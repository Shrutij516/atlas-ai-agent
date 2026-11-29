"""Eval 5: multi-agent graph vs the original single ReAct agent (commit 3873cb1).

Runs the SAME weather / news / weather+news queries through both systems with the
SAME model (GROQ_MODEL from backend/.env, overriding the original's dead llama default).

  multi    = current backend graph, in-process, production parallel fan-out
  baseline = the unmodified code from a separate git worktree at 3873cb1
             (evals/.work/baseline; create with `git worktree add --detach evals/.work/baseline 3873cb1`)

Each system must run in its own process (both define modules named agent/tools/config):

  python evals/eval_compare.py --system multi    [--runs 3]
  python evals/eval_compare.py --system baseline [--runs 3]

Queries needing the itinerary tool (m04-m07) are excluded: the baseline has no such tool,
so a comparison would only measure a missing feature. Resumable.
"""
from __future__ import annotations

import argparse
import asyncio
import json
import os
import sys
import time

sys.path.insert(0, str(__import__("pathlib").Path(__file__).resolve().parent))
import common  # noqa: E402
import reply_coverage as coverage  # noqa: E402

ALL = json.loads((common.EVALS / "routing_cases.json").read_text())["cases"]
CASES = [c for c in ALL if c["category"] in ("weather", "news") or c["id"] in ("m01", "m02", "m03")]
EST = {"weather": 3000, "news": 6500, "mixed": 8000}
BASELINE_WT = common.WORK_DIR / "baseline"


def prepare(system: str):
    """Return (runner, cleanup). runner(query, tracker) -> list[messages]."""
    model = common.load_backend_env()
    cls = common.make_retrying_chatgroq()
    from langchain_core.messages import HumanMessage

    if system == "multi":
        graph, _t, db_path = common.import_backend("compare_multi")
        import aiosqlite
        from langgraph.checkpoint.sqlite.aio import AsyncSqliteSaver

        state: dict = {}

        async def setup():
            state["conn"] = await aiosqlite.connect(db_path)
            saver = AsyncSqliteSaver(state["conn"])
            await saver.setup()
            from mcp_tools import load_mcp_tools  # noqa: PLC0415

            state["g"] = graph._build_graph(saver, await load_mcp_tools())

        async def runner(query, tracker):
            cfg = {"configurable": {"thread_id": f"cmp-{time.time_ns()}"}, "callbacks": [tracker]}
            res = await state["g"].ainvoke({"messages": [HumanMessage(content=query)]}, cfg)
            return res["messages"], res.get("route"), res.get("sub_results")

        async def cleanup():
            await state["conn"].close()

        return model, setup, runner, cleanup

    # baseline: import the ORIGINAL code from the worktree, untouched
    wt = BASELINE_WT / "backend"
    assert wt.exists(), f"missing worktree {wt}; create it first (see module docstring)"
    sys.path.insert(0, str(wt))
    os.environ["GROQ_MODEL"] = model  # same model as the multi-agent run
    import agent as base_agent  # noqa: PLC0415 - resolves to the worktree copy

    assert str(wt) in os.path.abspath(base_agent.__file__), base_agent.__file__
    base_agent.ChatGroq = cls
    state = {}

    async def setup():
        state["agent"] = base_agent.get_agent()

    async def runner(query, tracker):
        res = await state["agent"].ainvoke({"messages": [HumanMessage(content=query)]}, {"callbacks": [tracker]})
        return res["messages"], None, None

    async def cleanup():
        return None

    return model, setup, runner, cleanup


async def main_async(args) -> int:
    model, setup, runner, cleanup = prepare(args.system)
    await setup()
    store = common.ResultStore(f"compare_{args.system}")
    done = store.done()
    ran = 0
    try:
        for run in range(args.runs):
            for case in CASES:
                key = f"{case['id']}|{run}"
                if key in done:
                    continue
                cat = case["category"]
                common.check_daily_budget(EST[cat], args.daily_budget)
                if cat in ("news", "mixed"):
                    common.check_news_budget(2)
                waited = common.quiet_for(args.quiet) if common.LAST_CALLS else 0.0
                stats = common.RunStats()
                common.CURRENT_STATS.set(stats)
                common.CURRENT_LABEL.set(f"compare_{args.system}:{key}")
                tracker = common.make_tool_tracker()
                err, reply, routes, sub_results = None, "", None, None
                t0 = time.perf_counter()
                try:
                    msgs, routes, sub_results = await runner(case["query"], tracker)
                    reply = common.last_ai_text(msgs)
                except common.QuotaExhausted:
                    raise
                except Exception as exc:  # noqa: BLE001 - recorded as a failed run
                    err = f"{type(exc).__name__}: {str(exc)[:300]}"
                dt = time.perf_counter() - t0
                common.assert_no_upstream_quota(tracker.calls)
                common.record_news_calls(tracker.calls)
                cov = coverage.evaluate(case["routes"], tracker.calls, reply)
                tools_full = [{**c, "output": (c.get("output") or "")[:2500]} for c in tracker.calls]
                rec = store.add(key, system=args.system, case_id=case["id"], category=cat, run=run,
                                query=case["query"], expected_routes=sorted(case["routes"]), routes=routes,
                                latency_s=round(dt, 3), error=err, reply=reply[:6000], sub_results=sub_results, coverage=cov, coverage_checker_version=coverage.CHECKER_VERSION,
                                coverage_inputs={"temps_c": coverage.weather_temps(tracker.calls), "titles": coverage.news_titles(tracker.calls)},
                                tools=tools_full, pre_run_quiet_s=waited, model=model, **stats.summary(),
                                **{k: v for k, v in tracker.summary().items() if k != "tools"})
                ran += 1
                print(f"{args.system:8s} {key:8s} {dt:6.2f}s tools={rec['tool_calls']} llm={rec['llm_calls']} "
                      f"tok={rec['total_tokens']:5d} retries={rec['retries']} covered={cov['all_parts_covered']} "
                      f"{'ERR ' + err if err else ''}", flush=True)
    except common.QuotaExhausted as q:
        print(f"\nSTOPPED (quota): {q}", file=sys.stderr)
        return 3
    finally:
        await cleanup()
        print(f"\nran {ran} new runs; {len(store.all())}/{len(CASES) * args.runs} complete for {args.system}")
    return 0


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--system", choices=["multi", "baseline"], required=True)
    ap.add_argument("--runs", type=int, default=3)
    ap.add_argument("--daily-budget", type=int, default=190_000)
    ap.add_argument("--quiet", type=float, default=60.0)
    ap.add_argument("--only", default="", help="comma-separated case ids to run (e.g. m01,m02,m03); default all 23")
    args = ap.parse_args()
    if args.only:
        wanted = set(args.only.split(","))
        CASES[:] = [c for c in CASES if c["id"] in wanted]
    return asyncio.run(main_async(args))


if __name__ == "__main__":
    raise SystemExit(main())

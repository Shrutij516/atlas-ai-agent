"""Eval 2: end-to-end latency of the multi-agent graph, parallel fan-out vs sequential.

For each mixed query, runs the REAL graph two ways:
  parallel   = production graph (fan-out branches run concurrently)
  sequential = same production nodes, but sub-agent execution is serialized by a
               lock (eval-only wrapper in common.build_sequential_graph); production
               behaviour is unchanged.
Runs are counterbalanced (A/B order alternates) and each timed run starts after a
quiet period so the 8K tokens/min Groq bucket is full. Mixed queries that include
`itinerary` pause at interrupt(); the harness auto-approves and the reported latency
is first leg + resume leg (human think time excluded). Resumable.

  python evals/eval_latency.py [--runs 5] [--daily-budget 190000]
"""
from __future__ import annotations

import argparse
import asyncio
import json
import sys
import time

sys.path.insert(0, str(__import__("pathlib").Path(__file__).resolve().parent))
import common  # noqa: E402

CASES = [c for c in json.loads((common.EVALS / "routing_cases.json").read_text())["cases"] if c["category"] == "mixed"]
EST_TOKENS = 9000
EST_NEWS_CALLS = 2


async def timed_run(g, db, query: str, thread_id: str) -> dict:
    from langchain_core.messages import HumanMessage
    from langgraph.types import Command

    stats = common.RunStats()
    common.CURRENT_STATS.set(stats)
    tracker = common.make_tool_tracker()
    cfg = {"configurable": {"thread_id": thread_id}, "callbacks": [tracker]}
    out: dict = {"interrupted": False, "leg1_s": None, "leg2_s": 0.0, "error": None, "routes": None, "reply": ""}
    t0 = time.perf_counter()
    try:
        res = await g.ainvoke({"messages": [HumanMessage(content=query)]}, cfg)
        out["leg1_s"] = time.perf_counter() - t0
        if "__interrupt__" in res:
            out["interrupted"] = True
            out["proposal"] = res["__interrupt__"][0].value.get("proposed_item")
            t1 = time.perf_counter()
            res = await g.ainvoke(Command(resume={"decision": "approve"}), cfg)
            out["leg2_s"] = time.perf_counter() - t1
        out["routes"] = sorted(res.get("route") or [])
        out["reply"] = common.last_ai_text(res.get("messages", []))[:700]
    except common.QuotaExhausted:
        raise
    except Exception as exc:  # noqa: BLE001 - failed runs are recorded, not dropped
        out["error"] = f"{type(exc).__name__}: {str(exc)[:300]}"
    out["latency_s"] = time.perf_counter() - t0
    with db.get_connection() as conn:  # keep runs independent (overlap rule reads this table)
        conn.execute("DELETE FROM itinerary_items")
    common.assert_no_upstream_quota(tracker.calls)
    common.record_news_calls(tracker.calls)
    out["tools"] = tracker.summary()
    out.update(stats.summary())
    return out


async def main_async(args) -> int:
    import aiosqlite
    from langgraph.checkpoint.sqlite.aio import AsyncSqliteSaver

    model = common.load_backend_env()
    graph, _tools, db_path = common.import_backend("latency")
    import db
    from mcp_tools import load_mcp_tools

    conn = await aiosqlite.connect(db_path)
    saver = AsyncSqliteSaver(conn)
    await saver.setup()
    mcp_tools = await load_mcp_tools()
    graphs = {
        "parallel": graph._build_graph(saver, mcp_tools),
        "sequential": common.build_sequential_graph(graph, saver, mcp_tools),
    }
    store = common.ResultStore("latency")
    done = store.done()
    ran = 0
    try:
        for run in range(args.runs):
            for idx, case in enumerate(CASES):
                order = ["parallel", "sequential"] if (run + idx) % 2 == 0 else ["sequential", "parallel"]
                for variant in order:
                    key = f"{case['id']}|{variant}|{run}"
                    if key in done:
                        continue
                    common.check_daily_budget(EST_TOKENS, args.daily_budget)
                    if "news" in case["routes"]:
                        common.check_news_budget(EST_NEWS_CALLS)
                    waited = common.quiet_for(args.quiet) if common.LAST_CALLS else 0.0
                    common.CURRENT_LABEL.set(f"latency:{key}")
                    rec = await timed_run(graphs[variant], db, case["query"], f"lat-{key}-{int(time.time())}")
                    rec.update(case_id=case["id"], variant=variant, run=run, expected_routes=sorted(case["routes"]),
                               routes_match=rec["routes"] == sorted(case["routes"]), pre_run_quiet_s=waited, model=model)
                    store.add(key, **rec)
                    ran += 1
                    print(f"{key:28s} total={rec['latency_s']:6.2f}s leg1={rec['leg1_s'] or 0:5.2f}s "
                          f"retries={rec['retries']} tokens={rec['total_tokens']:5d} routes={rec['routes']} "
                          f"{'ERR ' + rec['error'] if rec['error'] else ''}", flush=True)
    except common.QuotaExhausted as q:
        print(f"\nSTOPPED (quota): {q}\nResume with the same command after the quota window resets.", file=sys.stderr)
        return 3
    finally:
        await conn.close()
        print(f"\nran {ran} new runs this invocation; {len(store.all())}/{len(CASES) * 2 * args.runs} complete")
    return 0


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--runs", type=int, default=5)
    ap.add_argument("--daily-budget", type=int, default=190_000)
    ap.add_argument("--quiet", type=float, default=60.0, help="seconds with no LLM calls before each timed run")
    return asyncio.run(main_async(ap.parse_args()))


if __name__ == "__main__":
    raise SystemExit(main())

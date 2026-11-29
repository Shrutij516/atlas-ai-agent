"""Eval 1: supervisor routing accuracy.

Runs the REAL supervisor node (graph.py's `supervisor_node`, pulled from the
compiled graph) in isolation, N times per query. No tools run, so no MCP/news
quota is used. Resumable: completed (case, run) pairs are skipped.

  python evals/eval_routing.py [--runs 3] [--daily-budget 190000] [--out routing]

--out names the results file (evals/results/<out>.jsonl); use a new name for a
fresh run, since an existing file's completed (case, run) pairs are skipped.
"""
from __future__ import annotations

import argparse
import json
import sys
import time

sys.path.insert(0, str(__import__("pathlib").Path(__file__).resolve().parent))
import common  # noqa: E402

CASES = json.loads((common.EVALS / "routing_cases.json").read_text())["cases"]
ROUTES = ["weather", "news", "itinerary"]
EST_TOKENS = 450  # measured ~423/call


def _stub_mcp_tools(tools_mod) -> dict:
    """Offline stand-ins so the graph can be built without the MCP server.

    Only the supervisor node runs here, so these are never called.
    """
    from langchain_core.tools import StructuredTool

    models = {
        "current_weather": tools_mod.CurrentWeatherInput,
        "weather_forecast": tools_mod.WeatherForecastInput,
        "news_headlines": tools_mod.NewsHeadlinesInput,
        "local_news": tools_mod.LocalNewsInput,
    }

    async def unused(**kwargs):
        raise RuntimeError("eval_routing runs only the supervisor; data tools are stubs")

    return {
        name: StructuredTool(name=name, description=f"Stub {name}.", args_schema=model, coroutine=unused)
        for name, model in models.items()
    }


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--runs", type=int, default=3)
    ap.add_argument("--daily-budget", type=int, default=190_000)
    ap.add_argument("--out", default="routing", help="results file name under evals/results/ (no extension)")
    args = ap.parse_args()

    model = common.load_backend_env()
    graph, tools_mod, _db = common.import_backend("routing")
    from langchain_core.messages import HumanMessage

    node = graph._build_graph(None, _stub_mcp_tools(tools_mod)).nodes["supervisor"].bound
    store = common.ResultStore(args.out)
    done = store.done()
    ran = 0
    try:
        # run index is the OUTER loop so a quota stop leaves balanced coverage
        for run in range(args.runs):
            for case in CASES:
                key = f"{case['id']}#{run}"
                if key in done:
                    continue
                common.check_daily_budget(EST_TOKENS, args.daily_budget)
                common.pace(EST_TOKENS)
                stats = common.RunStats()
                common.CURRENT_STATS.set(stats)
                common.CURRENT_LABEL.set(f"routing:{key}")
                t0 = time.perf_counter()
                pred, err = None, None
                try:
                    out = node.invoke({"messages": [HumanMessage(content=case["query"])]}, {})
                    pred = sorted(out["route"])
                except common.QuotaExhausted:
                    raise
                except Exception as exc:  # noqa: BLE001 - a failed case is a recorded failure
                    err = f"{type(exc).__name__}: {str(exc)[:300]}"
                dt = time.perf_counter() - t0
                store.add(key, case_id=case["id"], run=run, category=case["category"], query=case["query"],
                          expected=sorted(case["routes"]), predicted=pred, error=err,
                          latency_s=round(dt, 3), model=model, **stats.summary())
                ran += 1
                print(f"{key:8s} exp={sorted(case['routes'])!s:34s} pred={pred!s:34s} "
                      f"{'ERR '+err if err else 'ok' if pred == sorted(case['routes']) else 'MISS'}", flush=True)
    except common.QuotaExhausted as q:
        print(f"\nSTOPPED (quota): {q}\nResume tomorrow with the same command.", file=sys.stderr)
        return 3
    finally:
        print(f"\nran {ran} new calls this invocation; {len(store.all())}/{len(CASES) * args.runs} complete")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

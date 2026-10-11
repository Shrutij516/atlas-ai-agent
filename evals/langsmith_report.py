"""Summarize tokens, cost and tool-error rate from LangSmith traces of an eval run.

STATUS: written against the documented langsmith Client API but NOT exercised -
no LANGSMITH_API_KEY was available when these evals were produced, so this has
never run against live traces. Treat its first run as a smoke test.

Usage (the key is read only from your environment, never printed or stored):
  export LANGSMITH_API_KEY=...            # before running ANY eval runner
  export LANGSMITH_PROJECT=atlas-evals-1  # optional; common.langsmith_status() sets a default
  backend/.venv/bin/python evals/eval_compare.py --system multi --runs 1
  backend/.venv/bin/python evals/langsmith_report.py --project atlas-evals-1

Notes:
  * LangSmith only computes `total_cost` when it has pricing for the model; for
    Groq's openai/gpt-oss-120b it may be null, so list-price cost is also computed
    here from the traced token counts ($0.15/M in, $0.60/M out).
  * Tool runs that fail with GraphInterrupt are the intentional approval pause and
    are reported separately, not as errors.
"""
from __future__ import annotations

import argparse
import json
import os
import sys

sys.path.insert(0, str(__import__("pathlib").Path(__file__).resolve().parent))
import common  # noqa: E402


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--project", default=os.environ.get("LANGSMITH_PROJECT"))
    args = ap.parse_args()
    if not (os.environ.get("LANGSMITH_API_KEY") or os.environ.get("LANGCHAIN_API_KEY")):
        print("No LangSmith key in the environment; nothing to report.", file=sys.stderr)
        return 2
    if not args.project:
        print("Pass --project or set LANGSMITH_PROJECT.", file=sys.stderr)
        return 2
    from langsmith import Client

    client = Client()
    roots = list(client.list_runs(project_name=args.project, is_root=True))
    tools = list(client.list_runs(project_name=args.project, run_type="tool"))
    n = len(roots)
    tok_in = sum(r.prompt_tokens or 0 for r in roots)
    tok_out = sum(r.completion_tokens or 0 for r in roots)
    ls_cost = [r.total_cost for r in roots if r.total_cost is not None]
    interrupts = [t for t in tools if t.error and "Interrupt" in str(t.error)]
    errors = [t for t in tools if t.error and t not in interrupts]
    out = {
        "project": args.project, "root_runs": n,
        "mean_tokens_per_root_run": round((tok_in + tok_out) / n, 1) if n else None,
        "mean_input_tokens": round(tok_in / n, 1) if n else None,
        "mean_output_tokens": round(tok_out / n, 1) if n else None,
        "mean_cost_usd_list_price": round((tok_in / 1e6 * common.PRICE_IN_PER_M + tok_out / 1e6 * common.PRICE_OUT_PER_M) / n, 6) if n else None,
        "langsmith_reported_cost_available_for_runs": len(ls_cost),
        "mean_langsmith_reported_cost_usd": round(sum(ls_cost) / len(ls_cost), 6) if ls_cost else None,
        "tool_runs": len(tools), "tool_errors": len(errors), "tool_interrupts_not_errors": len(interrupts),
        "tool_error_rate": round(len(errors) / len(tools), 4) if tools else None,
    }
    print(json.dumps(out, indent=1))
    (common.RESULTS_DIR / "langsmith_summary.json").write_text(json.dumps(out, indent=1))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

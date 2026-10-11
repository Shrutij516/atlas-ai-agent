"""Aggregate raw eval outputs into evals/results.json and evals/RESULTS.md.

Pure function of the files in evals/results/ and evals/logs/ - re-run any time:
  python evals/report.py

Rules followed: exact counts with n; nothing rounded up; failed runs are counted
(never dropped); partial completion is stated explicitly.
"""
from __future__ import annotations

import json
import math
import subprocess
import sys
import time
from collections import Counter, defaultdict
from itertools import combinations

sys.path.insert(0, str(__import__("pathlib").Path(__file__).resolve().parent))
import common  # noqa: E402

ROUTES = ["weather", "news", "itinerary"]
CASES = {c["id"]: c for c in json.loads((common.EVALS / "routing_cases.json").read_text())["cases"]}


# ------------------------------------------------------------------ helpers
def wilson(k: int, n: int, z: float = 1.96):
    if n == 0:
        return None
    p = k / n
    d = 1 + z * z / n
    c = p + z * z / (2 * n)
    h = z * math.sqrt(p * (1 - p) / n + z * z / (4 * n * n))
    return [round((c - h) / d * 100, 1), round((c + h) / d * 100, 1)]


def frac(k: int, n: int) -> dict:
    return {"k": k, "n": n, "pct": round(100 * k / n, 1) if n else None, "wilson95_pct": wilson(k, n)}


def f1(x, nd=2):
    return "n/a" if x is None else f"{x:.{nd}f}"


def fr(d: dict) -> str:
    if d["n"] == 0:
        return "n/a (n=0)"
    lo, hi = d["wilson95_pct"]
    return f"{d['k']}/{d['n']} = {d['pct']}% (95% CI {lo}-{hi})"


def stats(vals: list[float]) -> dict:
    if not vals:
        return {"n": 0, "p50": None, "p95": None, "mean": None, "min": None, "max": None}
    return {"n": len(vals), "p50": common.percentile(vals, 50), "p95": common.percentile(vals, 95),
            "mean": sum(vals) / len(vals), "min": min(vals), "max": max(vals)}


def cells(label: str, s: dict) -> list:
    return [label, s["n"], f1(s["p50"]), f1(s["p95"]), f1(s["mean"]), f1(s["min"]), f1(s["max"])]


def table(headers: list[str], rows: list[list]) -> str:
    out = ["| " + " | ".join(headers) + " |", "|" + "|".join("---" for _ in headers) + "|"]
    out += ["| " + " | ".join(str(c) for c in r) + " |" for r in rows]
    return "\n".join(out)


def load(name: str) -> list[dict]:
    p = common.RESULTS_DIR / f"{name}.jsonl"
    d = {}
    for r in common.read_jsonl(p):
        d[r["key"]] = r
    return list(d.values())


def apply_reviews(fname: str, recs: list[dict]) -> list[dict]:
    """Apply logged manual corrections (results/manual_review.jsonl); every one is listed in RESULTS.md."""
    for rv in [r for r in common.read_jsonl(common.RESULTS_DIR / "manual_review.jsonl") if r["file"] == fname]:
        for r in recs:
            if r["key"] == rv["key"]:
                part = rv["field"].split(".")[2]
                r["coverage"]["parts"][part]["covered"] = rv["new"]
                flags = [v["covered"] for v in r["coverage"]["parts"].values()]
                r["coverage"]["all_parts_covered"] = False if any(f is False for f in flags) else (None if any(f is None for f in flags) else True)
                r["manual_override"] = True
    return recs


def pct_red(seq, par):
    return None if not seq or par is None or seq == 0 else round(100 * (seq - par) / seq, 1)


# ------------------------------------------------------------------ routing
def routing_section() -> dict:
    recs = load("routing")
    planned = len(CASES) * 3
    if not recs:
        return {"planned": planned, "completed": 0}
    exact = [r for r in recs if r["predicted"] is not None and set(r["predicted"]) == set(r["expected"])]
    failed = [r for r in recs if r["error"]]
    per_route = {}
    for rt in ROUTES:
        tp = fp = fn = 0
        for r in recs:
            exp, pred = set(r["expected"]), set(r["predicted"] or [])
            tp += rt in exp and rt in pred
            fp += rt not in exp and rt in pred
            fn += rt in exp and rt not in pred
        per_route[rt] = {"tp": tp, "fp": fp, "fn": fn,
                         "precision": frac(tp, tp + fp), "recall": frac(tp, tp + fn)}
    by_cat = defaultdict(list)
    for r in recs:
        by_cat[r["category"]].append(r)
    cat_acc = {c: frac(sum(1 for r in rs if r in exact), len(rs)) for c, rs in by_cat.items()}
    by_q = defaultdict(list)
    for r in recs:
        by_q[r["case_id"]].append(r)
    cons_eval = {q: rs for q, rs in by_q.items() if len([x for x in rs if x["predicted"] is not None]) >= 2}
    identical = [q for q, rs in cons_eval.items() if len({tuple(x["predicted"]) for x in rs if x["predicted"] is not None}) == 1]
    pair_agree = []
    for rs in cons_eval.values():
        ps = [tuple(x["predicted"]) for x in rs if x["predicted"] is not None]
        for a, b in combinations(ps, 2):
            pair_agree.append(a == b)
    all_runs = {q: rs for q, rs in by_q.items() if len(rs) >= 3}
    all_correct = [q for q, rs in all_runs.items() if all(r in exact for r in rs)]
    errors = [{"id": r["key"], "expected": r["expected"], "predicted": r["predicted"], "query": r["query"], "error": r["error"]}
              for r in recs if r not in exact]
    lat = [r["latency_s"] for r in recs if not r["error"]]
    return {
        "planned": planned, "completed": len(recs), "failed_calls": len(failed),
        "exact_match": frac(len(exact), len(recs)),
        "per_route": per_route, "per_category_exact_match": cat_acc,
        "consistency_identical_across_runs": frac(len(identical), len(cons_eval)),
        "consistency_pairwise_agreement": frac(sum(pair_agree), len(pair_agree)),
        "queries_with_all_3_runs_complete": len(all_runs),
        "queries_all_3_runs_exactly_correct": frac(len(all_correct), len(all_runs)),
        "supervisor_call_latency_s": stats(lat),
        "tokens_per_call_mean": round(sum(r["total_tokens"] for r in recs) / len(recs), 1),
        "mistakes": errors,
    }


# ------------------------------------------------------------------ latency
def latency_section() -> dict:
    recs = load("latency")
    planned = len([c for c in CASES.values() if c["category"] == "mixed"]) * 2 * 5
    if not recs:
        return {"planned": planned, "completed": 0}
    ok = [r for r in recs if not r["error"]]
    errs = [r for r in recs if r["error"]]

    def grp(rs, variant):
        return [r["latency_s"] for r in rs if r["variant"] == variant]

    def block(rs):
        par, seq = stats(grp(rs, "parallel")), stats(grp(rs, "sequential"))
        return {"parallel": par, "sequential": seq,
                "reduction_pct": {k: pct_red(seq[k], par[k]) for k in ("p50", "p95", "mean")}}

    subsets = {
        "all_runs_without_error": ok,
        "zero_retry_runs_only": [r for r in ok if r["retries"] == 0],
        "routes_matched_expected_only": [r for r in ok if r["routes_match"]],
        "weather_news_queries_only (no itinerary)": [r for r in ok if "itinerary" not in r["expected_routes"]],
        "queries_with_itinerary (leg1 + auto-approve resume)": [r for r in ok if "itinerary" in r["expected_routes"]],
    }
    paired = []
    idx = {(r["case_id"], r["run"], r["variant"]): r for r in ok}
    for (cid, run, v), r in idx.items():
        if v == "parallel" and (cid, run, "sequential") in idx:
            s = idx[(cid, run, "sequential")]
            paired.append({"case": cid, "run": run, "parallel_s": r["latency_s"], "sequential_s": s["latency_s"],
                           "diff_s": s["latency_s"] - r["latency_s"],
                           "both_zero_retry": r["retries"] == 0 and s["retries"] == 0})
    per_query = {}
    for cid in sorted({r["case_id"] for r in ok}):
        per_query[cid] = {v: stats([r["latency_s"] for r in ok if r["case_id"] == cid and r["variant"] == v]) for v in ("parallel", "sequential")}
    return {
        "planned": planned, "completed": len(recs), "runs_with_error": len(errs),
        "errors": [{"key": r["key"], "error": r["error"]} for r in errs],
        "subsets": {k: {"n_runs": len(v), **block(v)} for k, v in subsets.items()},
        "paired_runs": {"n_pairs": len(paired), "parallel_faster_in": frac(sum(1 for p in paired if p["diff_s"] > 0), len(paired)),
                        "median_diff_s_seq_minus_par": common.percentile([p["diff_s"] for p in paired], 50) if paired else None,
                        "pairs": paired},
        "per_query": per_query,
        "retries_in_runs": {"runs_with_retries": sum(1 for r in recs if r["retries"]), "total_retries": sum(r["retries"] for r in recs),
                            "total_retry_wait_s": round(sum(r["retry_wait_s"] for r in recs), 1)},
    }


# ------------------------------------------------------------------ compare
def compare_section() -> dict:
    m, b = apply_reviews("compare_multi.jsonl", load("compare_multi")), apply_reviews("compare_baseline.jsonl", load("compare_baseline"))
    out: dict = {"planned_per_system": 23 * 3, "completed": {"multi": len(m), "baseline": len(b)}}
    if not (m or b):
        return out

    def per_system(rs):
        if not rs:
            return None
        ok = [r for r in rs if not r["error"]]
        cats = {}
        for cat in ("weather", "news", "mixed"):
            c = [r for r in ok if r["category"] == cat]
            cats[cat] = {"n": len(c), "latency_s": stats([r["latency_s"] for r in c]),
                         "tool_calls_mean": round(sum(r["tool_calls"] for r in c) / len(c), 2) if c else None,
                         "llm_calls_mean": round(sum(r["llm_calls"] for r in c) / len(c), 2) if c else None,
                         "total_tokens_mean": round(sum(r["total_tokens"] for r in c) / len(c), 0) if c else None}
        mixed = [r for r in ok if r["category"] == "mixed"]
        mv = [r for r in mixed if r["coverage"]["all_parts_covered"] is not None]
        wn = {}
        for cat, part in (("weather", "weather"), ("news", "news")):
            rs_c = [r for r in ok if r["category"] == cat]
            ev = [r for r in rs_c if r["coverage"]["parts"][part]["covered"] is not None]
            wn[cat] = {"covered": frac(sum(1 for r in ev if r["coverage"]["parts"][part]["covered"]), len(ev)),
                       "unevaluable_no_tool_data": len(rs_c) - len(ev)}
        tools_total = sum(r["tool_calls"] for r in ok)
        return {
            "n_runs": len(rs), "n_errors": len(rs) - len(ok),
            "latency_s_all": stats([r["latency_s"] for r in ok]),
            "latency_s_zero_retry": stats([r["latency_s"] for r in ok if r["retries"] == 0]),
            "by_category": cats,
            "mixed_all_parts_covered": {**frac(sum(1 for r in mv if r["coverage"]["all_parts_covered"]), len(mv)),
                                        "unevaluable_no_tool_data": len(mixed) - len(mv), "n_mixed_runs": len(mixed)},
            "mixed_per_part": {part: {"tool_called": frac(sum(1 for r in mixed if r["coverage"]["parts"][part]["tool_called"]), len(mixed)),
                                      "covered_when_evaluable": frac(sum(1 for r in mixed if r["coverage"]["parts"][part]["covered"] is True),
                                                                     sum(1 for r in mixed if r["coverage"]["parts"][part]["covered"] is not None))}
                               for part in ("weather", "news")},
            "single_part_coverage": wn,
            "tool_calls_total": tools_total, "tool_errors_total": sum(r["tool_errors"] for r in ok),
            "tokens_per_request_mean": round(sum(r["total_tokens"] for r in ok) / len(ok), 0) if ok else None,
            "input_tokens_per_request_mean": round(sum(r["input_tokens"] for r in ok) / len(ok), 0) if ok else None,
            "output_tokens_per_request_mean": round(sum(r["output_tokens"] for r in ok) / len(ok), 0) if ok else None,
            "cost_usd_per_request_list_price_mean": round(sum(r["cost_usd_list_price"] for r in ok) / len(ok), 6) if ok else None,
            "retries": sum(r["retries"] for r in rs),
        }

    out["multi"], out["baseline"] = per_system(m), per_system(b)
    if m and b:
        shared = {(r["case_id"]) for r in m} & {(r["case_id"]) for r in b}
        out["queries_in_both_systems"] = len(shared)
    return out


# ------------------------------------------------------------------ tokens / tool errors / retries
def usage_section() -> dict:
    full_graph = [r for r in load("compare_multi") if not r["error"]] + [r for r in load("latency") if not r["error"] and r["variant"] == "parallel"]
    ledger = common.read_jsonl(common.LEDGER)
    by_label = Counter()
    calls_by_label = Counter()
    for r in ledger:
        key = (r.get("label") or "").split(":")[0] or "api_server(hitl)"
        by_label[key] += r.get("total_tokens", 0)
        calls_by_label[key] += 1
    tool_calls = tool_err = tool_int = 0
    for r in load("compare_multi") + load("compare_baseline") + load("latency"):
        t = r.get("tools")
        if isinstance(t, dict):
            tool_calls += t.get("tool_calls", 0)
            tool_err += t.get("tool_errors", 0)
            tool_int += t.get("tool_interrupts", 0)
        elif isinstance(t, list):
            tool_calls += len(t)
            tool_err += sum(1 for x in t if x.get("outcome") == "error")
            tool_int += sum(1 for x in t if x.get("outcome") == "interrupt")
    retries = common.read_jsonl(common.RETRY_LOG)
    return {
        "langsmith": {"enabled": False, "reason": "no LANGSMITH_API_KEY / LANGCHAIN_API_KEY was present in the environment when these evals ran"},
        "token_source": "per-call usage fields returned by Groq (the same numbers LangSmith would record), summed per request by evals/common.py",
        "full_graph_requests_counted": len(full_graph),
        "tokens_per_request_mean": round(sum(r["total_tokens"] for r in full_graph) / len(full_graph), 0) if full_graph else None,
        "input_tokens_per_request_mean": round(sum(r["input_tokens"] for r in full_graph) / len(full_graph), 0) if full_graph else None,
        "output_tokens_per_request_mean": round(sum(r["output_tokens"] for r in full_graph) / len(full_graph), 0) if full_graph else None,
        "list_price_cost_usd_per_request_mean": round(sum(r["cost_usd_list_price"] for r in full_graph) / len(full_graph), 6) if full_graph else None,
        "list_prices_usd_per_M_tokens": {"input": common.PRICE_IN_PER_M, "output": common.PRICE_OUT_PER_M},
        "tool_calls_total": tool_calls, "tool_errors_total": tool_err, "tool_interrupts_total_not_errors": tool_int,
        "tool_error_rate": frac(tool_err, tool_calls),
        "tokens_by_eval": dict(by_label), "llm_calls_by_eval": dict(calls_by_label),
        "ledger_total_tokens": sum(by_label.values()), "ledger_total_llm_calls": sum(calls_by_label.values()),
        "groq_retries": {"count": len(retries), "total_wait_s": round(sum(r.get("wait_s", 0) for r in retries), 1),
                         "by_status_limit": dict(Counter(f"{r.get('status')}/{r.get('limit')}" for r in retries))},
    }


def git(*a: str) -> str:
    try:
        return subprocess.run(["git", "-C", str(common.REPO), *a], capture_output=True, text=True, timeout=10).stdout.strip()
    except Exception:  # noqa: BLE001
        return "unknown"


# ------------------------------------------------------------------ main
def main() -> int:
    risk = json.loads((common.RESULTS_DIR / "risk_and_dates.json").read_text()) if (common.RESULTS_DIR / "risk_and_dates.json").exists() else None
    hitl_recs = load("hitl")
    hitl = next((r for r in hitl_recs if r["key"] == "summary"), None)
    R = {
        "generated_at": common.now_iso(),
        "repo_commit": git("rev-parse", "--short", "HEAD"), "baseline_commit": "3873cb1",
        "model": next((r.get("model") for r in load("routing") if r.get("model")), None),
        "routing": routing_section(), "latency": latency_section(),
        "risk_and_dates": risk and {"run_date": risk["run_date"], "risk": risk["risk"]["summary"], "dates": risk["dates"]["summary"]},
        "hitl": hitl and hitl["summary"], "compare": compare_section(), "usage": usage_section(),
    }
    (common.EVALS / "results.json").write_text(json.dumps(R, indent=1, default=str))
    (common.EVALS / "RESULTS.md").write_text(render(R, risk, hitl))
    print(f"wrote {common.EVALS/'results.json'} and {common.EVALS/'RESULTS.md'}")
    return 0


def render(R: dict, risk, hitl) -> str:
    L: list[str] = []
    a = L.append
    a("# Atlas evaluation results\n")
    a(f"Generated {R['generated_at']} · repo commit `{R['repo_commit']}` · baseline commit `{R['baseline_commit']}` · model `{R['model']}` "
      "(Groq free tier).\n")
    a("Every number below is computed by `evals/report.py` from the raw per-run records in `evals/results/*.jsonl` "
      "(one line per run, including failures). Nothing is rounded up; proportions show exact k/n and a 95% Wilson interval; "
      "failed runs count against the system and are never dropped. The only runs removed from the data are ones invalidated by a defect in the harness itself; they are kept in a separate file and listed under \"Data-quality events\" below.\n")

    # completion
    rt, lt, cp = R["routing"], R["latency"], R["compare"]
    a("## 0. Completion status (read this first)\n")
    a("The free Groq tier allows 200,000 tokens/day and 8,000 tokens/minute for this model, and NewsAPI's free tier allows 100 calls/day. "
      "The full suite specified needs well over 1M tokens, so evals run in priority order, resumably, and **anything not yet run is listed as such, not estimated.**\n")
    rows = [
        ["1 Routing (40 queries x 3 runs)", f"{rt.get('completed', 0)}/{rt['planned']}"],
        ["2 Latency (7 mixed queries x 2 variants x 5 runs)", f"{lt.get('completed', 0)}/{lt['planned']}"],
        ["3 Risk rules (30 proposals) + date normalization (20 strings)", "30/30 + 20/20 (deterministic)" if risk else "not run"],
        ["4 HITL integrity (20 proposals via real API)", f"{hitl['summary']['n_run']}/20 run" if hitl else "not run"],
        ["5a Baseline comparison: multi-agent runs (23 queries x 3)", f"{cp['completed']['multi']}/{cp['planned_per_system']}"],
        ["5b Baseline comparison: single-agent runs (23 queries x 3)", f"{cp['completed']['baseline']}/{cp['planned_per_system']}"],
        ["6 Tracing / tokens / cost", "LangSmith NOT enabled (no key in environment); local per-call accounting used"],
    ]
    a(table(["Eval", "Completed / planned"], rows) + "\n")

    # 1 routing
    a("## 1. Routing eval (supervisor node only)\n")
    if rt.get("completed"):
        a("**How computed.** The real `supervisor_node` (pulled from the compiled graph, no tools executed) is called 3 times per query with a single "
          "`HumanMessage`. A prediction is correct only if the *set* of routes equals the labeled set exactly. Per-route precision/recall are micro-averaged over "
          "all completed runs (a failed call counts as a miss for every expected route and produces no false positives).\n")
        a(f"- Exact-match accuracy (run level): **{fr(rt['exact_match'])}**; failed calls: {rt['failed_calls']}")
        a(f"- Queries exactly correct in all 3 runs: {fr(rt['queries_all_3_runs_exactly_correct'])} (of {rt['queries_with_all_3_runs_complete']} queries with 3 completed runs)")
        a(f"- Consistency, identical route set in every run of a query: {fr(rt['consistency_identical_across_runs'])}")
        a(f"- Consistency, pairwise agreement between runs: {fr(rt['consistency_pairwise_agreement'])}")
        a(f"- Supervisor call latency (s): p50 {f1(rt['supervisor_call_latency_s']['p50'])}, p95 {f1(rt['supervisor_call_latency_s']['p95'])}, "
          f"n={rt['supervisor_call_latency_s']['n']}; mean tokens/call {rt['tokens_per_call_mean']}\n")
        a(table(["Route", "TP", "FP", "FN", "Precision", "Recall"],
                [[k, v["tp"], v["fp"], v["fn"], fr(v["precision"]), fr(v["recall"])] for k, v in rt["per_route"].items()]) + "\n")
        a(table(["Category", "Exact-match accuracy"], [[k, fr(v)] for k, v in rt["per_category_exact_match"].items()]) + "\n")
        a(f"**Read with care:** a perfect score on 40 author-written queries (only {sum(1 for c in CASES.values() if c.get('hard'))} marked `hard`) mostly shows there are no gross routing errors on clear-cut phrasing. "
          "It is weak evidence about ambiguous or adversarial requests (e.g. a trip request with no dates, or travel advice that is not weather or news), which this set barely contains and which were not run.\n")
        a("Every misrouted run:\n")
        a(table(["Run", "Expected", "Predicted", "Query / error"],
                [[m["id"], m["expected"], m["predicted"], (m["error"] or m["query"])[:110]] for m in rt["mistakes"]]) if rt["mistakes"] else "_None._")
        a("")
    else:
        a("_Not run yet._\n")

    # 2 latency
    a("## 2. Latency: parallel fan-out vs sequential\n")
    if lt.get("completed"):
        a("**How computed.** Wall-clock seconds for the whole graph (`ainvoke`) on the 7 mixed queries, in-process (no HTTP/SSE layer). *parallel* = production graph; "
          "*sequential* = the same production nodes with sub-agent execution serialized by a lock (eval-only). A/B order alternates per run; each timed run starts "
          "after 60s without LLM calls so the 8K tokens/min bucket is full. Queries that include itinerary pause at `interrupt()`; the harness auto-approves and the "
          "latency is first leg + resume leg (the itinerary node re-executes on resume, which is real production behaviour). `% reduction = (sequential - parallel) / sequential`. "
          "Runs that errored are excluded from the timing stats and listed below.\n")
        for name, blk in lt["subsets"].items():
            a(f"**{name}** (n_runs={blk['n_runs']})\n")
            a(table(["Variant", "n", "p50 s", "p95 s", "mean s", "min s", "max s"],
                    [cells("parallel", blk["parallel"]), cells("sequential", blk["sequential"])]))
            a(f"\n% reduction (parallel vs sequential): p50 {blk['reduction_pct']['p50']}%, p95 {blk['reduction_pct']['p95']}%, mean {blk['reduction_pct']['mean']}%\n")
        pr = lt["paired_runs"]
        a(f"Paired by (query, run): parallel faster in {fr(pr['parallel_faster_in'])}; median (sequential - parallel) = {f1(pr['median_diff_s_seq_minus_par'])} s over {pr['n_pairs']} pairs.\n")
        r_ = lt["retries_in_runs"]
        a(f"Rate-limit retries inside timed runs: {r_['runs_with_retries']} runs affected, {r_['total_retries']} retries, {r_['total_retry_wait_s']} s of backoff included in those latencies.\n")
        a(f"Runs with errors: {lt['runs_with_error']}" + ("" if not lt["errors"] else "\n" + "\n".join(f"- `{e['key']}`: {e['error']}" for e in lt["errors"])) + "\n")
        a("Per query (p50 seconds, n):\n")
        a(table(["Query", "parallel p50 (n)", "sequential p50 (n)"],
                [[q, f"{f1(v['parallel']['p50'])} ({v['parallel']['n']})", f"{f1(v['sequential']['p50'])} ({v['sequential']['n']})"] for q, v in lt["per_query"].items()]) + "\n")
    else:
        a("**No latency data exists yet (0/70 runs).** The free-tier daily token cap (200K tokens/day) was used up by the higher-priority evals (routing, HITL, partial comparison) before this one "
          "could start, so there is **no parallel-vs-sequential number to report and none is estimated.** The runner (`evals/eval_latency.py`) is implemented and resumable; its graph construction and the "
          "sequential-variant lock were checked offline (a `--runs 0` dry run builds both graphs; the lock serializes two 0.5 s tasks to 1.02 s), but it has **not** yet executed a real timed run, "
          "so expect to shake out bugs on its first live run. One real data point does hint at the mechanism: a parallel multi-agent run (`compare_multi m02|1`) hit 6 per-minute rate-limit retries and took ~80 s "
          "because fan-out concentrates tokens into a few seconds against the 8K tokens/minute cap. That is a single observation, not a latency result.\n")

    # 3 risk
    a("## 3. Risk rules and date normalization (deterministic, no LLM)\n")
    if risk:
        rs, ds = risk["risk"]["summary"], risk["dates"]["summary"]
        a("**How computed.** 30 author-written proposals (15 seeded risky across rules R1 past start, R2 end<start, R3 overlap with an existing same-city trip, R4 >21 nights; "
          "15 clean, including boundary and near-miss cases). `risk.assess_itinerary_risk` is called directly against a throwaway SQLite DB; fired rules are decoded "
          "from the returned reason strings. Dates are stored as offsets from the run date so the set is date-independent. Level is checked too (R1/R2 -> high, R3/R4 -> medium).\n")
        a(table(["Rule", "TP", "FP", "FN", "Precision", "Recall"],
                [[k, v["tp"], v["fp"], v["fn"], f1(v["precision"]), f1(v["recall"])] for k, v in rs["per_rule"].items()] +
                [["overall (rule instances)", rs["overall_rule_level"]["tp"], rs["overall_rule_level"]["fp"], rs["overall_rule_level"]["fn"],
                  f1(rs["overall_rule_level"]["precision"]), f1(rs["overall_rule_level"]["recall"])]]) + "\n")
        a(f"- Risky proposals flagged at all: {rs['risky_flagged_at_all']}; clean proposals falsely flagged: {rs['clean_false_positives']}")
        a(f"- Exact rule-set match: {rs['case_level_exact_rule_set']}; risk level correct: {rs['level_accuracy']}; failing cases: {rs['failures']}\n")
        for r in risk["risk"]["rows"]:
            if not (r["rules_exact"] and r["level_ok"]):
                a(f"- **{r['id']}** FAILED: expected {r['expected_rules']}, fired {r['fired_rules']} ({r['adversarial']}).")
        a(f"\n**`_normalize_date`** on 20 strings: **{ds['correct']}/{ds['n']} = {ds['pct_correct']}% correct** "
          f"({ds['correct_excluding_ambiguous']}/{ds['n_excluding_ambiguous']} excluding 2 cases flagged ambiguous in the test set). Failing: {ds['failures']}.\n")
        for r in risk["dates"]["rows"]:
            if not r["correct"]:
                a(f"- **{r['id']}** `{r['input']}`: expected {r['expected']}, got {r['got']} (error: {r['error']}). {r['note'] or ''}")
        before_path = common.RESULTS_DIR / "risk_and_dates_before_fix.json"
        if before_path.exists():
            b = json.loads(before_path.read_text())
            bs, bd = b["risk"]["summary"], b["dates"]["summary"]
            a("\n### Documented fix: R3 city normalization (before / after)\n")
            a("The first run (`evals/results/risk_and_dates_before_fix.json`, repo commit `6245446`) failed case **r04** (`Lisbon, Portugal` vs an existing `Lisbon` trip): R3 compared "
              "city strings by exact casefold, so the overlap was missed. `backend/risk.py` now compares a normalized key (casefold, whitespace collapsed, anything after the first comma dropped) "
              "and `backend/tests/test_risk.py` covers it. The test set and cases were **not** changed between runs; only the code under test was. Because the fix was made after seeing "
              "this failure, the 'after' numbers are not a blind measurement of R3. Known trade-off: `Paris, FR` and `Paris, TX` now compare equal (an extra warning, not a missed one); "
              "no case in this set exercises that.\n")
            rows = []
            for k in ["R1", "R2", "R3", "R4"]:
                rows.append([k, f"{f1(bs['per_rule'][k]['precision'])} / {f1(bs['per_rule'][k]['recall'])}", f"{f1(rs['per_rule'][k]['precision'])} / {f1(rs['per_rule'][k]['recall'])}"])
            rows.append(["overall (rule instances)", f"TP {bs['overall_rule_level']['tp']} FP {bs['overall_rule_level']['fp']} FN {bs['overall_rule_level']['fn']}  "
                         f"{f1(bs['overall_rule_level']['precision'])} / {f1(bs['overall_rule_level']['recall'])}",
                         f"TP {rs['overall_rule_level']['tp']} FP {rs['overall_rule_level']['fp']} FN {rs['overall_rule_level']['fn']}  "
                         f"{f1(rs['overall_rule_level']['precision'])} / {f1(rs['overall_rule_level']['recall'])}"])
            rows.append(["risky flagged at all", bs["risky_flagged_at_all"], rs["risky_flagged_at_all"]])
            rows.append(["clean falsely flagged", bs["clean_false_positives"], rs["clean_false_positives"]])
            rows.append(["exact rule-set match", bs["case_level_exact_rule_set"], rs["case_level_exact_rule_set"]])
            rows.append(["`_normalize_date` correct", f"{bd['correct']}/{bd['n']}", f"{ds['correct']}/{ds['n']}"])
            a(table(["Metric (precision / recall)", "Before fix", "After fix"], rows) + "\n")
            a("**d15 (`Feb 29`, no year) is unchanged and still counted as a miss.** Its rejection is now documented as intentional behavior in the README and pinned by "
              "`backend/tests/test_dates.py`, but the eval's original expectation (resolve to the next leap year) was not edited to make the score look better. "
              "Mechanism, for the record: `_normalize_date` parses with two default years (1904, 1905) to detect a missing year; dateutil raises on the non-leap default, so the input "
              "is rejected before the leap-year roll-forward in `_with_year` can run. That branch is therefore unreachable for this input.\n")
        a("")
    else:
        a("_Not run yet._\n")

    # 4 hitl
    a("## 4. Human-in-the-loop integrity (real API, 20 proposals)\n")
    if hitl:
        s = hitl["summary"]
        a("**How computed.** `backend/main.py` runs as a subprocess against an isolated SQLite DB. For each proposal the harness calls `POST /chat/stream` "
          "(expects `pending_approval`), checks the DB is unchanged, then calls `POST /approve` with approve / edit / reject (8/6/6 planned). It then reads SQLite directly. "
          "A proposal passes only if all applicable checks pass; one that never reached `pending_approval` is a failure.\n")
        a(f"- **Passed all checks: {s['passed_all_checks']}/{s['n_run']}** (planned 20); reached `pending_approval`: {s['reached_pending_approval']}/{s['n_run']}")
        a(f"- Orphan `itinerary_items` rows with no matching approved/edited audit row: **{s['orphan_item_rows_without_matching_approved_or_edited_audit_row']}**; "
          f"item rows = {s['itinerary_items_rows']}, audit rows = {s['audit_log_rows']}; item-row count equals approve+edit count: {s['item_rows_equal_expected_count']}\n")
        a(table(["Action", "n", "passed"], [[k, v["n"], v["passed"]] for k, v in s["by_action"].items()]) + "\n")
        applic = {}
        for r in hitl["results"]:
            for k, v in r["checks"].items():
                a_, p_ = applic.get(k, (0, 0))
                applic[k] = (a_ + 1, p_ + (1 if v else 0))
        a("Each check is counted only over the proposals it applies to (e.g. `no_item_written` applies to rejects only):\n")
        a(table(["Check", "passed / applicable"], [[k, f"{p_}/{a_}"] for k, (a_, p_) in sorted(applic.items())]) + "\n")
        for r in hitl["results"]:
            if not r.get("passed"):
                a(f"- FAILED #{r['i']} ({r['action']}): failed checks {[k for k, v in r['checks'].items() if not v]}; notes {r['notes']}")
        a("")
    else:
        a("_Not run yet._\n")

    # 5 compare
    a("## 5. Baseline: original single ReAct agent (3873cb1) vs current multi-agent\n")
    if cp["completed"]["multi"] or cp["completed"]["baseline"]:
        a("**How computed.** Same weather (10), news (10) and weather+news mixed (3) queries, same model, same MCP server. The baseline is the unmodified code from a separate "
          "worktree at `3873cb1` (4 tools, one ReAct loop). Itinerary queries are excluded (baseline has no such tool). Coverage is judged by `evals/reply_coverage.py`, grounded in what "
          "the tools returned in that run: weather is covered if the reply states a temperature within 0.51 of a returned value; news is covered if the reply reuses >=60% of the "
          "distinctive words of a returned headline. Runs where a tool returned no usable data are *unevaluable* and excluded from the coverage denominator (counted separately). "
          "The two systems were run in separate time blocks, not interleaved.\n")
        for sysname in ("multi", "baseline"):
            S = cp[sysname]
            a(f"### {sysname}-agent (n_runs={S['n_runs'] if S else 0})\n")
            if not S:
                a("_Not run yet._\n")
                continue
            a(f"- Errors: {S['n_errors']}; retries: {S['retries']}; tool calls {S['tool_calls_total']}, tool errors {S['tool_errors_total']}")
            a(f"- Latency s, all runs: n={S['latency_s_all']['n']} p50 {f1(S['latency_s_all']['p50'])} p95 {f1(S['latency_s_all']['p95'])} mean {f1(S['latency_s_all']['mean'])}; "
              f"zero-retry runs only: n={S['latency_s_zero_retry']['n']} p50 {f1(S['latency_s_zero_retry']['p50'])} p95 {f1(S['latency_s_zero_retry']['p95'])}")
            a(f"- Mean tokens/request {S['tokens_per_request_mean']} (in {S['input_tokens_per_request_mean']}, out {S['output_tokens_per_request_mean']}); list-price cost/request ${S['cost_usd_per_request_list_price_mean']}")
            m_ = S["mixed_all_parts_covered"]
            a(f"- **Mixed weather+news: reply covers every part: {fr({k: m_[k] for k in ('k', 'n', 'pct', 'wilson95_pct')})}** "
              f"(+{m_['unevaluable_no_tool_data']} of {m_['n_mixed_runs']} mixed runs unevaluable)")
            for part, v in S["mixed_per_part"].items():
                a(f"  - {part}: tool called in {fr(v['tool_called'])}; covered when evaluable {fr(v['covered_when_evaluable'])}")
            for cat, v in S["single_part_coverage"].items():
                if v["covered"]["n"] or v["unevaluable_no_tool_data"]:
                    a(f"- {cat}-only queries: reply covers the part {fr(v['covered'])} (+{v['unevaluable_no_tool_data']} unevaluable)")
            a("")
            a(table(["Category", "n", "p50 s", "p95 s", "mean s", "tool calls/run", "LLM calls/run", "tokens/run"],
                    [[c, v["n"], f1(v["latency_s"]["p50"]), f1(v["latency_s"]["p95"]), f1(v["latency_s"]["mean"]), v["tool_calls_mean"], v["llm_calls_mean"], v["total_tokens_mean"]]
                     for c, v in S["by_category"].items() if v["n"]]) + "\n")
        M, B = cp.get("multi"), cp.get("baseline")
        if M and B and M["mixed_all_parts_covered"]["n"] and B["mixed_all_parts_covered"]["n"]:
            mp, bp = M["latency_s_zero_retry"]["p50"], B["latency_s_zero_retry"]["p50"]
            mt, bt = M["tokens_per_request_mean"], B["tokens_per_request_mean"]
            mc = M["mixed_all_parts_covered"]["k"] / max(1, M["mixed_all_parts_covered"]["n"])
            bc = B["mixed_all_parts_covered"]["k"] / max(1, B["mixed_all_parts_covered"]["n"])
            worse = [d for d, w in (("slower (zero-retry median)", mp is not None and bp is not None and mp > bp),
                                    ("more tokens per request", mt > bt), ("lower full-coverage rate", mc < bc)) if w]
            mm_ = [r for r in apply_reviews("compare_multi.jsonl", load("compare_multi")) if r["category"] == "mixed"]
            worst = max(mm_, key=lambda r: r["total_tokens"]) if mm_ else None
            verdict = (f"**On these queries the multi-agent graph is not better; it is: {', '.join(worse)}.**" if worse else
                       "On these queries the multi-agent graph was not worse on latency, tokens or coverage.")
            a("**Reading this honestly.** " +
              f"On the {M['by_category']['mixed']['n']} multi-agent and {B['by_category']['mixed']['n']} baseline runs of the weather+news queries: "
              f"the single agent covered every part in {B['mixed_all_parts_covered']['k']}/{B['mixed_all_parts_covered']['n']} runs, the multi-agent graph in "
              f"{M['mixed_all_parts_covered']['k']}/{M['mixed_all_parts_covered']['n']}. Median latency on zero-retry runs: baseline {f1(bp)} s vs multi-agent {f1(mp)} s. "
              f"Mean tokens per request: baseline {bt:.0f} vs multi-agent {mt:.0f}"
              + (f" (the multi-agent mean includes `{worst['key']}`: {worst['total_tokens']} tokens, {worst['retries']} rate-limit retries; see raw rows)" if worst and worst["retries"] else "")
              + f". {verdict} With n this small none of this supports a conclusion in either direction, and it says nothing about weather-only, news-only "
              "or itinerary queries, which are the cases where a router could plausibly help.\n")
        a("**Raw per-run rows (every completed comparison run, nothing filtered):**\n")
        raw = []
        for sysname, fname in (("multi", "compare_multi"), ("baseline", "compare_baseline")):
            for r in sorted(apply_reviews(fname + ".jsonl", load(fname)), key=lambda x: (x["case_id"], x["run"])):
                cov = r["coverage"]
                raw.append([sysname, r["key"].replace("|", " run "), f"{r['latency_s']:.2f}", r["retries"], r["tool_calls"], r["tool_errors"], r["llm_calls"], r["total_tokens"],
                            cov["all_parts_covered"], "yes" if r.get("manual_override") else "", (r["error"] or "")[:60]])
        a(table(["system", "run", "latency s", "retries", "tool calls", "tool errors", "LLM calls", "tokens", "all parts covered", "manual override", "error"], raw) + "\n")
    else:
        a("_Not run yet._\n")

    # 6 usage
    u = R["usage"]
    a("## 6. Tokens, cost, tool errors, retries\n")
    a("**LangSmith was not enabled**: no `LANGSMITH_API_KEY`/`LANGCHAIN_API_KEY` existed in the environment, and the harness only ever reads the key from the environment "
      "(never printed or written). `evals/common.py::langsmith_status()` turns tracing on automatically when the key is present. "
      "In its absence every LLM call is recorded locally from Groq's own usage fields (the numbers LangSmith would show), and tool outcomes from LangChain callbacks "
      "(the same events a trace records). These are **not** LangSmith traces and have not been cross-checked against any.\n")
    a(f"- Full-graph requests counted (multi-agent comparison runs + parallel latency runs): {u['full_graph_requests_counted']}")
    a(f"- Mean tokens per request: {u['tokens_per_request_mean']} (input {u['input_tokens_per_request_mean']}, output {u['output_tokens_per_request_mean']})")
    a(f"- Mean cost per request at list price (${u['list_prices_usd_per_M_tokens']['input']}/M in, ${u['list_prices_usd_per_M_tokens']['output']}/M out): ${u['list_price_cost_usd_per_request_mean']} "
      "(actual spend on the free tier: $0)")
    a(f"- Tool-error rate: {fr(u['tool_error_rate'])}. An error is an exception, an `Error:` string returned by a tool, or `status=error`. "
      f"{u['tool_interrupts_total_not_errors']} `GraphInterrupt`s (the intentional approval pause) are counted separately and are not errors.")
    a(f"- Groq retries: {u['groq_retries']['count']} total, {u['groq_retries']['total_wait_s']} s of backoff, by status/limit {u['groq_retries']['by_status_limit']}")
    a(f"- Tokens spent by eval (all, incl. calibration): {u['tokens_by_eval']}; total {u['ledger_total_tokens']} tokens over {u['ledger_total_llm_calls']} LLM calls\n")

    a("## Data-quality events (everything that was discarded, corrected or estimated)\n")
    disc = common.read_jsonl(common.RESULTS_DIR / "discarded_invalid_runs.jsonl")
    a(f"- **Discarded runs: {len(disc)}** (kept verbatim in `evals/results/discarded_invalid_runs.jsonl`). Reason: harness defect, not a system result: "
      "retry/backoff and token accounting initially covered only the sync LLM path, so the first baseline attempt (async `ainvoke` path) recorded `llm_calls=0` and two of its runs died on un-retried "
      "per-minute 429s. Fixed (`_agenerate`/`_astream` wrapped), then the same 3 baseline queries were rerun.")
    rev = common.read_jsonl(common.RESULTS_DIR / "manual_review.jsonl")
    for rv in rev:
        a(f"- **Manual correction** `{rv['file']}` `{rv['key']}` `{rv['field']}`: {rv['old']} -> {rv['new']}. {rv['reason']}")
    a("- **Estimated ledger entry**: the discarded baseline attempt consumed real tokens that were never recorded; a labelled 7,500-token estimate (`unaccounted_baseline_runs_estimate`) "
      "was added to the daily-budget ledger so the guard stays conservative. It is excluded from the per-request token averages above.")
    a("- Replies in the first 6 comparison records were stored truncated at 900 characters (their coverage verdicts were computed at run time on the full reply). "
      "Later records store up to 6000 characters plus the per-agent findings.\n")

    a("## Remaining work and rough cost\n")
    mm, bb = load("compare_multi"), load("compare_baseline")
    mixed_tok = sorted(r["total_tokens"] for r in mm + bb if r["category"] == "mixed" and not r["error"])
    med_mixed = mixed_tok[len(mixed_tok) // 2] if mixed_tok else 5800
    WEATHER_TOK, NEWS_TOK = 2500, 4500  # weather: one calibration run (2,520 tokens); news-only: UNMEASURED assumption
    def left(cat):  # remaining comparison runs for a category across both systems
        per = {"weather": 10, "news": 10, "mixed": 3}[cat] * 3
        return sum(per - len([r for r in rs if r["category"] == cat]) for rs in (mm, bb))
    cmp_tok = left("weather") * WEATHER_TOK + left("news") * NEWS_TOK + left("mixed") * med_mixed
    lat_tok = rem_lat = lt["planned"] - lt.get("completed", 0)
    lat_tok = rem_lat * med_mixed
    total = cmp_tok + lat_tok
    a(f"- Not yet run: routing {rt['planned'] - rt.get('completed', 0)}, latency {rem_lat} runs, comparison {left('weather') + left('news') + left('mixed')} runs (both systems), "
      f"HITL {20 - (hitl['summary']['n_run'] if hitl else 0)} proposals.")
    a(f"- **Rough estimate, not measured:** comparison ~{cmp_tok / 1e3:.0f}K tokens (weather runs at {WEATHER_TOK}, news-only at an *assumed* {NEWS_TOK}, mixed at the measured median {med_mixed}) + latency ~{lat_tok / 1e3:.0f}K "
      f"(mixed median, itinerary queries may differ) = ~{total / 1e3:.0f}K tokens. At 190K/day on the free tier that is about {total / 190000:.1f} more days; on a paid tier at list price "
      f"(~65% input / 35% output) roughly ${total / 1e6 * (0.65 * common.PRICE_IN_PER_M + 0.35 * common.PRICE_OUT_PER_M):.2f}. NewsAPI's 100 calls/day is a second, independent cap on the news-heavy runs.\n")

    a("## Known limitations\n")
    for s in [
        "**Author-written test sets.** All labels (routing, risk, dates, HITL plan, coverage rules) were written by the same people who know the implementation; expect optimism. "
        "The routing set mixes easy and `hard=true` cases, the risk/date sets include adversarial cases that did fail, but none of it is independent or blind.",
        "**Small n.** 40 queries x 3 runs, 20 HITL proposals, 5 latency runs per query/variant. Wilson intervals are shown and are wide; p95 on small n is essentially the maximum. "
        "Repeated runs of the same query are not independent samples of query difficulty.",
        "**Free-tier API variance and quotas.** 429s, queueing, and provider latency drift affect timings; retries/backoff are logged and their wait time is inside the reported latency "
        "(a zero-retry subset is also reported). Daily token and NewsAPI caps limit how much could run per day, see section 0.",
        "**One model.** Everything ran on the model in `backend/.env`. The baseline's prompt/tool wiring was written for a different (now retired) model, so the comparison measures "
        "'original design on this model', not the original in its best case.",
        "**Latency is in-process.** It excludes HTTP/SSE and frontend time. The sequential variant is an eval-only lock around sub-agent execution (production code untouched); the order "
        "in which the lock is acquired within a step is not controlled.",
        "**Coverage is a heuristic** (temperature number match, headline-word overlap): English only, can miss paraphrase and can credit coincidences. It is meant to detect dropped parts, not quality.",
        "**Baseline and multi-agent were run in separate time blocks**, so provider speed drift between blocks is a confounder.",
        "**HITL linkage.** `itinerary_items` has no thread/audit foreign key, so item rows are matched to audit rows by value equality; the plan uses unique cities/dates to keep this unambiguous. "
        "The checks verify the persisted data, not the wording of the model's reply.",
        "**Tracing.** See section 6: LangSmith was not available, so token/tool numbers are locally recorded, not trace-derived.",
    ]:
        a(f"- {s}")
    a("\n## Reproduce\n")
    a("```bash\n# prerequisites: backend/.venv (Python 3.11), mcp-server running on :8001, GROQ_API_KEY in backend/.env\n"
      "backend/.venv/bin/python evals/eval_risk.py\n"
      "backend/.venv/bin/python evals/eval_routing.py --runs 3\n"
      "backend/.venv/bin/python evals/eval_hitl.py\n"
      "backend/.venv/bin/python evals/eval_latency.py --runs 5\n"
      "git worktree add --detach evals/.work/baseline 3873cb1\n"
      "backend/.venv/bin/python evals/eval_compare.py --system multi --runs 3\n"
      "backend/.venv/bin/python evals/eval_compare.py --system baseline --runs 3\n"
      "backend/.venv/bin/python evals/report.py\n"
      "# optional: export LANGSMITH_API_KEY=... before running to enable tracing\n```\n"
      "Each runner is resumable and stops cleanly at a quota limit (exit code 3); re-run the same command after the window resets.\n")
    return "\n".join(L) + "\n"


if __name__ == "__main__":
    raise SystemExit(main())

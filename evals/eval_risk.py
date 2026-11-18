"""Eval 3: deterministic risk rules + date normalization. No LLM, no API quota.

  python evals/eval_risk.py

Calls backend/risk.py::assess_itinerary_risk and tools._normalize_date directly,
against a throwaway SQLite DB (the real db.py with an isolated path).
"""
from __future__ import annotations

import json
import re
import sys
from datetime import date, timedelta

sys.path.insert(0, str(__import__("pathlib").Path(__file__).resolve().parent))
import common  # noqa: E402

RULE_PATTERNS = {
    "R1": re.compile(r"is in the past"),
    "R2": re.compile(r"is before start date"),
    "R3": re.compile(r"Overlaps an existing"),
    "R4": re.compile(r"longer than the"),
}
RULE_LEVEL = {"R1": "high", "R2": "high", "R3": "medium", "R4": "medium"}
ORDER = {"low": 0, "medium": 1, "high": 2}


def expected_level(rules: list[str]) -> str:
    return max((RULE_LEVEL[r] for r in rules), key=ORDER.get, default="low")


def fired_rules(reasons: list[str]) -> list[str]:
    out = []
    for r in reasons:
        matched = [k for k, pat in RULE_PATTERNS.items() if pat.search(r)]
        out.extend(matched or ["OTHER"])
    return sorted(set(out))


def prf(tp: int, fp: int, fn: int) -> dict:
    p = tp / (tp + fp) if (tp + fp) else None
    r = tp / (tp + fn) if (tp + fn) else None
    return {"tp": tp, "fp": fp, "fn": fn, "precision": p, "recall": r}


def run_risk(db, risk, today: date) -> tuple[list[dict], dict]:
    cases = json.loads((common.EVALS / "risk_cases.json").read_text())["cases"]
    # The overlap rule is per-user; seed and assess as one user. itinerary_items
    # has no foreign key on user_id, so no users row is needed.
    eval_user_id = 1
    rows = []
    for c in cases:
        with db.get_connection() as conn:
            conn.execute("DELETE FROM itinerary_items")
        for e in c.get("existing", []):
            s = today + timedelta(days=e["start_offset_days"])
            db.insert_itinerary_item(e["city"], s.isoformat(), (s + timedelta(days=e["nights_days"])).isoformat(), "",
                                     user_id=eval_user_id)
        start = today + timedelta(days=c["start_offset_days"])
        end = start + timedelta(days=c["nights_days"])
        res = risk.assess_itinerary_risk(c["city"], start.isoformat(), end.isoformat(), user_id=eval_user_id)
        got = fired_rules(res["reasons"])
        exp = sorted(c["rules"])
        rows.append({"id": c["id"], "group": c["group"], "adversarial": c.get("adversarial"), "city": c["city"],
                     "start": start.isoformat(), "end": end.isoformat(), "expected_rules": exp, "fired_rules": got,
                     "expected_level": expected_level(exp), "got_level": res["level"], "reasons": res["reasons"],
                     "rules_exact": got == exp, "level_ok": res["level"] == expected_level(exp)})
    per_rule = {}
    for rule in RULE_PATTERNS:
        tp = sum(1 for r in rows if rule in r["expected_rules"] and rule in r["fired_rules"])
        fp = sum(1 for r in rows if rule not in r["expected_rules"] and rule in r["fired_rules"])
        fn = sum(1 for r in rows if rule in r["expected_rules"] and rule not in r["fired_rules"])
        per_rule[rule] = prf(tp, fp, fn)
    tp = sum(v["tp"] for v in per_rule.values())
    fp = sum(v["fp"] for v in per_rule.values()) + sum(1 for r in rows if "OTHER" in r["fired_rules"])
    fn = sum(v["fn"] for v in per_rule.values())
    risky = [r for r in rows if r["group"] == "risky"]
    clean = [r for r in rows if r["group"] == "clean"]
    summary = {
        "n_cases": len(rows), "n_risky": len(risky), "n_clean": len(clean),
        "per_rule": per_rule, "overall_rule_level": prf(tp, fp, fn),
        "case_level_exact_rule_set": f"{sum(r['rules_exact'] for r in rows)}/{len(rows)}",
        "level_accuracy": f"{sum(r['level_ok'] for r in rows)}/{len(rows)}",
        "risky_flagged_at_all": f"{sum(1 for r in risky if r['fired_rules'])}/{len(risky)}",
        "clean_false_positives": f"{sum(1 for r in clean if r['fired_rules'])}/{len(clean)}",
        "failures": [r["id"] for r in rows if not r["rules_exact"] or not r["level_ok"]],
    }
    return rows, summary


def run_dates(tools, today: date) -> tuple[list[dict], dict]:
    cases = json.loads((common.EVALS / "date_cases.json").read_text())["cases"]
    rows = []
    for c in cases:
        text = c["input"]
        if text == "<TODAY_MD>":
            text = today.strftime("%b %d")
        elif text == "<YESTERDAY_MD>":
            text = (today - timedelta(days=1)).strftime("%b %d")
        exp = c["expect"]
        if "next" in exp:
            if exp["next"] == "today":
                m, d = today.month, today.day
            elif exp["next"] == "yesterday":
                y = today - timedelta(days=1)
                m, d = y.month, y.day
            else:
                m, d = exp["next"]
            want = None
            for year in range(today.year, today.year + 9):
                try:
                    cand = date(year, m, d)
                except ValueError:
                    continue
                if cand >= today:
                    want = cand.isoformat()
                    break
            expect_repr = {"iso": want}
        else:
            want = exp.get("iso")
            expect_repr = exp
        try:
            got, err = tools._normalize_date(text, "start_date"), None
        except ValueError as e:
            got, err = None, str(e)
        ok = (err is not None) if exp.get("error") else (got == want)
        rows.append({"id": c["id"], "input": text, "expected": expect_repr, "got": got, "error": err, "correct": ok,
                     "ambiguous": c.get("ambiguous"), "note": c.get("note")})
    n_ok = sum(r["correct"] for r in rows)
    unamb = [r for r in rows if not r["ambiguous"]]
    summary = {"n": len(rows), "correct": n_ok, "pct_correct": round(100 * n_ok / len(rows), 1),
               "n_excluding_ambiguous": len(unamb), "correct_excluding_ambiguous": sum(r["correct"] for r in unamb),
               "failures": [r["id"] for r in rows if not r["correct"]]}
    return rows, summary


def main() -> int:
    graph, tools, _ = common.import_backend("risk")
    import db  # the isolated copy installed by import_backend
    import risk

    today = date.today()
    risk_rows, risk_summary = run_risk(db, risk, today)
    date_rows, date_summary = run_dates(tools, today)
    out = {"run_date": today.isoformat(), "risk": {"rows": risk_rows, "summary": risk_summary},
           "dates": {"rows": date_rows, "summary": date_summary}}
    (common.RESULTS_DIR / "risk_and_dates.json").write_text(json.dumps(out, indent=1, default=str))

    print("=== RISK RULES: per-case ===")
    for r in risk_rows:
        flag = "ok  " if r["rules_exact"] and r["level_ok"] else "FAIL"
        print(f"{flag} {r['id']} {r['group']:5s} exp={r['expected_rules']!s:12s} got={r['fired_rules']!s:12s} "
              f"level exp/got={r['expected_level']}/{r['got_level']}  {r['adversarial'] or ''}")
    print("\n=== RISK SUMMARY ===")
    print(json.dumps(risk_summary, indent=1))
    print("\n=== DATE NORMALIZATION: per-case ===")
    for r in date_rows:
        print(f"{'ok  ' if r['correct'] else 'FAIL'} {r['id']} {r['input']!r:22s} expected={r['expected']} got={r['got']} err={bool(r['error'])}")
    print("\n=== DATE SUMMARY ===")
    print(json.dumps(date_summary, indent=1))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

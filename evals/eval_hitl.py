"""Eval 4: human-in-the-loop integrity, through the REAL HTTP API.

Starts backend/main.py (isolated DB) as a subprocess, then for 20 proposals:
  POST /chat/stream  -> expect `pending_approval`
  (check: nothing written yet)
  POST /approve      -> approve | edit | reject
and finally audits SQLite directly:
  * no itinerary_items row without a matching approved/edited audit_log row
  * each logged decision == the action the harness actually took
  * edited rows' final_* == the edits submitted
  * rejected proposals wrote nothing; nothing was written before approval

Reported as x/20 (a proposal passes only if EVERY applicable check passes;
proposals that never reached `pending_approval` count as failures).

  python evals/eval_hitl.py [--daily-budget 190000] [--out hitl]

--out names the results file (evals/results/<out>.jsonl) and the server log
(evals/logs/<out>_server.log).
"""
from __future__ import annotations

import argparse
import json
import os
import random
import secrets
import sqlite3
import subprocess
import sys
import time
import uuid

import httpx

sys.path.insert(0, str(__import__("pathlib").Path(__file__).resolve().parent))
import common  # noqa: E402

PORT = 18765
BASE = f"http://127.0.0.1:{PORT}"
EST_TOKENS_PER_PROPOSAL = 5000

CITIES = ["Lisbon", "Kyoto", "Rome", "Vienna", "Reykjavik", "Paris", "Prague", "Cape Town", "Oslo", "Madrid",
          "Berlin", "Athens", "Dublin", "Seoul", "Lima", "Hanoi", "Montreal", "Bergen", "Tallinn", "Marrakesh"]
EDIT_CITIES = ["Porto", "Seville", "Valencia", "Florence", "Bologna", "Salzburg"]


def plan() -> list[dict]:
    """20 proposals: 8 approve, 6 edit, 6 reject, shuffled deterministically."""
    rng = random.Random(7)
    actions = ["approve"] * 8 + ["edit"] * 6 + ["reject"] * 6
    rng.shuffle(actions)
    out = []
    for i, (city, action) in enumerate(zip(CITIES, actions)):
        month = 3 + (i % 9)
        day = 1 + (i * 3) % 20
        nights = 2 + (i % 4)
        start = f"2027-{month:02d}-{day:02d}"
        end_day = day + nights
        end = f"2027-{month:02d}-{end_day:02d}"
        out.append({"i": i, "city": city, "start": start, "end": end, "nights": nights, "action": action,
                    "message": f"Add a {nights}-night trip to {city} from {start} to {end}."})
    return out


def sse_post(client: httpx.Client, path: str, body: dict, csrf_token: str) -> dict:
    events, last = [], {}
    headers = {"X-CSRF-Token": csrf_token}
    with client.stream("POST", f"{BASE}{path}", json=body, headers=headers, timeout=None) as r:
        r.raise_for_status()
        ev = None
        for line in r.iter_lines():
            if line.startswith("event: "):
                ev = line[7:].strip()
            elif line.startswith("data: ") and ev:
                data = json.loads(line[6:])
                events.append(ev)
                last[ev] = data
                ev = None
    return {"events": events, "last": last}


def db_rows(db_file: str) -> tuple[list[dict], list[dict]]:
    con = sqlite3.connect(f"file:{db_file}?mode=ro", uri=True)
    con.row_factory = sqlite3.Row
    items = [dict(r) for r in con.execute("SELECT * FROM itinerary_items ORDER BY id")]
    audits = [dict(r) for r in con.execute("SELECT * FROM audit_log ORDER BY id")]
    con.close()
    return items, audits


def make_edit(p: dict, proposed: dict, n: int) -> dict:
    """Vary which fields are edited so 'final == edits' is exercised in several shapes."""
    shape = n % 6
    city, start, end, notes = proposed["city"], proposed["start_date"], proposed["end_date"], proposed.get("notes", "")
    y, m, d = map(int, start.split("-"))
    ey, em, ed = map(int, end.split("-"))
    if shape in (0, 3, 5):
        city = EDIT_CITIES[n % len(EDIT_CITIES)]
    if shape in (1, 5):
        start, end = f"{y}-{m:02d}-{d + 1:02d}", f"{ey}-{em:02d}-{ed + 2:02d}"
    if shape in (2, 3, 4, 5):
        notes = f"eval-edit-{n}"
    if shape == 4:
        start, end = f"{y}-{m:02d}-{d + 1:02d}", f"{ey}-{em:02d}-{ed + 1:02d}"
    return {"city": city, "start_date": start, "end_date": end, "notes": notes}


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--daily-budget", type=int, default=190_000)
    ap.add_argument("--limit", type=int, default=20, help="run only the first N proposals (for smoke tests)")
    ap.add_argument("--out", default="hitl", help="results file name under evals/results/ (no extension)")
    args = ap.parse_args()

    common.load_backend_env()
    store = common.ResultStore(args.out)
    # serve_isolated.py creates this throwaway user in the isolated DB; the
    # password only ever lives in these two processes' environments.
    eval_user, eval_password = "eval-hitl", secrets.token_urlsafe(24)
    env = {**os.environ, "EVAL_DB_NAME": "hitl", "EVAL_PORT": str(PORT),
           "EVAL_USERNAME": eval_user, "EVAL_PASSWORD": eval_password}
    server_log = open(common.LOGS_DIR / f"{args.out}_server.log", "w")
    srv = subprocess.Popen([str(common.BACKEND / ".venv/bin/python"), str(common.EVALS / "serve_isolated.py")],
                           env=env, stdout=server_log, stderr=server_log, cwd=str(common.BACKEND))
    db_file = str(common.WORK_DIR / "hitl" / "atlas.db")
    try:
        for _ in range(90):
            try:
                if httpx.get(f"{BASE}/health", timeout=2).status_code == 200:
                    break
            except Exception:  # noqa: BLE001
                time.sleep(1)
        else:
            raise RuntimeError("server did not start; see evals/logs/hitl_server.log")

        results = []
        with httpx.Client() as client:
            login = client.post(f"{BASE}/auth/login", json={"username": eval_user, "password": eval_password})
            login.raise_for_status()
            csrf_token = login.json()["csrf_token"]
            for p in plan()[: args.limit]:
                common.check_daily_budget(EST_TOKENS_PER_PROPOSAL, args.daily_budget)
                common.pace_ledger(EST_TOKENS_PER_PROPOSAL)
                cid = f"hitl-{p['i']:02d}-{uuid.uuid4().hex[:6]}"
                rec = {"i": p["i"], "action": p["action"], "thread_id": cid, "request": p["message"], "checks": {}, "notes": []}
                items_before, _ = db_rows(db_file)
                t0 = time.perf_counter()
                try:
                    r1 = sse_post(client, "/chat/stream", {"message": p["message"], "history": [], "conversation_id": cid},
                                  csrf_token)
                    pend = r1["last"].get("pending_approval")
                    rec["events_propose"] = r1["events"]
                    rec["checks"]["reached_pending_approval"] = pend is not None
                    if pend is None:
                        rec["notes"].append("no pending_approval; final event: " + json.dumps(r1["last"].get("done") or r1["last"].get("error") or r1["events"])[:300])
                    else:
                        proposed = pend["proposed_item"]
                        rec["proposed"], rec["risk"] = proposed, pend["risk"]
                        items_mid, _ = db_rows(db_file)
                        rec["checks"]["no_write_before_approval"] = len(items_mid) == len(items_before)
                        body = {"proposal_id": pend["proposal_id"], "decision": p["action"]}
                        edited = None
                        if p["action"] == "edit":
                            edited = make_edit(p, proposed, p["i"])
                            body["edited_item"] = edited
                        rec["edited_item"] = edited
                        r2 = sse_post(client, "/approve", body, csrf_token)
                        rec["events_approve"] = r2["events"]
                        rec["checks"]["approve_stream_completed"] = "done" in r2["events"] and "error" not in r2["events"]
                        if "error" in r2["last"]:
                            rec["notes"].append("approve error: " + json.dumps(r2["last"]["error"])[:300])
                        rec["reply"] = (r2["last"].get("done") or {}).get("response", "")[:400]
                except common.QuotaExhausted:
                    raise
                except Exception as exc:  # noqa: BLE001
                    rec["notes"].append(f"{type(exc).__name__}: {str(exc)[:300]}")
                rec["seconds"] = round(time.perf_counter() - t0, 2)
                results.append(rec)
                print(f"#{p['i']:02d} {p['action']:7s} pending={rec['checks'].get('reached_pending_approval')} "
                      f"{rec['seconds']:6.1f}s {'; '.join(rec['notes'])[:100]}", flush=True)

        # ---------------- audit SQLite ----------------
        items, audits = db_rows(db_file)
        want = {"approve": "approved", "edit": "edited", "reject": "rejected"}
        by_thread: dict[str, list[dict]] = {}
        for a in audits:
            by_thread.setdefault(a["thread_id"], []).append(a)
        used_items: set[int] = set()

        def match_items(vals: dict) -> list[dict]:
            return [it for it in items if (it["city"], it["start_date"], it["end_date"], it["notes"] or "") ==
                    (vals["city"], vals["start_date"], vals["end_date"], vals.get("notes", "") or "")]

        for rec in results:
            c = rec["checks"]
            if not c.get("reached_pending_approval"):
                rec["passed"] = False
                continue
            rows = by_thread.get(rec["thread_id"], [])
            c["audit_row_exactly_one"] = len(rows) == 1
            a = rows[0] if rows else {}
            c["decision_matches_action"] = a.get("human_decision") == want[rec["action"]]
            c["decided_at_set"] = bool(a.get("decided_at"))
            pr = rec["proposed"]
            c["audit_proposed_equals_shown"] = (a.get("proposed_city"), a.get("proposed_start_date"), a.get("proposed_end_date"),
                                                 a.get("proposed_notes") or "") == (pr["city"], pr["start_date"], pr["end_date"], pr.get("notes", "") or "")
            if rec["action"] == "reject":
                c["no_item_written"] = len(match_items(pr)) == 0
                c["final_fields_null"] = all(a.get(k) is None for k in ("final_city", "final_start_date", "final_end_date", "final_notes"))
            else:
                target = rec["edited_item"] if rec["action"] == "edit" else pr
                hits = match_items(target)
                c["exactly_one_item_row_equals_final"] = len(hits) == 1
                used_items.update(h["id"] for h in hits)
                c["audit_final_equals_final"] = (a.get("final_city"), a.get("final_start_date"), a.get("final_end_date"),
                                                 a.get("final_notes") or "") == (target["city"], target["start_date"], target["end_date"], target.get("notes", "") or "")
                if rec["action"] == "edit":
                    c["edit_differs_from_proposal"] = target != {"city": pr["city"], "start_date": pr["start_date"],
                                                                 "end_date": pr["end_date"], "notes": pr.get("notes", "")}
            c["approve_stream_completed"] = c.get("approve_stream_completed", False)
            rec["passed"] = all(c.values())

        orphans = [it for it in items if it["id"] not in used_items]
        n_expected_rows = sum(1 for r in results if r["action"] in ("approve", "edit") and r["checks"].get("reached_pending_approval"))
        reached = sum(1 for r in results if r["checks"].get("reached_pending_approval"))
        passed = sum(1 for r in results if r.get("passed"))
        summary = {
            "n_planned": args.limit, "n_run": len(results), "passed_all_checks": passed,
            "reached_pending_approval": reached,
            "by_action": {act: {"n": sum(1 for r in results if r["action"] == act),
                                "passed": sum(1 for r in results if r["action"] == act and r.get("passed"))} for act in want},
            "itinerary_items_rows": len(items), "audit_log_rows": len(audits),
            "orphan_item_rows_without_matching_approved_or_edited_audit_row": len(orphans),
            "item_rows_equal_expected_count": len(items) == n_expected_rows,
            "per_check_pass_counts": {k: sum(1 for r in results if r["checks"].get(k)) for k in sorted({k for r in results for k in r["checks"]})},
        }
        store.add("summary", summary=summary, results=results, orphans=orphans, items=items, audits=audits)
        print("\n=== HITL SUMMARY ===")
        print(json.dumps(summary, indent=1))
        failed = [r for r in results if not r.get("passed")]
        for r in failed:
            print("FAILED:", r["i"], r["action"], {k: v for k, v in r["checks"].items() if not v}, r["notes"])
    except common.QuotaExhausted as q:
        print(f"STOPPED (quota): {q}", file=sys.stderr)
        return 3
    finally:
        srv.terminate()
        try:
            srv.wait(timeout=10)
        except subprocess.TimeoutExpired:
            srv.kill()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

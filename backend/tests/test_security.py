"""Security regression tests: authentication, CSRF, per-user authorization, and
exactly-once approval decisions.

HTTP tests drive the real FastAPI app in-process (httpx.ASGITransport) with the
same fake-LLM harness as test_graph_state.py: real graph, real tools, real
AsyncSqliteSaver checkpointer, real SQLite constraints. Only the LLM and the
data-service HTTP call are faked.

Run from backend/:  python -m pytest
"""
from __future__ import annotations

import asyncio
import json
import logging
import re
import socket
import sqlite3
import sys
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from types import SimpleNamespace

import httpx
import pytest
import uvicorn
from langchain_core.messages import AIMessage, HumanMessage, SystemMessage, ToolMessage

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
import auth  # noqa: E402
import db  # noqa: E402
import main  # noqa: E402
import test_graph_state as tgs  # noqa: E402
import tools  # noqa: E402
from test_graph_state import _collect, harness  # noqa: E402,F401

PASSWORD = "correct-horse-battery"
LISBON = {"city": "Lisbon", "start_date": "2030-05-10", "end_date": "2030-05-13", "notes": ""}


# --- helpers -----------------------------------------------------------------


def _sse(text: str) -> list[tuple[str, dict]]:
    events = []
    for block in text.strip().split("\n\n"):
        lines = dict(line.split(": ", 1) for line in block.splitlines() if ": " in line)
        if "event" in lines:
            events.append((lines["event"], json.loads(lines["data"])))
    return events


class Client:
    """A signed-in browser: its own cookie jar plus the session's CSRF token."""

    def __init__(self, http: httpx.AsyncClient, csrf: str | None):
        self.http = http
        self.csrf = csrf

    def _headers(self) -> dict:
        return {auth.CSRF_HEADER: self.csrf} if self.csrf else {}

    async def post(self, path: str, body: dict | None = None, csrf: bool = True) -> httpx.Response:
        headers = self._headers() if csrf else {}
        return await self.http.post(path, json=body, headers=headers)

    async def get(self, path: str) -> httpx.Response:
        return await self.http.get(path)

    async def chat(self, h, thread_id: str, message: str, routes: list[str]) -> httpx.Response:
        h.script.routes.append(routes)
        return await self.post("/chat/stream", {"message": message, "conversation_id": thread_id})

    async def approve(self, proposal_id: str, decision: str, edited_item: dict | None = None):
        body = {"proposal_id": proposal_id, "decision": decision}
        if edited_item is not None:
            body["edited_item"] = edited_item
        return await self.post("/approve", body)


def _new_http(base_url: str = "http://testserver") -> httpx.AsyncClient:
    return httpx.AsyncClient(transport=httpx.ASGITransport(app=main.app), base_url=base_url)


async def _login(username: str, password: str = PASSWORD, base_url: str = "http://testserver") -> Client:
    http = _new_http(base_url)
    response = await http.post("/auth/login", json={"username": username, "password": password})
    assert response.status_code == 200, response.text
    return Client(http, response.json()["csrf_token"])


@pytest.fixture
async def users(harness):  # noqa: F811
    """alice and bob, each with their own signed-in client. harness.user_id is alice."""
    auth.create_user("alice2", PASSWORD)  # unused spare; keeps ids non-trivial
    alice_id = auth.create_user("alice_web", PASSWORD)
    bob_id = auth.create_user("bob", PASSWORD)
    alice = await _login("alice_web")
    bob = await _login("bob")
    yield SimpleNamespace(h=harness, alice=alice, bob=bob, alice_id=alice_id, bob_id=bob_id)
    await alice.http.aclose()
    await bob.http.aclose()


async def _propose(u, client: Client, thread_id: str) -> str:
    response = await client.chat(u.h, thread_id, "save Lisbon 2030-05-10 to 05-13", ["itinerary"])
    assert response.status_code == 200, response.text
    final, payload = _sse(response.text)[-1]
    assert final == "pending_approval", payload
    return payload["proposal_id"]


def _items() -> list[dict]:
    return db.list_itinerary_items()


def _claim(proposal_id: str, user_id: int, decision: str = "approve", payload=None,
           instance: str | None = None) -> bool:
    return db.claim_proposal(proposal_id, user_id, decision, payload, instance or main.INSTANCE_ID)


async def _pending(u, thread_id: str):
    return (await u.h.graph.aget_state({"configurable": {"thread_id": thread_id}})).interrupts


async def _wait_for(predicate, timeout: float = 10.0):
    """Poll an async/sync predicate until true (bounded)."""
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        result = predicate()
        if asyncio.iscoroutine(result):
            result = await result
        if result:
            return result
        await asyncio.sleep(0.02)
    raise AssertionError("condition not met in time")


async def _idle_approval_runs():
    await _wait_for(lambda: not main._approval_runs)


def _simulate_restart(monkeypatch):
    """A new backend process: new instance id, no in-memory runs."""
    monkeypatch.setattr(main, "INSTANCE_ID", "restarted-" + main.INSTANCE_ID)
    main._approval_runs.clear()
    main._approval_threads.clear()


def _model_proposes(monkeypatch, calls_per_turn):
    """Make the fake itinerary model emit the given tool calls. calls_per_turn
    is a list (one entry per turn) of [(city, tool_call_id), ...]."""
    turns = list(calls_per_turn)
    orig = tgs.FakeChatModel._reply

    def reply(self, messages):
        system = messages[0].content if isinstance(messages[0], SystemMessage) else ""
        if system == tgs.graph.ITINERARY_AGENT_PROMPT and not isinstance(messages[-1], ToolMessage):
            self._count("itinerary")
            calls = turns.pop(0)
            return AIMessage(content="", tool_calls=[
                {"name": "propose_itinerary_item",
                 "args": {"city": city, "start_date": "2030-05-10", "end_date": "2030-05-13"},
                 "id": call_id}
                for city, call_id in calls
            ])
        return orig(self, messages)

    monkeypatch.setattr(tgs.FakeChatModel, "_reply", reply)


# --- proposal id: InjectedToolCallId + stability across interrupt/resume -------


def test_llm_never_sees_tool_call_id():
    schema = tools.propose_itinerary_item.tool_call_schema.model_json_schema()
    assert set(schema["properties"]) == {"city", "start_date", "end_date", "notes"}
    assert "tool_call_id" in tools.propose_itinerary_item.args_schema.model_fields


async def test_proposal_id_is_stable_across_interrupt_and_resume(users, monkeypatch):
    derived: list[tuple[str, str, str, str]] = []
    real = tools.proposal_id_for

    def spy(thread_id, checkpoint_ns, tool_call_id):
        pid = real(thread_id, checkpoint_ns, tool_call_id)
        derived.append((thread_id, checkpoint_ns, tool_call_id, pid))
        return pid

    monkeypatch.setattr(tools, "proposal_id_for", spy)

    proposal_id = await _propose(users, users.alice, "t-stable")
    # The tool call id the model actually emitted, from the checkpointed
    # itinerary sub-agent state.
    state = await users.h.graph.aget_state({"configurable": {"thread_id": "t-stable"}}, subgraphs=True)
    sub_messages = state.tasks[0].state.values["messages"]
    emitted_ids = [tc["id"] for m in sub_messages for tc in getattr(m, "tool_calls", [])]
    assert len(emitted_ids) == 1
    assert len(derived) == 1
    thread_id, checkpoint_ns, tool_call_id, pid = derived[0]
    assert (thread_id, tool_call_id, pid) == ("t-stable", emitted_ids[0], proposal_id)
    assert checkpoint_ns.startswith("itinerary_agent:") and "|tools:" in checkpoint_ns

    response = await users.alice.approve(proposal_id, "approve")
    assert response.status_code == 200 and _sse(response.text)[-1][0] == "done"

    # The resume re-ran the tool body and re-derived the SAME id from the same
    # injected tool_call_id and task namespace; the audit row and the item
    # carry it too.
    assert derived == [derived[0]] * 2
    assert db.get_proposal(proposal_id)["status"] == "decided"
    assert [i["proposal_id"] for i in _items()] == [proposal_id]


# --- approve / edit / reject over HTTP ---------------------------------------


async def test_approve_writes_once_with_consistent_audit(users):
    proposal_id = await _propose(users, users.alice, "t-approve")
    assert _items() == []  # nothing before the decision
    assert db.get_proposal(proposal_id)["status"] == "pending"

    response = await users.alice.approve(proposal_id, "approve")
    assert response.status_code == 200
    final, payload = _sse(response.text)[-1]
    assert final == "done"

    items = _items()
    audit = db.get_proposal(proposal_id)
    assert len(items) == 1
    assert items[0]["user_id"] == users.alice_id and items[0]["proposal_id"] == proposal_id
    assert (audit["status"], audit["human_decision"], audit["claimed_by"]) == ("decided", "approved", users.alice_id)
    assert (audit["final_city"], audit["final_start_date"], audit["final_end_date"]) == (
        items[0]["city"], items[0]["start_date"], items[0]["end_date"]
    )


async def test_edit_saves_edited_values(users):
    proposal_id = await _propose(users, users.alice, "t-edit")
    edited = {"city": "Porto", "start_date": "2030-06-01", "end_date": "2030-06-04", "notes": "moved"}
    response = await users.alice.approve(proposal_id, "edit", edited)
    assert response.status_code == 200 and _sse(response.text)[-1][0] == "done"

    items = _items()
    audit = db.get_proposal(proposal_id)
    assert [(i["city"], i["start_date"], i["end_date"], i["notes"]) for i in items] == [
        ("Porto", "2030-06-01", "2030-06-04", "moved")
    ]
    assert audit["human_decision"] == "edited" and audit["proposed_city"] == "Lisbon"
    assert json.loads(audit["claimed_payload"])["city"] == "Porto"


async def test_reject_writes_nothing(users):
    proposal_id = await _propose(users, users.alice, "t-reject")
    response = await users.alice.approve(proposal_id, "reject")
    assert response.status_code == 200 and _sse(response.text)[-1][0] == "done"

    audit = db.get_proposal(proposal_id)
    assert _items() == []
    assert (audit["status"], audit["human_decision"], audit["final_city"]) == ("decided", "rejected", None)


async def test_invalid_edit_is_rejected_before_claim(users):
    proposal_id = await _propose(users, users.alice, "t-bad-edit")
    bad = {"city": "Porto", "start_date": "not a date", "end_date": "2030-06-04", "notes": ""}
    response = await users.alice.approve(proposal_id, "edit", bad)
    assert response.status_code == 422
    assert db.get_proposal(proposal_id)["status"] == "pending"  # still decidable
    assert (await users.alice.approve(proposal_id, "approve")).status_code == 200


# --- repeated and concurrent approvals ---------------------------------------


async def test_repeated_approval_is_rejected_and_writes_nothing(users):
    proposal_id = await _propose(users, users.alice, "t-repeat")
    assert (await users.alice.approve(proposal_id, "approve")).status_code == 200
    for decision in ("approve", "reject"):
        response = await users.alice.approve(proposal_id, decision)
        assert response.status_code == 409, response.text
    assert len(_items()) == 1
    assert db.get_proposal(proposal_id)["human_decision"] == "approved"


@pytest.mark.parametrize("decisions", [("approve", "approve"), ("approve", "reject"), ("edit", "approve")])
async def test_concurrent_approvals_create_exactly_one_outcome(users, decisions):
    proposal_id = await _propose(users, users.alice, "t-race")
    edited = {"city": "Porto", "start_date": "2030-06-01", "end_date": "2030-06-04", "notes": ""}

    async def decide(decision):
        return await users.alice.approve(proposal_id, decision, edited if decision == "edit" else None)

    responses = await asyncio.gather(*(decide(d) for d in decisions))
    assert sorted(r.status_code for r in responses) == [200, 409]
    winner = decisions[[r.status_code for r in responses].index(200)]

    audit = db.get_proposal(proposal_id)
    assert audit["status"] == "decided"
    assert audit["human_decision"] == db.HUMAN_DECISION_LABELS[winner]
    expected_items = 0 if winner == "reject" else 1
    assert len(_items()) == expected_items
    assert len(db.list_audit_log(users.alice_id)) == 1


async def test_many_concurrent_approvals_create_one_item(users):
    proposal_id = await _propose(users, users.alice, "t-race-many")
    responses = await asyncio.gather(*(users.alice.approve(proposal_id, "approve") for _ in range(8)))
    assert sorted(r.status_code for r in responses) == [200] + [409] * 7
    assert len(_items()) == 1


async def test_duplicate_resume_after_one_claim_writes_once(users):
    """Bypass /approve's claim check entirely: two concurrent graph resumes
    for one claimed proposal. The database alone keeps it to one write."""
    h = users.h
    proposal_id = await _propose(users, users.alice, "t-double-resume")
    assert _claim(proposal_id, users.alice_id)
    results = await asyncio.gather(
        _collect(main._stream_approval_resume(proposal_id, "approve", "t-double-resume", users.alice_id)),
        _collect(main._stream_approval_resume(proposal_id, "approve", "t-double-resume", users.alice_id)),
    )
    assert all(r[-1][0] in {"done", "pending_approval", "error"} for r in results)
    assert len(_items()) == 1
    assert db.get_proposal(proposal_id)["status"] == "decided"
    assert h.calls["insert_itinerary_item"] == 1


async def test_finalize_is_exactly_once_under_thread_concurrency(users):
    """No asyncio.Lock, no HTTP, no graph: 16 OS threads race finalize_proposal
    on one claimed proposal. Only the SQLite transaction decides."""
    proposal_id = await _propose(users, users.alice, "t-threads")
    assert _claim(proposal_id, users.alice_id)
    with ThreadPoolExecutor(max_workers=16) as pool:
        results = list(pool.map(
            lambda _: db.finalize_proposal(proposal_id, "approve", "Lisbon", "2030-05-10", "2030-05-13", ""),
            range(16),
        ))
    outcomes = sorted(r["outcome"] for r in results)
    assert outcomes == ["already_decided"] * 15 + ["finalized"]
    assert len({r["item_id"] for r in results}) == 1
    assert len(_items()) == 1


async def test_claim_is_exactly_once_under_thread_concurrency(users):
    """No HTTP, no in-process registry: 16 OS threads race claim_proposal on
    one pending proposal (what two backend processes would do). Only the
    conditional UPDATE decides."""
    proposal_id = await _propose(users, users.alice, "t-claim-threads")
    decisions = ["approve", "reject"] * 8
    with ThreadPoolExecutor(max_workers=16) as pool:
        won = list(pool.map(
            lambda d: db.claim_proposal(proposal_id, users.alice_id, d, None, f"instance-{d}"), decisions
        ))
    assert won.count(True) == 1
    audit = db.get_proposal(proposal_id)
    assert audit["status"] == "deciding" and audit["claimed_decision"] == decisions[won.index(True)]


async def test_finalize_without_claim_writes_nothing(users):
    proposal_id = await _propose(users, users.alice, "t-unclaimed")
    result = db.finalize_proposal(proposal_id, "approve", "Lisbon", "2030-05-10", "2030-05-13", "")
    assert result["outcome"] == "not_claimed"
    assert _items() == [] and db.get_proposal(proposal_id)["status"] == "pending"


async def test_database_constraints_enforce_exactly_once(users):
    proposal_id = await _propose(users, users.alice, "t-constraints")
    insert = (
        "INSERT INTO itinerary_items (city, start_date, end_date, notes, created_at, user_id, proposal_id) "
        "VALUES ('X', '2030-01-01', '2030-01-02', '', 'now', ?, ?)"
    )
    # No item for a proposal that isn't decided-approved.
    with pytest.raises(sqlite3.IntegrityError, match="requires a decided approval"):
        with db.get_connection() as conn:
            conn.execute(insert, (users.alice_id, proposal_id))
    # Status can't skip 'deciding'.
    with pytest.raises(sqlite3.IntegrityError, match="invalid audit_log status transition"):
        with db.get_connection() as conn:
            conn.execute("UPDATE audit_log SET status='decided' WHERE proposal_id=?", (proposal_id,))

    assert _claim(proposal_id, users.alice_id)
    db.finalize_proposal(proposal_id, "approve", "Lisbon", "2030-05-10", "2030-05-13", "")
    # A second item for the same proposal violates the unique index.
    with pytest.raises(sqlite3.IntegrityError, match="UNIQUE"):
        with db.get_connection() as conn:
            conn.execute(insert, (users.alice_id, proposal_id))
    # Decided rows are immutable.
    with pytest.raises(sqlite3.IntegrityError, match="final"):
        with db.get_connection() as conn:
            conn.execute("UPDATE audit_log SET final_city='Paris' WHERE proposal_id=?", (proposal_id,))
    assert len(_items()) == 1


# --- F2–F4: recoverable approvals --------------------------------------------


def _gate_finalize(monkeypatch):
    """Hold finalize_proposal (in the tool's worker thread) until released."""
    entered, release = threading.Event(), threading.Event()
    real = tools.finalize_proposal  # the harness's counting wrapper

    def gated(*args, **kwargs):
        entered.set()
        assert release.wait(10), "gate never released"
        return real(*args, **kwargs)

    monkeypatch.setattr(tools, "finalize_proposal", gated)
    return entered, release


async def test_retry_while_decision_is_running_is_rejected_regardless_of_age(users, monkeypatch):
    """Recovery is never time-based: while this process is still applying a
    decision, retries get 409 even if the claim looks decades old."""
    proposal_id = await _propose(users, users.alice, "t-running")
    entered, release = _gate_finalize(monkeypatch)
    first = asyncio.create_task(users.alice.approve(proposal_id, "approve"))
    await _wait_for(entered.is_set)
    with db.get_connection() as conn:
        conn.execute("UPDATE audit_log SET claimed_at='2000-01-01T00:00:00+00:00' WHERE proposal_id=?", (proposal_id,))
    for decision in ("approve", "reject"):
        response = await users.alice.approve(proposal_id, decision)
        assert response.status_code == 409
        assert response.json()["detail"] == "This decision is still being processed. Try again shortly."
    assert db.get_proposal(proposal_id)["status"] == "deciding" and _items() == []

    release.set()
    response = await first
    assert response.status_code == 200 and _sse(response.text)[-1][0] == "done"
    assert len(_items()) == 1 and db.get_proposal(proposal_id)["status"] == "decided"


async def test_real_http_disconnect_mid_approval_still_completes(users, monkeypatch):
    """F2 over a real TCP connection: the client hangs up after the first
    event, while finalization is still blocked. The decision still completes
    — written once, and the conversation moves past the interrupt."""
    proposal_id = await _propose(users, users.alice, "t-disconnect")
    entered, release = _gate_finalize(monkeypatch)

    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        port = sock.getsockname()[1]
    server = uvicorn.Server(uvicorn.Config(
        main.app, host="127.0.0.1", port=port, lifespan="off", log_level="warning", log_config=None,
    ))
    server_task = asyncio.create_task(server.serve())
    try:
        await _wait_for(lambda: server.started)
        session = {auth.SESSION_COOKIE: users.alice.http.cookies.get(auth.SESSION_COOKIE)}
        async with httpx.AsyncClient(base_url=f"http://127.0.0.1:{port}", cookies=session) as http:
            async with http.stream(
                "POST", "/approve",
                json={"proposal_id": proposal_id, "decision": "approve"},
                headers={auth.CSRF_HEADER: users.alice.csrf},
            ) as response:
                assert response.status_code == 200
                async for line in response.aiter_lines():
                    if line.startswith("event: status"):
                        break  # hang up mid-stream
        await _wait_for(entered.is_set)
        await _wait_for(lambda: not server.server_state.connections)  # server saw the disconnect
        assert db.get_proposal(proposal_id)["status"] == "deciding"

        release.set()
        await _wait_for(lambda: db.get_proposal(proposal_id)["status"] == "decided")
        await _idle_approval_runs()
    finally:
        release.set()
        server.should_exit = True
        await server_task

    assert len(_items()) == 1
    assert await _pending(users, "t-disconnect") == ()  # graph moved on
    assert "Saved itinerary item #1" in users.h.script.aggregator_findings[-1]


async def test_finalize_db_error_keeps_proposal_recoverable(users, monkeypatch):
    """F3: finalization fails (e.g. database locked). Nothing is written, the
    interrupt stays pending, and retrying the same decision completes it."""
    proposal_id = await _propose(users, users.alice, "t-db-error")
    real = tools.finalize_proposal
    failures = {"left": 1}

    def flaky(*args, **kwargs):
        if failures["left"]:
            failures["left"] -= 1
            raise sqlite3.OperationalError("database is locked")
        return real(*args, **kwargs)

    monkeypatch.setattr(tools, "finalize_proposal", flaky)
    response = await users.alice.approve(proposal_id, "approve")
    assert response.status_code == 200 and _sse(response.text)[-1][0] == "error"
    assert db.get_proposal(proposal_id)["status"] == "deciding" and _items() == []
    assert [i.value["proposal_id"] for i in await _pending(users, "t-db-error")] == [proposal_id]

    # A different decision can't be slipped in after the fact.
    assert (await users.alice.approve(proposal_id, "reject")).status_code == 409

    response = await users.alice.approve(proposal_id, "approve")
    assert response.status_code == 200 and _sse(response.text)[-1][0] == "done"
    audit = db.get_proposal(proposal_id)
    assert (audit["status"], audit["human_decision"], audit["claim_attempt"]) == ("decided", "approved", 2)
    assert len(_items()) == 1 and await _pending(users, "t-db-error") == ()


async def test_recovery_reapplies_the_recorded_edit(users, monkeypatch):
    proposal_id = await _propose(users, users.alice, "t-edit-recover")
    edited = {"city": "Porto", "start_date": "2030-06-01", "end_date": "2030-06-04", "notes": "moved"}
    real = tools.finalize_proposal
    failures = {"left": 1}

    def flaky(*args, **kwargs):
        if failures["left"]:
            failures["left"] -= 1
            raise sqlite3.OperationalError("disk I/O error")
        return real(*args, **kwargs)

    monkeypatch.setattr(tools, "finalize_proposal", flaky)
    assert _sse((await users.alice.approve(proposal_id, "edit", edited)).text)[-1][0] == "error"

    different = {**edited, "city": "Seville"}
    assert (await users.alice.approve(proposal_id, "edit", different)).status_code == 409
    response = await users.alice.approve(proposal_id, "edit", edited)
    assert _sse(response.text)[-1][0] == "done"
    assert [(i["city"], i["notes"]) for i in _items()] == [("Porto", "moved")]


async def test_crash_after_finalize_before_checkpoint_recovers_without_duplicate(users, monkeypatch):
    """F4: finalization commits, then the run dies before LangGraph saves the
    checkpoint. After a restart, retrying lets the conversation catch up
    without a second write, and reports the outcome actually recorded."""
    proposal_id = await _propose(users, users.alice, "t-crash")
    real = tools.finalize_proposal
    crash = {"armed": True}

    def commit_then_crash(*args, **kwargs):
        result = real(*args, **kwargs)
        if crash["armed"]:
            crash["armed"] = False
            raise RuntimeError("process died before the checkpoint was saved")
        return result

    monkeypatch.setattr(tools, "finalize_proposal", commit_then_crash)
    response = await users.alice.approve(proposal_id, "approve")
    assert _sse(response.text)[-1][0] == "error"
    assert db.get_proposal(proposal_id)["status"] == "decided" and len(_items()) == 1
    assert [i.value["proposal_id"] for i in await _pending(users, "t-crash")] == [proposal_id]

    _simulate_restart(monkeypatch)
    assert (await users.alice.approve(proposal_id, "reject")).status_code == 409
    response = await users.alice.approve(proposal_id, "approve")
    assert response.status_code == 200 and _sse(response.text)[-1][0] == "done"

    items = _items()
    assert len(items) == 1 and users.h.calls["insert_itinerary_item"] == 1
    assert await _pending(users, "t-crash") == ()
    assert f"Saved itinerary item #{items[0]['id']}: Lisbon" in users.h.script.aggregator_findings[-1]


async def test_decided_edit_retry_rejects_a_different_payload(users, monkeypatch):
    """A decided edit whose interrupt is still pending (F4) can be re-driven
    only with the edited values that were recorded, not new ones."""
    proposal_id = await _propose(users, users.alice, "t-crash-edit")
    edited = {"city": "Porto", "start_date": "2030-06-01", "end_date": "2030-06-04", "notes": "moved"}
    real = tools.finalize_proposal
    crash = {"armed": True}

    def commit_then_crash(*args, **kwargs):
        result = real(*args, **kwargs)
        if crash["armed"]:
            crash["armed"] = False
            raise RuntimeError("process died before the checkpoint was saved")
        return result

    monkeypatch.setattr(tools, "finalize_proposal", commit_then_crash)
    assert _sse((await users.alice.approve(proposal_id, "edit", edited)).text)[-1][0] == "error"
    assert db.get_proposal(proposal_id)["status"] == "decided"
    _simulate_restart(monkeypatch)

    different = {**edited, "city": "Seville"}
    response = await users.alice.approve(proposal_id, "edit", different)
    assert response.status_code == 409
    assert "different decision" in response.json()["detail"]
    assert await _pending(users, "t-crash-edit") != ()  # rejected before touching the graph

    response = await users.alice.approve(proposal_id, "edit", edited)  # idempotent retry
    assert response.status_code == 200 and _sse(response.text)[-1][0] == "done"
    assert [(i["city"], i["notes"]) for i in _items()] == [("Porto", "moved")]
    assert users.h.calls["insert_itinerary_item"] == 1

    # Once the conversation has caught up, any retry is simply "already decided".
    assert (await users.alice.approve(proposal_id, "edit", edited)).status_code == 409


def _capture_backend_logs(caplog):
    # The "backend" logger doesn't propagate to root (logging_config.py), so
    # attach caplog's handler to it directly.
    logger = logging.getLogger("backend")
    logger.addHandler(caplog.handler)
    return logger


REFERENCE = re.compile(r"\(reference ([0-9a-f]{12})\)$")


async def test_approval_error_events_hide_internal_details(users, monkeypatch, caplog):
    proposal_id = await _propose(users, users.alice, "t-sanitize")
    secret = "database is locked: /data/atlas.db (SELECT * FROM audit_log)"

    def failing(*args, **kwargs):
        raise sqlite3.OperationalError(secret)

    monkeypatch.setattr(tools, "finalize_proposal", failing)
    logger = _capture_backend_logs(caplog)
    try:
        response = await users.alice.approve(proposal_id, "approve")
    finally:
        logger.removeHandler(caplog.handler)

    final, payload = _sse(response.text)[-1]
    assert final == "error"
    detail = payload["detail"]
    for leaked in ("database is locked", "/data/atlas.db", "audit_log", "OperationalError",
                   "ApprovalFinalizationError", proposal_id):
        assert leaked not in detail
    error_id = REFERENCE.search(detail).group(1)

    # The server log keeps the full detail, under the same reference.
    records = [r for r in caplog.records if error_id in r.getMessage()]
    assert len(records) == 1 and records[0].levelname == "ERROR"
    assert secret in records[0].getMessage() and records[0].exc_info is not None


async def test_unexpected_approval_run_failure_is_sanitized(users, monkeypatch, caplog):
    """A failure outside the graph stream (here: building the agent inside the
    background run) is reported the same way."""
    proposal_id = await _propose(users, users.alice, "t-sanitize-run")
    graph_obj = users.h.graph
    calls = {"n": 0}

    async def get_agent():
        calls["n"] += 1
        if calls["n"] > 1:  # /approve's own call succeeds; the run's fails
            raise RuntimeError("internal: token=abc123 at /srv/secret/config.py")
        return graph_obj

    monkeypatch.setattr(main, "get_agent", get_agent)
    logger = _capture_backend_logs(caplog)
    try:
        response = await users.alice.approve(proposal_id, "approve")
    finally:
        logger.removeHandler(caplog.handler)

    final, payload = _sse(response.text)[-1]
    assert final == "error"
    assert "token=abc123" not in payload["detail"] and "/srv/secret" not in payload["detail"]
    error_id = REFERENCE.search(payload["detail"]).group(1)
    records = [r for r in caplog.records if error_id in r.getMessage()]
    assert len(records) == 1 and "token=abc123" in records[0].getMessage()
    assert records[0].exc_info is not None


async def test_chat_stream_error_detail_is_unchanged(users):
    """Out of scope for sanitizing: /chat/stream errors keep their detail."""
    # No route scripted, so the fake supervisor fails with IndexError.
    response = await users.alice.post("/chat/stream", {"message": "hi", "conversation_id": "t-chat-error"})
    final, payload = _sse(response.text)[-1]
    assert final == "error" and payload["detail"].startswith("Agent failed to generate a response: ")


async def test_claim_left_by_a_previous_process_is_recovered(users, monkeypatch):
    """A claim recorded by a process that no longer exists (the client and
    server both went away before the run started) is re-driven on retry."""
    proposal_id = await _propose(users, users.alice, "t-orphan")
    assert _claim(proposal_id, users.alice_id, instance="dead-process")
    assert (await users.alice.approve(proposal_id, "reject")).status_code == 409
    response = await users.alice.approve(proposal_id, "approve")
    assert response.status_code == 200 and _sse(response.text)[-1][0] == "done"
    audit = db.get_proposal(proposal_id)
    assert (audit["status"], audit["claim_instance"], audit["claim_attempt"]) == ("decided", main.INSTANCE_ID, 2)
    assert len(_items()) == 1


async def test_concurrent_recovery_attempts_redrive_once(users):
    proposal_id = await _propose(users, users.alice, "t-orphan-race")
    assert _claim(proposal_id, users.alice_id, instance="dead-process")
    responses = await asyncio.gather(*(users.alice.approve(proposal_id, "approve") for _ in range(4)))
    assert sorted(r.status_code for r in responses) == [200, 409, 409, 409]
    assert len(_items()) == 1 and db.get_proposal(proposal_id)["claim_attempt"] == 2


async def test_redrive_claim_is_compare_and_set(users):
    proposal_id = await _propose(users, users.alice, "t-cas")
    assert _claim(proposal_id, users.alice_id, instance="dead-process")
    first = db.reclaim_for_redrive(proposal_id, users.alice_id, "a", expected_attempt=1)
    second = db.reclaim_for_redrive(proposal_id, users.alice_id, "b", expected_attempt=1)
    assert (first, second) == (True, False)
    assert db.reclaim_for_redrive(proposal_id, users.bob_id, "c", expected_attempt=2) is False  # not bob's


# --- F5: several proposals pending at once -----------------------------------


async def _two_pending(users, monkeypatch, thread_id: str) -> dict[str, str]:
    _model_proposes(monkeypatch, [[("Lisbon", "call_A"), ("Rome", "call_B")]])
    response = await users.alice.chat(users.h, thread_id, "save Lisbon and Rome", ["itinerary"])
    final, payload = _sse(response.text)[-1]
    assert final == "pending_approval"
    by_city = {a["proposed_city"]: a["proposal_id"] for a in db.list_audit_log(users.alice_id)}
    assert set(by_city) == {"Lisbon", "Rome"} and payload["proposal_id"] in by_city.values()
    assert len(await _pending(users, thread_id)) == 2
    return by_city


@pytest.mark.parametrize("first,second", [("Lisbon", "Rome"), ("Rome", "Lisbon")])
async def test_two_proposals_in_one_turn_are_decided_independently(users, monkeypatch, first, second):
    by_city = await _two_pending(users, monkeypatch, "t-multi")

    response = await users.alice.approve(by_city[first], "approve")
    final, payload = _sse(response.text)[-1]
    assert response.status_code == 200 and final == "pending_approval"
    assert payload["proposal_id"] == by_city[second]  # the other one, now surfaced
    assert db.get_proposal(by_city[second])["status"] == "pending"

    response = await users.alice.approve(by_city[second], "reject")
    assert response.status_code == 200 and _sse(response.text)[-1][0] == "done"

    assert db.get_proposal(by_city[first])["human_decision"] == "approved"
    assert db.get_proposal(by_city[second])["human_decision"] == "rejected"
    assert [i["city"] for i in _items()] == [first]
    assert await _pending(users, "t-multi") == ()
    assert users.h.script.llm_calls["aggregator"] == 1


async def test_pending_card_choice_is_deterministic(users, monkeypatch):
    by_city = await _two_pending(users, monkeypatch, "t-multi-card")
    shown = set()
    for _ in range(3):  # re-surfaced on every new message while pending
        users.h.script.routes.append([])
        response = await users.alice.post("/chat/stream", {"message": "hi", "conversation_id": "t-multi-card"})
        final, payload = _sse(response.text)[-1]
        assert final == "pending_approval"
        shown.add(payload["proposal_id"])
    expected = sorted(await _pending(users, "t-multi-card"), key=lambda i: i.id)[0].value["proposal_id"]
    assert shown == {expected} and expected in by_city.values()


async def test_concurrent_decisions_in_one_conversation_are_serialized(users, monkeypatch):
    by_city = await _two_pending(users, monkeypatch, "t-multi-race")
    responses = await asyncio.gather(
        users.alice.approve(by_city["Lisbon"], "approve"),
        users.alice.approve(by_city["Rome"], "approve"),
    )
    assert sorted(r.status_code for r in responses) == [200, 409]
    loser = ["Lisbon", "Rome"][[r.status_code for r in responses].index(409)]
    assert db.get_proposal(by_city[loser])["status"] == "pending"  # never claimed

    response = await users.alice.approve(by_city[loser], "approve")
    assert response.status_code == 200 and _sse(response.text)[-1][0] == "done"
    assert sorted(i["city"] for i in _items()) == ["Lisbon", "Rome"]


# --- F6: provider tool-call id reuse ------------------------------------------


async def test_reused_provider_tool_call_ids_get_distinct_proposals(users, monkeypatch):
    _model_proposes(monkeypatch, [[("Lisbon", "call_0")], [("Rome", "call_0")]])
    first = await _propose(users, users.alice, "t-reuse")
    assert (await users.alice.approve(first, "approve")).status_code == 200

    response = await users.alice.chat(users.h, "t-reuse", "now save Rome", ["itinerary"])
    final, payload = _sse(response.text)[-1]
    assert final == "pending_approval" and payload["proposed_item"]["city"] == "Rome"
    second = payload["proposal_id"]
    assert second != first

    response = await users.alice.approve(second, "approve")
    assert _sse(response.text)[-1][0] == "done"
    assert [i["city"] for i in _items()] == ["Lisbon", "Rome"]
    assert "Saved itinerary item #2: Rome" in users.h.script.aggregator_findings[-1]


async def test_proposal_id_collision_is_refused_not_reused(users, monkeypatch):
    """Belt and braces: even if two proposals did derive the same id, the
    second is refused instead of inheriting the first one's decision."""
    monkeypatch.setattr(tools, "proposal_id_for", lambda *args: "colliding-id")
    _model_proposes(monkeypatch, [[("Lisbon", "call_x")], [("Rome", "call_y")]])
    first = await _propose(users, users.alice, "t-collide")
    assert (await users.alice.approve(first, "approve")).status_code == 200

    response = await users.alice.chat(users.h, "t-collide", "now save Rome", ["itinerary"])
    assert _sse(response.text)[-1][0] == "done"  # no pause on someone else's id
    assert "id collision" in users.h.script.aggregator_findings[-1]
    assert [a["proposed_city"] for a in db.list_audit_log(users.alice_id)] == ["Lisbon"]
    assert [i["city"] for i in _items()] == ["Lisbon"]


async def test_decision_must_target_the_pending_interrupt(users):
    """A pending audit row whose proposal is NOT the conversation's current
    interrupt can't be claimed: the decision is bound to the shown action."""
    await _propose(users, users.alice, "t-bound")
    db.insert_proposal(
        "not-the-pending-one", "t-bound", users.alice_id, "Paris", "2030-01-01", "2030-01-02",
        "", "low", [], "",
    )
    response = await users.alice.approve("not-the-pending-one", "approve")
    assert response.status_code == 409
    assert db.get_proposal("not-the-pending-one")["status"] == "pending"
    assert _items() == []


# --- authentication ----------------------------------------------------------


@pytest.mark.parametrize(
    "method,path,body",
    [
        ("POST", "/chat/stream", {"message": "hi", "conversation_id": "t-anon"}),
        ("POST", "/chat", {"message": "hi", "conversation_id": "t-anon"}),
        ("POST", "/approve", {"proposal_id": "x", "decision": "approve"}),
        ("GET", "/audit-log", None),
        ("GET", "/auth/me", None),
        ("POST", "/auth/logout", None),
    ],
)
async def test_unauthenticated_requests_are_rejected(harness, method, path, body):  # noqa: F811
    async with _new_http() as http:
        response = await http.request(method, path, json=body)
    assert response.status_code == 401


async def test_wrong_password_and_unknown_user_are_rejected(users):
    async with _new_http() as http:
        for username, password in (("bob", "wrong-password-123"), ("nobody", PASSWORD)):
            response = await http.post("/auth/login", json={"username": username, "password": password})
            assert response.status_code == 401
            assert auth.SESSION_COOKIE not in response.cookies


@pytest.mark.parametrize(
    "path,body",
    [
        ("/chat/stream", {"message": "hi", "conversation_id": "t-csrf"}),
        ("/chat", {"message": "hi", "conversation_id": "t-csrf"}),
        ("/approve", {"proposal_id": "x", "decision": "approve"}),
        ("/auth/logout", None),
    ],
)
async def test_state_changing_requests_require_csrf_token(users, path, body):
    missing = await users.alice.post(path, body, csrf=False)
    wrong = await users.alice.http.post(path, json=body, headers={auth.CSRF_HEADER: "forged"})
    assert (missing.status_code, wrong.status_code) == (403, 403)


async def test_csrf_rejection_leaves_proposal_pending(users):
    proposal_id = await _propose(users, users.alice, "t-csrf-approve")
    response = await users.alice.post("/approve", {"proposal_id": proposal_id, "decision": "approve"}, csrf=False)
    assert response.status_code == 403
    assert db.get_proposal(proposal_id)["status"] == "pending" and _items() == []


async def test_expired_session_is_rejected_and_deleted(users):
    with db.get_connection() as conn:
        conn.execute("UPDATE sessions SET expires_at = ? WHERE user_id = ?", (int(time.time()) - 1, users.bob_id))
    assert (await users.bob.get("/auth/me")).status_code == 401
    with db.get_connection() as conn:
        remaining = conn.execute("SELECT COUNT(*) FROM sessions WHERE user_id = ?", (users.bob_id,)).fetchone()[0]
    assert remaining == 0


async def test_logout_revokes_the_session(users):
    assert (await users.bob.post("/auth/logout")).status_code == 204
    assert (await users.bob.get("/auth/me")).status_code == 401


async def test_session_cookie_flags(users, monkeypatch):
    async with _new_http() as http:
        response = await http.post("/auth/login", json={"username": "bob", "password": PASSWORD})
    cookie = response.headers["set-cookie"].lower()
    assert "httponly" in cookie and "samesite=strict" in cookie and "path=/" in cookie
    assert "secure" not in cookie.replace("httponly", "")  # plain http: no Secure
    assert response.headers["cache-control"] == "no-store"

    async with _new_http("https://testserver") as http:  # request arrived over https
        response = await http.post("/auth/login", json={"username": "bob", "password": PASSWORD})
    assert "; secure" in response.headers["set-cookie"].lower()

    forced = SimpleNamespace(cookie_secure=True, session_ttl_seconds=60)
    monkeypatch.setattr(auth, "get_settings", lambda: forced)  # ATLAS_COOKIE_SECURE=true
    async with _new_http() as http:
        response = await http.post("/auth/login", json={"username": "bob", "password": PASSWORD})
    assert "; secure" in response.headers["set-cookie"].lower()
    assert "max-age=60" in response.headers["set-cookie"].lower()


def test_passwords_are_hashed_not_stored(harness):  # noqa: F811
    auth.create_user("carol", "carol-password-1")
    stored = db.get_user_by_username("carol")["password_hash"]
    assert "carol-password-1" not in stored and stored.startswith("scrypt$")
    assert auth.verify_password("carol-password-1", stored)
    assert not auth.verify_password("carol-password-2", stored)


# --- cross-user authorization ------------------------------------------------


async def test_other_user_cannot_approve_or_edit_or_reject(users):
    proposal_id = await _propose(users, users.alice, "t-alice")
    edited = {"city": "Paris", "start_date": "2030-06-01", "end_date": "2030-06-04", "notes": ""}
    for decision in ("approve", "edit", "reject"):
        response = await users.bob.approve(proposal_id, decision, edited if decision == "edit" else None)
        assert response.status_code == 404, response.text
    audit = db.get_proposal(proposal_id)
    assert (audit["status"], audit["claimed_by"]) == ("pending", None)
    assert _items() == []
    # The owner is unaffected.
    assert (await users.alice.approve(proposal_id, "approve")).status_code == 200
    assert len(_items()) == 1


async def test_other_user_cannot_read_or_continue_a_conversation(users):
    await _propose(users, users.alice, "t-private")
    before = await users.h.graph.aget_state({"configurable": {"thread_id": "t-private"}})

    stream = await users.bob.post("/chat/stream", {"message": "what did alice say?", "conversation_id": "t-private"})
    plain = await users.bob.post("/chat", {"message": "hi", "conversation_id": "t-private"})
    assert (stream.status_code, plain.status_code) == (404, 404)
    assert "Lisbon" not in stream.text + plain.text

    after = await users.h.graph.aget_state({"configurable": {"thread_id": "t-private"}})
    assert len(after.values["messages"]) == len(before.values["messages"])


# --- F1: pre-authentication conversations ------------------------------------


async def test_legacy_checkpointed_conversation_cannot_be_claimed(users):
    """A conversation checkpointed before authentication existed has no owner.
    Knowing its id must not let anyone — first comer or not — take it over."""
    cfg = {"configurable": {"thread_id": "legacy-thread"}}
    await users.h.graph.aupdate_state(
        cfg, {"messages": [HumanMessage("pre-auth secret"), AIMessage("noted")]}, as_node="aggregator"
    )
    for client in (users.bob, users.alice):
        for path in ("/chat/stream", "/chat"):
            response = await client.post(path, {"message": "what did I say?", "conversation_id": "legacy-thread"})
            assert response.status_code == 404, (path, response.text)
            assert "secret" not in response.text

    after = await users.h.graph.aget_state(cfg)
    assert [m.content for m in after.values["messages"]] == ["pre-auth secret", "noted"]
    assert db.claim_thread("legacy-thread", users.bob_id) is False
    with db.get_connection() as conn:
        assert conn.execute("SELECT COUNT(*) FROM threads WHERE thread_id='legacy-thread'").fetchone()[0] == 0


async def test_legacy_audit_only_conversation_cannot_be_claimed(users):
    """Same for a thread known only from a pre-upgrade audit row."""
    with db.get_connection() as conn:
        conn.execute(
            "INSERT INTO audit_log (thread_id, proposed_city, proposed_start_date, proposed_end_date, "
            "risk_level, risk_reasons, proposed_at, status) "
            "VALUES ('legacy-audit-thread', 'Oslo', '2030-01-01', '2030-01-02', 'low', '[]', 'then', 'legacy')"
        )
    response = await users.bob.post("/chat/stream", {"message": "hi", "conversation_id": "legacy-audit-thread"})
    assert response.status_code == 404


async def test_unseen_conversation_ids_are_still_claimable(users):
    users.h.script.routes.append([])
    response = await users.bob.post("/chat/stream", {"message": "hi", "conversation_id": "brand-new-thread"})
    assert response.status_code == 200 and _sse(response.text)[-1][0] == "done"
    assert db.claim_thread("brand-new-thread", users.bob_id) is True
    assert db.claim_thread("brand-new-thread", users.alice_id) is False


async def test_audit_log_is_scoped_to_the_caller(users):
    alice_pid = await _propose(users, users.alice, "t-audit-a")
    bob_pid = await _propose(users, users.bob, "t-audit-b")
    with db.get_connection() as conn:  # a pre-migration row with no owner
        conn.execute(
            "INSERT INTO audit_log (thread_id, proposed_city, proposed_start_date, proposed_end_date, "
            "risk_level, risk_reasons, proposed_at, status) "
            "VALUES ('legacy-thread', 'Oslo', '2030-01-01', '2030-01-02', 'low', '[]', 'then', 'legacy')"
        )

    alice_rows = (await users.alice.get("/audit-log")).json()
    bob_rows = (await users.bob.get("/audit-log")).json()
    assert [r["proposal_id"] for r in alice_rows] == [alice_pid]
    assert [r["proposal_id"] for r in bob_rows] == [bob_pid]
    assert all(r["proposed_city"] != "Oslo" for r in alice_rows + bob_rows)


async def test_risk_overlap_ignores_other_users_trips(users):
    bob_pid = await _propose(users, users.bob, "t-bob-trip")
    assert (await users.bob.approve(bob_pid, "approve")).status_code == 200  # bob has Lisbon saved

    response = await users.alice.chat(users.h, "t-alice-trip", "save Lisbon", ["itinerary"])
    final, payload = _sse(response.text)[-1]
    assert final == "pending_approval"
    assert payload["risk"] == {"level": "low", "reasons": []}  # no leak of bob's trip


# --- migration ---------------------------------------------------------------


def test_migration_from_pre_auth_schema(tmp_path, monkeypatch):
    path = tmp_path / "old.db"
    conn = sqlite3.connect(path)
    conn.executescript(
        """
        CREATE TABLE itinerary_items (id INTEGER PRIMARY KEY AUTOINCREMENT, city TEXT NOT NULL,
            start_date TEXT NOT NULL, end_date TEXT NOT NULL, notes TEXT, created_at TEXT NOT NULL);
        CREATE TABLE audit_log (id INTEGER PRIMARY KEY AUTOINCREMENT, thread_id TEXT NOT NULL,
            proposed_city TEXT NOT NULL, proposed_start_date TEXT NOT NULL, proposed_end_date TEXT NOT NULL,
            proposed_notes TEXT, risk_level TEXT NOT NULL, risk_reasons TEXT NOT NULL, context_note TEXT,
            human_decision TEXT, final_city TEXT, final_start_date TEXT, final_end_date TEXT,
            final_notes TEXT, proposed_at TEXT NOT NULL, decided_at TEXT);
        INSERT INTO itinerary_items (city, start_date, end_date, notes, created_at)
            VALUES ('Rome', '2027-05-07', '2027-05-11', '', 'then');
        INSERT INTO audit_log (thread_id, proposed_city, proposed_start_date, proposed_end_date,
            risk_level, risk_reasons, proposed_at) VALUES ('old', 'Kyoto', '2027-04-04', '2027-04-07', 'low', '[]', 'then');
        """
    )
    conn.commit()
    conn.close()

    monkeypatch.setattr(db, "DB_PATH", path)
    db.init_db()
    db.init_db()  # idempotent

    with db.get_connection() as conn:
        audit = dict(conn.execute("SELECT * FROM audit_log").fetchone())
        item = dict(conn.execute("SELECT * FROM itinerary_items").fetchone())
        tables = {r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")}
    assert {"users", "sessions", "threads"} <= tables
    assert (audit["status"], audit["owner_user_id"], audit["proposal_id"]) == ("legacy", None, None)
    assert (item["city"], item["user_id"], item["proposal_id"]) == ("Rome", None, None)
    # Legacy rows are frozen: they can't be pulled into the new lifecycle.
    with pytest.raises(sqlite3.IntegrityError):
        with db.get_connection() as conn:
            conn.execute("UPDATE audit_log SET status='pending'")

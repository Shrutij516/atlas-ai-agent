"""Both streaming paths answer with one SSE error event when the agent graph cannot be built.

No Groq, MCP or network calls: get_agent and get_settings are monkeypatched.

Run from backend/:  python -m pytest tests/test_stream_errors.py
"""
from __future__ import annotations

import json
import sys
from pathlib import Path
from types import SimpleNamespace

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
import main  # noqa: E402
from schemas import ApproveRequest, ChatRequest  # noqa: E402

EXPECTED = [("error", {"detail": "The data tools are unavailable. Please try again in a moment."})]


def _parse(chunks: list[str]) -> list[tuple[str, dict]]:
    events = []
    for chunk in chunks:
        lines = dict(line.split(": ", 1) for line in chunk.strip().splitlines())
        events.append((lines["event"], json.loads(lines["data"])))
    return events


async def _collect(stream) -> list[tuple[str, dict]]:
    return _parse([chunk async for chunk in stream])


def _break_agent(monkeypatch) -> None:
    async def failing_get_agent():
        raise RuntimeError("boom http://internal:8001")

    monkeypatch.setattr(main, "get_agent", failing_get_agent)
    monkeypatch.setattr(main, "get_settings", lambda: SimpleNamespace(require_groq_key=lambda: "test"))


async def test_chat_stream_sends_error_event_when_graph_fails(monkeypatch) -> None:
    _break_agent(monkeypatch)
    events = await _collect(
        main._stream_agent_response(ChatRequest(message="hi", history=[], conversation_id="t-err"))
    )
    assert events == EXPECTED
    assert "internal" not in events[0][1]["detail"]


async def test_approval_stream_sends_error_event_when_graph_fails(monkeypatch) -> None:
    _break_agent(monkeypatch)
    events = await _collect(main._stream_approval_resume(ApproveRequest(thread_id="t-err", decision="approve")))
    assert events == EXPECTED
    assert "internal" not in events[0][1]["detail"]

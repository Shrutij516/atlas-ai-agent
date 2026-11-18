"""Per-turn state tests for the multi-agent graph, with no Groq or MCP calls.

The real graph (graph._build_graph), real sub-agents (create_react_agent), real
tools, and main.py's real streaming functions run end to end; only the LLM and
the MCP HTTP call are faked. A scripted FakeChatModel picks its behavior from
the system prompt it is called with, so one class plays supervisor, the three
specialists, and the aggregator. The checkpointer is the production
AsyncSqliteSaver on a temp file, so state round-trips through real
serialization.

Run from backend/:  python -m pytest
"""
from __future__ import annotations

import json
import re
import sys
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import aiosqlite
import pytest
from langchain_core.language_models.chat_models import BaseChatModel
from langchain_core.messages import AIMessage, BaseMessage, HumanMessage, SystemMessage, ToolMessage
from langchain_core.outputs import ChatGeneration, ChatResult
from langchain_core.runnables import RunnableLambda
from langgraph.checkpoint.sqlite.aio import AsyncSqliteSaver

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
import auth  # noqa: E402
import db  # noqa: E402
import graph  # noqa: E402
import main  # noqa: E402
import tools  # noqa: E402
from prompts import SYSTEM_PROMPT  # noqa: E402
from schemas import ChatMessage, ChatRequest  # noqa: E402


class Script:
    """Shared, mutable test script and call log for every FakeChatModel."""

    def __init__(self) -> None:
        self.routes: list[list[str]] = []
        self.aggregator_findings: list[str] = []
        self.llm_calls: dict[str, int] = {}

    def findings_keys(self, turn: int) -> list[str]:
        return re.findall(r"^\[(\w+)\]$", self.aggregator_findings[turn], flags=re.M)


SPECIALIST_TOOL_CALLS = {
    "weather": ("current_weather", {"city": "Tokyo"}),
    "news": ("local_news", {"city": "Tokyo"}),
    "itinerary": (
        "propose_itinerary_item",
        {"city": "Lisbon", "start_date": "2030-05-10", "end_date": "2030-05-13", "notes": ""},
    ),
}
SPECIALIST_PROMPTS = {
    "weather": graph.WEATHER_AGENT_PROMPT,
    "news": graph.NEWS_AGENT_PROMPT,
    "itinerary": graph.ITINERARY_AGENT_PROMPT,
}


class FakeChatModel(BaseChatModel):
    script: Any

    @property
    def _llm_type(self) -> str:
        return "fake"

    def bind_tools(self, tools, **kwargs):
        return self

    def with_structured_output(self, schema, **kwargs):
        def route(_prompt_value):
            self._count("supervisor")
            return schema(route=self.script.routes.pop(0))

        return RunnableLambda(route)

    def _count(self, role: str) -> None:
        self.script.llm_calls[role] = self.script.llm_calls.get(role, 0) + 1

    def _generate(self, messages: list[BaseMessage], stop=None, run_manager=None, **kwargs):
        return ChatResult(generations=[ChatGeneration(message=self._reply(messages))])

    def _reply(self, messages: list[BaseMessage]) -> AIMessage:
        system = messages[0].content if isinstance(messages[0], SystemMessage) else ""
        if system == SYSTEM_PROMPT:
            self._count("aggregator")
            findings = messages[-1].content
            self.script.aggregator_findings.append(findings)
            return AIMessage(content=f"reply #{len(self.script.aggregator_findings)}")

        role = next(r for r, prompt in SPECIALIST_PROMPTS.items() if system == prompt)
        self._count(role)
        last = messages[-1]
        if isinstance(last, ToolMessage):
            return AIMessage(content=f"{role} finding: {last.content}")
        name, args = SPECIALIST_TOOL_CALLS[role]
        return AIMessage(
            content="",
            tool_calls=[{"name": name, "args": args, "id": f"call_{role}_{len(messages)}"}],
        )


@pytest.fixture
async def harness(tmp_path, monkeypatch):
    script = Script()
    calls = {"tool_body": 0, "context_note": 0, "insert_itinerary_item": 0}

    monkeypatch.setattr(db, "DB_PATH", tmp_path / "atlas.db")
    db.init_db()

    monkeypatch.setattr(graph, "_build_llm", lambda: FakeChatModel(script=script))
    monkeypatch.setattr(tools, "_call_mcp", lambda path, params: f"{path} data for {params}")

    real_assess = tools.assess_itinerary_risk
    real_finalize = tools.finalize_proposal

    def counting_assess(*args, **kwargs):
        calls["tool_body"] += 1  # first statement of _propose_itinerary_item's body
        return real_assess(*args, **kwargs)

    def counting_context_note(*args, **kwargs):
        calls["context_note"] += 1
        return "fake context note"

    def counting_finalize(*args, **kwargs):
        # The tool's only itinerary write; count calls that actually inserted.
        result = real_finalize(*args, **kwargs)
        if result["outcome"] == "finalized" and result["item_id"] is not None:
            calls["insert_itinerary_item"] += 1
        return result

    monkeypatch.setattr(tools, "assess_itinerary_risk", counting_assess)
    monkeypatch.setattr(tools, "_generate_context_note", counting_context_note)
    monkeypatch.setattr(tools, "finalize_proposal", counting_finalize)

    conn = await aiosqlite.connect(db.DB_PATH)
    checkpointer = AsyncSqliteSaver(conn)
    await checkpointer.setup()
    compiled = graph._build_graph(checkpointer)

    async def get_agent():
        return compiled

    monkeypatch.setattr(main, "get_agent", get_agent)
    monkeypatch.setattr(main, "get_settings", lambda: SimpleNamespace(require_groq_key=lambda: "test"))

    user_id = auth.create_user("alice", "alice-password-1")
    yield SimpleNamespace(script=script, calls=calls, graph=compiled, user_id=user_id)
    await conn.close()


async def _collect(stream) -> list[tuple[str, dict]]:
    events = []
    async for chunk in stream:
        event_line, data_line = chunk.strip().split("\n", 1)
        events.append((event_line.removeprefix("event: "), json.loads(data_line.removeprefix("data: "))))
    return events


async def _chat(h, thread_id: str, message: str, history: list[ChatMessage], routes: list[str]):
    """One turn the way the frontend sends it: full client history every time."""
    h.script.routes.append(routes)
    request = ChatRequest(message=message, history=history, conversation_id=thread_id)
    assert db.claim_thread(thread_id, h.user_id)
    events = await _collect(main._stream_agent_response(request, thread_id, h.user_id))
    final_event, payload = events[-1]
    return final_event, payload


async def _pending_proposal_id(h, thread_id: str) -> str:
    state = await h.graph.aget_state({"configurable": {"thread_id": thread_id}})
    return state.interrupts[0].value["proposal_id"]


async def _approve(h, thread_id: str, decision: str, edited_item=None):
    """What /approve does after its checks: claim, then resume."""
    proposal_id = await _pending_proposal_id(h, thread_id)
    payload = edited_item.model_dump() if edited_item is not None else None
    assert db.claim_proposal(proposal_id, h.user_id, decision, payload, main.INSTANCE_ID)
    return await _collect(main._stream_approval_resume(proposal_id, decision, thread_id, h.user_id))


async def _checkpoint_messages(h, thread_id: str) -> list[BaseMessage]:
    state = await h.graph.aget_state({"configurable": {"thread_id": thread_id}})
    return state.values.get("messages", [])


# --- reducer ---------------------------------------------------------------


def test_reducer_merges_parallel_writes():
    merged = graph._merge_sub_results({}, {"weather": "w"})
    merged = graph._merge_sub_results(merged, {"news": "n"})
    assert merged == {"weather": "w", "news": "n"}


def test_reducer_reset_clears_previous_turn():
    assert graph._merge_sub_results({"weather": "old"}, graph.SUB_RESULTS_RESET) == {}
    assert graph._merge_sub_results(None, None) == {}


# --- Bug A: sub_results scoped to one turn -----------------------------------


async def test_second_turn_aggregator_sees_only_its_own_findings(harness):
    final, payload = await _chat(harness, "t-two-turn", "weather in Tokyo?", [], ["weather"])
    assert final == "done"
    final, _ = await _chat(harness, "t-two-turn", "any news there?", payload["history"], ["news"])
    assert final == "done"

    assert harness.script.findings_keys(0) == ["weather"]
    assert harness.script.findings_keys(1) == ["news"]
    assert "current_weather" not in harness.script.aggregator_findings[1]


async def test_parallel_turn_merges_both_findings(harness):
    final, _ = await _chat(harness, "t-parallel", "weather and news in Tokyo?", [], ["weather", "news"])
    assert final == "done"
    assert sorted(harness.script.findings_keys(0)) == ["news", "weather"]


async def test_chitchat_turn_after_specialist_turn_has_no_findings(harness):
    _, payload = await _chat(harness, "t-chitchat", "weather in Tokyo?", [], ["weather"])
    await _chat(harness, "t-chitchat", "thanks!", payload["history"], [])
    assert harness.script.aggregator_findings[1] == "No specialist data was needed for this message."


# --- Bug B: checkpointed history is not duplicated ---------------------------


async def test_three_turns_store_exactly_six_messages(harness):
    history: list[ChatMessage] = []
    turns = [("weather in Tokyo?", ["weather"]), ("any news there?", ["news"]), ("thanks!", [])]
    for message, routes in turns:
        final, payload = await _chat(harness, "t-count", message, history, routes)
        assert final == "done"
        history = [ChatMessage(**item) for item in payload["history"]]

    messages = await _checkpoint_messages(harness, "t-count")
    assert len(messages) == 6
    assert [type(m).__name__ for m in messages] == ["HumanMessage", "AIMessage"] * 3
    assert [m.content for m in messages if isinstance(m, HumanMessage)] == [t[0] for t in turns]
    # API contract unchanged: the client still gets its full history back.
    assert len(history) == 6


async def test_new_thread_is_seeded_from_client_history(harness):
    seeded = [
        ChatMessage(role="user", content="earlier question"),
        ChatMessage(role="assistant", content="earlier answer"),
    ]
    await _chat(harness, "t-seed", "follow-up", seeded, [])
    messages = await _checkpoint_messages(harness, "t-seed")
    assert [m.content for m in messages][:3] == ["earlier question", "earlier answer", "follow-up"]
    assert len(messages) == 4


async def test_non_streaming_chat_endpoint_also_avoids_duplicates(harness):
    harness.script.routes.extend([[], []])
    first = ChatRequest(message="hi", history=[], conversation_id="t-chat")
    reply = await main._run_agent(first, "t-chat", harness.user_id)
    second = ChatRequest(
        message="hello again",
        history=[ChatMessage(role="user", content="hi"), ChatMessage(role="assistant", content=reply)],
        conversation_id="t-chat",
    )
    await main._run_agent(second, "t-chat", harness.user_id)
    assert len(await _checkpoint_messages(harness, "t-chat")) == 4


# --- /approve resume path ----------------------------------------------------


async def test_approve_resume_writes_once_and_keeps_history_clean(harness):
    final, payload = await _chat(harness, "t-hitl", "save Lisbon 2030-05-10 to 05-13", [], ["itinerary"])
    assert final == "pending_approval"
    assert payload["proposed_item"]["city"] == "Lisbon"
    assert harness.calls == {"tool_body": 1, "context_note": 1, "insert_itinerary_item": 0}
    assert harness.script.llm_calls == {"supervisor": 1, "itinerary": 1}

    events = await _approve(harness, "t-hitl", "approve")
    final, payload = events[-1]
    assert final == "done"

    # The tool body (risk check + context note) re-runs once on resume, as
    # documented in tools._generate_context_note; the DB write does not.
    assert harness.calls == {"tool_body": 2, "context_note": 2, "insert_itinerary_item": 1}
    # The supervisor and the sub-agent's first LLM call are not repeated.
    assert harness.script.llm_calls == {"supervisor": 1, "itinerary": 2, "aggregator": 1}
    assert harness.script.findings_keys(0) == ["itinerary"]
    assert "Saved itinerary item #1: Lisbon from 2030-05-10 to 2030-05-13." in harness.script.aggregator_findings[0]

    assert len(db.list_itinerary_items()) == 1
    audit = db.list_audit_log(harness.user_id)
    assert len(audit) == 1 and audit[0]["human_decision"] == "approved"

    assert len(await _checkpoint_messages(harness, "t-hitl")) == 2
    assert [m["role"] for m in payload["history"]] == ["user", "assistant"]

    # The next turn on the same thread still starts with clean findings.
    await _chat(harness, "t-hitl", "thanks!", payload["history"], [])
    assert harness.script.aggregator_findings[1] == "No specialist data was needed for this message."
    assert len(await _checkpoint_messages(harness, "t-hitl")) == 4

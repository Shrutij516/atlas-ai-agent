"""graph.get_graph() loads the MCP tools once, caches only success, and retries after a failure.

No Groq, MCP or network calls: load_mcp_tools and _build_llm are monkeypatched,
and the checkpointer is the production AsyncSqliteSaver on a temp file (the same
isolation as test_graph_state.py).

Run from backend/:  python -m pytest tests/test_graph_loading.py
"""
from __future__ import annotations

import asyncio
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest
from langchain_core.language_models.chat_models import BaseChatModel
from langchain_core.messages import AIMessage
from langchain_core.outputs import ChatGeneration, ChatResult
from langchain_core.runnables import RunnableLambda

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
import graph  # noqa: E402
from fake_tools import fake_mcp_tools  # noqa: E402
from mcp_tools import McpToolsError  # noqa: E402


class UnusedChatModel(BaseChatModel):
    """Enough of a chat model for _build_graph; these tests never run the graph."""

    @property
    def _llm_type(self) -> str:
        return "unused"

    def bind_tools(self, tools, **kwargs):
        return self

    def with_structured_output(self, schema, **kwargs):
        return RunnableLambda(lambda _prompt: schema(route=[]))

    def _generate(self, messages, stop=None, run_manager=None, **kwargs):
        return ChatResult(generations=[ChatGeneration(message=AIMessage(content="unused"))])


@pytest.fixture
async def loader(tmp_path, monkeypatch):
    state = SimpleNamespace(calls=0, fail_first=False, delay=0.0)

    async def fake_load_mcp_tools():
        state.calls += 1
        if state.delay:
            await asyncio.sleep(state.delay)
        if state.fail_first and state.calls == 1:
            raise McpToolsError("Could not load tools from the MCP server at http://test/mcp: ConnectError")
        return fake_mcp_tools()

    monkeypatch.setattr(graph, "load_mcp_tools", fake_load_mcp_tools)
    monkeypatch.setattr(graph, "_build_llm", lambda: UnusedChatModel())
    monkeypatch.setattr(graph, "DB_PATH", tmp_path / "atlas.db")
    monkeypatch.setattr(graph, "_compiled_graph", None)
    # A fresh lock per test: an asyncio.Lock binds to the loop it first waits on.
    monkeypatch.setattr(graph, "_graph_lock", asyncio.Lock())

    yield state

    compiled = graph._compiled_graph
    if compiled is not None:
        await compiled.checkpointer.conn.close()


async def test_failed_load_is_not_cached_and_next_call_retries(loader) -> None:
    loader.fail_first = True
    with pytest.raises(McpToolsError, match="Could not load tools"):
        await graph.get_graph()
    assert graph._compiled_graph is None

    compiled = await graph.get_graph()
    assert compiled is not None
    assert compiled.name == graph.GRAPH_NAME
    assert loader.calls == 2


async def test_success_is_cached_and_tools_are_not_reloaded(loader) -> None:
    first = await graph.get_graph()
    second = await graph.get_graph()
    third = await graph.get_graph()
    assert first is second is third
    assert loader.calls == 1


async def test_concurrent_calls_load_tools_once(loader) -> None:
    loader.delay = 0.05
    first, second = await asyncio.gather(graph.get_graph(), graph.get_graph())
    assert first is second
    assert loader.calls == 1


async def test_build_failure_closes_connection_and_next_call_succeeds(loader, monkeypatch) -> None:
    opened = []
    real_connect = graph.aiosqlite.connect

    async def tracking_connect(*args, **kwargs):
        conn = await real_connect(*args, **kwargs)
        record = SimpleNamespace(conn=conn, closed=False)
        real_close = conn.close

        async def tracking_close():
            record.closed = True
            await real_close()

        conn.close = tracking_close
        opened.append(record)
        return conn

    def failing_build_graph(*args, **kwargs):
        raise RuntimeError("build failed")

    real_build_graph = graph._build_graph
    monkeypatch.setattr(graph.aiosqlite, "connect", tracking_connect)
    monkeypatch.setattr(graph, "_build_graph", failing_build_graph)

    with pytest.raises(RuntimeError, match="build failed"):
        await graph.get_graph()
    assert graph._compiled_graph is None
    assert len(opened) == 1
    assert opened[0].closed is True

    monkeypatch.setattr(graph, "_build_graph", real_build_graph)
    compiled = await graph.get_graph()
    assert compiled is not None
    assert compiled.name == graph.GRAPH_NAME
    assert len(opened) == 2
    assert opened[1].closed is False


def test_missing_mcp_tool_raises_key_error_naming_it() -> None:
    tools = fake_mcp_tools()
    del tools["local_news"]
    with pytest.raises(KeyError, match="local_news"):
        graph._select_tools(tools, graph.NEWS_TOOL_NAMES, "news")

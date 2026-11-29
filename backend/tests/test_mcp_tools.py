"""Tests for mcp_tools.load_mcp_tools against a local fake MCP server.

No external API calls: tests/fake_mcp_server.py runs as a subprocess on a free
127.0.0.1 port and only echoes its arguments.

Run from backend/:  python -m pytest tests/test_mcp_tools.py -v
"""
from __future__ import annotations

import contextlib
import json
import os
import socket
import subprocess
import sys
import tempfile
import time
from collections.abc import Iterator
from pathlib import Path

import httpx
import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
from langchain_core.callbacks import AsyncCallbackHandler  # noqa: E402
from langchain_core.tools import StructuredTool  # noqa: E402

from mcp_tools import (  # noqa: E402
    EXPECTED_TOOLS,
    INVALID_RESPONSE_MESSAGE,
    TIMEOUT_MESSAGE,
    McpToolsError,
    _wrap,
    load_mcp_tools,
)

FAKE_SERVER = Path(__file__).resolve().parent / "fake_mcp_server.py"
FAKE_DESCRIPTIONS = {
    "current_weather": "FAKE current weather",
    "weather_forecast": "FAKE weather forecast",
    "news_headlines": "FAKE news headlines",
    "local_news": "FAKE local news",
}


class FakeServer:
    def __init__(self, proc: subprocess.Popen, port: int, call_log: Path) -> None:
        self.proc = proc
        self.url = f"http://127.0.0.1:{port}/mcp"
        self.call_log = call_log

    def calls(self) -> list[dict]:
        if not self.call_log.exists():
            return []
        return [json.loads(line) for line in self.call_log.read_text().splitlines() if line.strip()]

    def stop(self) -> None:
        if self.proc.poll() is None:
            self.proc.terminate()
            try:
                self.proc.wait(timeout=10)
            except subprocess.TimeoutExpired:
                self.proc.kill()
                self.proc.wait()


def _free_port() -> int:
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        return sock.getsockname()[1]


@contextlib.contextmanager
def fake_server(**env_extra: str) -> Iterator[FakeServer]:
    port = _free_port()
    tmp = Path(tempfile.mkdtemp(prefix="fake-mcp-"))
    call_log = tmp / "calls.jsonl"
    env = {**os.environ, "FAKE_MCP_PORT": str(port), "FAKE_MCP_CALL_LOG": str(call_log), **env_extra}
    env.pop("FAKE_MCP_OMIT", None) if "FAKE_MCP_OMIT" not in env_extra else None
    env.pop("FAKE_MCP_DRIFT", None) if "FAKE_MCP_DRIFT" not in env_extra else None
    log = open(tmp / "server.log", "w")
    proc = subprocess.Popen([sys.executable, str(FAKE_SERVER)], env=env, stdout=log, stderr=subprocess.STDOUT)
    server = FakeServer(proc, port, call_log)
    try:
        for _ in range(100):
            if proc.poll() is not None:
                raise RuntimeError(f"fake MCP server exited early: {(tmp / 'server.log').read_text()}")
            try:
                if httpx.get(f"http://127.0.0.1:{port}/health", timeout=1).status_code == 200:
                    break
            except httpx.HTTPError:
                pass
            time.sleep(0.1)
        else:
            raise RuntimeError("fake MCP server did not become healthy")
        yield server
    finally:
        server.stop()
        log.close()


@pytest.fixture(scope="module")
def server() -> Iterator[FakeServer]:
    with fake_server() as srv:
        yield srv


async def test_only_expected_tools_with_server_descriptions(server: FakeServer) -> None:
    tools = await load_mcp_tools(server.url, timeout_s=5)
    assert set(tools) == set(FAKE_DESCRIPTIONS)
    assert "rogue_tool" not in tools
    assert {name: t.description for name, t in tools.items()} == FAKE_DESCRIPTIONS


async def test_missing_tool_raises() -> None:
    with fake_server(FAKE_MCP_OMIT="local_news") as srv:
        with pytest.raises(McpToolsError, match="local_news"):
            await load_mcp_tools(srv.url, timeout_s=5)


async def test_schema_drift_raises() -> None:
    with fake_server(FAKE_MCP_DRIFT="1") as srv:
        with pytest.raises(McpToolsError, match="weather_forecast"):
            await load_mcp_tools(srv.url, timeout_s=5)


@pytest.mark.parametrize("days", [3, 3.0])
async def test_days_int_and_float_reach_server_as_string(server: FakeServer, days: float) -> None:
    tools = await load_mcp_tools(server.url, timeout_s=5)
    result = await tools["weather_forecast"].ainvoke({"city": "London", "days": days})
    assert json.loads(result) == {"tool": "weather_forecast", "args": {"city": "London", "days": "3"}}
    assert server.calls()[-1]["args"]["days"] == "3"


async def test_list_city_reaches_server_as_first_element(server: FakeServer) -> None:
    tools = await load_mcp_tools(server.url, timeout_s=5)
    result = await tools["current_weather"].ainvoke({"city": ["London"]})
    assert json.loads(result)["args"] == {"city": "London"}
    assert server.calls()[-1] == {"tool": "current_weather", "args": {"city": "London"}}


async def test_unknown_extra_key_is_rejected_without_server_call(server: FakeServer) -> None:
    tools = await load_mcp_tools(server.url, timeout_s=5)
    before = len(server.calls())
    result = await tools["current_weather"].ainvoke({"city": "London", "extra": "x"})
    assert isinstance(result, str)
    assert result.startswith("Error:")
    assert len(server.calls()) == before


async def test_exception_inside_tool_becomes_error_string(server: FakeServer) -> None:
    tools = await load_mcp_tools(server.url, timeout_s=5)
    result = await tools["current_weather"].ainvoke({"city": "boom"})
    assert isinstance(result, str)
    assert result.startswith("Error:")


class ToolEventRecorder(AsyncCallbackHandler):
    def __init__(self) -> None:
        self.starts: list[str] = []
        self.ends: int = 0

    async def on_tool_start(self, serialized, input_str, **kwargs) -> None:
        self.starts.append((serialized or {}).get("name", ""))

    async def on_tool_end(self, output, **kwargs) -> None:
        self.ends += 1


async def test_one_tool_call_fires_one_start_and_one_end_callback(server: FakeServer) -> None:
    tools = await load_mcp_tools(server.url, timeout_s=5)
    handler = ToolEventRecorder()
    before = len(server.calls())
    await tools["current_weather"].ainvoke({"city": "London"}, config={"callbacks": [handler]})
    assert len(handler.starts) == 1, handler.starts
    assert handler.ends == 1
    assert len(server.calls()) == before + 1


async def test_one_tool_call_streams_one_start_and_one_end_event(server: FakeServer) -> None:
    tools = await load_mcp_tools(server.url, timeout_s=5)
    kinds = [
        event["event"]
        async for event in tools["current_weather"].astream_events({"city": "London"}, version="v2")
    ]
    assert kinds.count("on_tool_start") == 1, kinds
    assert kinds.count("on_tool_end") == 1, kinds


async def test_stopped_server_becomes_could_not_reach() -> None:
    with fake_server() as srv:
        tools = await load_mcp_tools(srv.url, timeout_s=5)
        srv.stop()
        result = await tools["current_weather"].ainvoke({"city": "London"})
    assert isinstance(result, str)
    assert "Could not reach" in result


async def test_slow_tool_hits_client_timeout(server: FakeServer) -> None:
    tools = await load_mcp_tools(server.url, timeout_s=1)
    start = time.perf_counter()
    result = await tools["current_weather"].ainvoke({"city": "slow"})
    elapsed = time.perf_counter() - start
    assert result == TIMEOUT_MESSAGE
    assert elapsed < 3


async def test_unreachable_server_at_load_raises_mcp_tools_error() -> None:
    port = _free_port()  # nothing listens here
    with pytest.raises(McpToolsError, match="Could not load tools"):
        await load_mcp_tools(f"http://127.0.0.1:{port}/mcp", timeout_s=2)


def _stub_remote(coroutine) -> StructuredTool:
    return StructuredTool(
        name="current_weather",
        description="stub",
        args_schema={"type": "object", "properties": {"city": {"type": "string"}}, "required": ["city"]},
        coroutine=coroutine,
    )


async def test_non_string_result_becomes_invalid_response() -> None:
    async def returns_list(**kwargs):
        return ["not", "a", "string"]

    tool = _wrap(_stub_remote(returns_list), EXPECTED_TOOLS["current_weather"], "http://unused/mcp")
    assert await tool.ainvoke({"city": "London"}) == INVALID_RESPONSE_MESSAGE


async def test_unexpected_exception_becomes_generic_error() -> None:
    async def raises(**kwargs):
        raise RuntimeError("x")

    tool = _wrap(_stub_remote(raises), EXPECTED_TOOLS["current_weather"], "http://unused/mcp")
    assert await tool.ainvoke({"city": "London"}) == "Error: Request to the data service failed: RuntimeError"

"""Load the Atlas data tools from the MCP server and wrap them for the agents.

The MCP server (mcp-server/mcp_app.py) owns the tool names, descriptions and
argument schemas. This module adds what the backend needs on top:

* an allowlist: only the four expected tools are used; anything else the server
  offers is logged and dropped;
* a drift check: each tool's property names and required list must match the
  local input model in tools.py, or loading fails;
* client-side validation with those input models, so model arguments are
  normalised exactly as before the migration (int or float days, a list city)
  and unknown keys are rejected without a server call;
* error mapping: every failure becomes an "Error: ..." string, never an
  exception, so the agents and agent_events.py see the same shape as before.

The returned tools are async only (the adapter has no sync path).
"""
from __future__ import annotations

import logging
from collections.abc import Iterator
from datetime import timedelta
from typing import Any

import httpx
from langchain_core.tools import BaseTool, StructuredTool, ToolException
from langchain_mcp_adapters.client import MultiServerMCPClient
from pydantic import BaseModel, ValidationError

from config import get_settings
from tools import CurrentWeatherInput, LocalNewsInput, NewsHeadlinesInput, WeatherForecastInput

logger = logging.getLogger(__name__)

SERVER_NAME = "atlas"

EXPECTED_TOOLS: dict[str, type[BaseModel]] = {
    "current_weather": CurrentWeatherInput,
    "weather_forecast": WeatherForecastInput,
    "news_headlines": NewsHeadlinesInput,
    "local_news": LocalNewsInput,
}

TIMEOUT_MESSAGE = "Error: The data service timed out. Ask the user to try again in a moment."
INVALID_RESPONSE_MESSAGE = "Error: The data service returned an invalid response."


class McpToolsError(RuntimeError):
    """The MCP server's tool list does not match what the backend expects."""


def _default_url() -> str:
    return f"{get_settings().mcp_server_url}/mcp"


def _leaves(exc: BaseException) -> Iterator[BaseException]:
    """Yield exc, every leaf of any (nested) exception group, and their causes."""
    seen: set[int] = set()
    stack = [exc]
    while stack:
        current = stack.pop()
        if id(current) in seen:
            continue
        seen.add(id(current))
        yield current
        if isinstance(current, BaseExceptionGroup):
            stack.extend(current.exceptions)
        if current.__cause__ is not None:
            stack.append(current.__cause__)
        if current.__context__ is not None and not current.__suppress_context__:
            stack.append(current.__context__)


def _error_text(exc: Exception, url: str) -> str:
    if isinstance(exc, ToolException):
        # Check for "Error:" (with the colon), the prefix agent_events.py looks
        # for. The adapter's own text starts "Error executing tool ...", which
        # would slip past a bare "Error" check.
        message = str(exc)
        return message if message.startswith("Error:") else f"Error: {message}"
    leaves = list(_leaves(exc))
    if any(isinstance(e, (httpx.TimeoutException, TimeoutError)) for e in leaves):
        return TIMEOUT_MESSAGE
    if any(isinstance(e, httpx.ConnectError) for e in leaves):
        return f"Error: Could not reach the MCP server. It should be running at {url}."
    return f"Error: Request to the data service failed: {type(exc).__name__}"


def _validation_text(name: str, exc: ValidationError) -> str:
    parts = []
    for err in exc.errors():
        loc = ".".join(str(p) for p in err.get("loc", ())) or "input"
        parts.append(f"{loc}: {err.get('msg', 'invalid value')}")
    return f"Error: Invalid arguments for {name}: " + "; ".join(parts)


def _schema_shape(schema: dict[str, Any]) -> tuple[set[str], set[str]]:
    return set(schema.get("properties", {})), set(schema.get("required", []))


def _check_drift(tool: BaseTool, model: type[BaseModel]) -> None:
    server_schema = tool.args_schema if isinstance(tool.args_schema, dict) else tool.args_schema.model_json_schema()
    server_props, server_required = _schema_shape(server_schema)
    local_props, local_required = _schema_shape(model.model_json_schema())
    if server_props != local_props or server_required != local_required:
        raise McpToolsError(
            f"MCP tool {tool.name!r} schema drift: server properties={sorted(server_props)} "
            f"required={sorted(server_required)}, local properties={sorted(local_props)} "
            f"required={sorted(local_required)}"
        )


def _wrap(remote: BaseTool, model: type[BaseModel], url: str) -> StructuredTool:
    name = remote.name

    async def call(**kwargs: Any) -> str:
        try:
            args = model.model_validate(kwargs).model_dump()
        except ValidationError as exc:
            return _validation_text(name, exc)
        try:
            # The empty list stops the inner call from inheriting the caller's
            # callbacks, so each tool call produces one tool event, not two.
            result = await remote.ainvoke(args, config={"callbacks": []})
        except Exception as exc:  # noqa: BLE001 - every failure becomes a tool message
            logger.warning("mcp_tool_failed tool=%s error_type=%s", name, type(exc).__name__)
            return _error_text(exc, url)
        if not isinstance(result, str):
            return INVALID_RESPONSE_MESSAGE
        return result

    return StructuredTool(
        name=name,
        description=remote.description,
        args_schema=remote.args_schema,
        coroutine=call,
    )


async def load_mcp_tools(url: str | None = None, timeout_s: float | None = None) -> dict[str, StructuredTool]:
    """Load, check and wrap the expected tools from the MCP server at url."""
    url = url or _default_url()
    timeout = timedelta(seconds=timeout_s if timeout_s is not None else get_settings().request_timeout)
    client = MultiServerMCPClient(
        {
            SERVER_NAME: {
                "transport": "streamable_http",
                "url": url,
                # mcp builds httpx.Timeout(timeout, read=sse_read_timeout), so the
                # read timeout of a tool call is sse_read_timeout: set both.
                "timeout": timeout,
                "sse_read_timeout": timeout,
            }
        }
    )
    try:
        loaded = await client.get_tools()
    except Exception as exc:
        # Class names only: no argument values or message text, which may hold URLs.
        names = [type(e).__name__ for e in _leaves(exc) if not isinstance(e, BaseExceptionGroup)]
        summary = ", ".join(dict.fromkeys(names)) or type(exc).__name__
        raise McpToolsError(f"Could not load tools from the MCP server at {url}: {summary}") from exc
    offered = {tool.name: tool for tool in loaded}

    unexpected = sorted(set(offered) - set(EXPECTED_TOOLS))
    if unexpected:
        logger.warning("mcp_tools_ignored names=%s", unexpected)
    missing = sorted(set(EXPECTED_TOOLS) - set(offered))
    if missing:
        raise McpToolsError(f"MCP server at {url} is missing expected tools: {missing}")

    wrapped: dict[str, StructuredTool] = {}
    for name, model in EXPECTED_TOOLS.items():
        remote = offered[name]
        _check_drift(remote, model)
        wrapped[name] = _wrap(remote, model, url)
    return wrapped

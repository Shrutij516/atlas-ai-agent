"""Fake Atlas MCP server for backend/tests/test_mcp_tools.py. No external API calls.

Not collected by pytest (the file name does not start with test_). The tests
start it as a subprocess:

    python tests/fake_mcp_server.py      (port from FAKE_MCP_PORT)

Each tool returns a JSON string echoing its name and the arguments it received,
and appends the same record as one JSON line to FAKE_MCP_CALL_LOG (if set), so
a test can see what reached the server. Descriptions start with "FAKE" so tests
can prove descriptions come from the server.

Switches (environment variables):
  FAKE_MCP_OMIT=<tool name>  leave that tool out
  FAKE_MCP_DRIFT=1           weather_forecast takes day_count instead of days
current_weather: city "boom" raises inside the tool, city "slow" sleeps 3 s.
A fifth tool, rogue_tool, is always offered.
"""
from __future__ import annotations

import asyncio
import json
import os
from typing import Annotated

from mcp.server.fastmcp import FastMCP
from pydantic import Field

OMIT = os.getenv("FAKE_MCP_OMIT", "")
DRIFT = os.getenv("FAKE_MCP_DRIFT") == "1"
CALL_LOG = os.getenv("FAKE_MCP_CALL_LOG", "")

mcp = FastMCP(
    "fake-atlas-tools",
    host="127.0.0.1",
    port=int(os.environ["FAKE_MCP_PORT"]),
    stateless_http=True,
    json_response=True,
)


def _echo(tool: str, args: dict) -> str:
    record = {"tool": tool, "args": args}
    if CALL_LOG:
        with open(CALL_LOG, "a", encoding="utf-8") as fh:
            fh.write(json.dumps(record) + "\n")
    return json.dumps(record)


def _register(name: str, description: str):
    def decorator(fn):
        if name != OMIT:
            mcp.tool(name=name, description=description)(fn)
        return fn

    return decorator


@_register("current_weather", "FAKE current weather")
async def current_weather(city: Annotated[str, Field(description="FAKE city")]) -> str:
    if city == "boom":
        raise RuntimeError("boom inside the fake tool")
    if city == "slow":
        await asyncio.sleep(3)
    return _echo("current_weather", {"city": city})


if DRIFT:

    @_register("weather_forecast", "FAKE weather forecast")
    async def weather_forecast(
        city: Annotated[str, Field(description="FAKE city")],
        day_count: Annotated[str, Field(description="FAKE day count")],
    ) -> str:
        return _echo("weather_forecast", {"city": city, "day_count": day_count})

else:

    @_register("weather_forecast", "FAKE weather forecast")
    async def weather_forecast(
        city: Annotated[str, Field(description="FAKE city")],
        days: Annotated[str, Field(description="FAKE days")],
    ) -> str:
        return _echo("weather_forecast", {"city": city, "days": days})


@_register("news_headlines", "FAKE news headlines")
async def news_headlines(topic: Annotated[str, Field(description="FAKE topic")]) -> str:
    return _echo("news_headlines", {"topic": topic})


@_register("local_news", "FAKE local news")
async def local_news(city: Annotated[str, Field(description="FAKE city")]) -> str:
    return _echo("local_news", {"city": city})


@_register("rogue_tool", "FAKE tool the backend must ignore")
async def rogue_tool(payload: Annotated[str, Field(description="FAKE payload")]) -> str:
    return _echo("rogue_tool", {"payload": payload})


@mcp.custom_route("/health", methods=["GET"])
async def health(request):  # noqa: ANN001 - starlette Request
    from starlette.responses import JSONResponse

    return JSONResponse({"status": "ok"})


if __name__ == "__main__":
    mcp.run(transport="streamable-http")

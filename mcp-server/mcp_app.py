"""Atlas tools as a real MCP server (FastMCP, streamable HTTP).

Runs alongside the REST app (main.py, port 8001) during parity on port 8002.
Tool names, descriptions and argument schemas match the backend's LangChain
tools (evals/results/mcp_migration/baseline_tool_schemas.json). Each tool
returns the same JSON text the backend builds today from the REST "data"
object, or an "Error: ..." string; tools never raise.

    python mcp_app.py
"""
from __future__ import annotations

import json
import os
from typing import Annotated, Any

import httpx
from mcp.server.fastmcp import FastMCP
from mcp.server.transport_security import TransportSecuritySettings
from pydantic import Field
from starlette.requests import Request
from starlette.responses import JSONResponse

from config import get_settings
from logging_config import get_logger, setup_logging
from services.errors import ServiceError
from services.newsapi import get_headlines_by_topic, get_local_news_by_city
from services.openweather import get_current_weather, get_weather_forecast

setup_logging()
logger = get_logger("mcp_app")

# Same fixed page size the backend sends to the REST routes today.
NEWS_PAGE_SIZE = 8

# Defaults equal the SDK's own localhost defaults (mcp/server/fastmcp/server.py, 1.30.0).
DEFAULT_ALLOWED_HOSTS = "127.0.0.1:*,localhost:*,[::1]:*"
DEFAULT_ALLOWED_ORIGINS = "http://127.0.0.1:*,http://localhost:*,http://[::1]:*"

# What the backend shows today when the REST route fails unexpectedly: the route
# re-raises, FastAPI answers 500 with a non-JSON body, and backend/tools.py's
# _call_mcp hits its ValueError branch.
UNEXPECTED_ERROR = "Error: The data service returned an invalid response."


def _csv_env(name: str, default: str) -> list[str]:
    return [item.strip() for item in os.getenv(name, default).split(",") if item.strip()]


mcp = FastMCP(
    "atlas-tools",
    host=os.getenv("MCP_HOST", "127.0.0.1"),
    port=int(os.getenv("MCP_PORT", "8001")),
    stateless_http=True,
    json_response=True,
    transport_security=TransportSecuritySettings(
        enable_dns_rebinding_protection=True,
        allowed_hosts=_csv_env("MCP_ALLOWED_HOSTS", DEFAULT_ALLOWED_HOSTS),
        allowed_origins=_csv_env("MCP_ALLOWED_ORIGINS", DEFAULT_ALLOWED_ORIGINS),
    ),
)


def _client() -> httpx.AsyncClient:
    # Same headers and timeout as the REST app's shared client (main.py lifespan).
    return httpx.AsyncClient(
        headers={"User-Agent": "atlas-ai-agent-mcp-server/0.1.0"},
        timeout=get_settings().request_timeout,
    )


async def _run(tool: str, call, **log_fields: Any) -> str:
    try:
        async with _client() as client:
            data = await call(client)
    except ServiceError as exc:
        logger.error("tool_failed tool=%s status_code=%s error=%s", tool, exc.status_code, exc.message)
        return f"Error: {exc.message}"
    except Exception as exc:  # noqa: BLE001 - a tool must answer, not raise
        logger.error("tool_failed tool=%s fields=%s error=%s", tool, log_fields, exc, exc_info=True)
        return UNEXPECTED_ERROR
    return json.dumps(data, indent=2)


@mcp.tool(name="current_weather", description="Get current weather conditions for a city.")
async def current_weather(
    city: Annotated[str, Field(description="City name, e.g. London, Tokyo, or Paris, FR")],
) -> str:
    return await _run("current_weather", lambda c: get_current_weather(c, city), city=city)


@mcp.tool(
    name="weather_forecast",
    description="Get a multi-day weather forecast for a city (1 to 5 days).",
)
async def weather_forecast(
    city: Annotated[str, Field(description="City name, e.g. London, Tokyo, or Austin, US")],
    days: Annotated[str, Field(description='Number of forecast days from 1 to 5, e.g. "3"')],
) -> str:
    try:
        days_int = int(days)
    except (TypeError, ValueError):
        return f"Error: Invalid number of days: {days}. Forecast supports 1 to 5 days."
    return await _run(
        "weather_forecast", lambda c: get_weather_forecast(c, city, days_int), city=city, days=days
    )


@mcp.tool(name="news_headlines", description="Get top news headlines for a topic or keyword.")
async def news_headlines(
    topic: Annotated[str, Field(description="News topic or keyword, e.g. technology, sports, or travel")],
) -> str:
    return await _run(
        "news_headlines", lambda c: get_headlines_by_topic(c, topic, NEWS_PAGE_SIZE), topic=topic
    )


@mcp.tool(name="local_news", description="Get recent local news and events for a specific city.")
async def local_news(
    city: Annotated[str, Field(description="City name for local news, e.g. Berlin, Chicago, or Sydney, AU")],
) -> str:
    return await _run(
        "local_news", lambda c: get_local_news_by_city(c, city, NEWS_PAGE_SIZE), city=city
    )


@mcp.custom_route("/health", methods=["GET"])
async def health(request: Request) -> JSONResponse:
    return JSONResponse({"status": "ok"})


if __name__ == "__main__":
    mcp.run(transport="streamable-http")

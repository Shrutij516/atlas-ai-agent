"""Offline stand-ins for the four MCP data tools, for graph tests.

Each tool is async (like the real MCP wrappers), uses the real input model from
tools.py as its args_schema, and returns "<name> data for <args>".
"""
from __future__ import annotations

import sys
from pathlib import Path
from typing import Any

from langchain_core.tools import StructuredTool
from pydantic import BaseModel

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
from tools import CurrentWeatherInput, LocalNewsInput, NewsHeadlinesInput, WeatherForecastInput  # noqa: E402

FAKE_TOOL_MODELS: dict[str, type[BaseModel]] = {
    "current_weather": CurrentWeatherInput,
    "weather_forecast": WeatherForecastInput,
    "news_headlines": NewsHeadlinesInput,
    "local_news": LocalNewsInput,
}


def _fake_tool(name: str, model: type[BaseModel]) -> StructuredTool:
    async def call(**args: Any) -> str:
        return f"{name} data for {args}"

    return StructuredTool(name=name, description=f"Fake {name}.", args_schema=model, coroutine=call)


def fake_mcp_tools() -> dict[str, StructuredTool]:
    return {name: _fake_tool(name, model) for name, model in FAKE_TOOL_MODELS.items()}

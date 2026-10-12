from __future__ import annotations

import time

import httpx
from fastapi import APIRouter, Query, Request

from logging_config import get_logger
from services.errors import ServiceError
from services.openweather import get_current_weather, get_weather_forecast

router = APIRouter(prefix="/weather", tags=["weather"])
logger = get_logger("routers.weather")


@router.get("/current")
async def current_weather(
    request: Request,
    city: str = Query(..., min_length=1, description="City name, optionally with country code"),
) -> dict:
    logger.info("incoming_request endpoint=/weather/current city=%s", city)
    start = time.perf_counter()
    client: httpx.AsyncClient = request.app.state.http_client

    try:
        data = await get_current_weather(client, city)
    except ServiceError:
        raise
    except Exception as exc:
        logger.error(
            "request_failed endpoint=/weather/current city=%s error=%s",
            city,
            exc,
            exc_info=True,
        )
        raise

    duration_ms = (time.perf_counter() - start) * 1000
    logger.info(
        "request_completed endpoint=/weather/current city=%s duration_ms=%.2f",
        city,
        duration_ms,
    )
    return {"success": True, "data": data}


@router.get("/forecast")
async def weather_forecast(
    request: Request,
    city: str = Query(..., min_length=1, description="City name, optionally with country code"),
    days: int = Query(..., ge=1, le=5, description="Number of forecast days (1-5)"),
) -> dict:
    logger.info(
        "incoming_request endpoint=/weather/forecast city=%s days=%s",
        city,
        days,
    )
    start = time.perf_counter()
    client: httpx.AsyncClient = request.app.state.http_client

    try:
        data = await get_weather_forecast(client, city, days)
    except ServiceError:
        raise
    except Exception as exc:
        logger.error(
            "request_failed endpoint=/weather/forecast city=%s days=%s error=%s",
            city,
            days,
            exc,
            exc_info=True,
        )
        raise

    duration_ms = (time.perf_counter() - start) * 1000
    logger.info(
        "request_completed endpoint=/weather/forecast city=%s days=%s duration_ms=%.2f",
        city,
        days,
        duration_ms,
    )
    return {"success": True, "data": data}

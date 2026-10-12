from __future__ import annotations

import time

import httpx
from fastapi import APIRouter, Query, Request

from logging_config import get_logger
from services.errors import ServiceError
from services.newsapi import get_headlines_by_topic, get_local_news_by_city

router = APIRouter(prefix="/news", tags=["news"])
logger = get_logger("routers.news")


@router.get("/headlines")
async def headlines_by_topic(
    request: Request,
    topic: str = Query(..., min_length=1, description="News topic or keyword"),
    page_size: int = Query(10, ge=1, le=100, description="Number of articles to return"),
) -> dict:
    logger.info(
        "incoming_request endpoint=/news/headlines topic=%s page_size=%s",
        topic,
        page_size,
    )
    start = time.perf_counter()
    client: httpx.AsyncClient = request.app.state.http_client

    try:
        data = await get_headlines_by_topic(client, topic, page_size)
    except ServiceError:
        raise
    except Exception as exc:
        logger.error(
            "request_failed endpoint=/news/headlines topic=%s error=%s",
            topic,
            exc,
            exc_info=True,
        )
        raise

    duration_ms = (time.perf_counter() - start) * 1000
    logger.info(
        "request_completed endpoint=/news/headlines topic=%s duration_ms=%.2f",
        topic,
        duration_ms,
    )
    return {"success": True, "data": data}


@router.get("/local")
async def local_news_by_city(
    request: Request,
    city: str = Query(..., min_length=1, description="City name for local news"),
    page_size: int = Query(10, ge=1, le=100, description="Number of articles to return"),
) -> dict:
    logger.info(
        "incoming_request endpoint=/news/local city=%s page_size=%s",
        city,
        page_size,
    )
    start = time.perf_counter()
    client: httpx.AsyncClient = request.app.state.http_client

    try:
        data = await get_local_news_by_city(client, city, page_size)
    except ServiceError:
        raise
    except Exception as exc:
        logger.error(
            "request_failed endpoint=/news/local city=%s error=%s",
            city,
            exc,
            exc_info=True,
        )
        raise

    duration_ms = (time.perf_counter() - start) * 1000
    logger.info(
        "request_completed endpoint=/news/local city=%s duration_ms=%.2f",
        city,
        duration_ms,
    )
    return {"success": True, "data": data}

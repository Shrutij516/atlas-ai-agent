"""Agent-step events, published to Kafka without ever affecting a request.

One JSON event per agent step — a top-level graph node run (supervisor,
specialists, aggregator) or a tool call inside a specialist — to the topic
`atlas.agent-events`:

    {"event_id", "session_id", "agent", "tool", "status", "latency_ms", "ts"}

`tool` is null for node steps. `status` is "ok", "error", or "interrupted"
(a proposal paused for human approval).

Publishing is fire-and-forget: the request path only does a non-blocking
put into a bounded queue. A single daemon thread drains the queue into the
Kafka producer. A full queue, a missing broker, or any producer error is
logged and the event dropped — never raised into the request.
"""
from __future__ import annotations

import json
import logging
import queue
import threading
import time
import uuid
from datetime import datetime, timezone
from typing import Any, Callable, Protocol

from langgraph.errors import GraphBubbleUp

from config import get_settings
from logging_config import get_logger
from status_messages import NODE_STATUS_MESSAGES

logger = get_logger("agent_events")

_STOP = object()


class EventSink(Protocol):
    """Where the publisher's worker thread sends events."""

    def send(self, key: str, value: bytes) -> None: ...

    def flush(self, timeout: float) -> None: ...


class KafkaSink:
    """confluent-kafka producer. Created on the worker thread, so connecting
    to the broker never happens on a request path."""

    def __init__(self, bootstrap_servers: str, topic: str) -> None:
        from confluent_kafka import Producer  # imported lazily: optional at runtime

        self._topic = topic
        self._producer = Producer(
            {
                "bootstrap.servers": bootstrap_servers,
                "client.id": "atlas-backend",
                # Bounded in librdkafka too; produce() raises BufferError when full.
                "queue.buffering.max.messages": 10000,
                # Give up on an undeliverable event after 30 s instead of retrying forever.
                "message.timeout.ms": 30000,
                "acks": "1",
            }
        )

    def _on_delivery(self, err, msg) -> None:
        if err is not None:
            logger.warning("agent_event_dropped reason=delivery_failed error=%s", err)

    def send(self, key: str, value: bytes) -> None:
        self._producer.produce(self._topic, key=key, value=value, on_delivery=self._on_delivery)
        self._producer.poll(0)  # serve delivery callbacks

    def flush(self, timeout: float) -> None:
        self._producer.flush(timeout)


class AgentEventPublisher:
    """Bounded, fire-and-forget event publisher. publish() never blocks or raises."""

    def __init__(self, sink_factory: Callable[[], EventSink], maxsize: int = 1000) -> None:
        self._sink_factory = sink_factory
        self._queue: queue.Queue = queue.Queue(maxsize=maxsize)
        self._lock = threading.Lock()
        self._thread: threading.Thread | None = None
        self._sink: EventSink | None = None
        self.published = 0  # handed to the sink
        self.dropped = 0  # queue full, or sink failed

    def publish(self, event: dict[str, Any]) -> bool:
        """Enqueue an event. False if it was dropped. Never raises."""
        try:
            self._ensure_worker()
            self._queue.put_nowait(event)
            return True
        except queue.Full:
            self._count_drop("queue_full")
        except Exception as exc:  # noqa: BLE001 — publishing must never break a request
            self._count_drop(f"publish_failed:{exc!r}")
        return False

    def close(self, timeout: float = 2.0) -> None:
        """Stop the worker after it drains what it can within `timeout`."""
        thread = self._thread
        if thread is None:
            return
        try:
            self._queue.put(_STOP, timeout=timeout)
        except queue.Full:
            pass
        thread.join(timeout)
        if self._sink is not None:
            try:
                self._sink.flush(timeout)
            except Exception as exc:  # noqa: BLE001
                logger.warning("agent_events_flush_failed error=%r", exc)

    def _count_drop(self, reason: str) -> None:
        with self._lock:
            self.dropped += 1
            dropped = self.dropped
        # First drop, then every 100th: a down broker must not flood the log.
        if dropped == 1 or dropped % 100 == 0:
            logger.warning("agent_event_dropped reason=%s total_dropped=%s", reason, dropped)

    def _ensure_worker(self) -> None:
        if self._thread is not None:
            return
        with self._lock:
            if self._thread is None:
                self._thread = threading.Thread(
                    target=self._run, name="agent-events-publisher", daemon=True
                )
                self._thread.start()

    def _run(self) -> None:
        try:
            self._sink = self._sink_factory()
        except Exception as exc:  # noqa: BLE001
            logger.error("agent_events_sink_unavailable error=%r", exc)
            self._sink = None
        while True:
            event = self._queue.get()
            if event is _STOP:
                return
            if self._sink is None:
                self._count_drop("no_sink")
                continue
            try:
                self._sink.send(event["session_id"] or "", json.dumps(event).encode())
                with self._lock:
                    self.published += 1
            except Exception as exc:  # noqa: BLE001 — includes BufferError
                self._count_drop(f"send_failed:{exc!r}")


class NullPublisher:
    """Used when no broker is configured."""

    published = 0
    dropped = 0

    def publish(self, event: dict[str, Any]) -> bool:
        return False

    def close(self, timeout: float = 2.0) -> None:
        return None


_publisher: AgentEventPublisher | NullPublisher | None = None
_publisher_lock = threading.Lock()


def get_publisher() -> AgentEventPublisher | NullPublisher:
    global _publisher
    if _publisher is None:
        with _publisher_lock:
            if _publisher is None:
                settings = get_settings()
                if settings.kafka_bootstrap_servers:
                    _publisher = AgentEventPublisher(
                        lambda: KafkaSink(
                            settings.kafka_bootstrap_servers, settings.agent_events_topic
                        ),
                        maxsize=settings.agent_events_queue_size,
                    )
                    logger.info(
                        "agent_events_enabled bootstrap=%s topic=%s",
                        settings.kafka_bootstrap_servers,
                        settings.agent_events_topic,
                    )
                else:
                    _publisher = NullPublisher()
    return _publisher


def close_publisher(timeout: float = 2.0) -> None:
    if _publisher is not None:
        _publisher.close(timeout)


# --- turning graph stream events into agent-step events --------------------


def _utc_now_iso() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="milliseconds").replace("+00:00", "Z")


def _agent_for_tool(metadata: dict) -> str:
    # e.g. "weather_agent:<task id>|tools:<task id>" -> "weather_agent"
    namespace = metadata.get("langgraph_checkpoint_ns") or metadata.get("checkpoint_ns") or ""
    return namespace.split(":", 1)[0] or "unknown"


def _is_top_level_node(event: dict) -> bool:
    name = event.get("name", "")
    return name in NODE_STATUS_MESSAGES and event.get("metadata", {}).get("langgraph_node") == name


def _tool_output_status(output: Any) -> str:
    # Tools report upstream failures (e.g. weather API down) as "Error: ..."
    # text rather than raising; ToolNode-handled exceptions arrive as a
    # ToolMessage with status="error".
    if getattr(output, "status", None) == "error":
        return "error"
    content = getattr(output, "content", output)
    if isinstance(content, str) and content.startswith("Error:"):
        return "error"
    return "ok"


class AgentStepTracker:
    """Feed it astream_events(v2) events for one run; it publishes one event
    per finished agent step. observe()/close_open() never raise."""

    def __init__(
        self,
        session_id: str,
        publisher: AgentEventPublisher | NullPublisher | None = None,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self._session_id = session_id
        self._publisher = publisher if publisher is not None else get_publisher()
        self._clock = clock
        self._open: dict[str, tuple[str, str | None, float]] = {}  # run_id -> (agent, tool, start)

    def observe(self, event: dict) -> None:
        try:
            self._observe(event)
        except Exception as exc:  # noqa: BLE001
            logger.warning("agent_step_tracking_failed error=%r", exc)

    def close_open(self, status: str) -> None:
        """Publish steps that started but never finished (the run failed, or
        paused on an interrupt), with the given status."""
        try:
            for run_id in list(self._open):
                self._finish(run_id, status)
        except Exception as exc:  # noqa: BLE001
            logger.warning("agent_step_tracking_failed error=%r", exc)

    def _observe(self, event: dict) -> None:
        kind = event.get("event")
        run_id = event.get("run_id")
        if not run_id:
            return
        if kind == "on_tool_start":
            agent = _agent_for_tool(event.get("metadata", {}))
            self._open[run_id] = (agent, event.get("name") or "unknown", self._clock())
        elif kind == "on_chain_start" and _is_top_level_node(event):
            self._open[run_id] = (event["name"], None, self._clock())
        elif kind == "on_tool_end" and run_id in self._open:
            self._finish(run_id, _tool_output_status(event.get("data", {}).get("output")))
        elif kind == "on_tool_error" and run_id in self._open:
            error = event.get("data", {}).get("error")
            self._finish(run_id, "interrupted" if isinstance(error, GraphBubbleUp) else "error")
        elif kind == "on_chain_end" and run_id in self._open:
            self._finish(run_id, "ok")

    def _finish(self, run_id: str, status: str) -> None:
        agent, tool, started = self._open.pop(run_id)
        self._publisher.publish(
            {
                "event_id": str(uuid.uuid4()),
                "session_id": self._session_id,
                "agent": agent,
                "tool": tool,
                "status": status,
                "latency_ms": max(0, round((self._clock() - started) * 1000)),
                "ts": _utc_now_iso(),
            }
        )

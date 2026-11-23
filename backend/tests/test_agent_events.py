"""Agent-step event publishing: never blocks or breaks a request.

Unit tests drive AgentEventPublisher with fake sinks (hung, failing, absent)
and AgentStepTracker with synthetic stream events. End-to-end tests run the
real graph (fake LLM, see test_graph_state.py) and record what is published.

Run from backend/:  python -m pytest
"""
from __future__ import annotations

import sys
import threading
import time
from pathlib import Path

import pytest
from langgraph.errors import GraphInterrupt

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
import agent_events  # noqa: E402
import main  # noqa: E402
from agent_events import AgentEventPublisher, AgentStepTracker, KafkaSink, NullPublisher  # noqa: E402
from schemas import ApproveRequest, ChatRequest  # noqa: E402
from test_graph_state import _chat, _collect, harness  # noqa: E402,F401

EVENT_KEYS = {"event_id", "session_id", "agent", "tool", "status", "latency_ms", "ts"}


def _event(i: int = 0) -> dict:
    return {"event_id": f"e{i}", "session_id": "s", "agent": "a", "tool": "t",
            "status": "ok", "latency_ms": 1, "ts": "2026-01-01T00:00:00.000Z"}


def _wait(predicate, timeout: float = 5.0) -> None:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if predicate():
            return
        time.sleep(0.01)
    raise AssertionError("condition not met in time")


class RecordingSink:
    def __init__(self):
        self.sent: list[tuple[str, bytes]] = []

    def send(self, key, value):
        self.sent.append((key, value))

    def flush(self, timeout):
        pass


class RecordingPublisher:
    def __init__(self):
        self.events: list[dict] = []

    def publish(self, event):
        self.events.append(event)
        return True


# --- publisher ----------------------------------------------------------------


def test_publisher_delivers_json_keyed_by_session():
    sink = RecordingSink()
    publisher = AgentEventPublisher(lambda: sink, maxsize=10)
    assert publisher.publish(_event(1))
    _wait(lambda: len(sink.sent) == 1)
    key, value = sink.sent[0]
    assert key == "s" and b'"event_id": "e1"' in value
    publisher.close(1)


def test_publish_never_blocks_when_the_sink_hangs():
    """A stuck broker connection must not slow requests: once the bounded
    queue is full, publish() drops immediately."""
    release = threading.Event()

    class HungSink(RecordingSink):
        def send(self, key, value):
            release.wait(10)

    publisher = AgentEventPublisher(HungSink, maxsize=5)
    started = time.monotonic()
    accepted = [publisher.publish(_event(i)) for i in range(500)]
    elapsed = time.monotonic() - started
    assert elapsed < 0.5, elapsed
    # The worker holds one event in send(); the queue holds at most 5 more.
    assert 5 <= accepted.count(True) <= 6
    assert publisher.dropped == accepted.count(False)
    release.set()
    publisher.close(1)


def test_sink_errors_are_logged_and_dropped_and_publishing_continues(caplog):
    class FlakySink(RecordingSink):
        def send(self, key, value):
            if b'"e1"' in value:
                raise BufferError("Local: Queue full")
            super().send(key, value)

    sink = FlakySink()
    publisher = AgentEventPublisher(lambda: sink, maxsize=10)
    for i in range(3):
        assert publisher.publish(_event(i))
    _wait(lambda: len(sink.sent) == 2)
    assert publisher.dropped == 1 and publisher.published == 2
    publisher.close(1)


def test_unavailable_sink_drops_events_without_raising():
    def broken_factory():
        raise RuntimeError("cannot create producer")

    publisher = AgentEventPublisher(broken_factory, maxsize=10)
    assert publisher.publish(_event(1)) is True  # enqueued; the request path never sees the failure
    _wait(lambda: publisher.dropped == 1)
    publisher.close(1)


def test_unreachable_broker_never_blocks_or_raises():
    """Real confluent-kafka producer pointed at a closed port."""
    publisher = AgentEventPublisher(lambda: KafkaSink("127.0.0.1:1", "atlas.agent-events"), maxsize=100)
    started = time.monotonic()
    for i in range(50):
        publisher.publish(_event(i))
    assert time.monotonic() - started < 0.5
    started = time.monotonic()
    publisher.close(1.0)
    assert time.monotonic() - started < 3.5


def test_no_broker_configured_means_null_publisher(monkeypatch):
    monkeypatch.setattr(agent_events, "_publisher", None)
    monkeypatch.setenv("KAFKA_BOOTSTRAP_SERVERS", "")
    agent_events.get_settings.cache_clear()
    try:
        publisher = agent_events.get_publisher()
        assert isinstance(publisher, NullPublisher) and publisher.publish(_event()) is False
    finally:
        agent_events.get_settings.cache_clear()
        monkeypatch.setattr(agent_events, "_publisher", None)


# --- tracker --------------------------------------------------------------------


class FakeClock:
    def __init__(self):
        self.now = 100.0

    def __call__(self):
        return self.now


def _tool_ns(agent):
    return {"langgraph_checkpoint_ns": f"{agent}:task-1|tools:task-2", "langgraph_node": "tools"}


def test_tracker_publishes_one_event_per_tool_and_node_step():
    pub, clock = RecordingPublisher(), FakeClock()
    tracker = AgentStepTracker("thread-9", pub, clock)
    tracker.observe({"event": "on_chain_start", "run_id": "n1", "name": "weather_agent",
                     "metadata": {"langgraph_node": "weather_agent"}})
    tracker.observe({"event": "on_tool_start", "run_id": "t1", "name": "current_weather",
                     "metadata": _tool_ns("weather_agent")})
    clock.now += 0.25
    tracker.observe({"event": "on_tool_end", "run_id": "t1", "name": "current_weather",
                     "data": {"output": "{\"temp\": 20}"}})
    clock.now += 0.5
    tracker.observe({"event": "on_chain_end", "run_id": "n1", "name": "weather_agent"})

    tool_event, node_event = pub.events
    assert set(tool_event) == EVENT_KEYS
    assert (tool_event["agent"], tool_event["tool"], tool_event["status"], tool_event["latency_ms"]) == (
        "weather_agent", "current_weather", "ok", 250)
    assert (node_event["agent"], node_event["tool"], node_event["status"], node_event["latency_ms"]) == (
        "weather_agent", None, "ok", 750)
    assert tool_event["session_id"] == "thread-9" and tool_event["ts"].endswith("Z")
    assert tool_event["event_id"] != node_event["event_id"]


@pytest.mark.parametrize(
    "event_kind,data,status",
    [
        ("on_tool_end", {"output": "Error: The weather service timed out."}, "error"),
        ("on_tool_error", {"error": ValueError("bad args")}, "error"),
        ("on_tool_error", {"error": GraphInterrupt(())}, "interrupted"),
    ],
)
def test_tracker_classifies_tool_outcomes(event_kind, data, status):
    pub = RecordingPublisher()
    tracker = AgentStepTracker("s", pub, FakeClock())
    tracker.observe({"event": "on_tool_start", "run_id": "t", "name": "x", "metadata": _tool_ns("news_agent")})
    tracker.observe({"event": event_kind, "run_id": "t", "name": "x", "data": data})
    assert [e["status"] for e in pub.events] == [status]


def test_tracker_ignores_nested_chains_and_closes_open_steps():
    pub = RecordingPublisher()
    tracker = AgentStepTracker("s", pub, FakeClock())
    # ReAct-internal node: not a top-level agent step.
    tracker.observe({"event": "on_chain_start", "run_id": "x", "name": "agent", "metadata": {"langgraph_node": "agent"}})
    tracker.observe({"event": "on_chain_start", "run_id": "n", "name": "aggregator",
                     "metadata": {"langgraph_node": "aggregator"}})
    tracker.close_open("error")
    assert [(e["agent"], e["status"]) for e in pub.events] == [("aggregator", "error")]


def test_tracker_never_raises_even_if_publishing_does():
    class ExplodingPublisher:
        def publish(self, event):
            raise RuntimeError("boom")

    tracker = AgentStepTracker("s", ExplodingPublisher(), FakeClock())
    tracker.observe({"event": "on_tool_start", "run_id": "t", "name": "x", "metadata": {}})
    tracker.observe({"event": "on_tool_end", "run_id": "t", "name": "x", "data": {"output": "ok"}})
    tracker.observe({"bogus": True})
    tracker.close_open("error")


# --- end to end through the real graph ----------------------------------------------


@pytest.fixture
def recorded(monkeypatch):
    publisher = RecordingPublisher()
    monkeypatch.setattr(agent_events, "_publisher", publisher)
    return publisher


async def test_parallel_turn_publishes_every_agent_step(harness, recorded):  # noqa: F811
    final, _ = await _chat(harness, "t-events", "weather and news in Tokyo?", [], ["weather", "news"])
    assert final == "done"
    def order(step):
        return step[0], step[1] or "", step[2]

    steps = sorted(((e["agent"], e["tool"], e["status"]) for e in recorded.events), key=order)
    assert steps == sorted([
        ("supervisor", None, "ok"),
        ("weather_agent", None, "ok"),
        ("weather_agent", "current_weather", "ok"),
        ("news_agent", None, "ok"),
        ("news_agent", "local_news", "ok"),
        ("aggregator", None, "ok"),
    ], key=order)
    assert all(set(e) == EVENT_KEYS and e["session_id"] == "t-events" for e in recorded.events)
    assert len({e["event_id"] for e in recorded.events}) == len(recorded.events)


async def test_itinerary_interrupt_and_resume_are_published(harness, recorded):  # noqa: F811
    final, _ = await _chat(harness, "t-hitl-events", "save Lisbon", [], ["itinerary"])
    assert final == "pending_approval"
    paused = {(e["agent"], e["tool"], e["status"]) for e in recorded.events}
    assert ("itinerary_agent", "propose_itinerary_item", "interrupted") in paused
    assert ("itinerary_agent", None, "interrupted") in paused

    recorded.events.clear()
    events = await _collect(main._stream_approval_resume(ApproveRequest(thread_id="t-hitl-events", decision="approve")))
    assert events[-1][0] == "done"
    resumed = {(e["agent"], e["tool"], e["status"]) for e in recorded.events}
    assert ("itinerary_agent", "propose_itinerary_item", "ok") in resumed
    assert ("aggregator", None, "ok") in resumed


async def test_failing_run_publishes_error_steps(harness, recorded):  # noqa: F811
    # No route scripted: the fake supervisor raises inside the graph.
    request = ChatRequest(message="hi", history=[], conversation_id="t-fail-events")
    events = await _collect(main._stream_agent_response(request))
    assert events[-1][0] == "error"
    assert ("supervisor", None, "error") in {(e["agent"], e["tool"], e["status"]) for e in recorded.events}


async def test_request_succeeds_when_the_publisher_is_broken(harness, monkeypatch):  # noqa: F811
    class ExplodingPublisher:
        def publish(self, event):
            raise RuntimeError("broker exploded")

    monkeypatch.setattr(agent_events, "_publisher", ExplodingPublisher())
    final, payload = await _chat(harness, "t-broken-pub", "weather in Tokyo?", [], ["weather"])
    assert final == "done" and payload["response"]

# Decisions and incidents

Every design decision and every incident for this work, logged as it happened.
Template:

```
## D-NNN: <decision>            ## I-NNN: <incident>
- Context:                      - What happened:
- Decision:                     - Impact:
- Alternatives:                 - Resolution:
- Consequences:                 - Follow-up:
```

---

# Feature: agent event streaming + Java metrics service (`feature/kafka-java-metrics`)

## I-001: Toolchain missing at start
- What happened: `java` and `mvn` were not installed. The Docker CLI (29.6.1) and Compose (v5.3.0) were present, but the daemon was not running (`~/.docker/run/docker.sock` absent).
- Impact: `mvn test`, Testcontainers, and `docker compose up` could not run.
- Resolution: with the user's approval, ran `brew install openjdk@21 maven` (JDK 21.0.13.1, Maven 3.10.2) and launched Docker Desktop (`open -a Docker`; server 29.6.1). `~/.zshrc` was not modified; Maven commands set `JAVA_HOME=$(brew --prefix openjdk@21)/libexec/openjdk.jdk/Contents/Home` explicitly.
- Follow-up: none.

## D-001: Branch from local `main`, park the security work
- Context: the user asked for a new branch `feature/kafka-java-metrics` from `main`, after committing or stashing the work on `security/approval-idempotency-auth`.
- Decision:
  - That branch's code was already committed and pushed (`11b821d`). Its three untracked review artifacts were stashed (`git stash push -u`, stash@{0}).
  - The new branch starts from **local** `main` at `41784b1`.
- Alternatives: `origin/main` (`80eabc0`), which lacks the unpushed `41784b1` fix.
- Consequences:
  - This branch has **no authentication**: `/chat` is open, as on `main`.
  - Merging with the security branch later will touch `backend/main.py` in both; the conflicts are expected to be mechanical.

## D-002: What an "agent step" is, and the event contract
- Context: the spec asks for one event per agent step: `{event_id, session_id, agent, tool, status, latency_ms, ts}`.
- Decision: a step is either
  - a **top-level graph node run** (`supervisor`, `weather_agent`, `news_agent`, `itinerary_agent`, `aggregator`), with `tool: null`; or
  - a **tool call** made by a specialist, where `agent` is the owning node (taken from the LangGraph checkpoint namespace, e.g. `weather_agent:<task>|tools:<task>`).

  Field rules:
  - `session_id` is the conversation/thread id, and is also the Kafka message key (per-session ordering).
  - `event_id` is a uuid4.
  - `ts` is the step's end time in ISO-8601 UTC with ms and a `Z` suffix.
  - `latency_ms` is measured with a monotonic clock, from the step's start event to its end event.
  - `status` is one of:
    - `ok`;
    - `error`: the tool raised, the tool returned an `Error: ...` string (that's how `_call_mcp` reports upstream API failures), or the run failed while the step was open;
    - `interrupted`: the step paused on `interrupt()` for human approval.
- Alternatives: tool calls only, which would mean chit-chat turns emit nothing and node-level latency is invisible.
- Consequences: the Java service computes per-tool metrics from `tool != null` events. Node-step events are consumed and deduplicated but don't appear in `/metrics/tools`.

## D-003: Fire-and-forget publishing: bounded queue plus one worker thread
- Context: publishing must never block or break a user request.
- Decision:
  - The request path does `queue.put_nowait()` into a bounded `queue.Queue` (`AGENT_EVENTS_QUEUE_SIZE`, default 1000). A single daemon thread drains it into a confluent-kafka producer.
  - Failures are logged and the event dropped:
    - queue full;
    - producer creation failed (it's created on the worker thread, so connecting never happens on a request);
    - `produce()` raised `BufferError` (librdkafka's own queue is also bounded);
    - delivery failed after `message.timeout.ms=30s`.
  - Drop logs are throttled (the 1st and every 100th) so a down broker can't flood the log.
  - `AgentStepTracker.observe()` catches everything.
  - An empty `KAFKA_BOOTSTRAP_SERVERS` gives a `NullPublisher`, so local runs and tests need no broker.
- Alternatives:
  - calling `producer.produce()` directly on the event loop: simpler, but librdkafka calls on the request thread can block during metadata refresh, and it adds no explicit bound;
  - `aiokafka`: async, but awaiting a send couples request latency to the broker.
- Consequences:
  - Delivery is at-most-once from the backend's side. Events are lost when the queue is full, the broker is down longer than 30 s, or the process exits (shutdown flushes for at most 2 s).
  - The metrics are best-effort telemetry, not an audit trail.

## D-004: `confluent-kafka==2.12.1` as the Python client
- Context: needs a maintained Kafka client with wheels for macOS arm64 and linux aarch64 (Docker Desktop on Apple Silicon).
- Decision: confluent-kafka 2.12.1. Its bundled librdkafka wheel installs on `python:3.11-slim` with no compiler; I verified a `manylinux_2_28_aarch64` wheel exists.
- Alternatives: kafka-python (pure Python, maintenance has been intermittent); aiokafka (see D-003).
- Consequences: a native dependency of about 4 MB.

## D-005: Java service stack and versions
- Context: Java 21, Spring Boot 3, Maven, spring-kafka.
- Decision:
  - Spring Boot **3.5.15** (the newest 3.5.x is 3.5.16, published within the last week; I took the previous patch). This brings spring-kafka 3.3.16, kafka-clients 3.9.2, and Testcontainers 1.21.4, the release that works with Docker Engine 29's minimum API version.
  - Redpanda image `v26.2.6` (2026-10-23), used both in compose and in the integration test, so tests run against the production broker.
- Alternatives: Spring Boot 4.0, which the spec rules out ("Spring Boot 3"); spring-kafka-test `EmbeddedKafka`, which needs no Docker but isn't the broker we deploy.
- Consequences: the integration test needs Docker, both locally and in CI (GitHub's ubuntu runners have it).

## D-006: Layering and a swappable store
- Decision:
  - `web` (controllers) → `service` (`MetricsService`: ingest, query, counters, scheduled eviction) → `store` (`ToolMetricsStore` interface, `InMemoryToolMetricsStore` behind it). The Kafka listener (`event`) also only talks to the service.
  - Controllers never see the store, so swapping in a Redis or TSDB implementation touches only the `store` package.
- Consequences: the listener and the REST API can be tested separately (`@WebMvcTest` mocks the service).

## D-007: Lock-free sliding window: a ring of LongAdder time slices
- Context: per-tool count, error rate, and p50/p95 over a sliding 5-minute window, updated by 3 consumer threads at once.
- Decision:
  - Each tool gets a ring of 30 slices of 10 s (`AtomicReferenceArray`). A slice holds `LongAdder`s for count, errors, and a latency histogram.
  - Writers only increment adders, so they never contend on a lock.
  - Rolling the window is a compare-and-set that replaces a stale slice.
  - A reader sums the slices inside the window.
  - Tools live in a `ConcurrentHashMap` (`computeIfAbsent`).
  - Events are bucketed by their own `ts` (event time). A future `ts` is clamped to now; anything older than the window is ignored and counted as `out_of_window`.
- Alternatives: storing every latency sample (exact percentiles, but memory grows with traffic); a global lock (simple, but serializes the consumer threads).
- Consequences:
  - The window advances in 10 s steps, so an event stays visible for 5 min to 5 min 10 s.
  - Memory is ~150 counters per slice per tool, independent of traffic.

## D-008: Percentiles from a fixed histogram, not exact samples
- Decision:
  - The bucket bounds are 0–10 ms exactly, then each bound ~10 % above the previous, up to 10 min, plus an overflow bucket.
  - p50/p95 use nearest-rank over the bucket counts and report the bucket's upper bound.
- Alternatives: HdrHistogram (more precise, but an extra dependency and harder to make lock-free across slices); exact samples (see D-007).
- Consequences: a reported percentile is **never below the true value and at most ~10 % above it**. The tests assert that bound rather than exact values.

## D-009: Idempotency by `event_id`, with a TTL longer than the window
- Context: spring-kafka commits offsets after the listener returns, so delivery is at-least-once and a rebalance or restart can redeliver.
- Decision:
  - `ConcurrentHashMap.putIfAbsent(event_id)` before aggregating, so of any number of concurrent deliveries exactly one counts.
  - Entries are evicted after `dedup-ttl` (10 min, enforced to be longer than the window) by a `@Scheduled` task every 30 s.
  - A redelivery arriving after its id was evicted carries a `ts` older than the window, so it's still not counted.
- Alternatives: keeping ids forever (unbounded memory); offset-based dedup (fails when the producer resends the same event).
- Consequences: dedup state is in memory, so a metrics-service restart clears both the windows and the seen ids; nothing is double-counted inside a single process lifetime. Node steps (`tool: null`) are deduped too, but not aggregated.

## D-010: Topic with 3 partitions, created explicitly; no auto-create
- Context: `concurrency=3` only parallelizes if the topic has ≥3 partitions. If the Python producer auto-created the topic first, it would get 1 partition.
- Decision:
  - Redpanda runs with `auto_create_topics_enabled=false`.
  - A one-shot `redpanda-init` compose service creates `atlas.agent-events` with 3 partitions.
  - The Java service also declares a `NewTopic` (3 partitions; KafkaAdmin creates it if missing, as in the integration test).
  - The backend does **not** depend on the broker: before the topic exists, its sends fail, are logged, and are dropped (D-003).
- Consequences: per-session ordering holds within a partition (keyed by `session_id`). Ordering across sessions isn't needed.

## D-011: Bad records are skipped, not retried
- Decision: the listener reads values as strings and parses JSON itself. An unparseable or invalid record (missing `event_id`/`ts`/`status`/`latency_ms`) is logged with partition and offset, counted as `invalid` in `/health`, and skipped.
- Alternatives: `ErrorHandlingDeserializer` with a dead-letter topic: more robust, but more moving parts than a metrics feed needs.
- Consequences: a poison message can't stall a partition. Invalid events are lost (visible only in the count and the log).

## D-012: `/health` semantics
- Decision:
  - 200 `UP` when the listener container is running, 503 `DOWN` otherwise.
  - The body includes the listener thread count, assigned partitions, and lifetime ingest counters.
  - It doesn't probe the broker: consumers reconnect on their own, and a broker blip shouldn't get the service restarted by its health check.

## I-002: Redpanda crash-looped on first `docker compose up`
- What happened: `docker compose up --build --wait` failed with `dependency failed to start: container inmarket-ai-builder-redpanda-1 is unhealthy`. The redpanda log, repeated on every restart: `ERROR main - cli_parser.cc:45 - Argument parse error: unrecognised option '--set=redpanda.auto_create_topics_enabled=false'`.
- Impact: the broker never started, so `redpanda-init`, `metrics-java` and `frontend` were never started. The backend did start and served without the broker (D-003 working as intended).
- Resolution: `auto_create_topics_enabled` is a *cluster* property, not a `redpanda start` flag. I removed the flag. `redpanda-init` now runs `rpk cluster config set auto_create_topics_enabled false`, creates the topic, and tops it up to 3 partitions if a producer auto-created it first in the brief window before init ran.
- Follow-up: D-010 is updated by this: auto-create is disabled at runtime by init, not at broker start. Lesson: this compose file isn't exercised by any test; CI only validates it with `docker compose config`, which can't catch a bad runtime flag.

## I-003: `redpanda-init` exited 1 on the second attempt
- What happened: `service "redpanda-init" didn't complete successfully: exit 1`. Log: `unable to query config schema: Get "http://127.0.0.1:9644/v1/cluster_config/schema": dial tcp 127.0.0.1:9644: connect: connection refused`.
- Impact: `metrics-java` (which waits for init) didn't start. The rest of the stack was healthy.
- Resolution: `rpk cluster config` uses the Admin API on port 9644, which `-X brokers=` doesn't cover. Added `-X admin.hosts=redpanda:9644` to that one command.
- Follow-up: none.

## I-004: Producer warning at the end of the Kafka integration test
- What happened: the last line of the `KafkaIntegrationTest` output is `WARN ... [Producer clientId=atlas-metrics-producer-1] Connection to node 0 (localhost/127.0.0.1:50106) could not be established`.
- Impact: none. The test had passed. The Testcontainers broker is stopped while the Spring context's `KafkaTemplate` producer is still closing.
- Resolution: none needed. Recorded so the warning isn't mistaken for a failure.
- Follow-up: Testcontainers created `~/.testcontainers.properties` (Docker socket strategy) on its first run. That file is outside the repository.

## D-013: End-to-end verification run (local, Docker Desktop)
- `docker compose up -d --build --wait`: all services healthy; `redpanda-init` exited 0. The topic has 3 partitions and `auto_create_topics_enabled` is `false`.
- 4 real `/chat` requests through nginx (Groq + OpenWeatherMap + NewsAPI) produced 18 events: 10 / 4 / 4 across the partitions, 5 tool steps and 13 node steps. `/health` shows `recorded=5, non_tool_steps=13, duplicates=0, invalid=0`, and `/metrics/tools` lists `current_weather` (2), `local_news` (2), `weather_forecast` (1).

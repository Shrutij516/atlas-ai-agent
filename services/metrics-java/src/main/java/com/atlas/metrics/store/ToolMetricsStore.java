package com.atlas.metrics.store;

import com.atlas.metrics.event.AgentEvent;
import java.util.Map;
import java.util.Optional;

/**
 * Where agent-step events are aggregated. The REST layer only sees this interface, so
 * the in-memory implementation can be swapped (e.g. Redis, a TSDB) without touching
 * controllers or the Kafka listener.
 *
 * <p>Implementations must be thread-safe: the Kafka listener calls {@link #record}
 * from several consumer threads at once.
 */
public interface ToolMetricsStore {

    enum RecordResult { RECORDED, DUPLICATE, OUT_OF_WINDOW, NOT_A_TOOL_STEP }

    /** Record one event, at most once per {@code event_id}. */
    RecordResult record(AgentEvent event);

    /** Every tool with at least one event in the current window. */
    Map<String, WindowSnapshot> snapshotAll();

    /** One tool's window, or empty if it has no events in the window. */
    Optional<WindowSnapshot> snapshot(String tool);

    /** Forget de-duplication state older than the configured TTL. */
    void evictExpired();
}

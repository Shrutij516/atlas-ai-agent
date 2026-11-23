package com.atlas.metrics.event;

import com.fasterxml.jackson.annotation.JsonIgnoreProperties;
import java.time.Instant;

/**
 * One agent step published by the Atlas backend to {@code atlas.agent-events}.
 * JSON uses snake_case (global Jackson naming strategy, see application.yml).
 *
 * @param tool null for a graph-node step (supervisor, aggregator, ...); set for a tool call.
 * @param status "ok", "error", or "interrupted" (paused for human approval).
 */
@JsonIgnoreProperties(ignoreUnknown = true)
public record AgentEvent(
        String eventId,
        String sessionId,
        String agent,
        String tool,
        String status,
        Long latencyMs,
        Instant ts) {

    public boolean isError() {
        return "error".equals(status);
    }

    public boolean isToolStep() {
        return tool != null && !tool.isBlank();
    }

    /** Minimal contract the aggregator relies on. */
    public boolean isValid() {
        return eventId != null && !eventId.isBlank()
                && ts != null
                && status != null
                && latencyMs != null && latencyMs >= 0;
    }
}

package com.atlas.metrics.store;

import com.atlas.metrics.config.MetricsProperties;
import com.atlas.metrics.event.AgentEvent;
import java.time.Clock;
import java.time.Duration;
import java.time.Instant;
import java.util.Map;
import java.util.Optional;
import java.util.TreeMap;
import java.util.concurrent.ConcurrentHashMap;
import org.springframework.stereotype.Repository;

/**
 * Single-process, in-memory store. Thread-safe without locks:
 * <ul>
 *   <li>de-duplication: {@code ConcurrentHashMap.putIfAbsent} on event_id, so of any
 *       number of concurrent deliveries of one event exactly one is recorded;</li>
 *   <li>per-tool state: {@code ConcurrentHashMap.computeIfAbsent} creates each tool's
 *       {@link SlidingWindowStats} once; updates inside it are LongAdder increments.</li>
 * </ul>
 * State is lost on restart (the window refills within 5 minutes of traffic).
 */
@Repository
public class InMemoryToolMetricsStore implements ToolMetricsStore {

    private final Clock clock;
    private final Duration window;
    private final Duration slice;
    private final Duration dedupTtl;
    private final ConcurrentHashMap<String, SlidingWindowStats> byTool = new ConcurrentHashMap<>();
    private final ConcurrentHashMap<String, Instant> seenEventIds = new ConcurrentHashMap<>();

    public InMemoryToolMetricsStore(MetricsProperties properties, Clock clock) {
        this.clock = clock;
        this.window = properties.window();
        this.slice = properties.slice();
        this.dedupTtl = properties.dedupTtl();
    }

    @Override
    public RecordResult record(AgentEvent event) {
        Instant now = clock.instant();
        if (seenEventIds.putIfAbsent(event.eventId(), now) != null) {
            return RecordResult.DUPLICATE;
        }
        if (!event.isToolStep()) {
            return RecordResult.NOT_A_TOOL_STEP;
        }
        SlidingWindowStats stats = byTool.computeIfAbsent(event.tool(), t -> new SlidingWindowStats(window, slice));
        return stats.record(event.ts(), event.latencyMs(), event.isError(), now)
                ? RecordResult.RECORDED
                : RecordResult.OUT_OF_WINDOW;
    }

    @Override
    public Map<String, WindowSnapshot> snapshotAll() {
        Instant now = clock.instant();
        Map<String, WindowSnapshot> result = new TreeMap<>();
        byTool.forEach((tool, stats) -> {
            WindowSnapshot snapshot = stats.snapshot(now);
            if (snapshot.count() > 0) {
                result.put(tool, snapshot);
            }
        });
        return result;
    }

    @Override
    public Optional<WindowSnapshot> snapshot(String tool) {
        SlidingWindowStats stats = byTool.get(tool);
        if (stats == null) {
            return Optional.empty();
        }
        WindowSnapshot snapshot = stats.snapshot(clock.instant());
        return snapshot.count() > 0 ? Optional.of(snapshot) : Optional.empty();
    }

    @Override
    public void evictExpired() {
        Instant cutoff = clock.instant().minus(dedupTtl);
        seenEventIds.entrySet().removeIf(entry -> entry.getValue().isBefore(cutoff));
    }

    int trackedEventIds() {
        return seenEventIds.size();
    }
}

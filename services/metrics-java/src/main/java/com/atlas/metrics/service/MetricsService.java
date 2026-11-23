package com.atlas.metrics.service;

import com.atlas.metrics.config.MetricsProperties;
import com.atlas.metrics.event.AgentEvent;
import com.atlas.metrics.store.ToolMetricsStore;
import com.atlas.metrics.store.ToolMetricsStore.RecordResult;
import com.atlas.metrics.store.WindowSnapshot;
import java.util.EnumMap;
import java.util.List;
import java.util.Map;
import java.util.Optional;
import java.util.concurrent.atomic.LongAdder;
import org.springframework.scheduling.annotation.Scheduled;
import org.springframework.stereotype.Service;

/** Ingestion and query logic between the Kafka listener / REST layer and the store. */
@Service
public class MetricsService {

    private final ToolMetricsStore store;
    private final long windowSeconds;
    private final Map<RecordResult, LongAdder> results = new EnumMap<>(RecordResult.class);
    private final LongAdder invalid = new LongAdder();

    public MetricsService(ToolMetricsStore store, MetricsProperties properties) {
        this.store = store;
        this.windowSeconds = properties.window().toSeconds();
        for (RecordResult result : RecordResult.values()) {
            results.put(result, new LongAdder()); // populated once; read-only map afterwards
        }
    }

    public RecordResult ingest(AgentEvent event) {
        RecordResult result = store.record(event);
        results.get(result).increment();
        return result;
    }

    public void recordInvalid() {
        invalid.increment();
    }

    public List<ToolMetrics> allTools() {
        return store.snapshotAll().entrySet().stream()
                .map(entry -> toApi(entry.getKey(), entry.getValue()))
                .toList();
    }

    public Optional<ToolMetrics> tool(String tool) {
        return store.snapshot(tool).map(snapshot -> toApi(tool, snapshot));
    }

    public long windowSeconds() {
        return windowSeconds;
    }

    public IngestStats ingestStats() {
        return new IngestStats(
                results.get(RecordResult.RECORDED).sum(),
                results.get(RecordResult.DUPLICATE).sum(),
                results.get(RecordResult.NOT_A_TOOL_STEP).sum(),
                results.get(RecordResult.OUT_OF_WINDOW).sum(),
                invalid.sum());
    }

    @Scheduled(fixedDelayString = "${atlas.metrics.evict-interval:30s}")
    public void evictExpiredDedupState() {
        store.evictExpired();
    }

    private ToolMetrics toApi(String tool, WindowSnapshot snapshot) {
        return new ToolMetrics(
                tool,
                snapshot.count(),
                snapshot.errors(),
                Math.round(snapshot.errorRate() * 10_000) / 10_000.0,
                snapshot.p50Ms(),
                snapshot.p95Ms(),
                windowSeconds);
    }
}

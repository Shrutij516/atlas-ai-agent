package com.atlas.metrics.store;

import static org.assertj.core.api.Assertions.assertThat;

import com.atlas.metrics.MutableClock;
import com.atlas.metrics.config.MetricsProperties;
import com.atlas.metrics.event.AgentEvent;
import com.atlas.metrics.store.ToolMetricsStore.RecordResult;
import java.time.Duration;
import java.time.Instant;
import java.util.ArrayList;
import java.util.List;
import java.util.Map;
import java.util.concurrent.Callable;
import java.util.concurrent.CountDownLatch;
import java.util.concurrent.ExecutorService;
import java.util.concurrent.Executors;
import java.util.concurrent.Future;
import java.util.concurrent.atomic.AtomicInteger;
import org.junit.jupiter.api.AfterEach;
import org.junit.jupiter.api.BeforeEach;
import org.junit.jupiter.api.Test;

class InMemoryToolMetricsStoreTest {

    private static final Instant T0 = Instant.parse("2026-11-23T12:00:00Z");
    private static final MetricsProperties PROPS = new MetricsProperties(
            "t", 3, 3, Duration.ofMinutes(5), Duration.ofSeconds(10), Duration.ofMinutes(10));

    private MutableClock clock;
    private InMemoryToolMetricsStore store;
    private ExecutorService pool;

    @BeforeEach
    void setUp() {
        clock = new MutableClock(T0);
        store = new InMemoryToolMetricsStore(PROPS, clock);
        pool = Executors.newFixedThreadPool(8);
    }

    @AfterEach
    void tearDown() {
        pool.shutdownNow();
    }

    private static AgentEvent event(String id, String tool, String status, long latencyMs, Instant ts) {
        return new AgentEvent(id, "session", "weather_agent", tool, status, latencyMs, ts);
    }

    @Test
    void aggregatesPerTool() {
        store.record(event("1", "current_weather", "ok", 100, T0));
        store.record(event("2", "current_weather", "error", 300, T0));
        store.record(event("3", "local_news", "ok", 50, T0));

        Map<String, WindowSnapshot> all = store.snapshotAll();
        assertThat(all).containsOnlyKeys("current_weather", "local_news");
        assertThat(all.get("current_weather").count()).isEqualTo(2);
        assertThat(all.get("current_weather").errorRate()).isEqualTo(0.5);
        assertThat(store.snapshot("local_news")).get().extracting(WindowSnapshot::count).isEqualTo(1L);
        assertThat(store.snapshot("unknown_tool")).isEmpty();
    }

    @Test
    void duplicateEventIdsAreCountedOnce() {
        assertThat(store.record(event("dup", "current_weather", "ok", 10, T0))).isEqualTo(RecordResult.RECORDED);
        assertThat(store.record(event("dup", "current_weather", "error", 10, T0))).isEqualTo(RecordResult.DUPLICATE);
        WindowSnapshot s = store.snapshot("current_weather").orElseThrow();
        assertThat(s.count()).isEqualTo(1);
        assertThat(s.errors()).isZero();
    }

    @Test
    void nodeStepsAreDeduplicatedButNotToolMetrics() {
        assertThat(store.record(event("n1", null, "ok", 10, T0))).isEqualTo(RecordResult.NOT_A_TOOL_STEP);
        assertThat(store.record(event("n1", null, "ok", 10, T0))).isEqualTo(RecordResult.DUPLICATE);
        assertThat(store.snapshotAll()).isEmpty();
    }

    @Test
    void toolsWithNoEventsInTheWindowDisappear() {
        store.record(event("1", "local_news", "ok", 10, T0));
        clock.advance(Duration.ofMinutes(6));
        assertThat(store.snapshotAll()).isEmpty();
        assertThat(store.snapshot("local_news")).isEmpty();
    }

    @Test
    void dedupStateExpiresOnlyAfterItsTtl() {
        store.record(event("1", "local_news", "ok", 10, T0));
        clock.advance(Duration.ofMinutes(9));
        store.evictExpired();
        assertThat(store.trackedEventIds()).isEqualTo(1);
        clock.advance(Duration.ofMinutes(2));
        store.evictExpired();
        assertThat(store.trackedEventIds()).isZero();
        // A redelivery this late carries an out-of-window timestamp: still not counted.
        assertThat(store.record(event("1", "local_news", "ok", 10, T0))).isEqualTo(RecordResult.OUT_OF_WINDOW);
    }

    @Test
    void concurrentUpdatesAcrossToolsAreExact() throws Exception {
        String[] tools = {"current_weather", "weather_forecast", "local_news", "news_headlines"};
        int threads = 8;
        int perThread = 20_000;
        AtomicInteger ids = new AtomicInteger();
        List<Callable<Void>> work = new ArrayList<>();
        CountDownLatch start = new CountDownLatch(1);
        for (int t = 0; t < threads; t++) {
            work.add(() -> {
                start.await();
                for (int i = 0; i < perThread; i++) {
                    int id = ids.incrementAndGet();
                    store.record(event("e" + id, tools[id % tools.length], id % 5 == 0 ? "error" : "ok", id % 1000, T0));
                }
                return null;
            });
        }
        List<Future<Void>> futures = work.stream().map(pool::submit).toList();
        start.countDown();
        for (Future<Void> f : futures) {
            f.get();
        }

        Map<String, WindowSnapshot> all = store.snapshotAll();
        long total = all.values().stream().mapToLong(WindowSnapshot::count).sum();
        long errors = all.values().stream().mapToLong(WindowSnapshot::errors).sum();
        assertThat(total).isEqualTo((long) threads * perThread);
        assertThat(errors).isEqualTo((long) threads * perThread / 5);
        for (String tool : tools) {
            assertThat(all.get(tool).count()).isEqualTo((long) threads * perThread / tools.length);
        }
    }

    @Test
    void concurrentRedeliveriesOfTheSameEventsCountEachOnce() throws Exception {
        int distinct = 5_000;
        int threads = 8;
        CountDownLatch start = new CountDownLatch(1);
        AtomicInteger recorded = new AtomicInteger();
        List<Future<?>> futures = new ArrayList<>();
        for (int t = 0; t < threads; t++) {
            futures.add(pool.submit(() -> {
                start.await();
                for (int i = 0; i < distinct; i++) { // every thread delivers every event
                    if (store.record(event("e" + i, "local_news", "ok", 20, T0)) == RecordResult.RECORDED) {
                        recorded.incrementAndGet();
                    }
                }
                return null;
            }));
        }
        start.countDown();
        for (Future<?> f : futures) {
            f.get();
        }
        assertThat(recorded.get()).isEqualTo(distinct);
        assertThat(store.snapshot("local_news").orElseThrow().count()).isEqualTo(distinct);
    }
}

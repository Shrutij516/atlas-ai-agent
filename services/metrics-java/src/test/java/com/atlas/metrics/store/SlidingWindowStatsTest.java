package com.atlas.metrics.store;

import static org.assertj.core.api.Assertions.assertThat;

import java.time.Duration;
import java.time.Instant;
import java.util.ArrayList;
import java.util.List;
import java.util.concurrent.CountDownLatch;
import java.util.concurrent.ExecutorService;
import java.util.concurrent.Executors;
import java.util.concurrent.Future;
import java.util.concurrent.ThreadLocalRandom;
import org.junit.jupiter.api.Test;

class SlidingWindowStatsTest {

    private static final Duration WINDOW = Duration.ofMinutes(5);
    private static final Duration SLICE = Duration.ofSeconds(10);
    private static final Instant T0 = Instant.parse("2026-11-23T12:00:00Z");

    @Test
    void countsErrorRateAndPercentiles() {
        SlidingWindowStats stats = new SlidingWindowStats(WINDOW, SLICE);
        for (int ms = 1; ms <= 100; ms++) {
            stats.record(T0, ms, ms % 10 == 0, T0); // every 10th is an error
        }
        WindowSnapshot s = stats.snapshot(T0);
        assertThat(s.count()).isEqualTo(100);
        assertThat(s.errors()).isEqualTo(10);
        assertThat(s.errorRate()).isEqualTo(0.10);
        // True p50 = 50, p95 = 95; histogram estimates are within +10%.
        assertThat(s.p50Ms()).isBetween(50L, 55L);
        assertThat(s.p95Ms()).isBetween(95L, 105L);
    }

    @Test
    void eventsLeaveTheWindowAfterFiveMinutes() {
        SlidingWindowStats stats = new SlidingWindowStats(WINDOW, SLICE);
        stats.record(T0, 100, true, T0);
        stats.record(T0.plusSeconds(120), 200, false, T0.plusSeconds(120));

        assertThat(stats.snapshot(T0.plusSeconds(299)).count()).isEqualTo(2);
        WindowSnapshot later = stats.snapshot(T0.plusSeconds(301));
        assertThat(later.count()).isEqualTo(1);
        assertThat(later.errors()).isZero();
        assertThat(later.p50Ms()).isBetween(200L, 220L);
        assertThat(stats.snapshot(T0.plusSeconds(430)).count()).isZero();
    }

    @Test
    void slotsAreReusedAsTheWindowSlides() {
        SlidingWindowStats stats = new SlidingWindowStats(WINDOW, SLICE);
        // Ten minutes of one event per second: the ring wraps twice.
        for (int s = 0; s < 600; s++) {
            Instant t = T0.plusSeconds(s);
            stats.record(t, 5, false, t);
        }
        // Window [T0+300s .. T0+599s] at 10 s granularity: 30 slices x 10 events.
        assertThat(stats.snapshot(T0.plusSeconds(599)).count()).isEqualTo(300);
    }

    @Test
    void oldEventsAreIgnoredAndFutureEventsCountAsNow() {
        SlidingWindowStats stats = new SlidingWindowStats(WINDOW, SLICE);
        Instant now = T0.plusSeconds(1_000);
        assertThat(stats.record(now.minusSeconds(301), 10, false, now)).isFalse();
        assertThat(stats.record(now.plusSeconds(3_600), 10, false, now)).isTrue();
        assertThat(stats.snapshot(now).count()).isEqualTo(1);
    }

    @Test
    void lateEventForAReusedSlotIsDroppedNotMisfiled() {
        SlidingWindowStats stats = new SlidingWindowStats(WINDOW, SLICE);
        Instant now = T0.plusSeconds(300);
        stats.record(now, 10, false, now); // occupies the slot T0's slice used to use
        assertThat(stats.record(T0, 10, false, T0)).isFalse();
        assertThat(stats.snapshot(now).count()).isEqualTo(1);
    }

    @Test
    void concurrentWritersAcrossSliceBoundariesLoseNothing() throws Exception {
        SlidingWindowStats stats = new SlidingWindowStats(WINDOW, SLICE);
        int threads = 8;
        int perThread = 50_000;
        ExecutorService pool = Executors.newFixedThreadPool(threads);
        CountDownLatch start = new CountDownLatch(1);
        List<Future<?>> futures = new ArrayList<>();
        for (int t = 0; t < threads; t++) {
            futures.add(pool.submit(() -> {
                start.await();
                ThreadLocalRandom random = ThreadLocalRandom.current();
                for (int i = 0; i < perThread; i++) {
                    // Spread over 4 minutes so threads keep racing to roll fresh slices.
                    Instant ts = T0.plusMillis(random.nextLong(240_000));
                    stats.record(ts, i % 100, i % 4 == 0, T0.plusSeconds(240));
                }
                return null;
            }));
        }
        start.countDown();
        for (Future<?> f : futures) {
            f.get();
        }
        pool.shutdown();

        WindowSnapshot s = stats.snapshot(T0.plusSeconds(240));
        assertThat(s.count()).isEqualTo((long) threads * perThread);
        assertThat(s.errors()).isEqualTo((long) threads * perThread / 4);
    }
}

package com.atlas.metrics.store;

import java.time.Duration;
import java.time.Instant;
import java.util.concurrent.atomic.AtomicReferenceArray;
import java.util.concurrent.atomic.LongAdder;

/**
 * Lock-free sliding-window statistics for one tool.
 *
 * <p>The window is a ring of time slices (default 30 x 10 s = 5 min). Each slice holds
 * LongAdder counters: count, errors, and a latency histogram. Writers on different
 * threads only ever increment adders, so they never block each other. Moving the
 * window forward is a compare-and-set that swaps a stale slice for a fresh one. A
 * reader sums the slices still inside the window, so a snapshot can include writes
 * that land while it is reading; it is never torn in a way that loses them.
 *
 * <p>Events are placed by their own timestamp (event time). Timestamps in the future
 * (clock skew) are treated as "now"; events older than the window are ignored.
 */
public final class SlidingWindowStats {

    private final long sliceMillis;
    private final int slices;
    private final AtomicReferenceArray<Slice> ring;

    public SlidingWindowStats(Duration window, Duration slice) {
        this.sliceMillis = slice.toMillis();
        this.slices = (int) (window.toMillis() / sliceMillis);
        this.ring = new AtomicReferenceArray<>(slices);
    }

    /** @return false if the event is older than the window and was ignored. */
    public boolean record(Instant ts, long latencyMs, boolean error, Instant now) {
        long nowEpoch = epochOf(now);
        long epoch = Math.min(epochOf(ts), nowEpoch);
        if (nowEpoch - epoch >= slices) {
            return false;
        }
        int index = (int) Math.floorMod(epoch, (long) slices);
        while (true) {
            Slice current = ring.get(index);
            if (current != null && current.epoch == epoch) {
                current.add(latencyMs, error);
                return true;
            }
            if (current != null && current.epoch > epoch) {
                return false; // slot already reused by a newer slice: this event is too old
            }
            Slice fresh = new Slice(epoch);
            if (ring.compareAndSet(index, current, fresh)) {
                fresh.add(latencyMs, error);
                return true;
            }
            // Another thread rolled the slot first; retry against its slice.
        }
    }

    public WindowSnapshot snapshot(Instant now) {
        long nowEpoch = epochOf(now);
        long count = 0;
        long errors = 0;
        long[] buckets = new long[LatencyBuckets.count()];
        for (int i = 0; i < slices; i++) {
            Slice slice = ring.get(i);
            if (slice == null || slice.epoch > nowEpoch || nowEpoch - slice.epoch >= slices) {
                continue;
            }
            count += slice.count.sum();
            errors += slice.errors.sum();
            for (int b = 0; b < buckets.length; b++) {
                buckets[b] += slice.latency[b].sum();
            }
        }
        if (count == 0) {
            return WindowSnapshot.EMPTY;
        }
        // Percentiles over the histogram total, which is consistent with the buckets
        // even if `count` was read a moment earlier than them.
        long histogramTotal = 0;
        for (long c : buckets) {
            histogramTotal += c;
        }
        return new WindowSnapshot(
                count,
                errors,
                LatencyBuckets.percentile(buckets, histogramTotal, 0.50),
                LatencyBuckets.percentile(buckets, histogramTotal, 0.95));
    }

    private long epochOf(Instant instant) {
        return Math.floorDiv(instant.toEpochMilli(), sliceMillis);
    }

    private static final class Slice {
        final long epoch;
        final LongAdder count = new LongAdder();
        final LongAdder errors = new LongAdder();
        final LongAdder[] latency = new LongAdder[LatencyBuckets.count()];

        Slice(long epoch) {
            this.epoch = epoch;
            for (int i = 0; i < latency.length; i++) {
                latency[i] = new LongAdder();
            }
        }

        void add(long latencyMs, boolean error) {
            latency[LatencyBuckets.indexOf(latencyMs)].increment();
            if (error) {
                errors.increment();
            }
            count.increment();
        }
    }
}

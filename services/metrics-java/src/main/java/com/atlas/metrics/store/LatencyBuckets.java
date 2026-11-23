package com.atlas.metrics.store;

import java.util.ArrayList;
import java.util.Arrays;
import java.util.List;

/**
 * Fixed latency histogram boundaries: every integer from 1 to 10 ms, then each bound
 * ~10% above the previous, up to 10 minutes; plus an overflow bucket.
 *
 * <p>A latency is counted in the first bucket whose upper bound is &gt;= it, and a
 * percentile is reported as that bucket's upper bound. So an estimate is never below
 * the true value and at most ~10% above it, with memory independent of traffic
 * (~150 counters per slice).
 */
final class LatencyBuckets {

    static final long[] UPPER_BOUNDS_MS = build();

    private LatencyBuckets() {
    }

    private static long[] build() {
        List<Long> bounds = new ArrayList<>();
        for (long ms = 0; ms <= 10; ms++) {
            bounds.add(ms);
        }
        double next = 10;
        while (bounds.get(bounds.size() - 1) < 600_000) {
            next *= 1.1;
            long bound = (long) Math.ceil(next);
            if (bound > bounds.get(bounds.size() - 1)) {
                bounds.add(bound);
            }
        }
        bounds.add(Long.MAX_VALUE); // overflow
        return bounds.stream().mapToLong(Long::longValue).toArray();
    }

    static int count() {
        return UPPER_BOUNDS_MS.length;
    }

    static int indexOf(long latencyMs) {
        int i = Arrays.binarySearch(UPPER_BOUNDS_MS, Math.max(0, latencyMs));
        return i >= 0 ? i : -i - 1;
    }

    /** Nearest-rank percentile over merged bucket counts; 0 if empty. */
    static long percentile(long[] counts, long total, double p) {
        if (total == 0) {
            return 0;
        }
        long rank = Math.max(1, (long) Math.ceil(p * total));
        long seen = 0;
        for (int i = 0; i < counts.length; i++) {
            seen += counts[i];
            if (seen >= rank) {
                return UPPER_BOUNDS_MS[i] == Long.MAX_VALUE ? UPPER_BOUNDS_MS[i - 1] : UPPER_BOUNDS_MS[i];
            }
        }
        return UPPER_BOUNDS_MS[counts.length - 2];
    }
}

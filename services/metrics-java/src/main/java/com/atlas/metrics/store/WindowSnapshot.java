package com.atlas.metrics.store;

/**
 * A tool's statistics over the sliding window at one moment.
 *
 * @param p50Ms 0 when count is 0. Percentiles are histogram estimates: never below the
 *              true value and at most ~10% above it (see {@link LatencyBuckets}).
 */
public record WindowSnapshot(long count, long errors, long p50Ms, long p95Ms) {

    public static final WindowSnapshot EMPTY = new WindowSnapshot(0, 0, 0, 0);

    public double errorRate() {
        return count == 0 ? 0.0 : (double) errors / count;
    }
}

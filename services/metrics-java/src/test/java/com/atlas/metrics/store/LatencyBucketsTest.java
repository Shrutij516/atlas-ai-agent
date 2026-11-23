package com.atlas.metrics.store;

import static org.assertj.core.api.Assertions.assertThat;

import org.junit.jupiter.api.Test;
import org.junit.jupiter.params.ParameterizedTest;
import org.junit.jupiter.params.provider.ValueSource;

class LatencyBucketsTest {

    @ParameterizedTest
    @ValueSource(longs = {0, 1, 7, 10, 11, 99, 250, 1_234, 9_999, 45_000, 599_999})
    void bucketBoundIsNeverBelowAndAtMostTenPercentAboveTheValue(long latencyMs) {
        long bound = LatencyBuckets.UPPER_BOUNDS_MS[LatencyBuckets.indexOf(latencyMs)];
        assertThat(bound).isGreaterThanOrEqualTo(latencyMs);
        assertThat((double) bound).isLessThanOrEqualTo(Math.max(latencyMs * 1.1, latencyMs + 1));
    }

    @Test
    void smallLatenciesAreExact() {
        for (long ms = 0; ms <= 10; ms++) {
            assertThat(LatencyBuckets.UPPER_BOUNDS_MS[LatencyBuckets.indexOf(ms)]).isEqualTo(ms);
        }
    }

    @Test
    void overflowAndNegativeValuesAreHandled() {
        assertThat(LatencyBuckets.indexOf(Long.MAX_VALUE - 1)).isEqualTo(LatencyBuckets.count() - 1);
        assertThat(LatencyBuckets.indexOf(-5)).isZero();
        long[] counts = new long[LatencyBuckets.count()];
        counts[LatencyBuckets.count() - 1] = 1;
        assertThat(LatencyBuckets.percentile(counts, 1, 0.5)).isGreaterThanOrEqualTo(600_000);
    }

    @Test
    void emptyHistogramHasZeroPercentiles() {
        assertThat(LatencyBuckets.percentile(new long[LatencyBuckets.count()], 0, 0.95)).isZero();
    }
}

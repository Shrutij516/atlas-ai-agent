package com.atlas.metrics.config;

import java.time.Duration;
import org.springframework.boot.context.properties.ConfigurationProperties;
import org.springframework.boot.context.properties.bind.DefaultValue;

/**
 * @param topic        Kafka topic carrying agent-step events.
 * @param partitions   partitions the topic is created with; at least {@code concurrency}
 *                     so every listener thread gets work.
 * @param concurrency  listener threads (one consumer each).
 * @param window       sliding window the metrics cover.
 * @param slice        window granularity: the window advances one slice at a time.
 * @param dedupTtl     how long an event_id is remembered for de-duplication. Must exceed
 *                     {@code window}: a duplicate arriving later than that is outside the
 *                     window anyway and is not counted.
 */
@ConfigurationProperties(prefix = "atlas.metrics")
public record MetricsProperties(
        @DefaultValue("atlas.agent-events") String topic,
        @DefaultValue("3") int partitions,
        @DefaultValue("3") int concurrency,
        @DefaultValue("5m") Duration window,
        @DefaultValue("10s") Duration slice,
        @DefaultValue("10m") Duration dedupTtl) {

    public MetricsProperties {
        if (window.isNegative() || window.isZero() || slice.isNegative() || slice.isZero()
                || window.toMillis() % slice.toMillis() != 0) {
            throw new IllegalArgumentException("window must be a positive multiple of slice");
        }
        if (dedupTtl.compareTo(window) <= 0) {
            throw new IllegalArgumentException("dedupTtl must be longer than window");
        }
    }
}

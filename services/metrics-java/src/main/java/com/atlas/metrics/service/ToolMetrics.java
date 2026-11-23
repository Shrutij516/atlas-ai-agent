package com.atlas.metrics.service;

/** API view of one tool's sliding-window metrics (serialized as snake_case). */
public record ToolMetrics(
        String tool,
        long count,
        long errors,
        double errorRate,
        long p50Ms,
        long p95Ms,
        long windowSeconds) {
}

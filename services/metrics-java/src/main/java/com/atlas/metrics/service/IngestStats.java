package com.atlas.metrics.service;

/** Lifetime ingestion counters, reported by /health. */
public record IngestStats(
        long recorded,
        long duplicates,
        long nonToolSteps,
        long outOfWindow,
        long invalid) {
}

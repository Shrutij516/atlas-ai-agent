package com.atlas.metrics.web;

import com.atlas.metrics.service.MetricsService;
import com.atlas.metrics.service.ToolMetrics;
import java.time.Clock;
import java.time.Instant;
import java.util.List;
import java.util.Map;
import org.springframework.http.HttpStatus;
import org.springframework.http.ResponseEntity;
import org.springframework.web.bind.annotation.GetMapping;
import org.springframework.web.bind.annotation.PathVariable;
import org.springframework.web.bind.annotation.RequestMapping;
import org.springframework.web.bind.annotation.RestController;

@RestController
@RequestMapping("/metrics/tools")
public class MetricsController {

    private final MetricsService metrics;
    private final Clock clock;

    public MetricsController(MetricsService metrics, Clock clock) {
        this.metrics = metrics;
        this.clock = clock;
    }

    public record ToolMetricsList(long windowSeconds, Instant generatedAt, List<ToolMetrics> tools) {
    }

    @GetMapping
    public ToolMetricsList all() {
        return new ToolMetricsList(metrics.windowSeconds(), clock.instant(), metrics.allTools());
    }

    @GetMapping("/{tool}")
    public ResponseEntity<?> one(@PathVariable String tool) {
        return metrics.tool(tool)
                .<ResponseEntity<?>>map(ResponseEntity::ok)
                .orElseGet(() -> ResponseEntity.status(HttpStatus.NOT_FOUND).body(Map.of(
                        "error", "no events for tool '" + tool + "' in the last "
                                + metrics.windowSeconds() + "s")));
    }
}

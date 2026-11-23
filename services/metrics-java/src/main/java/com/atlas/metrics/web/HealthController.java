package com.atlas.metrics.web;

import com.atlas.metrics.event.AgentEventListener;
import com.atlas.metrics.service.IngestStats;
import com.atlas.metrics.service.MetricsService;
import org.springframework.http.HttpStatus;
import org.springframework.http.ResponseEntity;
import org.springframework.kafka.config.KafkaListenerEndpointRegistry;
import org.springframework.kafka.listener.ConcurrentMessageListenerContainer;
import org.springframework.kafka.listener.MessageListenerContainer;
import org.springframework.web.bind.annotation.GetMapping;
import org.springframework.web.bind.annotation.RestController;

/**
 * Liveness plus the consumer's state. 503 when the Kafka listener container isn't
 * running. A running container means its consumer threads are up; it does not prove
 * the broker is reachable at this instant (the consumers keep reconnecting).
 */
@RestController
public class HealthController {

    private final KafkaListenerEndpointRegistry registry;
    private final MetricsService metrics;

    public HealthController(KafkaListenerEndpointRegistry registry, MetricsService metrics) {
        this.registry = registry;
        this.metrics = metrics;
    }

    public record Health(
            String status,
            boolean listenerRunning,
            int listenerThreads,
            int assignedPartitions,
            IngestStats ingest) {
    }

    @GetMapping("/health")
    public ResponseEntity<Health> health() {
        MessageListenerContainer container = registry.getListenerContainer(AgentEventListener.LISTENER_ID);
        boolean running = container != null && container.isRunning();
        int threads = 0;
        int assigned = 0;
        if (container instanceof ConcurrentMessageListenerContainer<?, ?> concurrent) {
            threads = concurrent.getContainers().size();
        }
        if (container != null && container.getAssignedPartitions() != null) {
            assigned = container.getAssignedPartitions().size();
        }
        Health body = new Health(running ? "UP" : "DOWN", running, threads, assigned, metrics.ingestStats());
        return ResponseEntity.status(running ? HttpStatus.OK : HttpStatus.SERVICE_UNAVAILABLE).body(body);
    }
}

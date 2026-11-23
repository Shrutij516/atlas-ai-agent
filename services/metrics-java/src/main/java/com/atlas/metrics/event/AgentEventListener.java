package com.atlas.metrics.event;

import com.atlas.metrics.service.MetricsService;
import com.fasterxml.jackson.core.JsonProcessingException;
import com.fasterxml.jackson.databind.ObjectMapper;
import org.apache.kafka.clients.consumer.ConsumerRecord;
import org.slf4j.Logger;
import org.slf4j.LoggerFactory;
import org.springframework.kafka.annotation.KafkaListener;
import org.springframework.stereotype.Component;

/**
 * Consumes {@code atlas.agent-events}. The container runs {@code concurrency} consumer
 * threads (default 3, one per partition), so this method runs concurrently; all shared
 * state lives in the thread-safe store.
 *
 * <p>Delivery is at-least-once (offsets are committed after the listener returns), so
 * a rebalance can redeliver; the store de-duplicates by event_id. A malformed or
 * invalid record is logged and skipped rather than retried forever.
 */
@Component
public class AgentEventListener {

    public static final String LISTENER_ID = "agent-events";
    private static final Logger log = LoggerFactory.getLogger(AgentEventListener.class);

    private final MetricsService metrics;
    private final ObjectMapper objectMapper;

    public AgentEventListener(MetricsService metrics, ObjectMapper objectMapper) {
        this.metrics = metrics;
        this.objectMapper = objectMapper;
    }

    @KafkaListener(
            id = LISTENER_ID,
            topics = "${atlas.metrics.topic}",
            concurrency = "${atlas.metrics.concurrency}")
    public void onEvent(ConsumerRecord<String, String> record) {
        AgentEvent event;
        try {
            event = objectMapper.readValue(record.value(), AgentEvent.class);
        } catch (JsonProcessingException | IllegalArgumentException e) {
            metrics.recordInvalid();
            String message = String.valueOf(e.getMessage());
            log.warn("agent_event_invalid partition={} offset={} reason=unparseable error={}: {}",
                    record.partition(), record.offset(), e.getClass().getSimpleName(),
                    message.length() > 200 ? message.substring(0, 200) + "..." : message);
            return;
        }
        if (event == null || !event.isValid()) {
            metrics.recordInvalid();
            log.warn("agent_event_invalid partition={} offset={} reason=missing_fields",
                    record.partition(), record.offset());
            return;
        }
        metrics.ingest(event);
    }
}

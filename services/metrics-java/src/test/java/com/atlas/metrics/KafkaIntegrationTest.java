package com.atlas.metrics;

import static org.assertj.core.api.Assertions.assertThat;
import static org.awaitility.Awaitility.await;

import com.atlas.metrics.event.AgentEventListener;
import com.fasterxml.jackson.databind.JsonNode;
import com.fasterxml.jackson.databind.ObjectMapper;
import java.time.Duration;
import java.time.Instant;
import java.util.LinkedHashMap;
import java.util.Map;
import org.junit.jupiter.api.Test;
import org.springframework.beans.factory.annotation.Autowired;
import org.springframework.boot.test.context.SpringBootTest;
import org.springframework.boot.test.web.client.TestRestTemplate;
import org.springframework.kafka.config.KafkaListenerEndpointRegistry;
import org.springframework.kafka.core.KafkaTemplate;
import org.springframework.kafka.listener.ConcurrentMessageListenerContainer;
import org.springframework.test.context.DynamicPropertyRegistry;
import org.springframework.test.context.DynamicPropertySource;
import org.testcontainers.junit.jupiter.Container;
import org.testcontainers.junit.jupiter.Testcontainers;
import org.testcontainers.redpanda.RedpandaContainer;

/**
 * End to end against a real broker: Redpanda (same image as docker-compose) in
 * Testcontainers, the real listener container with concurrency=3, the real store,
 * and the REST API over HTTP.
 */
@SpringBootTest(webEnvironment = SpringBootTest.WebEnvironment.RANDOM_PORT)
@Testcontainers
class KafkaIntegrationTest {

    @Container
    static final RedpandaContainer REDPANDA =
            new RedpandaContainer("docker.redpanda.com/redpandadata/redpanda:v26.2.6");

    @DynamicPropertySource
    static void kafkaProperties(DynamicPropertyRegistry registry) {
        registry.add("spring.kafka.bootstrap-servers", REDPANDA::getBootstrapServers);
    }

    @Autowired
    KafkaTemplate<String, String> kafka;

    @Autowired
    TestRestTemplate rest;

    @Autowired
    KafkaListenerEndpointRegistry registry;

    @Autowired
    ObjectMapper objectMapper;

    private String event(String id, String session, String tool, String status, long latencyMs, Instant ts)
            throws Exception {
        Map<String, Object> e = new LinkedHashMap<>();
        e.put("event_id", id);
        e.put("session_id", session);
        e.put("agent", tool == null ? "supervisor" : "weather_agent");
        e.put("tool", tool);
        e.put("status", status);
        e.put("latency_ms", latencyMs);
        e.put("ts", ts.toString());
        return objectMapper.writeValueAsString(e);
    }

    @Test
    void consumesOnThreeThreadsDeduplicatesAndServesMetrics() throws Exception {
        ConcurrentMessageListenerContainer<?, ?> container =
                (ConcurrentMessageListenerContainer<?, ?>) registry.getListenerContainer(AgentEventListener.LISTENER_ID);
        assertThat(container.getConcurrency()).isEqualTo(3);
        // Three consumers, each owning one of the topic's three partitions.
        await().atMost(Duration.ofSeconds(60)).untilAsserted(() -> {
            assertThat(container.getContainers()).hasSize(3);
            assertThat(container.getContainers()).allSatisfy(c ->
                    assertThat(c.getAssignedPartitions()).hasSize(1));
        });

        Instant now = Instant.now();
        long[] weatherLatencies = {100, 200, 300, 400};
        for (int i = 0; i < weatherLatencies.length; i++) {
            String status = i == 3 ? "error" : "ok";
            kafka.send("atlas.agent-events", "s" + i,
                    event("w" + i, "s" + i, "current_weather", status, weatherLatencies[i], now));
        }
        kafka.send("atlas.agent-events", "s9", event("n1", "s9", "local_news", "ok", 50, now));
        kafka.send("atlas.agent-events", "s8", event("n2", "s8", "local_news", "ok", 70, now));
        // Redeliveries (same event_id, even on another partition) must not count again.
        kafka.send("atlas.agent-events", "s7", event("w0", "s7", "current_weather", "error", 9_000, now));
        kafka.send("atlas.agent-events", "s6", event("w1", "s6", "current_weather", "error", 9_000, now));
        // Node step, malformed, missing fields, and an event older than the window.
        kafka.send("atlas.agent-events", "s5", event("node1", "s5", null, "ok", 12, now));
        kafka.send("atlas.agent-events", "s4", "{not json");
        kafka.send("atlas.agent-events", "s3", "{\"event_id\": \"x\"}");
        kafka.send("atlas.agent-events", "s2", event("old", "s2", "current_weather", "ok", 1, now.minusSeconds(600)));
        kafka.flush();

        await().atMost(Duration.ofSeconds(30)).untilAsserted(() -> {
            JsonNode health = rest.getForObject("/health", JsonNode.class);
            assertThat(health.at("/ingest/recorded").asLong()).isEqualTo(6);
            assertThat(health.at("/ingest/duplicates").asLong()).isEqualTo(2);
            assertThat(health.at("/ingest/non_tool_steps").asLong()).isEqualTo(1);
            assertThat(health.at("/ingest/out_of_window").asLong()).isEqualTo(1);
            assertThat(health.at("/ingest/invalid").asLong()).isEqualTo(2);
        });

        JsonNode all = rest.getForObject("/metrics/tools", JsonNode.class);
        assertThat(all.get("window_seconds").asLong()).isEqualTo(300);
        assertThat(all.get("tools")).hasSize(2);

        JsonNode weather = rest.getForObject("/metrics/tools/current_weather", JsonNode.class);
        assertThat(weather.get("count").asLong()).isEqualTo(4);
        assertThat(weather.get("errors").asLong()).isEqualTo(1);
        assertThat(weather.get("error_rate").asDouble()).isEqualTo(0.25);
        assertThat(weather.get("p50_ms").asLong()).isBetween(200L, 220L);
        assertThat(weather.get("p95_ms").asLong()).isBetween(400L, 440L);

        JsonNode news = rest.getForObject("/metrics/tools/local_news", JsonNode.class);
        assertThat(news.get("count").asLong()).isEqualTo(2);
        assertThat(news.get("error_rate").asDouble()).isZero();

        JsonNode health = rest.getForObject("/health", JsonNode.class);
        assertThat(health.get("status").asText()).isEqualTo("UP");
        assertThat(health.get("listener_threads").asInt()).isEqualTo(3);
        assertThat(health.get("assigned_partitions").asInt()).isEqualTo(3);
    }
}

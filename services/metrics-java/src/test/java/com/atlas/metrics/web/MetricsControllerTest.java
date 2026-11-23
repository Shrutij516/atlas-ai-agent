package com.atlas.metrics.web;

import static org.mockito.ArgumentMatchers.anyString;
import static org.mockito.BDDMockito.given;
import static org.springframework.test.web.servlet.request.MockMvcRequestBuilders.get;
import static org.springframework.test.web.servlet.result.MockMvcResultMatchers.jsonPath;
import static org.springframework.test.web.servlet.result.MockMvcResultMatchers.status;

import com.atlas.metrics.MutableClock;
import com.atlas.metrics.event.AgentEventListener;
import com.atlas.metrics.service.IngestStats;
import com.atlas.metrics.service.MetricsService;
import com.atlas.metrics.service.ToolMetrics;
import java.time.Clock;
import java.time.Instant;
import java.util.List;
import java.util.Optional;
import org.junit.jupiter.api.Test;
import org.springframework.beans.factory.annotation.Autowired;
import org.springframework.boot.test.autoconfigure.web.servlet.WebMvcTest;
import org.springframework.boot.test.context.TestConfiguration;
import org.springframework.context.annotation.Bean;
import org.springframework.kafka.config.KafkaListenerEndpointRegistry;
import org.springframework.kafka.listener.MessageListenerContainer;
import org.springframework.test.context.bean.override.mockito.MockitoBean;
import org.springframework.test.web.servlet.MockMvc;

/** Web layer only: the service and Kafka registry are mocked. */
@WebMvcTest(controllers = {MetricsController.class, HealthController.class})
class MetricsControllerTest {

    @TestConfiguration
    static class Clocks {
        @Bean
        Clock clock() {
            return new MutableClock(Instant.parse("2026-11-23T12:00:00Z"));
        }
    }

    @Autowired
    MockMvc mvc;

    @MockitoBean
    MetricsService metrics;

    @MockitoBean
    KafkaListenerEndpointRegistry registry;

    private static final ToolMetrics WEATHER = new ToolMetrics("current_weather", 12, 3, 0.25, 180, 950, 300);

    @Test
    void listsAllToolsInSnakeCase() throws Exception {
        given(metrics.windowSeconds()).willReturn(300L);
        given(metrics.allTools()).willReturn(List.of(WEATHER));

        mvc.perform(get("/metrics/tools"))
                .andExpect(status().isOk())
                .andExpect(jsonPath("$.window_seconds").value(300))
                .andExpect(jsonPath("$.generated_at").value("2026-11-23T12:00:00Z"))
                .andExpect(jsonPath("$.tools[0].tool").value("current_weather"))
                .andExpect(jsonPath("$.tools[0].count").value(12))
                .andExpect(jsonPath("$.tools[0].errors").value(3))
                .andExpect(jsonPath("$.tools[0].error_rate").value(0.25))
                .andExpect(jsonPath("$.tools[0].p50_ms").value(180))
                .andExpect(jsonPath("$.tools[0].p95_ms").value(950))
                .andExpect(jsonPath("$.tools[0].window_seconds").value(300));
    }

    @Test
    void emptyListWhenNothingInTheWindow() throws Exception {
        given(metrics.windowSeconds()).willReturn(300L);
        given(metrics.allTools()).willReturn(List.of());
        mvc.perform(get("/metrics/tools"))
                .andExpect(status().isOk())
                .andExpect(jsonPath("$.tools").isEmpty());
    }

    @Test
    void oneTool() throws Exception {
        given(metrics.tool("current_weather")).willReturn(Optional.of(WEATHER));
        mvc.perform(get("/metrics/tools/current_weather"))
                .andExpect(status().isOk())
                .andExpect(jsonPath("$.tool").value("current_weather"))
                .andExpect(jsonPath("$.p95_ms").value(950));
    }

    @Test
    void unknownToolIs404WithAReason() throws Exception {
        given(metrics.tool(anyString())).willReturn(Optional.empty());
        given(metrics.windowSeconds()).willReturn(300L);
        mvc.perform(get("/metrics/tools/no_such_tool"))
                .andExpect(status().isNotFound())
                .andExpect(jsonPath("$.error").value("no events for tool 'no_such_tool' in the last 300s"));
    }

    @Test
    void healthIsUpWhenTheListenerRuns() throws Exception {
        MessageListenerContainer container = org.mockito.Mockito.mock(MessageListenerContainer.class);
        given(container.isRunning()).willReturn(true);
        given(registry.getListenerContainer(AgentEventListener.LISTENER_ID)).willReturn(container);
        given(metrics.ingestStats()).willReturn(new IngestStats(5, 1, 7, 0, 2));

        mvc.perform(get("/health"))
                .andExpect(status().isOk())
                .andExpect(jsonPath("$.status").value("UP"))
                .andExpect(jsonPath("$.listener_running").value(true))
                .andExpect(jsonPath("$.ingest.recorded").value(5))
                .andExpect(jsonPath("$.ingest.duplicates").value(1))
                .andExpect(jsonPath("$.ingest.invalid").value(2));
    }

    @Test
    void healthIs503WhenTheListenerIsDown() throws Exception {
        given(registry.getListenerContainer(AgentEventListener.LISTENER_ID)).willReturn(null);
        given(metrics.ingestStats()).willReturn(new IngestStats(0, 0, 0, 0, 0));
        mvc.perform(get("/health"))
                .andExpect(status().isServiceUnavailable())
                .andExpect(jsonPath("$.status").value("DOWN"));
    }
}

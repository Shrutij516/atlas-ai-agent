package com.atlas.metrics.config;

import java.time.Clock;
import org.apache.kafka.clients.admin.NewTopic;
import org.springframework.context.annotation.Bean;
import org.springframework.context.annotation.Configuration;
import org.springframework.kafka.config.TopicBuilder;

@Configuration
public class KafkaConfig {

    /**
     * Declares the topic so KafkaAdmin creates it on startup if missing (compose also
     * creates it). At least {@code concurrency} partitions, otherwise the extra
     * listener threads would sit idle.
     */
    @Bean
    public NewTopic agentEventsTopic(MetricsProperties properties) {
        return TopicBuilder.name(properties.topic())
                .partitions(Math.max(properties.partitions(), properties.concurrency()))
                .replicas(1)
                .build();
    }

    @Bean
    public Clock clock() {
        return Clock.systemUTC();
    }
}

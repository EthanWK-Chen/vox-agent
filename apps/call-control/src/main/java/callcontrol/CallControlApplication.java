package callcontrol;

import callcontrol.application.CallRecordRepository;
import callcontrol.application.MediaRoomPort;
import callcontrol.application.StartCallService;
import callcontrol.domain.SnowflakeIdGenerator;
import callcontrol.infrastructure.LiveKitProperties;
import org.springframework.beans.factory.annotation.Value;
import org.springframework.boot.SpringApplication;
import org.springframework.boot.autoconfigure.SpringBootApplication;
import org.springframework.boot.context.properties.EnableConfigurationProperties;
import org.springframework.context.annotation.Bean;

@SpringBootApplication
@EnableConfigurationProperties(LiveKitProperties.class)
public class CallControlApplication {

    public static void main(String[] args) {
        SpringApplication.run(CallControlApplication.class, args);
    }

    @Bean
    StartCallService startCallService(MediaRoomPort mediaRooms, CallRecordRepository records,
                                      @Value("${call-control.snowflake.worker-id}") int workerId) {
        return new StartCallService(mediaRooms, records, new SnowflakeIdGenerator(workerId));
    }
}

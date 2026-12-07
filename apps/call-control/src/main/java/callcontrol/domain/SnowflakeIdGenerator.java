package callcontrol.domain;

import java.time.Clock;
import java.time.Instant;

public final class SnowflakeIdGenerator {

    private static final long EPOCH_MILLIS = Instant.parse("2025-01-01T00:00:00Z").toEpochMilli();
    private static final int WORKER_BITS = 10;
    private static final int SEQUENCE_BITS = 12;
    private static final int MAX_WORKER_ID = (1 << WORKER_BITS) - 1;
    private static final int MAX_SEQUENCE = (1 << SEQUENCE_BITS) - 1;
    private static final long MAX_TIMESTAMP = (1L << 41) - 1;

    private final int workerId;
    private final Clock clock;
    private long lastTimestamp = -1;
    private int sequence;

    public SnowflakeIdGenerator(int workerId) {
        this(workerId, Clock.systemUTC());
    }

    SnowflakeIdGenerator(int workerId, Clock clock) {
        if (workerId < 0 || workerId > MAX_WORKER_ID) {
            throw new IllegalArgumentException("Snowflake worker ID must be between 0 and " + MAX_WORKER_ID);
        }
        this.workerId = workerId;
        this.clock = clock;
    }

    public synchronized long nextId() {
        long timestamp = currentTimestamp();
        if (timestamp == lastTimestamp && sequence == MAX_SEQUENCE) {
            do {
                Thread.onSpinWait();
                timestamp = currentTimestamp();
            } while (timestamp == lastTimestamp);
        }

        sequence = timestamp == lastTimestamp ? sequence + 1 : 0;
        lastTimestamp = timestamp;
        return (timestamp << (WORKER_BITS + SEQUENCE_BITS)) | ((long) workerId << SEQUENCE_BITS) | sequence;
    }

    private long currentTimestamp() {
        long timestamp = clock.millis() - EPOCH_MILLIS;
        if (timestamp < 0 || timestamp > MAX_TIMESTAMP) {
            throw new IllegalStateException("Clock is outside the Snowflake timestamp range");
        }
        if (timestamp < lastTimestamp) {
            throw new IllegalStateException("Clock moved backwards while generating a Snowflake ID");
        }
        return timestamp;
    }
}

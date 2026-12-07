package callcontrol.domain;

import static org.assertj.core.api.Assertions.assertThat;
import static org.assertj.core.api.Assertions.assertThatIllegalArgumentException;
import static org.assertj.core.api.Assertions.assertThatIllegalStateException;
import static org.mockito.Mockito.mock;
import static org.mockito.Mockito.when;

import java.time.Clock;
import java.time.Instant;
import java.time.ZoneOffset;
import java.util.stream.IntStream;
import org.junit.jupiter.api.Test;

class SnowflakeIdGeneratorTest {

    private static final Instant TEST_TIME = Instant.parse("2025-01-01T00:00:00.001Z");

    @Test
    void encodesTimestampWorkerAndSequenceInSeparateBits() {
        Clock clock = Clock.fixed(TEST_TIME, ZoneOffset.UTC);
        SnowflakeIdGenerator first = new SnowflakeIdGenerator(0, clock);
        SnowflakeIdGenerator second = new SnowflakeIdGenerator(1023, clock);

        assertThat(first.nextId()).isEqualTo(1L << 22);
        assertThat(first.nextId()).isEqualTo((1L << 22) + 1);
        assertThat(second.nextId()).isEqualTo((1L << 22) | (1023L << 12));
    }

    @Test
    void waitsForTheNextMillisecondWhenTheSequenceIsExhausted() {
        Clock clock = mock(Clock.class);
        long timestamp = TEST_TIME.toEpochMilli();
        when(clock.millis()).thenReturn(timestamp);
        SnowflakeIdGenerator generator = new SnowflakeIdGenerator(0, clock);

        for (int sequence = 0; sequence < 4096; sequence++) {
            assertThat(generator.nextId()).isEqualTo((1L << 22) + sequence);
        }
        when(clock.millis()).thenReturn(timestamp, timestamp + 1);

        assertThat(generator.nextId()).isEqualTo(2L << 22);
    }

    @Test
    void rejectsClockRollbackAndKeepsTheSequenceWhenTheClockRecovers() {
        Clock clock = mock(Clock.class);
        long timestamp = TEST_TIME.toEpochMilli();
        when(clock.millis()).thenReturn(timestamp, timestamp - 1, timestamp);
        SnowflakeIdGenerator generator = new SnowflakeIdGenerator(0, clock);

        long firstId = generator.nextId();
        assertThatIllegalStateException().isThrownBy(generator::nextId).withMessageContaining("backwards");
        assertThat(generator.nextId()).isEqualTo(firstId + 1);
    }

    @Test
    void generatesUniqueIdsForConcurrentCallsInTheSameMillisecond() {
        SnowflakeIdGenerator generator = new SnowflakeIdGenerator(0, Clock.fixed(TEST_TIME, ZoneOffset.UTC));

        long[] ids = IntStream.range(0, 2048).parallel().mapToLong(request -> generator.nextId()).toArray();

        assertThat(ids).doesNotHaveDuplicates();
    }

    @Test
    void rejectsInvalidWorkerIds() {
        assertThatIllegalArgumentException().isThrownBy(() -> new SnowflakeIdGenerator(-1));
        assertThatIllegalArgumentException().isThrownBy(() -> new SnowflakeIdGenerator(1024));
    }
}

package callcontrol.application;

import callcontrol.domain.CallScript;
import callcontrol.domain.CallSession;
import callcontrol.domain.SnowflakeIdGenerator;
import org.slf4j.Logger;
import org.slf4j.LoggerFactory;

public class StartCallService {

    private static final Logger log = LoggerFactory.getLogger(StartCallService.class);

    private final MediaRoomPort mediaRooms;
    private final CallRecordRepository records;
    private final SnowflakeIdGenerator sessionIds;

    public StartCallService(MediaRoomPort mediaRooms, CallRecordRepository records, SnowflakeIdGenerator sessionIds) {
        this.mediaRooms = mediaRooms;
        this.records = records;
        this.sessionIds = sessionIds;
    }

    public StartedCall start(String systemPrompt, String greeting) {
        return start(systemPrompt, greeting, null);
    }

    public StartedCall start(String systemPrompt, String greeting, String voice) {
        CallScript script;
        try {
            script = new CallScript(systemPrompt, greeting, voice);
        } catch (IllegalArgumentException failure) {
            throw new InvalidScript(failure);
        }

        CallSession session = CallSession.create(script, sessionIds.nextId());
        mediaRooms.createRoom(session);

        MediaRoomPort.Connection connection;
        try {
            connection = mediaRooms.issueCallerToken(session);
        } catch (RuntimeException failure) {
            discardRoom(session.roomName(), failure);
            throw failure;
        }

        try {
            records.save(session);
        } catch (CallRecordRepository.InsertRejected failure) {
            discardRoom(session.roomName(), failure);
            throw failure;
        } catch (RuntimeException failure) {
            // An interrupted database connection can leave the insert outcome unknown.
            log.warn("Call record outcome unknown for {}; leaving the room to expire", session.roomName());
            throw failure;
        }
        return new StartedCall(session.roomName(), connection.token(), connection.livekitUrl());
    }

    private void discardRoom(String roomName, RuntimeException failure) {
        try {
            mediaRooms.deleteRoom(roomName);
        } catch (RuntimeException cleanupFailure) {
            failure.addSuppressed(cleanupFailure);
            log.warn("Could not delete room {}; leaving it to expire", roomName);
        }
    }

    public record StartedCall(String roomName, String token, String livekitUrl) {}

    public static class InvalidScript extends RuntimeException {
        InvalidScript(IllegalArgumentException cause) {
            super(cause.getMessage(), cause);
        }
    }
}

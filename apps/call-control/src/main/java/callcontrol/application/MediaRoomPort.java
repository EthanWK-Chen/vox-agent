package callcontrol.application;

import callcontrol.domain.CallSession;

public interface MediaRoomPort {

    void createRoom(CallSession session);

    Connection issueCallerToken(CallSession session);

    void deleteRoom(String roomName);

    record Connection(String token, String livekitUrl) {}

    class Unavailable extends RuntimeException {
        public Unavailable(String message) {
            super(message);
        }

        public Unavailable(String message, Throwable cause) {
            super(message, cause);
        }
    }
}

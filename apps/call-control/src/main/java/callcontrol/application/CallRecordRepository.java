package callcontrol.application;

import callcontrol.domain.CallSession;

public interface CallRecordRepository {

    void save(CallSession session);

    /** The database rejected the insert without saving a record. */
    class InsertRejected extends RuntimeException {
        public InsertRejected(Throwable cause) {
            super("The database rejected the call record", cause);
        }
    }
}

package callcontrol.infrastructure;

import callcontrol.application.CallRecordRepository;
import callcontrol.domain.CallSession;
import org.springframework.dao.DataIntegrityViolationException;
import org.springframework.stereotype.Repository;

@Repository
class MyBatisCallRecordRepository implements CallRecordRepository {

    private final CallRecordMapper mapper;

    MyBatisCallRecordRepository(CallRecordMapper mapper) {
        this.mapper = mapper;
    }

    @Override
    public void save(CallSession session) {
        CallRecordRow row = new CallRecordRow(session.roomName(), session.script().systemPrompt(),
            session.script().greeting(), session.script().voice());
        try {
            if (mapper.insert(row) != 1) {
                throw new InsertRejected(null);
            }
        } catch (DataIntegrityViolationException failure) {
            throw new InsertRejected(failure);
        }
    }
}

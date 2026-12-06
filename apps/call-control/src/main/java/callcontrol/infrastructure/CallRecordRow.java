package callcontrol.infrastructure;

import com.baomidou.mybatisplus.annotation.IdType;
import com.baomidou.mybatisplus.annotation.TableId;
import com.baomidou.mybatisplus.annotation.TableName;

@TableName("call_record")
public class CallRecordRow {

    @TableId(type = IdType.AUTO)
    private Long id;
    private final String roomName;
    private final String systemPrompt;
    private final String greeting;

    public CallRecordRow(String roomName, String systemPrompt, String greeting) {
        this.roomName = roomName;
        this.systemPrompt = systemPrompt;
        this.greeting = greeting;
    }

    public Long getId() {
        return id;
    }

    public void setId(Long id) {
        this.id = id;
    }

    public String getRoomName() {
        return roomName;
    }

    public String getSystemPrompt() {
        return systemPrompt;
    }

    public String getGreeting() {
        return greeting;
    }
}

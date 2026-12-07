package callcontrol.domain;

public record CallSession(String roomName, String callerIdentity, CallScript script) {

    public static CallSession create(CallScript script, long identifier) {
        return new CallSession("call-" + identifier, "caller-" + identifier, script);
    }
}

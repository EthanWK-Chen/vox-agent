package callcontrol.domain;

import java.nio.charset.StandardCharsets;

public record CallScript(String systemPrompt, String greeting) {

    private static final String DEFAULT_SYSTEM_PROMPT = "你是一名礼貌高效的智能外呼客服，请用简洁自然的口语与用户交流。";
    private static final String DEFAULT_GREETING = "您好，我是智能语音助手，请问现在方便通话吗？";
    private static final int MAX_SYSTEM_PROMPT_BYTES = 65_535;
    private static final int MAX_GREETING_CHARACTERS = 500;

    public CallScript {
        systemPrompt = useDefaultIfBlank(systemPrompt, DEFAULT_SYSTEM_PROMPT);
        greeting = useDefaultIfBlank(greeting, DEFAULT_GREETING);

        if (systemPrompt.getBytes(StandardCharsets.UTF_8).length > MAX_SYSTEM_PROMPT_BYTES) {
            throw new IllegalArgumentException("systemPrompt must be at most 65535 UTF-8 bytes");
        }
        if (greeting.codePointCount(0, greeting.length()) > MAX_GREETING_CHARACTERS) {
            throw new IllegalArgumentException("greeting must be at most 500 characters");
        }
    }

    private static String useDefaultIfBlank(String text, String defaultText) {
        return text == null || text.isBlank() ? defaultText : text;
    }
}

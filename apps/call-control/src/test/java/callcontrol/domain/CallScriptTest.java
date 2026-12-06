package callcontrol.domain;

import static org.assertj.core.api.Assertions.assertThat;
import static org.assertj.core.api.Assertions.assertThatIllegalArgumentException;

import org.junit.jupiter.api.Test;

class CallScriptTest {

    @Test
    void fillsMissingAndBlankFieldsIndependently() {
        CallScript defaultScript = new CallScript(null, null);

        assertThat(defaultScript).isEqualTo(new CallScript("你是一名礼貌高效的智能外呼客服，请用简洁自然的口语与用户交流。",
                "您好，我是智能语音助手，请问现在方便通话吗？"));
        assertThat(new CallScript(" \t\n", "您好 👋"))
                .isEqualTo(new CallScript(defaultScript.systemPrompt(), "您好 👋"));
        assertThat(new CallScript(" 测试话术 ", "\u3000"))
                .isEqualTo(new CallScript(" 测试话术 ", defaultScript.greeting()));
    }

    @Test
    void measuresLengthsInTheUnitsUsedByMySql() {
        String maxPrompt = "汉".repeat(21_845);
        String maxGreeting = "👋".repeat(500);

        assertThat(new CallScript(maxPrompt, maxGreeting).greeting()).isEqualTo(maxGreeting);
        assertThatIllegalArgumentException().isThrownBy(() -> new CallScript(maxPrompt + "a", null))
                .withMessageContaining("systemPrompt");
        assertThatIllegalArgumentException().isThrownBy(() -> new CallScript(null, maxGreeting + "a"))
                .withMessageContaining("greeting");
    }

    @Test
    void normalizesAndValidatesOptionalVoice() {
        assertThat(new CallScript(null, null, "   ").voice()).isNull();
        assertThat(new CallScript(null, null, "  longyingmu_v3  ").voice()).isEqualTo("longyingmu_v3");
        assertThat(new CallScript(null, null, "v".repeat(128)).voice()).hasSize(128);
        assertThatIllegalArgumentException()
                .isThrownBy(() -> new CallScript(null, null, "v".repeat(129)))
                .withMessageContaining("voice");
    }
}

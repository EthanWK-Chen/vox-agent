package callcontrol.interfaces;

import static org.mockito.Mockito.mock;
import static org.mockito.Mockito.verifyNoInteractions;
import static org.mockito.Mockito.when;
import static org.springframework.test.web.servlet.request.MockMvcRequestBuilders.post;
import static org.springframework.test.web.servlet.result.MockMvcResultMatchers.header;
import static org.springframework.test.web.servlet.result.MockMvcResultMatchers.jsonPath;
import static org.springframework.test.web.servlet.result.MockMvcResultMatchers.status;

import callcontrol.application.StartCallService;
import org.junit.jupiter.api.Test;
import org.springframework.http.MediaType;
import org.springframework.test.web.servlet.MockMvc;
import org.springframework.test.web.servlet.setup.MockMvcBuilders;

class CallControllerTest {

    private final StartCallService startCall = mock(StartCallService.class);
    private final MockMvc mvc = MockMvcBuilders.standaloneSetup(new CallController(startCall)).build();

    @Test
    void acceptsPostWithoutBodyOrContentType() throws Exception {
        when(startCall.start(null, null, null))
                .thenReturn(new StartCallService.StartedCall("call-example", "jwt", "ws://127.0.0.1:7880"));

        mvc.perform(post("/api/calls/start"))
                .andExpect(status().isOk())
                .andExpect(header().string("Cache-Control", "no-store"))
                .andExpect(jsonPath("$.roomName").value("call-example"))
                .andExpect(jsonPath("$.token").value("jwt"))
                .andExpect(jsonPath("$.livekitUrl").value("ws://127.0.0.1:7880"));
    }

    @Test
    void forwardsCustomVoiceToStartCallService() throws Exception {
        when(startCall.start(null, null, "longyingmu_v3"))
                .thenReturn(new StartCallService.StartedCall("call-voice", "jwt", "ws://127.0.0.1:7880"));

        mvc.perform(post("/api/calls/start")
                        .contentType(MediaType.APPLICATION_JSON)
                        .content("{\"voice\":\"longyingmu_v3\"}"))
                .andExpect(status().isOk())
                .andExpect(jsonPath("$.roomName").value("call-voice"));
    }

    @Test
    void rejectsNonStringScriptFieldsBeforeStartingACall() throws Exception {
        mvc.perform(post("/api/calls/start").contentType(MediaType.APPLICATION_JSON).content("{\"greeting\":42}"))
                .andExpect(status().isBadRequest())
                .andExpect(jsonPath("$.detail").value("greeting must be a string"));

        mvc.perform(post("/api/calls/start").contentType(MediaType.APPLICATION_JSON).content("{\"voice\":true}"))
                .andExpect(status().isBadRequest())
                .andExpect(jsonPath("$.detail").value("voice must be a string"));

        verifyNoInteractions(startCall);
    }
}

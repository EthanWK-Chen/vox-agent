package callcontrol.interfaces;

import com.fasterxml.jackson.databind.JsonNode;
import callcontrol.application.MediaRoomPort;
import callcontrol.application.StartCallService;
import org.slf4j.Logger;
import org.slf4j.LoggerFactory;
import org.springframework.http.CacheControl;
import org.springframework.http.HttpStatus;
import org.springframework.http.ProblemDetail;
import org.springframework.http.ResponseEntity;
import org.springframework.web.bind.annotation.ExceptionHandler;
import org.springframework.web.bind.annotation.PostMapping;
import org.springframework.web.bind.annotation.RequestBody;
import org.springframework.web.bind.annotation.RestController;

@RestController
class CallController {

    private static final Logger log = LoggerFactory.getLogger(CallController.class);

    private final StartCallService startCall;

    CallController(StartCallService startCall) {
        this.startCall = startCall;
    }

    @PostMapping("/api/calls/start")
    ResponseEntity<StartCallResponse> start(@RequestBody(required = false) StartCallRequest request) {
        StartCallService.StartedCall call;
        if (request == null) {
            call = startCall.start(null, null, null);
        } else {
            call = startCall.start(
                    textOrNull(request.systemPrompt(), "systemPrompt"),
                    textOrNull(request.greeting(), "greeting"),
                    textOrNull(request.voice(), "voice"));
        }
        return ResponseEntity.ok().cacheControl(CacheControl.noStore())
                .body(new StartCallResponse(call.roomName(), call.token(), call.livekitUrl()));
    }

    @ExceptionHandler({StartCallService.InvalidScript.class, InvalidRequest.class})
    ProblemDetail invalidScript(RuntimeException failure) {
        return ProblemDetail.forStatusAndDetail(HttpStatus.BAD_REQUEST, failure.getMessage());
    }

    @ExceptionHandler(MediaRoomPort.Unavailable.class)
    ProblemDetail roomUnavailable(MediaRoomPort.Unavailable failure) {
        log.warn("{}", failure.getMessage());
        return ProblemDetail.forStatusAndDetail(HttpStatus.BAD_GATEWAY, "Could not create the media room");
    }

    private static String textOrNull(JsonNode value, String field) {
        if (value == null || value.isNull()) {
            return null;
        }
        if (!value.isTextual()) {
            throw new InvalidRequest(field + " must be a string");
        }
        return value.textValue();
    }

    record StartCallRequest(JsonNode systemPrompt, JsonNode greeting, JsonNode voice) {}

    record StartCallResponse(String roomName, String token, String livekitUrl) {}

    private static class InvalidRequest extends RuntimeException {
        InvalidRequest(String message) {
            super(message);
        }
    }
}

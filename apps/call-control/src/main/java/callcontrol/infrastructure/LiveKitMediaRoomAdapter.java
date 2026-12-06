package callcontrol.infrastructure;

import callcontrol.application.MediaRoomPort;
import callcontrol.domain.CallSession;
import com.fasterxml.jackson.core.JsonProcessingException;
import com.fasterxml.jackson.databind.ObjectMapper;
import io.livekit.server.AccessToken;
import io.livekit.server.CanPublish;
import io.livekit.server.CanPublishData;
import io.livekit.server.CanSubscribe;
import io.livekit.server.RoomJoin;
import io.livekit.server.RoomName;
import io.livekit.server.RoomServiceClient;
import java.io.IOException;
import java.time.Duration;
import livekit.LivekitModels;
import okhttp3.OkHttpClient;
import org.springframework.stereotype.Component;
import retrofit2.Call;
import retrofit2.Response;

@Component
class LiveKitMediaRoomAdapter implements MediaRoomPort {

    private static final int EMPTY_ROOM_TIMEOUT_SECONDS = 300;
    private static final Duration JOIN_TOKEN_TTL = Duration.ofMinutes(2);
    private static final Duration ROOM_API_TIMEOUT = Duration.ofSeconds(8);

    private final ObjectMapper json;
    private final LiveKitProperties properties;
    private final RoomServiceClient rooms;

    LiveKitMediaRoomAdapter(ObjectMapper json, LiveKitProperties properties) {
        this.json = json;
        this.properties = properties;
        OkHttpClient httpClient = new OkHttpClient.Builder()
                .callTimeout(ROOM_API_TIMEOUT)
                .retryOnConnectionFailure(false)
                .build();
        this.rooms = RoomServiceClient.createClient(
                properties.apiUrl().toString(), properties.apiKey(), properties.apiSecret(), () -> httpClient);
    }

    @Override
    public void createRoom(CallSession session) {
        String metadata;
        try {
            metadata = json.writeValueAsString(session.script());
        } catch (JsonProcessingException failure) {
            throw new IllegalStateException("Could not serialize the call script", failure);
        }

        LivekitModels.Room room = execute(
                rooms.createRoom(session.roomName(), EMPTY_ROOM_TIMEOUT_SECONDS, null, null, metadata),
                "create", session.roomName());
        if (room == null || !session.roomName().equals(room.getName()) || !metadata.equals(room.getMetadata())) {
            throw new Unavailable("LiveKit did not confirm the requested room and metadata for " + session.roomName());
        }
    }

    @Override
    public Connection issueCallerToken(CallSession session) {
        AccessToken token = new AccessToken(properties.apiKey(), properties.apiSecret());
        token.setIdentity(session.callerIdentity());
        token.setTtl(JOIN_TOKEN_TTL.toMillis());
        token.addGrants(new RoomJoin(true), new RoomName(session.roomName()),
                new CanPublish(true), new CanSubscribe(true), new CanPublishData(true));
        return new Connection(token.toJwt(), properties.wsUrl().toString());
    }

    @Override
    public void deleteRoom(String roomName) {
        execute(rooms.deleteRoom(roomName), "delete", roomName);
    }

    private <T> T execute(Call<T> call, String operation, String roomName) {
        try {
            Response<T> response = call.execute();
            if (!response.isSuccessful()) {
                if (response.errorBody() != null) {
                    response.errorBody().close();
                }
                throw new Unavailable("LiveKit could not " + operation + " room " + roomName
                        + " (HTTP " + response.code() + ")");
            }
            return response.body();
        } catch (IOException failure) {
            throw new Unavailable("LiveKit " + operation + " request failed for room " + roomName, failure);
        }
    }
}

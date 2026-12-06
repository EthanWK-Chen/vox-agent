package callcontrol.infrastructure;

import java.net.URI;
import org.springframework.boot.context.properties.ConfigurationProperties;

@ConfigurationProperties("livekit")
public record LiveKitProperties(URI apiUrl, URI wsUrl, String apiKey, String apiSecret) {

    public LiveKitProperties {
        validateUrl(apiUrl, "livekit.api-url", "http", "https");
        validateUrl(wsUrl, "livekit.ws-url", "ws", "wss");
        if (apiKey == null || apiKey.isBlank() || apiSecret == null || apiSecret.isBlank()) {
            throw new IllegalArgumentException("LiveKit API key and secret must be configured");
        }
    }

    private static void validateUrl(URI url, String property, String scheme, String secureScheme) {
        if (url == null || url.getHost() == null || url.getUserInfo() != null
                || !(scheme.equalsIgnoreCase(url.getScheme()) || secureScheme.equalsIgnoreCase(url.getScheme()))) {
            throw new IllegalArgumentException(property + " must be an absolute " + scheme + " or " + secureScheme + " URL");
        }
    }
}

"""Constants for the anonymous YouTube Music provider."""

YTM_DOMAIN = "https://music.youtube.com"
CONF_PLAYER_CLIENTS = "player_clients"
# yt-dlp "player_client" names, tried in order. Which of these still work changes over time
# as YouTube changes its checks, so this is user-configurable.
DEFAULT_PLAYER_CLIENTS = "android_music"
DEFAULT_STREAM_URL_EXPIRATION = 3600 * 5

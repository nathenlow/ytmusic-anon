# YouTube Music (Anonymous) for Music Assistant

An **unofficial** [Music Assistant](https://music-assistant.io) music provider that searches and
plays YouTube Music **without an account**, using
[ytmusicapi](https://github.com/sigma67/ytmusicapi) for browsing and
[yt-dlp](https://github.com/yt-dlp/yt-dlp) for streams.

> **Use at your own risk.** This uses YouTube's unofficial APIs and does not go through the
> official clients, so it is against YouTube's Terms of Service. It is not accepted into the
> Music Assistant community catalog and is meant for personal use. It can break whenever YouTube
> changes something; updating `yt-dlp` / changing the player client option is the usual fix.

## What works

- Search tracks, albums, artists and playlists
- Album, artist (albums, singles, top tracks) and playlist pages
- Playback with seeking, queueing and "endless mix" (similar tracks)
- No login, cookie or Premium needed

## Limits

- Audio is YouTube's free tier: about 130 kbps AAC (Music Assistant labels this "LQ"). No lossless.
- No library sync, likes or personal recommendations (those need an account).
- Some tracks YouTube hides from signed-out requests do not appear.

## Install on Home Assistant OS

This repository follows the layout the *Music Assistant DEV* app loads providers from.

1. Add the official add-on repository `https://github.com/music-assistant/home-assistant-addon`
   (Settings -> Add-ons -> Add-on store -> menu -> Repositories).
2. Install **Music Assistant DEV SERVER**. Stop the regular Music Assistant add-on first: both use
   the same network port.
3. In the DEV app's **Configuration**, set:

   ```yaml
   provider_repo: nathenlow/ytmusic-anon
   ```

   Leave `server_repo` and `frontend_repo` empty. Start the app; the repository is fetched at every start.
4. In Music Assistant: Settings -> Music -> Add a music source -> **YouTube Music (Anonymous)**.

The DEV app runs a nightly build of Music Assistant and keeps its own data, separate from the
regular add-on.

## Options

- **yt-dlp player client** (default `android_music`): the client used to fetch streams. Use a single
  client; combining several was observed to return no audio.

## Development

The provider is the `ytmusic_anon/` folder. `__init__.py` holds the provider, `constants.py` its
settings keys. It passes `ruff` and `mypy` against the Music Assistant server checkout.

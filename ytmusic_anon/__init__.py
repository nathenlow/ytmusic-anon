"""
Unofficial, anonymous YouTube Music provider for Music Assistant.

Browsing/search use ytmusicapi (signed out). Playback resolves a fresh stream URL with yt-dlp
every time a track starts; URLs expire and are IP bound so they must never be cached.
This breaks YouTube's Terms of Service. Use at your own risk.
"""

from __future__ import annotations

import asyncio
import importlib
import re
import time
from contextlib import suppress
from typing import TYPE_CHECKING, Any
from urllib.parse import parse_qs, urlparse

import ytmusicapi
from music_assistant_models.config_entries import ConfigEntry
from music_assistant_models.enums import (
    AlbumType,
    ConfigEntryType,
    ContentType,
    ImageType,
    MediaType,
    ProviderFeature,
    StreamType,
)
from music_assistant_models.errors import InvalidDataError, MediaNotFoundError, UnplayableMediaError
from music_assistant_models.media_items import (
    Album,
    Artist,
    AudioFormat,
    ItemMapping,
    MediaItemImage,
    Playlist,
    ProviderMapping,
    SearchResults,
    Track,
    UniqueList,
)
from music_assistant_models.streamdetails import StreamDetails

from music_assistant.models.music_provider import MusicProvider

from .constants import (
    CONF_PLAYER_CLIENTS,
    DEFAULT_PLAYER_CLIENTS,
    DEFAULT_STREAM_URL_EXPIRATION,
    YTM_DOMAIN,
)

if TYPE_CHECKING:
    from music_assistant_models.config_entries import ProviderConfig
    from music_assistant_models.provider import ProviderManifest

    from music_assistant.mass import MusicAssistant
    from music_assistant.models import ProviderInstanceType

SUPPORTED_FEATURES = {
    ProviderFeature.SEARCH,
    ProviderFeature.ARTIST_ALBUMS,
    ProviderFeature.ARTIST_TOPTRACKS,
    ProviderFeature.SIMILAR_TRACKS,
}

_ALBUM_TYPES = {"single": AlbumType.SINGLE, "ep": AlbumType.EP, "album": AlbumType.ALBUM}
ARTIST_NAME_PREFIX = "name:"  # artists YouTube lists without a channel id
_SIZE_RE = re.compile(r"=w\d+-h\d+")
# generic suffixes on music-video titles, e.g. "Song (Official Audio)"
_VIDEO_SUFFIX_RE = re.compile(
    r"\s*[\(\[]\s*(?:official\s+)?(?:music\s+)?(?:audio|video|lyric\s+video|lyrics?|visuali[sz]er)\s*[\)\]]\s*$",
    re.IGNORECASE,
)


async def setup(
    mass: MusicAssistant, manifest: ProviderManifest, config: ProviderConfig
) -> ProviderInstanceType:
    """Initialize provider(instance) with given configuration."""
    return YTMusicAnonProvider(mass, manifest, config, SUPPORTED_FEATURES)


class YTMusicAnonProvider(MusicProvider):
    """Anonymous YouTube Music provider."""

    _ytm: ytmusicapi.YTMusic | None = None
    _yt_dlp_module: Any = None

    async def get_config_entries(self) -> tuple[ConfigEntry, ...]:
        """Return the options for this provider instance."""
        return (
            ConfigEntry(
                key=CONF_PLAYER_CLIENTS,
                type=ConfigEntryType.STRING,
                label="yt-dlp player clients",
                description="yt-dlp player client used to fetch streams (one is best: combining "
                "several was observed to return no audio). Change this if playback stops "
                "working after a YouTube change.",
                default_value=DEFAULT_PLAYER_CLIENTS,
                required=False,
            ),
        )

    @property
    def is_streaming_provider(self) -> bool:
        """Return True: the catalog is not the library."""
        return True

    # ---- helpers -------------------------------------------------------------------------

    def _client(self) -> ytmusicapi.YTMusic:
        if self._ytm is None:
            # signed out; always English so result shelf titles match ytmusicapi's filters
            self._ytm = ytmusicapi.YTMusic(language="en")
        return self._ytm

    def _mapping(self, item_id: str, url: str, *, audio: bool = False) -> ProviderMapping:
        return ProviderMapping(
            item_id=item_id,
            provider_domain=self.domain,
            provider_instance=self.instance_id,
            url=url,
            audio_format=AudioFormat(content_type=ContentType.M4A) if audio else AudioFormat(),
        )

    def _artist_mappings(
        self, artists: list[dict[str, Any]] | None
    ) -> UniqueList[Artist | ItemMapping]:
        """Map YouTube artists; ones without a channel id are resolved by name when opened."""
        result: UniqueList[Artist | ItemMapping] = UniqueList()
        for artist in artists or []:
            if not (name := artist.get("name")):
                continue
            artist_id = artist.get("id") or f"{ARTIST_NAME_PREFIX}{name}"
            result.append(self._item_mapping(MediaType.ARTIST, artist_id, name))
        return result

    async def _resolve_artist_id(self, prov_artist_id: str) -> str:
        """Return the real channel id for an artist id (resolving name: ids by search)."""
        if not prov_artist_id.startswith(ARTIST_NAME_PREFIX):
            return prov_artist_id
        name = prov_artist_id.removeprefix(ARTIST_NAME_PREFIX)
        try:
            results = await self._run(self._client().search, name, filter="artists", limit=5)
        except Exception as err:
            raise MediaNotFoundError(f"Artist {name} not found") from err
        for item in results:
            if (item.get("artist") or "").casefold() == name.casefold() and item.get("browseId"):
                return str(item["browseId"])
        if results and results[0].get("browseId"):
            return str(results[0]["browseId"])
        raise MediaNotFoundError(f"Artist {name} not found")

    def _item_mapping(self, media_type: MediaType, item_id: str, name: str) -> ItemMapping:
        return ItemMapping(
            media_type=media_type, item_id=item_id, provider=self.instance_id, name=name
        )

    @staticmethod
    def _images(thumbnails: list[dict[str, Any]] | None) -> UniqueList[MediaItemImage]:
        images: UniqueList[MediaItemImage] = UniqueList()
        for thumb in sorted(thumbnails or [], key=lambda t: t.get("width", 0), reverse=True):
            if not thumb.get("url"):
                continue
            url: str = thumb["url"]
            if "googleusercontent.com" in url or "ggpht.com" in url:
                # the API returns tiny (60-226px) variants; ask for a sharp one
                url = _SIZE_RE.sub("=w544-h544", url, count=1)
            images.append(
                MediaItemImage(
                    type=ImageType.THUMB,
                    path=url,
                    provider="builtin",  # remote url, no provider proxy needed
                    remotely_accessible=True,
                )
            )
        return images

    def _parse_artist(self, obj: dict[str, Any]) -> Artist:
        artist_id = obj.get("browseId") or obj.get("channelId") or obj.get("id")
        if not artist_id:
            raise InvalidDataError("Artist is missing an id")
        artist = Artist(
            item_id=artist_id,
            provider=self.instance_id,
            name=obj.get("artist") or obj.get("name") or obj.get("title") or "Unknown",
            provider_mappings={self._mapping(artist_id, f"{YTM_DOMAIN}/channel/{artist_id}")},
        )
        if thumbs := obj.get("thumbnails"):
            artist.metadata.images = self._images(thumbs)
        if description := obj.get("description"):
            artist.metadata.description = description
        return artist

    def _parse_album(self, obj: dict[str, Any], album_id: str | None = None) -> Album:
        album_id = album_id or obj.get("browseId")
        if not album_id:
            raise InvalidDataError("Album is missing an id")
        album = Album(
            item_id=album_id,
            provider=self.instance_id,
            name=obj.get("title") or obj.get("name") or "Unknown",
            provider_mappings={self._mapping(album_id, f"{YTM_DOMAIN}/browse/{album_id}")},
        )
        album.album_type = _ALBUM_TYPES.get(str(obj.get("type") or "").casefold(), AlbumType.ALBUM)
        if (year := str(obj.get("year") or "")).isdigit():
            album.year = int(year)
        if thumbs := obj.get("thumbnails"):
            album.metadata.images = self._images(thumbs)
        if "isExplicit" in obj:
            album.metadata.explicit = obj["isExplicit"]
        album.artists = self._artist_mappings(obj.get("artists"))
        return album

    def _parse_track(self, obj: dict[str, Any], track_number: int = 0) -> Track:
        video_id = obj.get("videoId")
        if not video_id:
            raise InvalidDataError("Track is missing videoId")
        track = Track(
            item_id=video_id,
            provider=self.instance_id,
            name=obj.get("title") or "Unknown",
            provider_mappings={
                self._mapping(video_id, f"{YTM_DOMAIN}/watch?v={video_id}", audio=True)
            },
            disc_number=1,
            track_number=obj.get("trackNumber") or track_number or 0,
        )
        track.artists = self._artist_mappings(obj.get("artists"))
        if not track.artists:
            raise InvalidDataError("Track is missing artists")
        if thumbs := obj.get("thumbnails"):
            track.metadata.images = self._images(thumbs)
        album = obj.get("album")
        if isinstance(album, dict) and album.get("id"):
            track.album = self._item_mapping(MediaType.ALBUM, album["id"], album["name"])
        if "isExplicit" in obj:
            track.metadata.explicit = obj["isExplicit"]
        for key in ("duration_seconds", "duration"):
            if str(obj.get(key, "")).isdigit():
                track.duration = int(obj[key])
                break
        return track

    def _parse_playlist(self, obj: dict[str, Any], playlist_id: str | None = None) -> Playlist:
        playlist_id = playlist_id or obj.get("playlistId") or obj.get("browseId")
        if not playlist_id:
            raise InvalidDataError("Playlist is missing an id")
        playlist_id = self._clean_playlist_id(playlist_id)
        author = obj.get("author")
        owner = (author.get("name") if isinstance(author, dict) else author) or "YouTube Music"
        playlist = Playlist(
            item_id=playlist_id,
            provider=self.instance_id,
            name=obj.get("title") or "Unknown",
            owner=owner,
            is_editable=False,
            provider_mappings={
                self._mapping(playlist_id, f"{YTM_DOMAIN}/playlist?list={playlist_id}")
            },
        )
        if thumbs := obj.get("thumbnails"):
            playlist.metadata.images = self._images(thumbs)
        return playlist

    @staticmethod
    def _clean_playlist_id(playlist_id: str) -> str:
        """Browse ids are the playlist id with a 'VL' prefix; use one form everywhere."""
        return playlist_id.removeprefix("VL")

    async def _run(self, func: Any, *args: Any, **kwargs: Any) -> Any:
        """Run a blocking ytmusicapi call in a thread."""
        return await asyncio.to_thread(func, *args, **kwargs)

    # ---- search / lookups ----------------------------------------------------------------

    async def search(
        self, search_query: str, media_types: list[MediaType], limit: int = 5
    ) -> SearchResults:
        """Search YouTube Music."""
        result = SearchResults()
        search_query = search_query.strip()
        if not search_query:
            return result
        filters = {
            MediaType.TRACK: "songs",
            MediaType.ALBUM: "albums",
            MediaType.ARTIST: "artists",
            MediaType.PLAYLIST: "playlists",
        }
        for media_type in media_types:
            if media_type not in filters:
                continue
            try:
                raw = await self._run(
                    self._client().search, search_query, filter=filters[media_type], limit=limit
                )
            except Exception as err:  # noqa: BLE001 - ytmusicapi raises many types
                self.logger.warning("Search failed for %s: %s", media_type, err)
                continue
            parsed: list[Any] = []
            for item in raw[:limit]:
                try:
                    if media_type == MediaType.TRACK:
                        parsed.append(self._parse_track(item))
                    elif media_type == MediaType.ALBUM:
                        parsed.append(self._parse_album(item))
                    elif media_type == MediaType.ARTIST:
                        parsed.append(self._parse_artist(item))
                    else:
                        parsed.append(self._parse_playlist(item))
                except InvalidDataError as err:
                    self.logger.debug("Skipping unparsable %s: %s", media_type, err)
            setattr(result, f"{media_type.value}s", parsed)
        return result

    async def get_track(self, prov_track_id: str) -> Track:
        """Get a track by videoId."""
        try:
            data = await self._run(
                self._client().get_watch_playlist, videoId=prov_track_id, limit=1
            )
        except Exception as err:
            raise MediaNotFoundError(f"Track {prov_track_id} not found") from err
        tracks = data.get("tracks") or []
        if not tracks or tracks[0].get("videoId") != prov_track_id:
            raise MediaNotFoundError(f"Track {prov_track_id} not found")
        return self._parse_track(self._prepare_watch_item(tracks[0]))

    async def get_album(self, prov_album_id: str) -> Album:
        """Get an album by browseId."""
        try:
            data = await self._run(self._client().get_album, prov_album_id)
        except Exception as err:
            raise MediaNotFoundError(f"Album {prov_album_id} not found") from err
        return self._parse_album(data, prov_album_id)

    async def get_album_tracks(self, prov_album_id: str) -> list[Track]:
        """Get the tracks of an album."""
        data = await self._run(self._client().get_album, prov_album_id)
        items = data.get("tracks") or []
        await self._use_audio_versions(data, items)
        album_ref = {"id": prov_album_id, "name": data.get("title", "")}
        tracks: list[Track] = []
        for idx, item in enumerate(items, 1):
            if not item.get("videoId"):
                continue
            item.setdefault("album", album_ref)
            item.setdefault("thumbnails", data.get("thumbnails"))
            try:
                tracks.append(self._parse_track(item, idx))
            except InvalidDataError:
                continue
        return tracks

    async def _use_audio_versions(self, album: dict[str, Any], items: list[dict[str, Any]]) -> None:
        """
        Swap an album's track ids for the audio-only versions, in place.

        The album listing links tracks to their music videos where one exists (for some
        releases every track points at the same video, with the wrong length). The album's
        audio playlist has the real per-track audio ids, as the YouTube Music app plays.
        """
        if not (playlist_id := album.get("audioPlaylistId")) or not items:
            return
        try:
            audio = await self._run(self._client().get_playlist, playlist_id, limit=None)
        except Exception as err:  # noqa: BLE001 - ytmusicapi raises many types
            self.logger.debug("Audio playlist %s unavailable: %s", playlist_id, err)
            return
        audio_tracks = audio.get("tracks") or []
        if len(audio_tracks) != len(items) or not all(t.get("videoId") for t in audio_tracks):
            return  # can't line them up safely, keep the listing as is
        for item, audio_item in zip(items, audio_tracks, strict=True):
            item["videoId"] = audio_item["videoId"]
            if audio_item.get("duration_seconds"):
                item["duration_seconds"] = audio_item["duration_seconds"]
            if "isAvailable" in audio_item:
                item["isAvailable"] = audio_item["isAvailable"]

    async def get_artist(self, prov_artist_id: str) -> Artist:
        """Get an artist by channelId."""
        channel_id = await self._resolve_artist_id(prov_artist_id)
        try:
            data = await self._run(self._client().get_artist, channel_id)
        except Exception as err:
            raise MediaNotFoundError(f"Artist {prov_artist_id} not found") from err
        data["channelId"] = prov_artist_id  # keep the id the caller used
        data["name"] = data.get("name") or "Unknown"
        return self._parse_artist(data)

    async def _get_artist_data(self, prov_artist_id: str) -> dict[str, Any]:
        channel_id = await self._resolve_artist_id(prov_artist_id)
        try:
            data: dict[str, Any] = await self._run(self._client().get_artist, channel_id)
        except Exception as err:
            raise MediaNotFoundError(f"Artist {prov_artist_id} not found") from err
        return data

    async def get_artist_albums(self, prov_artist_id: str) -> list[Album]:
        """Get albums for an artist."""
        data = await self._get_artist_data(prov_artist_id)
        albums: list[Album] = []
        seen: set[str] = set()
        for key in ("albums", "singles"):
            section = data.get(key) or {}
            items = section.get("results") or []
            if section.get("browseId") and section.get("params"):
                with suppress(Exception):  # fall back to the preview list
                    items = (
                        await self._run(
                            self._client().get_artist_albums,
                            section["browseId"],
                            section["params"],
                        )
                        or items
                    )
            for item in items:
                try:
                    album = self._parse_album(item)
                except InvalidDataError:
                    continue
                if album.item_id not in seen:
                    seen.add(album.item_id)
                    albums.append(album)
        return albums

    async def get_artist_toptracks(self, prov_artist_id: str) -> list[Track]:
        """Get top tracks for an artist."""
        data = await self._get_artist_data(prov_artist_id)
        tracks: list[Track] = []
        for item in (data.get("songs") or {}).get("results") or []:
            try:
                tracks.append(self._parse_track(item))
            except InvalidDataError:
                continue
        return tracks

    async def get_playlist(self, prov_playlist_id: str) -> Playlist:
        """Get a playlist."""
        try:
            data = await self._run(self._client().get_playlist, prov_playlist_id, limit=1)
        except Exception as err:
            raise MediaNotFoundError(f"Playlist {prov_playlist_id} not found") from err
        return self._parse_playlist(data, prov_playlist_id)

    async def get_playlist_tracks(self, prov_playlist_id: str, page: int = 0) -> list[Track]:
        """Get playlist tracks (all in one page)."""
        if page > 0:
            return []
        data = await self._run(self._client().get_playlist, prov_playlist_id, limit=None)
        tracks: list[Track] = []
        for idx, item in enumerate(data.get("tracks") or [], 1):
            if not item.get("videoId") or item.get("isAvailable") is False:
                continue
            try:
                track = self._parse_track(item, idx)
            except InvalidDataError:
                continue
            track.position = idx
            tracks.append(track)
        return tracks

    async def get_similar_tracks(self, prov_track_id: str, limit: int = 25) -> list[Track]:
        """Return the YouTube Music radio (endless mix) for a track."""
        try:
            data = await self._run(
                self._client().get_watch_playlist,
                videoId=prov_track_id,
                radio=True,
                limit=limit + 1,
            )
        except Exception as err:  # noqa: BLE001 - ytmusicapi raises many types
            self.logger.debug("Similar tracks failed for %s: %s", prov_track_id, err)
            return []
        tracks: list[Track] = []
        for item in data.get("tracks") or []:
            if item.get("videoId") == prov_track_id:
                continue
            try:
                tracks.append(self._parse_track(self._prepare_watch_item(item)))
            except InvalidDataError:
                continue
        return tracks[:limit]

    @staticmethod
    def _prepare_watch_item(item: dict[str, Any]) -> dict[str, Any]:
        """Normalize a watch-playlist item (as returned by get_watch_playlist) for parsing."""
        item["thumbnails"] = item.get("thumbnail") or item.get("thumbnails")
        if length := item.get("length"):
            item["duration_seconds"] = YTMusicAnonProvider._length_to_seconds(length)
        # song versions have clean titles; plain videos often carry "(Official Audio)" etc.
        if item.get("videoType") != "MUSIC_VIDEO_TYPE_ATV" and item.get("title"):
            item["title"] = _VIDEO_SUFFIX_RE.sub("", item["title"]) or item["title"]
        return item

    @staticmethod
    def _length_to_seconds(length: str) -> int:
        """Convert 'm:ss' / 'h:mm:ss' to seconds."""
        seconds = 0
        for part in str(length).split(":"):
            seconds = seconds * 60 + int(part) if part.isdigit() else seconds
        return seconds

    # ---- streaming -----------------------------------------------------------------------

    async def get_stream_details(self, item_id: str, media_type: MediaType) -> StreamDetails:
        """Resolve a fresh stream URL with yt-dlp. Never cache the result."""
        fmt = await asyncio.to_thread(self._extract_stream_format, item_id)
        url = fmt["url"]
        expiration = DEFAULT_STREAM_URL_EXPIRATION
        if (expire_ts := parse_qs(urlparse(url).query).get("expire", [None])[0]) and str(
            expire_ts
        ).isdigit():
            expiration = int(expire_ts) - int(time.time())
        audio_format = AudioFormat(
            content_type=ContentType.try_parse(fmt.get("audio_ext") or "") or ContentType.UNKNOWN
        )
        if str(fmt.get("audio_channels") or "").isdigit():
            audio_format.channels = int(fmt["audio_channels"])
        if fmt.get("asr"):
            audio_format.sample_rate = int(fmt["asr"])
        return StreamDetails(
            provider=self.instance_id,
            item_id=item_id,
            media_type=media_type,
            duration=int(fmt["_duration"]) if fmt.get("_duration") else None,
            audio_format=audio_format,
            stream_type=StreamType.HTTP,
            path=url,
            can_seek=True,
            allow_seek=True,
            expiration=expiration,
            # YouTube throttles delivery to roughly playback rate
            is_realtime=True,
        )

    def _extract_stream_format(self, video_id: str) -> dict[str, Any]:
        """Blocking: ask yt-dlp for the best audio format (runs in a thread)."""
        if self._yt_dlp_module is None:
            self._yt_dlp_module = importlib.import_module("yt_dlp")
        yt_dlp = self._yt_dlp_module
        clients = [
            c.strip()
            for c in str(
                self.config.get_value(CONF_PLAYER_CLIENTS) or DEFAULT_PLAYER_CLIENTS
            ).split(",")
            if c.strip()
        ]
        opts = {
            "quiet": True,
            "no_warnings": True,
            "extractor_args": {"youtube": {"player_client": clients, "skip": ["translated_subs"]}},
        }
        with yt_dlp.YoutubeDL(opts) as ydl:
            try:
                info = ydl.extract_info(f"{YTM_DOMAIN}/watch?v={video_id}", download=False)
            except yt_dlp.utils.DownloadError as err:
                raise UnplayableMediaError(err) from err
            selector = ydl.build_format_selector("m4a/bestaudio")
            chosen = next(selector({"formats": info["formats"]}), None)
        if not chosen or not chosen.get("url"):
            raise UnplayableMediaError("No audio stream found")
        result = dict(chosen)
        result["_duration"] = info.get("duration")
        return result

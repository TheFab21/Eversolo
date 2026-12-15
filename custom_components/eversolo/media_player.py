"""Media player platform for Eversolo."""

from __future__ import annotations

import asyncio
from collections.abc import Mapping
from html import escape
import json
from typing import Any

import aiohttp

from homeassistant.components.media_player import (
    ATTR_MEDIA_EXTRA,
    BrowseError,
    BrowseMedia,
    MediaClass,
    MediaPlayerDeviceClass,
    MediaPlayerEnqueue,
    MediaPlayerEntity,
    MediaPlayerEntityFeature,
    MediaPlayerState,
    MediaType,
    RepeatMode,
    SearchMedia,
    SearchMediaQuery,
    SearchError,
)
from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant, callback
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers.aiohttp_client import async_get_clientsession
from homeassistant.helpers.entity_platform import AddConfigEntryEntitiesCallback
from yarl import URL

from .api import (
    RB_CUSTOM,
    RB_FAVORITES,
    EversoloApiClientError,
    EversoloApiClientResponseError,
)
from .const import CONF_ARTWORK_LOOKUP, LOGGER
from .coordinator import EversoloDataUpdateCoordinator
from .dlna import EversoloDlnaError, async_play_stream
from .entity import EversoloEntity

STREAM_URL_SCHEMES = ("http://", "https://")
# The internet-radio app reports its stations with this source type.
RADIO_SOURCE_TYPE = 19
DEEZER_SEARCH_URL = "https://api.deezer.com/search"
DEEZER_TIMEOUT = 10
# Covers looked up, kept per track so a track is looked up once.
COVER_CACHE_SIZE = 200


def _text(value: Any) -> str | None:
    """Return a non-empty string, stripped, or None."""
    text = str(value).strip() if value is not None else ""
    return text or None


def _is_stream(value: Any) -> bool:
    """Return whether a value is a stream URL the device's players can take."""
    return isinstance(value, str) and value.strip().startswith(STREAM_URL_SCHEMES)


def _stream_key(url: str) -> str:
    """Return what identifies a stream, whatever the scheme or default port.

    The internet-radio directory lists many stations over http while a
    dashboard may name the same stream over https.
    """
    parsed = URL(url.strip())
    port = "" if parsed.is_default_port() else f":{parsed.port}"
    query = f"?{parsed.query_string}" if parsed.query_string else ""
    return f"{(parsed.host or '').lower()}{port}{parsed.path.rstrip('/')}{query}"


def _station_index(stations: list[dict[str, Any]], url: str) -> int | None:
    """Return the position of the station playing this stream, if listed."""
    wanted = _stream_key(url)
    for index, station in enumerate(stations):
        for key in ("url", "playableUrl"):
            value = station.get(key)
            if isinstance(value, str) and value and _stream_key(value) == wanted:
                return index
    return None


BASE_FEATURES = (
    MediaPlayerEntityFeature.TURN_OFF
    | MediaPlayerEntityFeature.SELECT_SOURCE
    | MediaPlayerEntityFeature.PLAY
    | MediaPlayerEntityFeature.PAUSE
    | MediaPlayerEntityFeature.VOLUME_SET
    | MediaPlayerEntityFeature.VOLUME_MUTE
    | MediaPlayerEntityFeature.VOLUME_STEP
    | MediaPlayerEntityFeature.PREVIOUS_TRACK
    | MediaPlayerEntityFeature.NEXT_TRACK
    | MediaPlayerEntityFeature.SEEK
    | MediaPlayerEntityFeature.REPEAT_SET
    | MediaPlayerEntityFeature.SHUFFLE_SET
    | MediaPlayerEntityFeature.BROWSE_MEDIA
    | MediaPlayerEntityFeature.SEARCH_MEDIA
    | MediaPlayerEntityFeature.PLAY_MEDIA
)

APP_ICON_STYLES = {
    "com.amazon.mp3": ("#00A8E1", "AM"),
    "com.apple.android.music": ("#FA243C", "♫"),
    "com.aspiro.tidal": ("#111111", "T"),
    "com.audials": ("#F26A21", "A"),
    "com.bbc.sounds": ("#F54997", "BBC"),
    "com.earthflare.anddroid.radioparadisewidget": ("#111111", "RP"),
    "com.eversolo.mycollection.app": ("#E33F50", "♥"),
    "com.prestomusic.app": ("#6F3FA0", "P"),
    "com.qobuz.music": ("#0070EF", "Q"),
    "com.rhapsody.napster": ("#2856FF", "N"),
    "com.spotify.music": ("#1DB954", "S"),
    "com.tunein.player": ("#14D8CC", "TI"),
    "com.yuriy.openradio": ("#617187", "OR"),
    "deezer.android.app": ("#A238FF", "D"),
    "net.programmierecke.radiodroid2": ("#EA4335", "R"),
}


async def async_setup_entry(
    _hass: HomeAssistant,
    entry: ConfigEntry[EversoloDataUpdateCoordinator],
    async_add_entities: AddConfigEntryEntitiesCallback,
) -> None:
    """Set up the Eversolo media player."""
    async_add_entities([EversoloMediaPlayer(entry.runtime_data)])


class EversoloMediaPlayer(EversoloEntity, MediaPlayerEntity):
    """Expose an Eversolo streamer as one rich Home Assistant media player."""

    _attr_device_class = MediaPlayerDeviceClass.RECEIVER
    _attr_name = None
    _attr_media_content_type = MediaType.MUSIC
    _attr_media_image_remotely_accessible = False

    def __init__(self, coordinator: EversoloDataUpdateCoordinator) -> None:
        """Initialize the media player."""
        super().__init__(coordinator)
        self._attr_unique_id = f"{coordinator.config_entry.entry_id}_media_player"
        # The last stream started from Home Assistant: its title and logo,
        # shown while the device names that station and has no artwork.
        self._started_stream: dict[str, str | None] | None = None
        # Deezer covers by (artist, title), None when none was found.
        self._covers: dict[tuple[str, str], str | None] = {}
        self._cover_lookups: set[tuple[str, str]] = set()

    @property
    def supported_features(self) -> MediaPlayerEntityFeature:
        """Return features supported by the current device."""
        features = BASE_FEATURES
        if self.coordinator.can_wake:
            features |= MediaPlayerEntityFeature.TURN_ON
        return features

    @property
    def available(self) -> bool:
        """Keep an offline player available only when Home Assistant can wake it."""
        return self.coordinator.can_wake or super().available

    @property
    def state(self) -> MediaPlayerState | None:
        """Return playback state."""
        if not self.coordinator.last_update_success:
            return MediaPlayerState.OFF if self.coordinator.can_wake else None
        raw = self._playback.get("state")
        try:
            state = int(raw)
        except TypeError:
            return MediaPlayerState.ON
        except ValueError:
            return MediaPlayerState.ON
        if state in (0, 1):
            return MediaPlayerState.IDLE
        if state == 3:
            return MediaPlayerState.PLAYING
        if state == 4:
            return MediaPlayerState.PAUSED
        return MediaPlayerState.ON

    @property
    def _playback(self) -> dict[str, Any]:
        """Return cached playback state."""
        return self.coordinator.data.get("music_control_state") or {}

    @property
    def _playing_music(self) -> dict[str, Any]:
        """Return cached local-library metadata."""
        return self._playback.get("playingMusic") or {}

    @property
    def _play_info(self) -> dict[str, Any]:
        """Return cached source-specific metadata."""
        return self._playback.get("everSoloPlayInfo") or {}

    @property
    def _audio_info(self) -> dict[str, Any]:
        """Return cached generic audio metadata."""
        return self._play_info.get("everSoloPlayAudioInfo") or {}

    @property
    def volume_level(self) -> float | None:
        """Return normalized volume."""
        volume = self._playback.get("volumeData") or {}
        current = volume.get("currenttVolume")
        maximum = volume.get("maxVolume")
        if current is None or not maximum:
            return None
        return max(0.0, min(1.0, float(current) / float(maximum)))

    @property
    def is_volume_muted(self) -> bool | None:
        """Return mute state."""
        return (self._playback.get("volumeData") or {}).get("isMute")

    @property
    def source(self) -> str | None:
        """Return the active input name using the device-provided index."""
        io_state = self.coordinator.data.get("input_output_state") or {}
        index = io_state.get("inputIndex")
        if not isinstance(index, int):
            return None
        for item in io_state.get("transformed_sources") or []:
            if int(item["index"]) == index:
                return str(item["title"])
        return None

    @property
    def source_list(self) -> list[str] | None:
        """Return inputs, favorites, playlists, and music apps as one list."""
        return [source["name"] for source in self._selectable_sources] or None

    @property
    def _selectable_sources(self) -> list[dict[str, Any]]:
        """Return everything Home Assistant can switch to by name."""
        data = self.coordinator.data
        return self.coordinator.client.transform_selectable_sources(
            data.get("input_output_state") or {},
            data.get("favorites") or [],
            data.get("song_lists") or [],
            data.get("streaming_apps") or [],
            data.get("play_queue") or [],
        )

    @property
    def media_title(self) -> str | None:
        """Return current title across local and streamed playback."""
        if radio := self._radio_metadata:
            return radio["track"] or radio["station"]
        return self._metadata_value("title", "songName", "audioTitle")

    @property
    def media_artist(self) -> str | None:
        """Return current artist."""
        if radio := self._radio_metadata:
            return radio["artist"]
        return self._metadata_value("artist", "artistName", "audioArtist")

    @property
    def media_album_name(self) -> str | None:
        """Return current album, the station on the internet-radio app."""
        if radio := self._radio_metadata:
            return radio["station"]
        return self._metadata_value("album", "albumName", "audioAlbum")

    @property
    def _radio_metadata(self) -> dict[str, str | None] | None:
        """Return the station, track and artist the internet-radio app plays.

        The app reports a station one field off: the station as the title,
        the track as the artist and the artist as the album (DMP-A6, firmware
        1.6.15 to 1.6.40: "RadioMonster.FM - Evergreens", "Sweet Sixteen",
        "Billy Idol"). None when something else plays.
        """
        if self._is_streaming_to_device:
            return None
        music = self._playing_music
        if music.get("sourceType") != RADIO_SOURCE_TYPE and not music.get("stationId"):
            return None
        return {
            "station": _text(music.get("title")),
            "track": _text(music.get("artist")),
            "artist": _text(music.get("album")),
        }

    @property
    def _is_streaming_to_device(self) -> bool:
        """Return whether something is being pushed to the device over DLNA.

        The firmware leaves `playingMusic` on the last queue item while a DLNA
        stream plays, so its title would name a station that stopped. The live
        audio block describes what is actually playing.
        """
        subtitle = str(self._play_info.get("playTypeSubtitle") or "")
        return subtitle.casefold() == "dlna" or self._playback.get("playType") == 7

    def _metadata_value(
        self, local_key: str, audio_key: str, bt_key: str
    ) -> str | None:
        """Read metadata from firmware-specific structures."""
        sources = (
            (self._audio_info.get(audio_key), self._playing_music.get(local_key))
            if self._is_streaming_to_device
            else (self._playing_music.get(local_key), self._audio_info.get(audio_key))
        )
        value = next((candidate for candidate in sources if candidate), None)
        if not value:
            value = (self._play_info.get("everSoloBtInInfo") or {}).get(bt_key)
        return str(value) if value else None

    @property
    def media_image_url(self) -> str | None:
        """Return a device-local artwork URL for Home Assistant to proxy."""
        if self._is_streaming_to_device:
            # Showing the stopped station's logo over a DLNA stream is worse
            # than showing nothing.
            album_url = self._audio_info.get("albumUrl")
            return str(album_url) if album_url else None
        if cover := self._radio_cover:
            return cover
        album_url = self._play_info.get("icon") or self._playing_music.get("albumArt")
        if album_url and str(album_url).startswith("http"):
            return str(album_url)
        if logo := self._started_stream_logo:
            return logo
        if album_url:
            return self.coordinator.client.create_image_url_by_path(str(album_url))
        song_id = self._playing_music.get("id")
        if song_id is not None:
            return self.coordinator.client.create_image_url_by_song_id(song_id)
        return None

    @property
    def media_image_remotely_accessible(self) -> bool:
        """Let the browser load an https image from the internet itself.

        Home Assistant fetches the others, the device's own images among
        them. Some image hosts refuse a server's request, as Wikimedia did
        for a station logo, where a browser gets the image.
        """
        url = self.media_image_url
        if not url or not url.startswith("https://"):
            return False
        return URL(url).host != self.coordinator.client.host

    @property
    def _artwork_lookup_enabled(self) -> bool:
        """Return whether radio covers are looked up on Deezer."""
        return bool(self.coordinator.config_entry.options.get(CONF_ARTWORK_LOOKUP))

    @property
    def _radio_track(self) -> tuple[str, str] | None:
        """Return the (artist, title) of the radio track playing, if both known."""
        radio = self._radio_metadata
        if not radio or not radio["artist"] or not radio["track"]:
            return None
        return (radio["artist"], radio["track"])

    @property
    def _radio_cover(self) -> str | None:
        """Return the Deezer cover found for the radio track playing."""
        if not self._artwork_lookup_enabled:
            return None
        track = self._radio_track
        return self._covers.get(track) if track else None

    @callback
    def _handle_coordinator_update(self) -> None:
        """Look up the cover of a new radio track, then update the state."""
        track = self._radio_track if self._artwork_lookup_enabled else None
        if (
            track
            and track not in self._covers
            and track not in self._cover_lookups
            and self.hass is not None
        ):
            self._cover_lookups.add(track)
            self.hass.async_create_background_task(
                self._async_look_up_cover(track), "eversolo radio cover lookup"
            )
        super()._handle_coordinator_update()

    async def _async_look_up_cover(self, track: tuple[str, str]) -> None:
        """Find a track's cover on Deezer, once, and show it."""
        try:
            cover = await self._async_deezer_cover(*track)
        finally:
            self._cover_lookups.discard(track)
        if len(self._covers) >= COVER_CACHE_SIZE:
            self._covers.pop(next(iter(self._covers)))
        self._covers[track] = cover
        if cover and self._radio_track == track:
            self.async_write_ha_state()

    async def _async_deezer_cover(self, artist: str, title: str) -> str | None:
        """Return the album cover of a track on Deezer, or None.

        The exact search comes first; a radio often credits several artists
        ("DJ GOJA & JASON DERULO & MELODY"), which Deezer lists apart, so a
        plain search follows.
        """
        session = async_get_clientsession(self.hass)
        for query in (f'artist:"{artist}" track:"{title}"', f"{artist} {title}"):
            try:
                async with asyncio.timeout(DEEZER_TIMEOUT):
                    response = await session.get(
                        DEEZER_SEARCH_URL, params={"q": query, "limit": 1}
                    )
                    response.raise_for_status()
                    result = await response.json(content_type=None)
            except (aiohttp.ClientError, TimeoutError, ValueError) as err:
                LOGGER.debug(
                    "Deezer cover lookup for %s - %s failed: %s", artist, title, err
                )
                return None
            for item in (result or {}).get("data") or []:
                album = item.get("album") or {}
                cover = album.get("cover_xl") or album.get("cover_big")
                if cover:
                    return str(cover)
        return None

    @property
    def _started_stream_logo(self) -> str | None:
        """Return the logo of the stream started here, while it is what plays.

        The internet-radio app shows a cover only when the stream sends one,
        so most stations play with none. The logo the dashboard gave is
        shown instead, but only while the device names that same station:
        a logo next to anything else would be wrong.
        """
        started = self._started_stream
        if not started or not started.get("logo"):
            return None
        if self.state not in (MediaPlayerState.PLAYING, MediaPlayerState.PAUSED):
            return None
        wanted = str(started["title"]).casefold().strip()
        shown = (self.media_title, self.media_album_name, self.media_artist)
        if any(value and str(value).casefold().strip() == wanted for value in shown):
            return str(started["logo"])
        return None

    @property
    def media_duration(self) -> float | None:
        """Return duration in seconds."""
        duration = self._playback.get("duration")
        return float(duration) / 1000 if duration else None

    @property
    def media_position(self) -> float | None:
        """Return position in seconds."""
        position = self._playback.get("position")
        return float(position) / 1000 if position is not None else None

    @property
    def media_position_updated_at(self):
        """Return the UTC timestamp of the last real-time update."""
        if self.state is MediaPlayerState.PLAYING:
            return self.coordinator.last_realtime_update
        return None

    @property
    def media_track(self) -> int | None:
        """Return one-based queue position."""
        index = self._playback.get("trackIndex")
        return index + 1 if isinstance(index, int) and index >= 0 else None

    @property
    def repeat(self) -> RepeatMode:
        """Return repeat mode."""
        mode = self._playback.get("loopModel")
        if mode == 1:
            return RepeatMode.ONE
        if mode == 0:
            return RepeatMode.ALL
        return RepeatMode.OFF

    @property
    def shuffle(self) -> bool:
        """Return whether queue shuffle is active."""
        return self._playback.get("loopModel") == 2

    @property
    def extra_state_attributes(self) -> dict[str, Any]:
        """Expose useful audiophile metadata without creating entity clutter."""
        output = self._play_info.get("everSoloPlayOutputInfo") or {}
        volume = self._playback.get("volumeData") or {}
        attributes = {
            "audio_format": self._playing_music.get("extension"),
            "sample_rate": self._playing_music.get("sampleRate"),
            "bit_depth": self._playing_music.get("bits"),
            "bitrate": self._playing_music.get("bitrate"),
            "channels": self._playing_music.get("channels"),
            "output_codec": output.get("outPutDecodec"),
            "output_sample_rate": output.get("outPutSampleRate"),
            "output_bit_depth": output.get("outPutBits"),
            "volume_display": volume.get("display"),
            "playback_source": self._play_info.get("playTypeSubtitle"),
            "dsp_active": self._playback.get("dspActive"),
            "eq_active": self._playback.get("eqActive"),
            "mqa_mode": self._playback.get("mqaMode"),
        }
        return {key: value for key, value in attributes.items() if value is not None}

    async def async_media_seek(self, position: float) -> None:
        """Seek to a position."""
        await self.coordinator.client.async_seek_time(round(position * 1000))
        await self.coordinator.async_request_refresh()

    async def async_turn_off(self) -> None:
        """Power off or enter standby according to the integration option."""
        await self.coordinator.async_power_off()

    async def async_turn_on(self) -> None:
        """Wake the device with a magic packet."""
        await self.coordinator.async_send_wol()

    async def async_toggle(self) -> None:
        """Wake a device that stopped answering, power down one that answers.

        Home Assistant decides this from the reported state, which would send
        a magic packet to a device reporting standby while it still answers
        its API. Whether the device answers is the better question.
        """
        if self.coordinator.last_update_success:
            await self.async_turn_off()
        else:
            await self.async_turn_on()

    async def async_set_volume_level(self, volume: float) -> None:
        """Set normalized volume."""
        maximum = int((self._playback.get("volumeData") or {}).get("maxVolume", 200))
        await self.coordinator.client.async_set_volume(round(volume * maximum))
        await self.coordinator.async_request_refresh()

    async def async_volume_up(self) -> None:
        """Increase volume."""
        await self.coordinator.client.async_volume_up()
        await self.coordinator.async_request_refresh()

    async def async_volume_down(self) -> None:
        """Decrease volume."""
        await self.coordinator.client.async_volume_down()
        await self.coordinator.async_request_refresh()

    async def async_mute_volume(self, mute: bool) -> None:
        """Mute or unmute."""
        await self.coordinator.client.async_set_mute(mute)
        await self.coordinator.async_request_refresh()

    async def async_select_source(self, source: str) -> None:
        """Select an input, a device favorite, a playlist, or a music app."""
        selected = self.coordinator.client.match_source(
            self._selectable_sources, source
        )
        if selected is None:
            raise HomeAssistantError(
                translation_domain="eversolo",
                translation_key="source_not_found",
                translation_placeholders={
                    "source": source,
                    "sources": ", ".join(self.source_list or []) or "none",
                },
            )
        item = selected["item"]
        try:
            if selected["kind"] == "input":
                await self.coordinator.client.async_set_input(
                    int(item["index"]), str(item["tag"])
                )
                await self.coordinator.async_refresh_settings()
                return
            if selected["kind"] == "queue" and _is_stream(item.get("url")):
                # A station of the internet-radio queue: playQueueMusic answers
                # it with success and plays nothing, so it goes the way a
                # stream sent to play_media goes.
                await self._async_play_stream(
                    str(item["url"]), {"title": item.get("title") or selected["name"]}
                )
                return
            if selected["kind"] == "queue":
                await self.coordinator.client.async_play_queue_item(
                    int(selected["index"])
                )
            elif selected["kind"] == "app":
                await self.coordinator.client.async_open_app(str(item["packageName"]))
            elif selected["kind"] == "playlist":
                await self._async_play_playlist(item.get("id", item.get("songListId")))
            else:
                await self.coordinator.client.async_play_library_item(item)
        except (EversoloApiClientError, KeyError, TypeError, ValueError) as err:
            raise HomeAssistantError(
                translation_domain="eversolo",
                translation_key="source_select_failed",
                translation_placeholders={"source": source, "error": str(err)},
            ) from err
        await self.coordinator.async_request_refresh()

    async def _async_play_playlist(self, playlist_id: str | int | None) -> None:
        """Start a local playlist from its first track."""
        if playlist_id is None:
            raise HomeAssistantError("The Eversolo playlist has no identifier")
        tracks = await self.coordinator.client.async_get_song_list_musics(playlist_id)
        if not tracks:
            raise HomeAssistantError("The selected Eversolo playlist is empty")
        await self.coordinator.client.async_play_library_item(
            tracks[0], context_id=playlist_id, track_index=0
        )

    async def async_media_play_pause(self) -> None:
        """Toggle play/pause."""
        await self.coordinator.client.async_toggle_play_pause()
        await self.coordinator.async_request_refresh()

    async def async_media_play(self) -> None:
        """Resume playback."""
        if self.state is not MediaPlayerState.PLAYING:
            await self.async_media_play_pause()

    async def async_media_pause(self) -> None:
        """Pause playback."""
        if self.state is MediaPlayerState.PLAYING:
            await self.async_media_play_pause()

    async def async_media_next_track(self) -> None:
        """Play next track."""
        await self.coordinator.client.async_next_title()
        await self.coordinator.async_request_refresh()

    async def async_media_previous_track(self) -> None:
        """Play previous track."""
        await self.coordinator.client.async_previous_title()
        await self.coordinator.async_request_refresh()

    async def async_set_repeat(self, repeat: RepeatMode | str) -> None:
        """Set repeat mode."""
        mode = {RepeatMode.OFF: 3, RepeatMode.ONE: 1, RepeatMode.ALL: 0}.get(
            RepeatMode(repeat), 3
        )
        await self.coordinator.client.async_set_loop_mode(mode)
        await self.coordinator.async_request_refresh()

    async def async_set_shuffle(self, shuffle: bool) -> None:
        """Enable or disable shuffle."""
        await self.coordinator.client.async_set_loop_mode(2 if shuffle else 0)
        await self.coordinator.async_request_refresh()

    async def async_browse_media(
        self,
        media_content_type: str | None = None,
        media_content_id: str | None = None,
    ) -> BrowseMedia:
        """Browse queue, favorites, and local playlists."""
        del media_content_type
        try:
            request = self._decode_media_id(media_content_id)
            kind = request.get("kind", "root")
            if kind == "favorites":
                return self._tracks_browser(
                    "Favorites",
                    "favorites",
                    await self.coordinator.client.async_get_favorites(),
                )
            if kind == "queue":
                return self._tracks_browser(
                    "Play queue",
                    "queue",
                    await self.coordinator.client.async_get_play_queue(),
                )
            if kind == "apps":
                return self._apps_browser(
                    await self.coordinator.client.async_get_streaming_apps()
                )
            if kind == "playlists":
                return self._playlists_browser(
                    await self.coordinator.client.async_get_song_lists()
                )
            if kind == "playlist":
                playlist_id = request["id"]
                tracks = await self.coordinator.client.async_get_song_list_musics(
                    playlist_id
                )
                return self._tracks_browser(
                    str(request.get("title", "Playlist")),
                    "playlist_track",
                    tracks,
                    context_id=playlist_id,
                )
        except (EversoloApiClientError, KeyError, TypeError, ValueError) as err:
            raise BrowseError(f"Could not browse Eversolo library: {err}") from err
        return self._root_browser()

    async def async_search_media(self, query: SearchMediaQuery) -> SearchMedia:
        """Search the local Eversolo library."""
        if (
            query.media_filter_classes
            and MediaClass.MUSIC not in query.media_filter_classes
        ):
            return SearchMedia(result=[])
        try:
            tracks = await self.coordinator.client.async_search_music(
                query.search_query
            )
        except EversoloApiClientError as err:
            raise SearchError(f"Could not search Eversolo library: {err}") from err
        return SearchMedia(
            result=[
                self._track_item("library_track", track, index)
                for index, track in enumerate(tracks)
            ]
        )

    async def async_play_media(
        self,
        media_type: str,
        media_id: str,
        enqueue: MediaPlayerEnqueue | None = None,
        announce: bool | None = None,
        **kwargs: Any,
    ) -> None:
        """Play a stream URL, or a queue, favorite, search, or playlist item."""
        del media_type, enqueue, announce
        if isinstance(media_id, str) and media_id.startswith(STREAM_URL_SCHEMES):
            await self._async_play_stream(media_id, kwargs.get(ATTR_MEDIA_EXTRA) or {})
            return
        try:
            request = self._decode_media_id(media_id)
        except (TypeError, ValueError) as err:
            raise HomeAssistantError(
                translation_domain="eversolo",
                translation_key="media_id_not_supported",
                translation_placeholders={"media_id": str(media_id)},
            ) from err
        try:
            if request.get("kind") == "app":
                await self.coordinator.client.async_open_app(request["package_name"])
            elif request.get("kind") == "queue_track":
                await self.coordinator.client.async_play_queue_item(
                    int(request["index"])
                )
            elif request.get("kind") == "playlist":
                await self._async_play_playlist(request["id"])
            else:
                await self.coordinator.client.async_play_library_item(
                    request["item"],
                    context_id=request.get("context_id"),
                    track_index=int(request.get("index", 0)),
                )
        except (EversoloApiClientError, KeyError, TypeError, ValueError) as err:
            raise HomeAssistantError(f"Could not play Eversolo media: {err}") from err
        await self.coordinator.async_request_refresh()

    async def _async_play_stream(self, url: str, extra: Mapping[str, Any]) -> None:
        """Play a stream URL, on the device's own players before its DLNA renderer.

        The title and logo come from the call's ``extra``, under the keys Home
        Assistant's own DLNA integration reads: ``title`` and ``thumb``. The
        players are tried in turn, each only if the one before failed:

        1. The internet-radio app, the only one that shows the artist and
           title a stream carries. The station is looked up by its stream in
           the favorites, then in the custom stations, and added to the
           custom stations if neither has it.
        2. The TuneIn app, as a custom-URL station: the device's own player
           too, in full quality, but showing the station name only.
        3. The DLNA renderer, announced as a radio station.
        """
        title = str(extra.get("title") or url)
        logo = str(extra["thumb"]) if extra.get("thumb") else None
        errors: list[str] = []
        for player, play in (
            ("internet radio", self._async_play_with_internet_radio),
            ("TuneIn", self._async_play_with_tunein),
            ("DLNA", self._async_play_with_dlna),
        ):
            try:
                await play(url, title, logo)
            except (EversoloApiClientError, EversoloDlnaError) as err:
                errors.append(f"{player}: {err}")
                continue
            self._started_stream = {"title": title, "logo": logo}
            await self.coordinator.async_request_refresh()
            return
        raise HomeAssistantError(
            translation_domain="eversolo",
            translation_key="stream_play_failed",
            translation_placeholders={"url": url, "error": "; ".join(errors)},
        )

    async def _async_play_with_internet_radio(
        self, url: str, title: str, logo: str | None
    ) -> None:
        """Play the stream as a station of the internet-radio app.

        The device plays a station by its position in the list it was last
        asked for, so the list a station is played from is always the last
        one read.
        """
        client = self.coordinator.client
        for list_type in (RB_FAVORITES, RB_CUSTOM):
            stations = await client.async_get_rb_stations(list_type)
            index = _station_index(stations, url)
            if index is not None:
                break
        else:
            await client.async_add_rb_station(title, url, logo)
            list_type = RB_CUSTOM
            stations = await client.async_get_rb_stations(RB_CUSTOM)
            index = _station_index(stations, url)
            if index is None:
                raise EversoloApiClientResponseError(
                    "The station was added but is not in the first page of the "
                    "custom stations"
                )
        await client.async_play_rb_station(
            list_type, str(stations[index]["stationuuid"]), index
        )

    async def _async_play_with_tunein(
        self, url: str, title: str, logo: str | None
    ) -> None:
        """Play the stream as a TuneIn custom-URL station."""
        await self.coordinator.client.async_play_tunein_url(url, title, logo)

    async def _async_play_with_dlna(
        self, url: str, title: str, logo: str | None
    ) -> None:
        """Play the stream through the DLNA renderer, as a radio station.

        Every description URL Home Assistant knows for the device is tried in
        turn, so an address left stale by a port change does not stop it.
        """
        locations = await self.coordinator.async_dlna_locations()
        if not locations:
            raise EversoloDlnaError(
                "Home Assistant has not discovered the DLNA renderer of "
                f"{self.coordinator.client.host}"
            )
        session = async_get_clientsession(self.hass)
        errors: list[str] = []
        for location in locations:
            try:
                await async_play_stream(session, location, url, title, logo)
            except EversoloDlnaError as err:
                errors.append(str(err))
                continue
            return
        raise EversoloDlnaError("; ".join(errors))

    async def async_get_browse_image(
        self,
        media_content_type: str,
        media_content_id: str,
        media_image_id: str | None = None,
    ) -> tuple[bytes | None, str | None]:
        """Proxy local album art without accepting arbitrary URLs."""
        del media_content_type, media_content_id
        if media_image_id is None:
            return None, None
        if media_image_id.startswith("{"):
            image_request = self._decode_media_id(media_image_id)
            if image_request.get("kind") == "app_icon":
                package_name = str(image_request.get("package_name") or "")
                title = str(image_request.get("title") or package_name or "App")
                if package_name in APP_ICON_STYLES:
                    return self._generated_app_icon(package_name, title)
                icon_path = str(image_request.get("path") or "")
                if icon_path.startswith("/"):
                    try:
                        return await self.coordinator.client.async_get_image(
                            self.coordinator.client.create_image_url_by_path(icon_path)
                        )
                    except EversoloApiClientError:
                        pass
                if package_name:
                    try:
                        return await self.coordinator.client.async_get_app_icon(
                            package_name
                        )
                    except EversoloApiClientError:
                        pass
                return self._generated_app_icon(package_name, title)
        if media_image_id.startswith("app:"):
            package_name = media_image_id.removeprefix("app:")
            if not package_name:
                return None, None
            return await self.coordinator.client.async_get_app_icon(package_name)
        if media_image_id.startswith("path:"):
            icon_path = media_image_id.removeprefix("path:")
            if not icon_path:
                return None, None
            icon_url = (
                icon_path
                if icon_path.startswith(("http://", "https://"))
                else self.coordinator.client.create_image_url_by_path(icon_path)
            )
            return await self.coordinator.client.async_get_image(icon_url)
        if not media_image_id.isdigit():
            return None, None
        return await self.coordinator.client.async_get_image(
            self.coordinator.client.create_image_url_by_song_id(media_image_id)
        )

    def _root_browser(self) -> BrowseMedia:
        """Return the Eversolo library root."""
        return BrowseMedia(
            media_class=MediaClass.APP,
            media_content_id=self._encode_media_id({"kind": "root"}),
            media_content_type="eversolo",
            title="Eversolo",
            can_play=False,
            can_expand=True,
            can_search=True,
            children=[
                BrowseMedia(
                    media_class=MediaClass.DIRECTORY,
                    media_content_id=self._encode_media_id({"kind": kind}),
                    media_content_type="eversolo",
                    title=title,
                    can_play=False,
                    can_expand=True,
                )
                for kind, title in (
                    ("apps", "Music apps & service favorites"),
                    ("favorites", "Favorites"),
                    ("playlists", "Playlists"),
                    ("queue", "Play queue"),
                )
            ],
        )

    def _apps_browser(self, apps: list[dict[str, Any]]) -> BrowseMedia:
        """Return installed streaming applications and Eversolo favorites."""
        children = []
        for app in apps:
            package_name = str(app.get("packageName") or "")
            if not package_name:
                continue
            media_id = self._encode_media_id(
                {"kind": "app", "package_name": package_name}
            )
            icon_path = next(
                (
                    str(app[key])
                    for key in (
                        "icon",
                        "iconUrl",
                        "iconPath",
                        "appIcon",
                        "logo",
                        "image",
                    )
                    if app.get(key)
                ),
                None,
            )
            children.append(
                BrowseMedia(
                    media_class=MediaClass.MUSIC,
                    media_content_id=media_id,
                    media_content_type=MediaType.MUSIC,
                    title=str(app.get("label") or package_name),
                    can_play=True,
                    can_expand=False,
                    thumbnail=self.get_browse_image_url(
                        MediaType.MUSIC,
                        media_id,
                        self._encode_media_id(
                            {
                                "kind": "app_icon",
                                "package_name": package_name,
                                "title": str(app.get("label") or package_name),
                                "path": icon_path,
                            }
                        ),
                    ),
                )
            )
        return BrowseMedia(
            media_class=MediaClass.DIRECTORY,
            media_content_id=self._encode_media_id({"kind": "apps"}),
            media_content_type="eversolo",
            title="Music apps & service favorites",
            can_play=False,
            can_expand=True,
            children=children,
        )

    @staticmethod
    def _generated_app_icon(package_name: str, title: str) -> tuple[bytes, str]:
        """Create a clean deterministic fallback icon without external requests."""
        color, glyph = APP_ICON_STYLES.get(
            package_name,
            ("#34495E", "".join(word[:1] for word in title.split()[:2]).upper() or "♪"),
        )
        font_size = 92 if len(glyph) <= 2 else 64
        svg = f"""<svg xmlns="http://www.w3.org/2000/svg" width="256" height="256" viewBox="0 0 256 256">
<rect width="256" height="256" rx="48" fill="{color}"/>
<circle cx="128" cy="128" r="84" fill="#ffffff" fill-opacity="0.12"/>
<text x="128" y="151" text-anchor="middle" font-family="Arial, sans-serif" font-size="{font_size}" font-weight="700" fill="#ffffff">{escape(glyph)}</text>
</svg>"""
        return svg.encode(), "image/svg+xml"

    def _playlists_browser(self, playlists: list[dict[str, Any]]) -> BrowseMedia:
        """Return a playlist directory."""
        children = []
        for playlist in playlists:
            client = self.coordinator.client
            playlist_id = client.library_item_id(playlist)
            if playlist_id is None:
                continue
            title = str(client.library_item_name(playlist) or playlist_id)
            children.append(
                BrowseMedia(
                    media_class=MediaClass.PLAYLIST,
                    media_content_id=self._encode_media_id(
                        {"kind": "playlist", "id": playlist_id, "title": title}
                    ),
                    media_content_type=MediaType.PLAYLIST,
                    title=title,
                    can_play=True,
                    can_expand=True,
                )
            )
        return BrowseMedia(
            media_class=MediaClass.DIRECTORY,
            media_content_id=self._encode_media_id({"kind": "playlists"}),
            media_content_type="eversolo",
            title="Playlists",
            can_play=False,
            can_expand=True,
            children=children,
        )

    def _tracks_browser(
        self,
        title: str,
        kind: str,
        tracks: list[dict[str, Any]],
        *,
        context_id: str | int | None = None,
    ) -> BrowseMedia:
        """Return a track directory."""
        return BrowseMedia(
            media_class=MediaClass.DIRECTORY,
            media_content_id=self._encode_media_id(
                {"kind": "playlist", "id": context_id, "title": title}
                if context_id is not None
                else {"kind": kind}
            ),
            media_content_type="eversolo",
            title=title,
            can_play=False,
            can_expand=True,
            children=[
                self._track_item(kind, track, index, context_id=context_id)
                for index, track in enumerate(tracks)
            ],
        )

    def _track_item(
        self,
        kind: str,
        track: dict[str, Any],
        index: int,
        *,
        context_id: str | int | None = None,
    ) -> BrowseMedia:
        """Build a playable media-browser track."""
        song_id = track.get("musicId", track.get("id"))
        media_id = (
            {"kind": "queue_track", "index": index}
            if kind == "queue"
            else {
                "kind": "library_track",
                "item": track,
                "index": index,
                "context_id": context_id,
            }
        )
        title = str(track.get("title") or track.get("name") or f"Track {index + 1}")
        artist = track.get("artist") or track.get("artistName")
        if artist:
            title = f"{title} — {artist}"
        return BrowseMedia(
            media_class=MediaClass.MUSIC,
            media_content_id=self._encode_media_id(media_id),
            media_content_type=MediaType.MUSIC,
            title=title,
            can_play=True,
            can_expand=False,
            thumbnail=(
                self.get_browse_image_url(
                    MediaType.MUSIC,
                    self._encode_media_id(media_id),
                    str(song_id),
                )
                if song_id is not None and str(song_id).isdigit()
                else None
            ),
        )

    @staticmethod
    def _encode_media_id(value: Mapping[str, Any]) -> str:
        """Encode a self-contained media browser identifier."""
        return json.dumps(value, ensure_ascii=False, separators=(",", ":"))

    @staticmethod
    def _decode_media_id(media_id: str | None) -> dict[str, Any]:
        """Decode a media browser identifier."""
        if not media_id:
            return {"kind": "root"}
        decoded = json.loads(media_id)
        if not isinstance(decoded, dict):
            raise TypeError("Invalid media identifier")
        return decoded

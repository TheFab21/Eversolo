"""Tests for what Home Assistant shows while the internet-radio app plays."""

from __future__ import annotations

from unittest.mock import AsyncMock, MagicMock, patch

import aiohttp
import pytest

pytest.importorskip("homeassistant")

from homeassistant.components.media_player import MediaPlayerState

from custom_components.eversolo import media_player
from custom_components.eversolo.const import CONF_ARTWORK_LOOKUP

HOST = "172.22.22.128"
DEEZER_COVER = (
    "https://cdn-images.dzcdn.net/images/cover/abc/1000x1000-000000-80-0-0.jpg"
)

# Shortened from a DMP-A6's getState (firmware 1.6.15) on the internet-radio
# app: the station as the title, the track as the artist, the artist as the
# album.
RADIO_MONSTER = {
    "state": 3,
    "playType": 5,
    "playingMusic": {
        "title": "RadioMonster.FM - Evergreens",
        "artist": "Sweet Sixteen",
        "album": "Billy Idol",
        "sourceType": 19,
        "stationId": "33c4c928-1158-42db-a85c-5985e5ee635e",
        "albumArt": "https://www.radiomonster.fm/evergreens-100x100.png",
    },
    "everSoloPlayInfo": {"playTypeSubtitle": "LOCAL", "playType": 5},
}


def _player(playback: dict, *, lookup: bool = False):
    """Return a media player whose device reports this playback state."""
    coordinator = MagicMock()
    coordinator.config_entry.entry_id = "entry"
    coordinator.config_entry.title = "DMP-A6"
    coordinator.config_entry.options = {CONF_ARTWORK_LOOKUP: lookup}
    coordinator.device_info = {"model": "DMP-A6", "net_mac": "80:0a:80:5f:53:7a"}
    coordinator.client.host = HOST
    coordinator.client.create_image_url_by_path = lambda path: (
        f"http://{HOST}:9529{path}"
    )
    coordinator.last_update_success = True
    coordinator.data = {"music_control_state": playback}
    player = media_player.EversoloMediaPlayer(coordinator)
    player.hass = MagicMock()
    player.async_write_ha_state = MagicMock()
    return player


def _radio(**music) -> dict:
    """Return the internet-radio state with these playingMusic fields."""
    return {**RADIO_MONSTER, "playingMusic": {**RADIO_MONSTER["playingMusic"], **music}}


def test_radio_fields_are_put_back_in_place() -> None:
    """Track as title, its artist as artist, the station as album."""
    player = _player(RADIO_MONSTER)

    assert player.state is MediaPlayerState.PLAYING
    assert player.media_title == "Sweet Sixteen"
    assert player.media_artist == "Billy Idol"
    assert player.media_album_name == "RadioMonster.FM - Evergreens"


def test_a_station_without_track_names_itself() -> None:
    """FIP sends no track: the station is the title, and the album."""
    player = _player(_radio(title="FIP", artist="", album=""))

    assert player.media_title == "FIP"
    assert player.media_artist is None
    assert player.media_album_name == "FIP"


def test_local_tracks_keep_their_fields() -> None:
    """Only the internet-radio app is read one field off."""
    player = _player(
        {
            "state": 3,
            "playingMusic": {
                "title": "Cherish",
                "artist": "Kool",
                "album": "Emergency",
            },
            "everSoloPlayInfo": {"playTypeSubtitle": "LOCAL"},
        }
    )

    assert (player.media_title, player.media_artist, player.media_album_name) == (
        "Cherish",
        "Kool",
        "Emergency",
    )


def test_an_https_logo_is_loaded_by_the_browser() -> None:
    """Wikimedia refused Home Assistant's request for a station logo."""
    player = _player(_radio(albumArt="https://upload.wikimedia.org/logo.png"))

    assert player.media_image_url == "https://upload.wikimedia.org/logo.png"
    assert player.media_image_remotely_accessible is True


def test_device_and_plain_http_images_go_through_home_assistant() -> None:
    """A browser on an https dashboard would block an http image."""
    assert (
        _player(
            _radio(albumArt="http://example.org/logo.png")
        ).media_image_remotely_accessible
        is False
    )
    local = _player(_radio(albumArt="/ZidooMusicControl/v2/getImage?id=1"))
    assert local.media_image_url.startswith(f"http://{HOST}")
    assert local.media_image_remotely_accessible is False


def _deezer(*answers):
    """Return a session whose searches answer these JSON bodies in turn."""
    responses = []
    for answer in answers:
        response = MagicMock()
        response.raise_for_status = MagicMock()
        response.json = AsyncMock(return_value=answer)
        responses.append(response)
    session = MagicMock()
    session.get = AsyncMock(side_effect=responses)
    return session


async def test_cover_is_looked_up_once_per_track_when_enabled() -> None:
    """The Deezer cover replaces the station logo for that track."""
    player = _player(RADIO_MONSTER, lookup=True)
    session = _deezer({"data": [{"album": {"cover_xl": DEEZER_COVER}}]})
    tasks = []
    player.hass.async_create_background_task = lambda coro, name: tasks.append(coro)

    with patch.object(media_player, "async_get_clientsession", return_value=session):
        player._handle_coordinator_update()
        player._handle_coordinator_update()
        assert len(tasks) == 1
        await tasks[0]
        player._handle_coordinator_update()

    assert len(tasks) == 1
    query = session.get.await_args.kwargs["params"]["q"]
    assert query == 'artist:"Billy Idol" track:"Sweet Sixteen"'
    assert player.media_image_url == DEEZER_COVER
    assert player.media_image_remotely_accessible is True
    player.async_write_ha_state.assert_called()


async def test_a_loose_search_follows_an_empty_exact_one() -> None:
    """Radios credit several artists in one field, Deezer lists them apart."""
    player = _player(
        _radio(artist="MI CHICO", album="DJ GOJA & JASON DERULO & MELODY"), lookup=True
    )
    session = _deezer({"data": []}, {"data": [{"album": {"cover_big": DEEZER_COVER}}]})

    with patch.object(media_player, "async_get_clientsession", return_value=session):
        await player._async_look_up_cover(player._radio_track)

    assert session.get.await_count == 2
    assert session.get.await_args.kwargs["params"]["q"] == (
        "DJ GOJA & JASON DERULO & MELODY MI CHICO"
    )
    assert player.media_image_url == DEEZER_COVER


async def test_a_failed_lookup_keeps_the_station_logo() -> None:
    """Deezer unreachable: the device's logo stays, and it is not retried."""
    player = _player(RADIO_MONSTER, lookup=True)
    session = MagicMock()
    session.get = AsyncMock(side_effect=aiohttp.ClientError("unreachable"))

    with patch.object(media_player, "async_get_clientsession", return_value=session):
        await player._async_look_up_cover(player._radio_track)

    assert player.media_image_url == RADIO_MONSTER["playingMusic"]["albumArt"]
    assert player._radio_track in player._covers


def test_nothing_is_looked_up_when_the_option_is_off() -> None:
    """Off by default: nothing playing leaves the house."""
    player = _player(RADIO_MONSTER)
    player.hass.async_create_background_task = MagicMock()

    player._handle_coordinator_update()

    player.hass.async_create_background_task.assert_not_called()
    assert player.media_image_url == RADIO_MONSTER["playingMusic"]["albumArt"]

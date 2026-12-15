"""Tests for playing a stream URL on the Eversolo, native players first."""

from __future__ import annotations

import sys
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, PropertyMock, patch

import pytest

pytest.importorskip("homeassistant")

from homeassistant.components.media_player import MediaPlayerState
from homeassistant.exceptions import HomeAssistantError

from custom_components.eversolo import media_player
from custom_components.eversolo.api import (
    RB_CUSTOM,
    RB_FAVORITES,
    EversoloApiClientCommunicationError,
    EversoloApiClientUnsupportedError,
)
from custom_components.eversolo.coordinator import EversoloDataUpdateCoordinator
from custom_components.eversolo.dlna import EversoloDlnaError

HOST = "172.22.22.128"
OPTION_MUSIQUE = "http://stream.srg-ssr.ch/m/option-musique/aacp_96"
OPTION_MUSIQUE_LOGO = "https://example.org/option-musique.png"
FIP_AAC = "http://icecast.radiofrance.fr/fip-hifi.aac"
LOCATION = f"http://{HOST}:1639/description.xml"

# Shortened from a DMP-A6's answers (firmware 1.6.40): the favorites hold
# radio-browser stations, the custom list the stations added by URL.
FAVORITES = [
    {
        "id": 8,
        "name": "RTS Option Musique",
        "stationuuid": "9607cc5d-0601-11e8-ae97-52543be04c81",
        "url": "http://stream.srg-ssr.ch/option-musique/mp3_128.m3u",
    },
    {
        "id": 6,
        "name": "Radio Paradise Main Mix (EU) 320k AAC",
        "stationuuid": "9617a958-0601-11e8-ae97-52543be04c81",
        "url": "http://stream-uk1.radioparadise.com/aac-320",
    },
    {
        "id": 3,
        "name": "FIP",
        "stationuuid": "932eb148-e6f6-11e9-a96c-52543be04c81",
        "url": FIP_AAC,
    },
]
CUSTOM_OPTION_MUSIQUE = {
    "id": 9,
    "custom": True,
    "name": "RTS Option Musique",
    "stationuuid": "1798004986606",
    "url": OPTION_MUSIQUE,
}


def _player(
    favorites: list | None = None,
    custom: list | None = None,
    locations: list[str] | None = None,
) -> media_player.EversoloMediaPlayer:
    """Return a media player whose device lists the given stations."""
    coordinator = MagicMock()
    coordinator.config_entry.entry_id = "entry"
    coordinator.config_entry.title = "DMP-A6"
    coordinator.device_info = {"model": "DMP-A6", "net_mac": "80:0a:80:5f:53:7a"}
    coordinator.client.host = HOST
    lists = {RB_FAVORITES: list(favorites or []), RB_CUSTOM: list(custom or [])}
    coordinator.client.async_get_rb_stations = AsyncMock(
        side_effect=lambda list_type: list(lists[list_type])
    )

    async def add(name, url, icon):
        station = {"stationuuid": "1798004999999", "name": name, "url": url}
        lists[RB_CUSTOM].append(station)
        return station

    coordinator.client.async_add_rb_station = AsyncMock(side_effect=add)
    coordinator.client.async_play_rb_station = AsyncMock()
    coordinator.client.async_play_tunein_url = AsyncMock()
    coordinator.async_dlna_locations = AsyncMock(
        return_value=[LOCATION] if locations is None else locations
    )
    coordinator.async_request_refresh = AsyncMock()
    player = media_player.EversoloMediaPlayer(coordinator)
    player.hass = MagicMock()
    return player


@pytest.fixture
def play_stream():
    """Replace the DLNA network call and the session lookup."""
    with (
        patch.object(media_player, "async_get_clientsession"),
        patch.object(media_player, "async_play_stream", AsyncMock()) as mocked,
    ):
        yield mocked


def _lists_read(player) -> list[int]:
    """Return the internet-radio lists read, in order."""
    client = player.coordinator.client
    return [call.args[0] for call in client.async_get_rb_stations.await_args_list]


async def test_a_favorite_plays_from_the_favorites(play_stream) -> None:
    """A stream already among the favorites plays from there, nothing added."""
    player = _player(favorites=FAVORITES)

    await player.async_play_media("music", FIP_AAC, extra={"title": "FIP"})

    client = player.coordinator.client
    client.async_play_rb_station.assert_awaited_once_with(
        RB_FAVORITES, "932eb148-e6f6-11e9-a96c-52543be04c81", 2
    )
    assert _lists_read(player) == [RB_FAVORITES]
    client.async_add_rb_station.assert_not_awaited()
    client.async_play_tunein_url.assert_not_awaited()
    play_stream.assert_not_awaited()
    player.coordinator.async_request_refresh.assert_awaited_once()


async def test_a_favorite_is_found_over_https_too(play_stream) -> None:
    """The directory lists Radio Paradise over http; the dashboard uses https."""
    player = _player(favorites=FAVORITES)

    await player.async_play_media(
        "music", "https://stream-uk1.radioparadise.com/aac-320/"
    )

    player.coordinator.client.async_play_rb_station.assert_awaited_once_with(
        RB_FAVORITES, "9617a958-0601-11e8-ae97-52543be04c81", 1
    )


async def test_a_custom_station_plays_from_the_custom_list(play_stream) -> None:
    """The favorites point Option Musique at other streams; the custom one matches."""
    player = _player(favorites=FAVORITES, custom=[CUSTOM_OPTION_MUSIQUE])

    await player.async_play_media(
        "music", OPTION_MUSIQUE, extra={"title": "RTS Option Musique"}
    )

    client = player.coordinator.client
    client.async_play_rb_station.assert_awaited_once_with(RB_CUSTOM, "1798004986606", 0)
    # The device plays from the list it was last asked for.
    assert _lists_read(player) == [RB_FAVORITES, RB_CUSTOM]
    client.async_add_rb_station.assert_not_awaited()


async def test_an_unknown_stream_is_added_once_then_played(play_stream) -> None:
    """A stream no list has becomes a custom station, read back, then played."""
    other = {**CUSTOM_OPTION_MUSIQUE, "stationuuid": "1", "url": "http://x/y"}
    player = _player(favorites=FAVORITES, custom=[other])

    await player.async_play_media(
        "music",
        OPTION_MUSIQUE,
        extra={"title": "RTS Option Musique", "thumb": OPTION_MUSIQUE_LOGO},
    )

    client = player.coordinator.client
    client.async_add_rb_station.assert_awaited_once_with(
        "RTS Option Musique", OPTION_MUSIQUE, OPTION_MUSIQUE_LOGO
    )
    assert _lists_read(player) == [RB_FAVORITES, RB_CUSTOM, RB_CUSTOM]
    client.async_play_rb_station.assert_awaited_once_with(RB_CUSTOM, "1798004999999", 1)


async def test_station_lost_after_adding_falls_back_to_tunein(play_stream) -> None:
    """If the added station cannot be found again, TuneIn plays the stream."""
    player = _player()
    player.coordinator.client.async_add_rb_station = AsyncMock(
        return_value={"stationuuid": "1"}
    )

    await player.async_play_media("music", OPTION_MUSIQUE, extra={"title": "OM"})

    player.coordinator.client.async_play_rb_station.assert_not_awaited()
    player.coordinator.client.async_play_tunein_url.assert_awaited_once_with(
        OPTION_MUSIQUE, "OM", None
    )


async def test_firmware_without_internet_radio_uses_tunein(play_stream) -> None:
    """Without the internet-radio endpoints, TuneIn plays it natively."""
    player = _player()
    player.coordinator.client.async_get_rb_stations.side_effect = (
        EversoloApiClientUnsupportedError("405")
    )

    await player.async_play_media(
        "music", FIP_AAC, extra={"title": "FIP", "thumb": OPTION_MUSIQUE_LOGO}
    )

    player.coordinator.client.async_play_tunein_url.assert_awaited_once_with(
        FIP_AAC, "FIP", OPTION_MUSIQUE_LOGO
    )
    play_stream.assert_not_awaited()


async def test_dlna_is_the_last_resort(play_stream) -> None:
    """When both native players fail, the DLNA renderer plays the stream."""
    player = _player()
    client = player.coordinator.client
    client.async_get_rb_stations.side_effect = EversoloApiClientUnsupportedError("405")
    client.async_play_tunein_url.side_effect = EversoloApiClientCommunicationError(
        "timeout"
    )

    await player.async_play_media("music", FIP_AAC, extra={"title": "FIP"})

    _session, location, url, title, logo = play_stream.await_args.args
    assert (location, url, title, logo) == (LOCATION, FIP_AAC, "FIP", None)


async def test_stale_dlna_address_falls_through_to_the_next(play_stream) -> None:
    """A port left stale by a restart does not stop the DLNA fallback."""
    stale = f"http://{HOST}:1429/description.xml"
    player = _player(locations=[stale, LOCATION])
    client = player.coordinator.client
    client.async_get_rb_stations.side_effect = EversoloApiClientUnsupportedError("405")
    client.async_play_tunein_url.side_effect = EversoloApiClientUnsupportedError("405")
    play_stream.side_effect = [EversoloDlnaError("unreachable"), None]

    await player.async_play_media("music", FIP_AAC)

    assert [call.args[1] for call in play_stream.await_args_list] == [stale, LOCATION]


async def test_every_player_failing_reports_each_reason(play_stream) -> None:
    """When nothing plays, the error says what each player answered."""
    player = _player(locations=[])
    client = player.coordinator.client
    client.async_get_rb_stations.side_effect = EversoloApiClientUnsupportedError(
        "no RB"
    )
    client.async_play_tunein_url.side_effect = EversoloApiClientCommunicationError(
        "no TuneIn"
    )

    with pytest.raises(HomeAssistantError) as raised:
        await player.async_play_media("music", FIP_AAC)

    assert raised.value.translation_key == "stream_play_failed"
    error = raised.value.translation_placeholders["error"]
    assert "internet radio: no RB" in error
    assert "TuneIn: no TuneIn" in error
    assert f"DLNA: Home Assistant has not discovered the DLNA renderer of {HOST}" in (
        error
    )
    player.coordinator.async_request_refresh.assert_not_called()


async def test_library_identifiers_still_use_the_api(play_stream) -> None:
    """Only http and https URLs take the stream path."""
    player = _player()
    player.coordinator.client.async_play_queue_item = AsyncMock()

    await player.async_play_media("music", '{"kind":"queue_track","index":3}')

    player.coordinator.client.async_play_queue_item.assert_awaited_once_with(3)
    player.coordinator.client.async_get_rb_stations.assert_not_awaited()
    play_stream.assert_not_called()


def _shown(player, *, state, title=None, album=None, artist=None, art=None):
    """Return the artwork shown for a given device report."""
    cls = type(player)
    with (
        patch.object(cls, "state", new_callable=PropertyMock, return_value=state),
        patch.object(cls, "media_title", new_callable=PropertyMock, return_value=title),
        patch.object(
            cls, "media_album_name", new_callable=PropertyMock, return_value=album
        ),
        patch.object(
            cls, "media_artist", new_callable=PropertyMock, return_value=artist
        ),
        patch.object(
            cls,
            "_is_streaming_to_device",
            new_callable=PropertyMock,
            return_value=False,
        ),
        patch.object(
            cls,
            "_playing_music",
            new_callable=PropertyMock,
            return_value={"albumArt": art} if art else {},
        ),
        patch.object(cls, "_play_info", new_callable=PropertyMock, return_value={}),
    ):
        return player.media_image_url


async def test_started_station_keeps_its_logo_while_it_plays(play_stream) -> None:
    """The internet-radio app sends no cover; the dashboard's logo stands in."""
    player = _player(custom=[CUSTOM_OPTION_MUSIQUE])
    await player.async_play_media(
        "music",
        OPTION_MUSIQUE,
        extra={"title": "RTS Option Musique", "thumb": OPTION_MUSIQUE_LOGO},
    )

    assert (
        _shown(
            player,
            state=MediaPlayerState.PLAYING,
            title="Reckless",
            album="RTS Option Musique",
            artist="Imelda Gabs",
        )
        == OPTION_MUSIQUE_LOGO
    )


async def test_logo_is_not_shown_over_something_else(play_stream) -> None:
    """Once the device plays another station, the old logo goes."""
    player = _player(custom=[CUSTOM_OPTION_MUSIQUE])
    player.coordinator.client.create_image_url_by_song_id.return_value = None
    await player.async_play_media(
        "music",
        OPTION_MUSIQUE,
        extra={"title": "RTS Option Musique", "thumb": OPTION_MUSIQUE_LOGO},
    )

    shown = _shown(
        player,
        state=MediaPlayerState.PLAYING,
        title="Paranoid Android",
        album="Radio Paradise",
    )
    assert shown != OPTION_MUSIQUE_LOGO


async def test_a_real_cover_wins_over_the_logo(play_stream) -> None:
    """A station that sends its cover, like Radio Paradise, keeps it."""
    player = _player(custom=[CUSTOM_OPTION_MUSIQUE])
    await player.async_play_media(
        "music",
        OPTION_MUSIQUE,
        extra={"title": "RTS Option Musique", "thumb": OPTION_MUSIQUE_LOGO},
    )

    cover = "https://img.example.org/cover.jpg"
    shown = _shown(
        player, state=MediaPlayerState.PLAYING, album="RTS Option Musique", art=cover
    )
    assert shown == cover


async def test_locations_prefer_ssdp_and_keep_only_this_device() -> None:
    """SSDP comes first, dlna_dmr's stored URL second, other hosts never."""
    fresh = f"http://{HOST}:1639/description.xml"
    stored = f"http://{HOST}:1429/description.xml"
    other = "http://172.22.22.11:8080/description.xml"
    discovered = {
        "urn:schemas-upnp-org:device:MediaRenderer:1": [
            SimpleNamespace(ssdp_location=other),
            SimpleNamespace(ssdp_location=fresh),
        ],
        "urn:schemas-upnp-org:service:AVTransport:1": [
            SimpleNamespace(ssdp_location=fresh),
            SimpleNamespace(ssdp_location=None),
        ],
    }
    fake = SimpleNamespace(
        hass=MagicMock(),
        client=SimpleNamespace(host=HOST),
    )
    fake.hass.config_entries.async_entries.return_value = [
        SimpleNamespace(data={"url": stored}),
        SimpleNamespace(data={"url": other}),
        SimpleNamespace(data={}),
    ]

    async def by_st(_hass, target):
        return discovered[target]

    fake_ssdp = SimpleNamespace(async_get_discovery_info_by_st=by_st)
    with patch.dict(sys.modules, {"homeassistant.components.ssdp": fake_ssdp}):
        locations = await EversoloDataUpdateCoordinator.async_dlna_locations(fake)

    assert locations == [fresh, stored]
    fake.hass.config_entries.async_entries.assert_called_once_with("dlna_dmr")


def _with_queue(player, queue: list[dict]) -> None:
    """Give the player a device whose play queue holds these entries."""
    from custom_components.eversolo.api import EversoloApiClient

    client = player.coordinator.client
    client.transform_selectable_sources = EversoloApiClient.transform_selectable_sources
    client.match_source = EversoloApiClient.match_source
    client.async_play_queue_item = AsyncMock()
    player.coordinator.data = {"play_queue": queue}


async def test_a_queued_station_selected_by_name_plays_in_internet_radio(
    play_stream,
) -> None:
    """The device accepts playQueueMusic for a station and plays nothing.

    Selecting a station by name from the dashboard did nothing on a DMP-A6
    (firmware 1.6.40), so the station's stream goes the play_media way.
    """
    player = _player(favorites=FAVORITES)
    _with_queue(
        player,
        [
            {"title": "RTS Option Musique", "url": FAVORITES[0]["url"]},
            {"title": "FIP", "url": FIP_AAC, "sourceType": 19},
        ],
    )

    await player.async_select_source("FIP")

    client = player.coordinator.client
    client.async_play_rb_station.assert_awaited_once_with(
        RB_FAVORITES, "932eb148-e6f6-11e9-a96c-52543be04c81", 2
    )
    client.async_play_queue_item.assert_not_awaited()
    assert player._started_stream == {"title": "FIP", "logo": None}


async def test_a_repeated_station_is_added_under_its_own_title(play_stream) -> None:
    """The bitrate qualifies the source name, not the station it adds."""
    player = _player(favorites=FAVORITES)
    _with_queue(
        player,
        [
            {"title": "RTS Option Musique", "url": FAVORITES[0]["url"]},
            {
                "title": "RTS Option Musique",
                "url": OPTION_MUSIQUE,
                "bitrate": 96000,
            },
        ],
    )

    await player.async_select_source("RTS Option Musique (96 kbps)")

    player.coordinator.client.async_add_rb_station.assert_awaited_once_with(
        "RTS Option Musique", OPTION_MUSIQUE, None
    )


async def test_a_queued_track_without_a_stream_plays_from_the_queue(
    play_stream,
) -> None:
    """A local track in the queue keeps playing by its queue position."""
    player = _player()
    _with_queue(player, [{"title": "Cherish", "id": 42}])

    await player.async_select_source("Cherish")

    player.coordinator.client.async_play_queue_item.assert_awaited_once_with(0)
    player.coordinator.client.async_get_rb_stations.assert_not_awaited()

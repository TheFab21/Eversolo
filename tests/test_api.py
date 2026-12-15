"""Tests for the asynchronous Eversolo client."""

from __future__ import annotations

from importlib.util import module_from_spec, spec_from_file_location
from pathlib import Path
import sys
from types import ModuleType
from unittest.mock import AsyncMock

import pytest

ROOT = Path(__file__).resolve().parents[1]
PACKAGE = ROOT / "custom_components" / "eversolo"


def _load_api_module():
    """Load the API module without importing Home Assistant integration setup."""
    package_name = "_eversolo_api_tests"
    package = ModuleType(package_name)
    package.__path__ = [str(PACKAGE)]
    sys.modules[package_name] = package

    for module_name in ("const", "api"):
        qualified = f"{package_name}.{module_name}"
        spec = spec_from_file_location(qualified, PACKAGE / f"{module_name}.py")
        assert spec and spec.loader
        module = module_from_spec(spec)
        sys.modules[qualified] = module
        spec.loader.exec_module(module)

    api = sys.modules[f"{package_name}.api"]
    del sys.modules[package_name]
    del sys.modules[f"{package_name}.const"]
    del sys.modules[f"{package_name}.api"]
    return api


api = _load_api_module()


@pytest.fixture
def client():
    """Return a client whose transport can be mocked."""
    return api.EversoloApiClient("192.168.1.50", 9529, AsyncMock())


def test_transform_sources_preserves_device_indices(client) -> None:
    """Input tags and indexes must never be synthesized."""
    assert client.transform_sources(
        {
            "inputData": [
                {"tag": "XMOS", "name": "Internal", "index": 4},
                {"tag": "RCA/A", "name": "Line in", "index": 9},
            ]
        }
    ) == [
        {"tag": "XMOS", "title": "Internal", "index": 4},
        {"tag": "RCA/A", "title": "Line in", "index": 9},
    ]


def test_transform_outputs_filters_without_renumbering(client) -> None:
    """Disabled outputs must not shift indexes used by commands."""
    assert client.transform_outputs(
        {
            "outputData": [
                {"tag": "XLR", "name": "Balanced", "enable": True, "index": 2},
                {"tag": "USB", "name": "USB", "enable": False, "index": 3},
                {"tag": "RCA", "name": "Analog", "enable": 1, "index": 7},
            ]
        }
    ) == [
        {"tag": "XLR", "title": "Balanced", "index": 2},
        {"tag": "RCA", "title": "Analog", "index": 7},
    ]


@pytest.mark.parametrize(
    ("response", "expected"),
    [
        ({"data": [{"tag": "screen", "isOn": False}]}, False),
        ({"data": [{"tag": "screen", "name": "Screen off"}]}, True),
        ({"data": [{"tag": "standby", "name": "Standby"}]}, None),
    ],
)
def test_extract_screen_state(client, response, expected) -> None:
    """Screen state handles flags, localized action labels, and unknown data."""
    assert client.extract_is_screen_on(response) is expected


def test_extract_items_handles_firmware_wrappers(client) -> None:
    """Collections may be wrapped under several firmware-specific keys."""
    assert client._extract_items([{"id": 0}]) == [{"id": 0}]
    assert client._extract_items({"data": {"array": [{"id": 1}]}}) == [{"id": 1}]
    assert client._extract_items({"items": [{"id": 2}]}) == [{"id": 2}]
    assert client._extract_items({"data": "invalid"}) == []


@pytest.mark.parametrize(
    ("status", "error"),
    [
        (405, api.EversoloApiClientUnsupportedError),
        (804, api.EversoloApiClientUnsupportedError),
        (401, api.EversoloApiClientAuthenticationError),
        (805, api.EversoloApiClientResponseError),
        ("bad", api.EversoloApiClientResponseError),
    ],
)
def test_device_status_errors(client, status, error) -> None:
    """Device status codes map to stable exception types."""
    with pytest.raises(error):
        client._raise_for_device_status({"status": status, "msg": "failure"})


def test_success_statuses_are_accepted(client) -> None:
    """Firmware responses may omit status or serialize it as a string."""
    client._raise_for_device_status({})
    client._raise_for_device_status({"status": 200})
    client._raise_for_device_status({"status": "200"})


@pytest.mark.asyncio
async def test_device_info_endpoint_fallback(client) -> None:
    """Older firmware identity endpoints are tried after modern ones."""
    client._request_json = AsyncMock(
        side_effect=[
            api.EversoloApiClientUnsupportedError(),
            api.EversoloApiClientUnsupportedError(),
            {"model": "DMP-A6"},
        ]
    )
    assert await client.async_get_device_model() == {"model": "DMP-A6"}
    assert client._request_json.await_count == 3


@pytest.mark.asyncio
async def test_device_info_endpoint_fallback_after_malformed_response(client) -> None:
    """A broken legacy endpoint must not prevent trying the next variant."""
    client._request_json = AsyncMock(
        side_effect=[
            api.EversoloApiClientResponseError(),
            {"model": "DMP-A8"},
        ]
    )
    assert await client.async_get_device_model() == {"model": "DMP-A8"}
    assert client._request_json.await_count == 2


@pytest.mark.asyncio
async def test_settings_refresh_tolerates_optional_endpoints(client) -> None:
    """A missing cosmetic endpoint must not make the player unavailable."""
    client.async_get_display_brightness = AsyncMock(return_value=120)
    client.async_get_input_output_state = AsyncMock(return_value={"inputData": []})
    client.async_get_knob_brightness = AsyncMock(
        side_effect=api.EversoloApiClientUnsupportedError()
    )
    client.async_get_vu_mode_state = AsyncMock(return_value={"data": []})
    client.async_get_spectrum_state = AsyncMock(return_value={"data": []})
    client.async_get_power_options = AsyncMock(
        return_value={"data": [{"tag": "screen", "name": "Screen off"}]}
    )
    client.async_get_streaming_apps = AsyncMock(return_value=[])
    client.async_get_source_favorites = AsyncMock(return_value=[{"title": "Radio"}])
    client.async_get_song_lists = AsyncMock(
        side_effect=api.EversoloApiClientUnsupportedError()
    )
    client.async_get_play_queue = AsyncMock(return_value=[{"title": "FIP"}])
    client.async_has_knob_color = AsyncMock(return_value=False)

    result = await client.async_get_settings_data({"knob_brightness": 33})

    assert result["display_brightness"] == 120
    assert result["is_display_on"] is True
    assert result["favorites"] == [{"title": "Radio"}]
    assert result["play_queue"] == [{"title": "FIP"}]
    assert "knob_brightness" not in result
    assert "song_lists" not in result


@pytest.mark.asyncio
async def test_input_output_normalization(client) -> None:
    """The I/O response is enriched in one place."""
    client._request_json = AsyncMock(
        return_value={
            "inputData": [{"tag": "XMOS", "name": "Internal", "index": 4}],
            "outputData": [{"tag": "RCA", "name": "Analog", "index": 7}],
        }
    )
    result = await client.async_get_input_output_state()
    assert result["transformed_sources"][0]["index"] == 4
    assert result["transformed_outputs"][0]["index"] == 7


@pytest.mark.asyncio
async def test_library_endpoints_and_play_command(client) -> None:
    """Library collection wrappers and playback parameters remain consistent."""
    client._request_json_value = AsyncMock(return_value={"array": [{"id": 42}]})
    client._request_bytes = AsyncMock(return_value=b"")

    assert await client.async_get_favorites() == [{"id": 42}]
    assert await client.async_get_song_lists() == [{"id": 42}]
    assert await client.async_get_song_list_musics(8) == [{"id": 42}]
    assert await client.async_search_music("jazz") == [{"id": 42}]
    assert await client.async_get_play_queue() == [{"id": 42}]

    await client.async_play_library_item(
        {"id": 42, "type": 1}, context_id=8, track_index=3
    )
    _, params = client._request_bytes.await_args.args
    assert params == {
        "type": 1,
        "id": 8,
        "musicId": 42,
        "musicType": 1,
        "trackIndex": 3,
        "sort": 0,
    }


@pytest.mark.asyncio
async def test_song_lists_accepts_root_json_array(client) -> None:
    """DMP-A6 firmware may return playlists as a root JSON array."""
    client._request_raw = AsyncMock(
        return_value=(b'[{"id": 42, "name": "Favorites"}]', "application/json")
    )

    assert await client.async_get_song_lists() == [{"id": 42, "name": "Favorites"}]


@pytest.mark.asyncio
async def test_streaming_apps_include_music_and_favorites(client) -> None:
    """Application discovery combines streaming and installed-app endpoints."""
    client._request_json_value = AsyncMock(
        side_effect=[
            {
                "data": [
                    {
                        "appName": "com.qobuz.music",
                        "packageName": "com.qobuz.music",
                        "isCanOpen": True,
                    }
                ]
            },
            {
                "apps": [
                    {
                        "label": "My Favorites",
                        "packageName": "com.eversolo.mycollection.app",
                        "isCanOpen": True,
                        "isSystemApp": True,
                    },
                    {
                        "label": "Apple Music",
                        "packageName": "com.apple.android.music",
                        "isCanOpen": True,
                    },
                    {
                        "label": "Chrome",
                        "packageName": "com.android.chrome",
                        "isCanOpen": True,
                    },
                ]
            },
            api.EversoloApiClientUnsupportedError(),
        ]
    )

    apps = await client.async_get_streaming_apps()

    assert [app["label"] for app in apps] == [
        "My Favorites",
        "Apple Music",
        "Qobuz",
    ]


@pytest.mark.asyncio
async def test_open_app_uses_structured_package_parameter(client) -> None:
    """Application package names are sent as encoded query parameters."""
    client._request_bytes = AsyncMock(return_value=b"")

    await client.async_open_app("com.apple.android.music")

    assert [call.args for call in client._request_bytes.await_args_list] == [
        (
            "/ZidooControlCenter/Apps/openApp",
            {"packageName": "com.apple.android.music"},
        ),
        (
            "/ControlCenter/Apps/openApp",
            {"packageName": "com.apple.android.music"},
        ),
    ]


@pytest.mark.asyncio
async def test_open_app_falls_back_to_newer_control_center(client) -> None:
    """One successful control-center endpoint is enough to launch an app."""
    client._request_bytes = AsyncMock(
        side_effect=[api.EversoloApiClientUnsupportedError(), b""]
    )

    await client.async_open_app("com.qobuz.music")

    assert client._request_bytes.await_args_list[1].args[0] == (
        "/ControlCenter/Apps/openApp"
    )


@pytest.mark.parametrize(
    ("package_name", "expected"),
    [
        ("com.amazon.mp3", "Amazon Music"),
        ("com.apple.android.music", "Apple Music"),
        ("com.qobuz.music", "Qobuz"),
        ("com.spotify.music", "Spotify"),
        ("deezer.android.app", "Deezer"),
        ("org.example.super_radio", "Super Radio"),
    ],
)
def test_friendly_app_labels(client, package_name, expected) -> None:
    """Known and unknown Android packages receive readable labels."""
    assert client._friendly_app_label(package_name, package_name) == expected


@pytest.mark.asyncio
async def test_control_commands_use_structured_parameters(client) -> None:
    """Control values are passed as query parameters, not interpolated URLs."""
    client._request_bytes = AsyncMock(return_value=b"")
    await client.async_set_mute(False)
    await client.async_set_input(9, "RCA/A")
    await client.async_set_output(7, "XLR/RCA")
    await client.async_set_loop_mode(2)
    await client.async_seek_time(-10)
    await client.async_set_volume(140)
    await client.async_send_key("Key.MediaPlay")
    await client.async_play_queue_item(4)

    calls = client._request_bytes.await_args_list
    assert calls[0].args[1] == {"isMute": 0}
    assert calls[1].args[1] == {"tag": "RCA/A", "index": 9}
    assert calls[2].args[1] == {"tag": "XLR/RCA", "index": 7}
    assert calls[4].args[1] == {"time": 0}


def test_artwork_urls_and_host_validation(client) -> None:
    """Artwork helpers keep requests pinned to the configured device."""
    assert "id=12" in client.create_image_url_by_song_id(12)
    assert (
        client.create_image_url_by_path("/art.jpg")
        == "http://192.168.1.50:9529/art.jpg"
    )
    assert (
        client.create_image_url_by_path("/ZidooMusicControl/v2/getImage?id=12")
        == "http://192.168.1.50:9529/ZidooMusicControl/v2/getImage?id=12"
    )


@pytest.mark.asyncio
async def test_image_proxy_rejects_other_hosts(client) -> None:
    """The artwork proxy cannot be abused as an arbitrary LAN fetcher."""
    with pytest.raises(api.EversoloApiClientResponseError):
        await client.async_get_image("http://192.168.1.99/private")


@pytest.mark.asyncio
async def test_brightness_conversion_and_clamping(client) -> None:
    """Brightness conversion follows the device's documented ranges."""
    client._request_json = AsyncMock(return_value={"currentValue": 115})
    client._request_bytes = AsyncMock(return_value=b"")
    assert await client.async_get_display_brightness() == 255
    assert await client.async_get_knob_brightness() == 115
    await client.async_set_display_brightness(999)
    await client.async_set_knob_brightness(-1)
    assert client._request_bytes.await_args_list[0].args[1] == {"index": 115}
    assert client._request_bytes.await_args_list[1].args[1] == {"index": 0}


@pytest.mark.asyncio
async def test_library_prefix_falls_back_and_is_remembered(client) -> None:
    """Firmware serving the library under /MusicControl/v2 must still work."""
    client._request_json_value = AsyncMock(
        side_effect=[
            api.EversoloApiClientUnsupportedError(),
            {"array": [{"id": 1}]},
            {"array": [{"id": 2}]},
        ]
    )

    assert await client.async_get_favorites() == [{"id": 1}]
    assert client.library_prefix == "/MusicControl/v2"

    assert await client.async_get_play_queue() == [{"id": 2}]
    assert client._request_json_value.await_args_list[-1].args[0] == (
        "/MusicControl/v2/getPlayQueue"
    )


@pytest.mark.asyncio
async def test_library_prefix_reports_unsupported_when_none_answers(client) -> None:
    """A library the firmware does not expose must not look like an outage."""
    client._request_json_value = AsyncMock(
        side_effect=api.EversoloApiClientUnsupportedError()
    )

    with pytest.raises(api.EversoloApiClientUnsupportedError):
        await client.async_get_favorites()
    assert client.library_prefix is None


@pytest.mark.asyncio
async def test_missing_endpoint_is_unsupported_not_a_communication_error() -> None:
    """HTTP 404 means this firmware lacks the endpoint, not that it is offline."""

    class _Response:
        status = 404

        async def __aenter__(self):
            return self

        async def __aexit__(self, *exc_info):
            return False

    class _Session:
        def get(self, _url, **_kwargs):
            return _Response()

    client = api.EversoloApiClient("192.168.1.50", 9529, _Session())

    with pytest.raises(api.EversoloApiClientUnsupportedError):
        await client.async_get_favorites()


def test_selectable_sources_merge_inputs_favorites_playlists_and_apps(client) -> None:
    """Favorites are selectable by name, and an input keeps a repeated name."""
    sources = client.transform_selectable_sources(
        {"transformed_sources": [{"title": "Internal", "tag": "XMOS", "index": 4}]},
        [{"title": "Radio Paradise"}, {"songName": "Internal"}, {"artist": "no name"}],
        [{"name": "Jazz", "id": 3}],
        [{"label": "Qobuz", "packageName": "com.qobuz.music"}, {"label": "No package"}],
    )

    assert [(source["kind"], source["name"]) for source in sources] == [
        ("input", "Internal"),
        ("favorite", "Radio Paradise"),
        # The input keeps the plain name; the repeat stays reachable, qualified.
        ("favorite", "Internal (2)"),
        ("playlist", "Jazz"),
        ("app", "Qobuz"),
    ]


@pytest.mark.parametrize(
    ("requested", "expected"),
    [
        ("Radio Paradise", "favorite"),
        ("  radio paradise ", "favorite"),
        ("Internal", "input"),
        ("xmos", "input"),
        ("Unknown station", None),
    ],
)
def test_match_source_is_tolerant_then_falls_back_to_tags(
    client, requested, expected
) -> None:
    """Dashboards send names with stray case and spacing."""
    sources = client.transform_selectable_sources(
        {"transformed_sources": [{"title": "Internal", "tag": "XMOS", "index": 4}]},
        [{"title": "Radio Paradise"}],
        [],
        [],
    )

    matched = client.match_source(sources, requested)
    assert (matched["kind"] if matched else None) == expected


@pytest.mark.asyncio
async def test_streaming_app_label_comes_from_the_title_key(client) -> None:
    """The streaming list names an app under "title", not "label"."""
    client._request_json_value = AsyncMock(
        side_effect=[
            {
                "data": [
                    {
                        "appType": 1,
                        "code": 271526,
                        "iconUrl": "http://music.eversolo.com/dmp/icon/app_tuneInradio.png",
                        "packageName": "tunein.player",
                        "title": "TuneIn Radio",
                    }
                ]
            },
            api.EversoloApiClientUnsupportedError(),
            api.EversoloApiClientUnsupportedError(),
        ]
    )

    apps = await client.async_get_streaming_apps()

    assert [(app["label"], app["packageName"]) for app in apps] == [
        ("TuneIn Radio", "tunein.player")
    ]


def test_play_queue_entries_are_selectable_by_name(client) -> None:
    """On the internet-radio source the queue is where the stations live."""
    queue = [
        {
            "title": "RTS Option Musique",
            "url": "http://stream.srg-ssr.ch/option-musique/mp3_128.m3u",
            "sourceType": 19,
        },
        {
            "title": "Radio Paradise Main Mix (EU) 320k AAC",
            "url": "http://stream-uk1.radioparadise.com/aac-320",
            "sourceType": 19,
        },
    ]
    sources = client.transform_selectable_sources(
        {
            "transformed_sources": [
                {"title": "Lecteur interne", "tag": "XMOS", "index": 0}
            ]
        },
        [],
        [],
        [],
        queue,
    )

    assert [(source["kind"], source["name"]) for source in sources] == [
        ("input", "Lecteur interne"),
        ("queue", "RTS Option Musique"),
        ("queue", "Radio Paradise Main Mix (EU) 320k AAC"),
    ]
    station = client.match_source(sources, "radio paradise main mix (eu) 320k aac")
    assert station["index"] == 1


def test_repeated_station_stays_reachable_through_its_bitrate(client) -> None:
    """The internet-radio queue holds one station twice, at two bitrates."""
    queue = [
        {
            "title": "RTS Option Musique",
            "url": "http://stream.srg-ssr.ch/option-musique/mp3_128.m3u",
            "bitrate": 128000,
        },
        {
            "title": "RTS Option Musique",
            "url": "http://icy-zurich.mpbnl.nl/rts-optionmusique",
            "bitrate": 320000,
        },
    ]
    sources = client.transform_selectable_sources({}, [], [], [], queue)

    assert [(source["name"], source["index"]) for source in sources] == [
        ("RTS Option Musique", 0),
        ("RTS Option Musique (320 kbps)", 1),
    ]


def test_wrapped_playlist_keeps_its_name_and_identifier(client) -> None:
    """This firmware wraps a playlist in an "obj" member."""
    playlist = {
        "count": 0,
        "obj": {
            "createTime": 1792333967019,
            "id": 1,
            "name": "t",
            "m3uFilePath": "/data/user/0/com.zidoo.streamer/files/m3u_file/t",
        },
    }

    assert client.library_item_name(playlist) == "t"
    assert client.library_item_id(playlist) == 1

    sources = client.transform_selectable_sources({}, [], [playlist], [], [])
    assert [(source["kind"], source["name"]) for source in sources] == [
        ("playlist", "t")
    ]


# The assignment and configuration shapes below follow real getDSPSourceInList
# and getDSPConfigList captures (DMP-A8 Gen 2, published with tmeynell's
# integration), reduced to the fields the integration reads.
EQ_ASSIGNMENT = {
    "id": 1,
    "eqId": 4,
    "name": "Internal player",
    "enable": True,
    "sourceType": "XMOS",
    "configName": "FIR salon",
}


async def test_dsp_current_source_asks_the_chain_it_is_given(client) -> None:
    """The EQ chain is asked with isDSP=false, as the app's DSP page does."""
    client._request_json = AsyncMock(
        return_value={"status": "200", "dspSource": EQ_ASSIGNMENT}
    )

    assert await client.async_get_dsp_current_source(False) == EQ_ASSIGNMENT
    path, params = client._request_json.await_args.args
    assert path == "/ZidooMusicControl/v2/getDSPCurrentSource"
    assert params == {"isDSP": "false"}


@pytest.mark.parametrize(
    "response",
    [{"status": "200"}, {"dspSource": {}}, {"dspSource": "none"}],
    ids=["absent", "empty", "not-an-object"],
)
async def test_dsp_current_source_none_when_nothing_applies(client, response) -> None:
    """A source without processing reads as None, not as an assignment."""
    client._request_json = AsyncMock(return_value=response)
    assert await client.async_get_dsp_current_source(True) is None


async def test_dsp_configs_keep_id_and_name(client) -> None:
    """Configurations reduce to id and name; nameless ones are named by id."""
    client._request_json = AsyncMock(
        return_value={
            "status": "200",
            "isHasDrcNew": True,
            "dspConfig": [
                {"id": 1, "name": "Flat", "enableFir": False},
                {"id": 4, "name": "FIR salon", "enablePeqLeftFir": True},
                {"id": 7, "name": ""},
                {"name": "no id"},
                "junk",
            ],
            "dspRange": {"volume": {"max": 12, "min": -30}},
        }
    )

    assert await client.async_get_dsp_configs(False) == [
        {"id": 1, "name": "Flat"},
        {"id": 4, "name": "FIR salon"},
        {"id": 7, "name": "7"},
    ]
    path, params = client._request_json.await_args.args
    assert path == "/ZidooMusicControl/v2/getDSPConfigList"
    assert params == {"limit": 50, "offset": 0, "isDSP": "false", "isPEQDrc": "false"}


async def test_dsp_configs_tolerate_a_missing_list(client) -> None:
    """A device without configurations yields an empty list."""
    client._request_json = AsyncMock(return_value={"status": "200"})
    assert await client.async_get_dsp_configs(True) == []


async def test_set_dsp_source_sends_the_assignment_back(client) -> None:
    """The source's own id and type go back with the new state and config."""
    client._request_bytes = AsyncMock(return_value=b'{"status":200}')

    await client.async_set_dsp_source(EQ_ASSIGNMENT, False, 1)

    path, params = client._request_bytes.await_args.args
    assert path == "/ZidooMusicControl/v2/setDSPSource"
    assert params == {"id": 1, "sourceType": "XMOS", "enable": "false", "eqId": 1}


# Answers from a DMP-A6 on firmware 1.6.x (2026-12-15), shortened: the EQ
# chain is assigned to the output, and getDSPCurrentSource returns the whole
# configuration in use next to the assignment.
DMP_A6_CURRENT_SOURCE = {
    "status": "200",
    "dspSource": {
        "id": 1,
        "eqId": 1,
        "name": "XLR/RCA",
        "enable": True,
        "sourceType": "XLRRCAOUT",
        "configName": "Config 1",
    },
    "dspConfig": {
        "id": 1,
        "name": "Config 1",
        "isDSP": False,
        "enableLeftFir": True,
        "enableRightFir": True,
        "enablePeqLeftFir": False,
        "enableGeq": True,
        "peqFirList": [{"fc": 61.7, "gain": -8.6, "q": 6, "type": 6}],
    },
    "dspRange": {"gain": {"gainMax": 15, "gainMin": -15}},
}
DMP_A6_CONFIG_LIST = {
    "status": "200",
    "limit": 50,
    "offset": 0,
    "isHasDrcNew": True,
    "isHasFir": True,
    "isHasLoudness": True,
    "dspConfig": [DMP_A6_CURRENT_SOURCE["dspConfig"]],
    "dspRange": {"gain": {"gainMax": 15, "gainMin": -15}},
}


async def test_dmp_a6_answers_read_as_an_output_assignment(client) -> None:
    """On a DMP-A6 the EQ belongs to the output, and its config list is read."""
    client._request_json = AsyncMock(
        side_effect=[DMP_A6_CURRENT_SOURCE, DMP_A6_CONFIG_LIST]
    )

    source = await client.async_get_dsp_current_source(False)
    configs = await client.async_get_dsp_configs(False)

    assert source == DMP_A6_CURRENT_SOURCE["dspSource"]
    assert configs == [{"id": 1, "name": "Config 1"}]

    client._request_bytes = AsyncMock(return_value=b'{"status":200}')
    await client.async_set_dsp_source(source, False, 1)
    _, params = client._request_bytes.await_args.args
    assert params == {
        "id": 1,
        "sourceType": "XLRRCAOUT",
        "enable": "false",
        "eqId": 1,
    }


# Internet-radio ("RB") and TuneIn calls, as the Eversolo Control app makes
# them and as a DMP-A6 on firmware 1.6.40 answered them.


async def test_rb_stations_read_one_list(client) -> None:
    """A list is read with the app's page size and default sort."""
    client._request_json = AsyncMock(
        return_value={
            "type": 9,
            "offset": 0,
            "limit": 50,
            "sort": 3,
            "data": [{"stationuuid": "1798004986606"}, "junk"],
        }
    )

    assert await client.async_get_rb_stations(9) == [{"stationuuid": "1798004986606"}]
    path, params = client._request_json.await_args.args
    assert path == "/ZidooMusicControl/v2/getRBStations"
    assert params == {"type": 9, "offset": 0, "limit": 50, "sort": 3}


async def test_rb_station_is_added_by_url(client) -> None:
    """Adding returns the new station, whose uuid plays it."""
    station = {"id": 9, "stationuuid": "1798004986606", "custom": True}
    client._request_json = AsyncMock(
        return_value={"status": 200, "dataRadioStation": station}
    )

    added = await client.async_add_rb_station(
        "RTS Option Musique", "http://stream.srg-ssr.ch/m/option-musique/aacp_96"
    )

    assert added == station
    path, params = client._request_json.await_args.args
    assert path == "/ZidooMusicControl/v2/addRBStation"
    assert params == {
        "name": "RTS Option Musique",
        "addr": "http://stream.srg-ssr.ch/m/option-musique/aacp_96",
        "iconAddr": "",
    }


async def test_rb_station_added_without_an_answer_is_an_error(client) -> None:
    """Without the added station there is nothing to play."""
    client._request_json = AsyncMock(return_value={"status": 200})
    with pytest.raises(api.EversoloApiClientResponseError):
        await client.async_add_rb_station("x", "http://x/y")


async def test_rb_station_plays_with_the_apps_parameters(client) -> None:
    """The absent search goes as the text null, which the device requires."""
    client._request_bytes = AsyncMock(return_value=b'{"status":200}')

    await client.async_play_rb_station(9, "1798004986606", 0)

    path, params = client._request_bytes.await_args.args
    assert path == "/ZidooMusicControl/v2/playRBStation"
    assert params == {
        "type": 9,
        "playType": 0,
        "id": "1798004986606",
        "index": 0,
        "query": "null",
        "sort": 3,
    }


async def test_rb_play_ignores_the_status_it_answers_while_playing(client) -> None:
    """Firmware 1.6.40 answers 805 although the station starts."""
    client._request_bytes = AsyncMock(
        side_effect=api.EversoloApiClientResponseError(
            "Device returned status 805: The parameter is error", status=805
        )
    )

    await client.async_play_rb_station(9, "1798004986606", 0)


async def test_rb_play_reports_any_other_failure(client) -> None:
    """Only that one status is overlooked."""
    client._request_bytes = AsyncMock(
        side_effect=api.EversoloApiClientResponseError("boom", status=500)
    )
    with pytest.raises(api.EversoloApiClientResponseError):
        await client.async_play_rb_station(9, "1", 0)


def test_device_status_is_kept_on_the_error(client) -> None:
    """The device's code travels with the error, so callers can tell them apart."""
    with pytest.raises(api.EversoloApiClientResponseError) as raised:
        client._raise_for_device_status({"status": 805, "msg": "parameter error"})
    assert raised.value.status == 805


async def test_tunein_custom_url_carries_the_stream_as_json(client) -> None:
    """TuneIn plays a custom URL from a JSON of image, title and url."""
    client._request_bytes = AsyncMock(return_value=b'{"status":200}')

    await client.async_play_tunein_url(
        "http://icecast.radiofrance.fr/fip-hifi.aac", "FIP — hifi", "http://l/o.png"
    )

    path, params = client._request_bytes.await_args.args
    assert path == "/ZidooMusicControl/v2/playTuneinRadioMusic"
    assert params == {
        "guideId": "",
        "isCustomUrl": "true",
        "playJson": '{"image":"http://l/o.png","title":"FIP — hifi",'
        '"url":"http://icecast.radiofrance.fr/fip-hifi.aac"}',
    }

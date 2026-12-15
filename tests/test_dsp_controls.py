"""Tests for switching DSP and EQ processing, room correction included."""

from __future__ import annotations

from typing import Any
from unittest.mock import AsyncMock, MagicMock

import pytest

pytest.importorskip("homeassistant")

from homeassistant.exceptions import HomeAssistantError
from pytest_homeassistant_custom_component.common import MockConfigEntry

from custom_components.eversolo.api import (
    EversoloApiClientCommunicationError,
    EversoloApiClientUnsupportedError,
)
from custom_components.eversolo.coordinator import EversoloDataUpdateCoordinator
from custom_components.eversolo.entity import async_add_dsp_entities
from custom_components.eversolo.select import EversoloDspConfigSelect
from custom_components.eversolo.switch import EversoloDspSwitch

INTERNAL_PLAYER = {
    "id": 1,
    "eqId": 4,
    "name": "Internal player",
    "enable": True,
    "sourceType": "XMOS",
    "configName": "FIR salon",
}
CONFIGS = [{"id": 1, "name": "Flat"}, {"id": 4, "name": "FIR salon"}]

# A DMP-A6 playing from the internal player: no DSP, EQ on.
A6_PLAYBACK = {
    "state": 3,
    "hasDspSetting": False,
    "dspActive": False,
    "hasEQSetting": True,
    "eqActive": True,
}


def _client() -> MagicMock:
    """Return an API client answering like a DMP-A6 with room correction."""
    client = MagicMock()
    client.host = "172.22.22.128"
    client.library_prefix = "/ZidooMusicControl/v2"
    client.async_get_music_control_state = AsyncMock(return_value=dict(A6_PLAYBACK))
    client.async_get_settings_data = AsyncMock(
        return_value={"input_output_state": {"inputIndex": 0, "outputIndex": 1}}
    )
    client.async_get_dsp_current_source = AsyncMock(return_value=dict(INTERNAL_PLAYER))
    client.async_get_dsp_configs = AsyncMock(return_value=list(CONFIGS))
    client.async_set_dsp_source = AsyncMock()
    return client


@pytest.fixture
def coordinator(hass) -> EversoloDataUpdateCoordinator:
    """Return a real coordinator over a mocked client."""
    entry = MockConfigEntry(
        domain="eversolo",
        title="DMP-A6",
        data={"host": "172.22.22.128", "port": 9529, "model": "DMP-A6"},
    )
    entry.add_to_hass(hass)
    coordinator = EversoloDataUpdateCoordinator(hass, _client(), entry)
    # The debounced refresh a write asks for would run at once and leave
    # timers behind; these tests check that it is asked for.
    coordinator.async_request_refresh = AsyncMock()
    return coordinator


async def test_poll_reads_the_assignment_of_the_offered_chain(coordinator) -> None:
    """Only the chain the source offers is read, with its configurations."""
    data = await coordinator._async_update_data()

    assert data["dsp"] == {"eq": {"source": INTERNAL_PLAYER, "configs": CONFIGS}}
    coordinator.client.async_get_dsp_current_source.assert_awaited_once_with(False)
    coordinator.client.async_get_dsp_configs.assert_awaited_once_with(False)


async def test_assignment_is_not_read_again_while_nothing_changes(
    coordinator,
) -> None:
    """Between settings refreshes, an unchanged source costs no DSP request."""
    await coordinator._async_update_data()
    await coordinator._async_update_data()

    assert coordinator.client.async_get_dsp_current_source.await_count == 1


@pytest.mark.parametrize(
    "change",
    [{"eqActive": False}, {"hasDspSetting": True}],
    ids=["switched-off", "other-chain-offered"],
)
async def test_assignment_is_read_again_when_the_source_changes(
    coordinator, change: dict[str, Any]
) -> None:
    """A flag moving means the stored assignment may no longer be right."""
    await coordinator._async_update_data()
    coordinator.client.async_get_music_control_state.return_value = {
        **A6_PLAYBACK,
        **change,
    }
    await coordinator._async_update_data()

    assert coordinator.client.async_get_dsp_current_source.await_count >= 2


async def test_controls_go_when_the_source_stops_offering_the_chain(
    coordinator,
) -> None:
    """A source without EQ drops the stored assignment at the next poll."""
    await coordinator._async_update_data()
    coordinator.client.async_get_music_control_state.return_value = {
        **A6_PLAYBACK,
        "hasEQSetting": False,
    }

    data = await coordinator._async_update_data()

    assert data["dsp"] == {}


async def test_assignment_is_read_again_when_the_input_changes(coordinator) -> None:
    """On models that assign per input, each input has its own assignment."""
    await coordinator._async_update_data()
    coordinator._settings_data["input_output_state"] = {
        "inputIndex": 3,
        "outputIndex": 1,
    }
    await coordinator._async_update_data()

    assert coordinator.client.async_get_dsp_current_source.await_count == 2


async def test_source_without_processing_has_no_assignment(coordinator) -> None:
    """No assignment means no configurations are asked for."""
    coordinator.client.async_get_dsp_current_source.return_value = None

    data = await coordinator._async_update_data()

    assert data["dsp"] == {}
    coordinator.client.async_get_dsp_configs.assert_not_awaited()


async def test_firmware_without_dsp_endpoints_leaves_the_chain_out(
    coordinator,
) -> None:
    """An unsupported endpoint is not an error, and does not fail the poll."""
    coordinator.client.async_get_dsp_current_source.side_effect = (
        EversoloApiClientUnsupportedError("405")
    )

    data = await coordinator._async_update_data()

    assert data["dsp"] == {}
    assert data["music_control_state"]["eqActive"] is True


async def test_missed_request_keeps_the_last_known_assignment(coordinator) -> None:
    """A transient failure does not make the controls disappear."""
    await coordinator._async_update_data()
    coordinator.client.async_get_dsp_current_source.side_effect = (
        EversoloApiClientCommunicationError("timeout")
    )
    coordinator._dsp_key = None

    data = await coordinator._async_update_data()

    assert data["dsp"]["eq"]["source"] == INTERNAL_PLAYER


async def test_switching_off_keeps_the_configuration(coordinator) -> None:
    """Turning processing off sends the assigned configuration back unchanged."""
    await coordinator.async_set_dsp("eq", enable=False)

    coordinator.client.async_set_dsp_source.assert_awaited_once_with(
        INTERNAL_PLAYER, False, 4
    )
    # The next poll reads the assignment back instead of trusting the write.
    assert coordinator._dsp_key is None
    coordinator.async_request_refresh.assert_awaited_once()


async def test_changing_configuration_keeps_the_state(coordinator) -> None:
    """Picking a configuration leaves processing on or off as it was."""
    await coordinator.async_set_dsp("eq", config_id=1)

    coordinator.client.async_set_dsp_source.assert_awaited_once_with(
        INTERNAL_PLAYER, True, 1
    )


async def test_setting_reads_the_current_source_first(coordinator) -> None:
    """The write uses the source playing now, not the one of the last poll."""
    await coordinator._async_update_data()
    bluetooth = {**INTERNAL_PLAYER, "id": 2, "sourceType": "BT", "eqId": 1}
    coordinator.client.async_get_dsp_current_source.return_value = bluetooth

    await coordinator.async_set_dsp("eq", enable=False)

    coordinator.client.async_set_dsp_source.assert_awaited_once_with(
        bluetooth, False, 1
    )


async def test_setting_where_nothing_applies_is_reported(coordinator) -> None:
    """A source without processing gets a translated error, and no write."""
    coordinator.client.async_get_dsp_current_source.return_value = None

    with pytest.raises(HomeAssistantError) as raised:
        await coordinator.async_set_dsp("eq", enable=True)

    assert raised.value.translation_key == "dsp_not_available"
    coordinator.client.async_set_dsp_source.assert_not_awaited()


async def test_refused_write_is_reported(coordinator) -> None:
    """A device error becomes a translated error carrying its reason."""
    coordinator.client.async_set_dsp_source.side_effect = (
        EversoloApiClientCommunicationError("timeout")
    )

    with pytest.raises(HomeAssistantError) as raised:
        await coordinator.async_set_dsp("eq", enable=True)

    assert raised.value.translation_key == "dsp_set_failed"
    assert raised.value.translation_placeholders == {"error": "timeout"}


@pytest.mark.parametrize(
    ("model", "playback", "expected"),
    [
        ({"hasDspSetting": False, "hasEqSetting": True}, {}, ["eq"]),
        ({"hasDspSetting": True, "hasEqSetting": True}, {}, ["dsp", "eq"]),
        ({}, {"hasDspSetting": True}, ["dsp"]),
        ({}, {}, []),
    ],
    ids=["dmp-a6", "dmp-a8", "state-only", "none"],
)
def test_controls_follow_what_the_device_declares(
    model: dict[str, Any], playback: dict[str, Any], expected: list[str]
) -> None:
    """Both device spellings count: hasEqSetting in getModel, hasEQSetting in getState."""
    fake = MagicMock()
    fake.device_info = model
    fake.data = {"music_control_state": playback}

    assert EversoloDataUpdateCoordinator.dsp_kinds.fget(fake) == expected


def _entity_coordinator(dsp: dict[str, Any], playback: dict[str, Any]) -> MagicMock:
    """Return a coordinator stand-in holding the given state."""
    coordinator = MagicMock()
    coordinator.config_entry.entry_id = "entry"
    coordinator.config_entry.title = "DMP-A6"
    coordinator.device_info = {"model": "DMP-A6"}
    coordinator.last_update_success = True
    coordinator.data = {"music_control_state": playback, "dsp": dsp}
    coordinator.async_set_dsp = AsyncMock()
    return coordinator


EQ_DATA = {"eq": {"source": INTERNAL_PLAYER, "configs": CONFIGS}}


async def test_switch_follows_the_device_and_switches_the_source() -> None:
    """The switch shows the live flag and writes through the coordinator."""
    switch = EversoloDspSwitch(_entity_coordinator(EQ_DATA, A6_PLAYBACK), "eq")

    assert switch.available
    assert switch.is_on is True
    await switch.async_turn_off()
    switch.coordinator.async_set_dsp.assert_awaited_once_with("eq", enable=False)


def test_switch_unavailable_where_the_source_offers_nothing() -> None:
    """On a source without the chain, the switch cannot be used."""
    switch = EversoloDspSwitch(_entity_coordinator({}, A6_PLAYBACK), "eq")
    assert not switch.available


def test_switch_state_unknown_without_a_reading() -> None:
    """No flag in the state means unknown, not off."""
    switch = EversoloDspSwitch(_entity_coordinator(EQ_DATA, {}), "eq")
    assert switch.is_on is None


async def test_select_lists_configurations_and_assigns_one() -> None:
    """The select shows the assigned configuration and assigns another by id."""
    select = EversoloDspConfigSelect(_entity_coordinator(EQ_DATA, A6_PLAYBACK), "eq")

    assert select.available
    assert select.options == ["Flat", "FIR salon"]
    assert select.current_option == "FIR salon"
    await select.async_select_option("Flat")
    select.coordinator.async_set_dsp.assert_awaited_once_with("eq", config_id=1)


def test_select_tells_configurations_with_one_name_apart() -> None:
    """Two configurations sharing a name stay distinct, by id."""
    dsp = {
        "eq": {
            "source": {**INTERNAL_PLAYER, "eqId": 9},
            "configs": [{"id": 4, "name": "FIR"}, {"id": 9, "name": "FIR"}],
        }
    }
    select = EversoloDspConfigSelect(_entity_coordinator(dsp, A6_PLAYBACK), "eq")

    assert select.options == ["FIR (4)", "FIR (9)"]
    assert select.current_option == "FIR (9)"


async def test_select_refuses_an_unknown_configuration() -> None:
    """An option that is not offered is reported, and nothing is written."""
    select = EversoloDspConfigSelect(_entity_coordinator(EQ_DATA, A6_PLAYBACK), "eq")

    with pytest.raises(HomeAssistantError) as raised:
        await select.async_select_option("Missing")

    assert raised.value.translation_key == "dsp_config_not_found"
    select.coordinator.async_set_dsp.assert_not_awaited()


def test_select_unavailable_where_the_source_offers_nothing() -> None:
    """Without configurations for the current source, nothing can be picked."""
    select = EversoloDspConfigSelect(_entity_coordinator({}, A6_PLAYBACK), "eq")
    assert not select.available
    assert select.current_option is None


def test_controls_appear_once_a_sleeping_device_declares_them() -> None:
    """Started while the device sleeps, the controls come when it wakes, once."""
    coordinator = MagicMock()
    coordinator.dsp_kinds = []
    listeners: list = []
    coordinator.async_add_listener.side_effect = lambda cb: listeners.append(cb)
    entry = MagicMock()
    entry.runtime_data = coordinator
    added: list[list[str]] = []

    def record(entities) -> None:
        added.append([entity for _coordinator, entity in entities])

    async_add_dsp_entities(entry, record, lambda coord, key: (coord, key))
    assert added == []

    coordinator.dsp_kinds = ["eq"]
    listeners[0]()
    listeners[0]()
    coordinator.dsp_kinds = ["dsp", "eq"]
    listeners[0]()

    assert added == [["eq"], ["dsp"]]
    entry.async_on_unload.assert_called_once()

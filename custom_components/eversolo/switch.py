"""Switch platform for Eversolo DSP and EQ processing."""

from __future__ import annotations

from typing import Any

from homeassistant.components.switch import SwitchEntity
from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant
from homeassistant.helpers.entity_platform import AddConfigEntryEntitiesCallback

from .const import DSP_KINDS
from .coordinator import EversoloDataUpdateCoordinator
from .entity import EversoloEntity, async_add_dsp_entities


async def async_setup_entry(
    _hass: HomeAssistant,
    entry: ConfigEntry[EversoloDataUpdateCoordinator],
    async_add_entities: AddConfigEntryEntitiesCallback,
) -> None:
    """Set up one switch per processing chain the device has."""
    async_add_dsp_entities(entry, async_add_entities, EversoloDspSwitch)


class EversoloDspSwitch(EversoloEntity, SwitchEntity):
    """Switch DSP or EQ processing, room correction included, for the current source.

    The device keeps one assignment per source, as on the Eversolo app's DSP
    page: turning this off for one leaves the others as they are. A source
    is an input on the DMP-A8 and the output on the DMP-A6.
    """

    def __init__(self, coordinator: EversoloDataUpdateCoordinator, key: str) -> None:
        """Initialize the switch for one processing chain."""
        super().__init__(coordinator)
        self._key = key
        self._attr_translation_key = key
        self._attr_unique_id = f"{coordinator.config_entry.entry_id}_{key}"

    @property
    def available(self) -> bool:
        """Return whether the current source and output offer this chain."""
        return super().available and self._key in (
            self.coordinator.data.get("dsp") or {}
        )

    @property
    def is_on(self) -> bool | None:
        """Return the state the device reports, refreshed with every poll."""
        playback = self.coordinator.data.get("music_control_state") or {}
        active = playback.get(DSP_KINDS[self._key].active_flag)
        return None if active is None else bool(active)

    async def async_turn_on(self, **_kwargs: Any) -> None:
        """Turn processing on for the current source."""
        await self.coordinator.async_set_dsp(self._key, enable=True)

    async def async_turn_off(self, **_kwargs: Any) -> None:
        """Turn processing off for the current source."""
        await self.coordinator.async_set_dsp(self._key, enable=False)

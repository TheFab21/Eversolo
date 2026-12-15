"""Base entity for Eversolo."""

from __future__ import annotations

from collections.abc import Callable

from homeassistant.config_entries import ConfigEntry
from homeassistant.core import callback
from homeassistant.helpers.device_registry import CONNECTION_NETWORK_MAC, DeviceInfo
from homeassistant.helpers.entity import Entity, EntityDescription
from homeassistant.helpers.entity_platform import AddConfigEntryEntitiesCallback
from homeassistant.helpers.update_coordinator import CoordinatorEntity

from .const import ATTRIBUTION, DOMAIN, NAME
from .coordinator import EversoloDataUpdateCoordinator


class EversoloEntity(CoordinatorEntity[EversoloDataUpdateCoordinator]):
    """Represent an entity belonging to one Eversolo device."""

    _attr_attribution = ATTRIBUTION
    _attr_has_entity_name = True
    entity_description: EntityDescription

    def __init__(self, coordinator: EversoloDataUpdateCoordinator) -> None:
        """Initialize the entity while preserving legacy identifiers."""
        super().__init__(coordinator)
        entry = coordinator.config_entry
        self._attr_unique_id = entry.entry_id
        device_info = coordinator.device_info
        mac = device_info.get("net_mac")
        connections = {(CONNECTION_NETWORK_MAC, mac)} if mac else set()
        self._attr_device_info = DeviceInfo(
            identifiers={(DOMAIN, entry.entry_id)},
            connections=connections,
            name=entry.title,
            model=device_info.get("model"),
            model_id=device_info.get("model"),
            sw_version=device_info.get("firmware"),
            manufacturer=NAME,
        )


@callback
def async_add_dsp_entities(
    entry: ConfigEntry[EversoloDataUpdateCoordinator],
    async_add_entities: AddConfigEntryEntitiesCallback,
    entity_factory: Callable[[EversoloDataUpdateCoordinator, str], Entity],
) -> None:
    """Add one entity per DSP chain, now and whenever the device declares one.

    A device asleep when Home Assistant starts declares nothing, so creating
    the controls at setup only would lose them until the next restart.
    """
    coordinator = entry.runtime_data
    added: set[str] = set()

    @callback
    def add_declared() -> None:
        new = [key for key in coordinator.dsp_kinds if key not in added]
        if new:
            added.update(new)
            async_add_entities(entity_factory(coordinator, key) for key in new)

    add_declared()
    entry.async_on_unload(coordinator.async_add_listener(add_declared))

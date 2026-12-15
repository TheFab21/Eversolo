"""Data coordinator for Eversolo devices."""

from __future__ import annotations

from datetime import timedelta
from functools import partial
import time
from typing import Any

from homeassistant.config_entries import ConfigEntry
from homeassistant.const import CONF_HOST, CONF_PORT, CONF_URL
from homeassistant.core import HomeAssistant
from homeassistant.exceptions import ConfigEntryAuthFailed, HomeAssistantError
from homeassistant.helpers.update_coordinator import DataUpdateCoordinator, UpdateFailed
from homeassistant.helpers.device_registry import format_mac
from homeassistant.util import dt as dt_util
from wakeonlan import send_magic_packet
from yarl import URL

from .api import (
    EversoloApiClient,
    EversoloApiClientAuthenticationError,
    EversoloApiClientCommunicationError,
    EversoloApiClientError,
    EversoloApiClientUnsupportedError,
)
from .const import (
    CONF_ABLE_REMOTE_BOOT,
    CONF_ABLE_REMOTE_REBOOT,
    CONF_ABLE_REMOTE_SHUTDOWN,
    CONF_ABLE_REMOTE_SLEEP,
    CONF_FIRMWARE,
    CONF_MODEL,
    CONF_NET_MAC,
    CONF_POWER_BEHAVIOR,
    DEFAULT_POWER_BEHAVIOR,
    DEFAULT_UPDATE_INTERVAL,
    DOMAIN,
    DSP_KINDS,
    LOGGER,
    POWER_DOWN_SETTLE,
    SETTINGS_UPDATE_INTERVAL,
    TOLERATED_FAILED_POLLS,
    WOL_PORTS,
)
from .dlna import RENDERER_SEARCH_TARGETS

DLNA_DMR_DOMAIN = "dlna_dmr"


class EversoloDataUpdateCoordinator(DataUpdateCoordinator[dict[str, Any]]):
    """Coordinate real-time state and slower-changing device settings."""

    config_entry: ConfigEntry

    def __init__(
        self,
        hass: HomeAssistant,
        client: EversoloApiClient,
        config_entry: ConfigEntry,
    ) -> None:
        """Initialize the coordinator."""
        self.client = client
        self.device_info: dict[str, Any] = self._device_info_from_entry(config_entry)
        self._settings_data: dict[str, Any] = {}
        self._settings_refresh_at = 0.0
        # "dsp" / "eq" -> {"source": assignment, "configs": [{id, name}]}, for
        # the chains that apply to the current source only.
        self._dsp: dict[str, dict[str, Any]] = {}
        self._dsp_key: tuple[Any, ...] | None = None
        self._failed_polls = 0
        self._power_down_at: float | None = None
        self.last_realtime_update = None
        super().__init__(
            hass=hass,
            logger=LOGGER,
            config_entry=config_entry,
            name=DOMAIN,
            update_interval=timedelta(seconds=DEFAULT_UPDATE_INTERVAL),
        )
        self.data = {}

    @staticmethod
    def _device_info_from_entry(entry: ConfigEntry) -> dict[str, Any]:
        """Build the persisted identity fallback for an offline device."""
        return {
            "model": entry.data.get(CONF_MODEL),
            "firmware": entry.data.get(CONF_FIRMWARE),
            "net_mac": entry.data.get(CONF_NET_MAC),
            "ableRemoteBoot": entry.data.get(CONF_ABLE_REMOTE_BOOT, False),
            "ableRemoteSleep": entry.data.get(CONF_ABLE_REMOTE_SLEEP, False),
            "ableRemoteShutdown": entry.data.get(CONF_ABLE_REMOTE_SHUTDOWN, True),
            "ableRemoteReboot": entry.data.get(CONF_ABLE_REMOTE_REBOOT, True),
        }

    async def _async_setup(self) -> None:
        """Load device identity once, outside the two-second polling loop."""
        try:
            self.device_info = await self.client.async_get_device_model()
        except EversoloApiClientAuthenticationError as err:
            raise ConfigEntryAuthFailed from err
        except EversoloApiClientError as err:
            if not self.device_info.get(CONF_NET_MAC):
                raise UpdateFailed(
                    f"Could not identify Eversolo device: {err}"
                ) from err
            LOGGER.debug("Using persisted device identity while offline: %s", err)
            return

        persistent = {
            **self.config_entry.data,
            CONF_MODEL: self.device_info.get("model"),
            CONF_FIRMWARE: self.device_info.get("firmware"),
            CONF_NET_MAC: self.device_info.get("net_mac"),
            CONF_ABLE_REMOTE_BOOT: bool(self.device_info.get("ableRemoteBoot", False)),
            CONF_ABLE_REMOTE_SLEEP: bool(
                self.device_info.get("ableRemoteSleep", False)
            ),
            CONF_ABLE_REMOTE_SHUTDOWN: bool(
                self.device_info.get("ableRemoteShutdown", True)
            ),
            CONF_ABLE_REMOTE_REBOOT: bool(
                self.device_info.get("ableRemoteReboot", True)
            ),
        }
        persistent = {
            key: value for key, value in persistent.items() if value is not None
        }
        if persistent != dict(self.config_entry.data):
            self.hass.config_entries.async_update_entry(
                self.config_entry,
                data=persistent,
                title=self._device_title,
                unique_id=(
                    format_mac(mac)
                    if self.config_entry.unique_id is None
                    and (mac := self.device_info.get("net_mac"))
                    else self.config_entry.unique_id
                ),
            )

    @property
    def _device_title(self) -> str:
        """Return a friendly config-entry title."""
        model = self.device_info.get("model")
        return f"Eversolo {model}" if model else "Eversolo"

    @property
    def can_wake(self) -> bool:
        """Return whether Wake-on-LAN can be offered."""
        return bool(
            self.device_info.get("ableRemoteBoot") and self.device_info.get("net_mac")
        )

    @property
    def can_standby(self) -> bool:
        """Return whether standby is advertised or discovered."""
        if self.device_info.get("ableRemoteSleep"):
            return True
        options = self._settings_data.get("power_options", {}).get("data") or []
        return any(
            isinstance(option, dict) and option.get("tag") == "standby"
            for option in options
        )

    @property
    def _tolerated_failed_polls(self) -> int:
        """Return how many missed polls to ride out before reporting a loss.

        None of them while the device is shutting down on request: there a
        missed poll is the expected answer, and riding it out would leave the
        player reporting the state it had before the power button was pressed.
        A poll that still succeeds inside that window only means the device
        has not gone yet, so asking it to wake is what ends the window.
        """
        if self._power_down_at is None:
            return TOLERATED_FAILED_POLLS
        if time.monotonic() - self._power_down_at <= POWER_DOWN_SETTLE:
            return 0
        self._power_down_at = None
        return TOLERATED_FAILED_POLLS

    async def _async_update_data(self) -> dict[str, Any]:
        """Refresh playback state quickly and settings only when due."""
        try:
            playback = await self.client.async_get_music_control_state()
        except EversoloApiClientAuthenticationError as err:
            raise ConfigEntryAuthFailed from err
        except EversoloApiClientCommunicationError as err:
            self._failed_polls += 1
            if self.data and self._failed_polls <= self._tolerated_failed_polls:
                LOGGER.debug(
                    "Keeping the last Eversolo state after %s failed poll(s): %s",
                    self._failed_polls,
                    err,
                )
                return self.data
            raise UpdateFailed(str(err)) from err
        except EversoloApiClientError as err:
            raise UpdateFailed(f"Invalid Eversolo response: {err}") from err

        self._failed_polls = 0
        now = time.monotonic()
        settings_refreshed = now >= self._settings_refresh_at
        if settings_refreshed:
            self._settings_data = await self.client.async_get_settings_data(
                self._settings_data
            )
            self._settings_refresh_at = now + SETTINGS_UPDATE_INTERVAL

        dsp_key = self._dsp_state_key(playback)
        if settings_refreshed or dsp_key != self._dsp_key:
            self._dsp_key = dsp_key
            self._dsp = await self._async_fetch_dsp(playback)

        self.last_realtime_update = dt_util.utcnow()
        return {
            "music_control_state": playback,
            **self._settings_data,
            "dsp": self._dsp,
        }

    def _dsp_state_key(self, playback: dict[str, Any]) -> tuple[Any, ...]:
        """Return what the DSP assignment depends on, to re-read it on change.

        The assignment belongs to the current input and output, and switching
        it on or off moves the active flags: a change in any of them means
        the stored assignment no longer describes the source playing.
        """
        io_state = self._settings_data.get("input_output_state") or {}
        return (
            io_state.get("inputIndex"),
            io_state.get("outputIndex"),
            *(
                (playback.get(kind.offered_flag), playback.get(kind.active_flag))
                for kind in DSP_KINDS.values()
            ),
        )

    async def _async_fetch_dsp(
        self, playback: dict[str, Any]
    ) -> dict[str, dict[str, Any]]:
        """Read the DSP and EQ assignment of the current source, and its choices.

        A chain the current source does not offer is left out. One that could
        not be read keeps its last known value, so a missed request does not
        make the controls disappear.
        """
        dsp: dict[str, dict[str, Any]] = {}
        for key, kind in DSP_KINDS.items():
            if not playback.get(kind.offered_flag):
                continue
            try:
                source = await self.client.async_get_dsp_current_source(kind.is_dsp)
                configs = (
                    await self.client.async_get_dsp_configs(kind.is_dsp)
                    if source
                    else []
                )
            except EversoloApiClientUnsupportedError:
                LOGGER.debug("This firmware does not serve the %s settings", key)
                continue
            except EversoloApiClientError as err:
                LOGGER.debug("Could not refresh the %s settings: %s", key, err)
                if key in self._dsp:
                    dsp[key] = self._dsp[key]
                continue
            if source:
                dsp[key] = {"source": source, "configs": configs}
        return dsp

    @property
    def dsp_kinds(self) -> list[str]:
        """Return the processing chains this device has, to create their controls."""
        playback = (self.data or {}).get("music_control_state") or {}
        return [
            key
            for key, kind in DSP_KINDS.items()
            if self.device_info.get(kind.model_flag) or playback.get(kind.offered_flag)
        ]

    async def async_set_dsp(
        self, key: str, *, enable: bool | None = None, config_id: Any = None
    ) -> None:
        """Switch a chain on or off for the current source, or change its configuration.

        The assignment is read again first: the source may have changed since
        the last poll, and the device expects the current source's own id.
        Whatever is not being changed is sent back as the device reported it.
        """
        kind = DSP_KINDS[key]
        try:
            source = await self.client.async_get_dsp_current_source(kind.is_dsp)
            if source is None:
                raise HomeAssistantError(
                    translation_domain=DOMAIN,
                    translation_key="dsp_not_available",
                )
            await self.client.async_set_dsp_source(
                source,
                bool(source.get("enable")) if enable is None else enable,
                source.get("eqId") if config_id is None else config_id,
            )
        except EversoloApiClientError as err:
            raise HomeAssistantError(
                translation_domain=DOMAIN,
                translation_key="dsp_set_failed",
                translation_placeholders={"error": str(err)},
            ) from err
        self._dsp_key = None
        await self.async_request_refresh()

    async def async_refresh_settings(self) -> None:
        """Force settings to refresh after a command changes them."""
        self._settings_refresh_at = 0
        await self.async_request_refresh()

    async def async_send_wol(self) -> None:
        """Send the magic packet on Eversolo's documented and legacy ports."""
        net_mac = self.device_info.get("net_mac")
        if not net_mac:
            LOGGER.warning("No wired MAC address is available for Wake-on-LAN")
            return
        self._power_down_at = None
        for port in WOL_PORTS:
            await self.hass.async_add_executor_job(
                partial(send_magic_packet, net_mac, port=port)
            )

    async def async_power_off(self) -> None:
        """Apply the configured power-off behavior."""
        behavior = self.config_entry.options.get(
            CONF_POWER_BEHAVIOR, DEFAULT_POWER_BEHAVIOR
        )
        if behavior == "standby" and self.can_standby:
            await self.client.async_trigger_standby()
        else:
            await self.client.async_trigger_power_off()
        self._power_down_at = time.monotonic()
        await self.async_request_refresh()

    async def async_dlna_locations(self) -> list[str]:
        """Return the DLNA description URLs Home Assistant knows for this device.

        The SSDP cache comes first: Home Assistant refreshes it whenever the
        device announces itself, so it follows the renderer when its port
        changes. The URL stored by Home Assistant's dlna_dmr integration is
        the fallback, for when the cache has not heard from the device yet.
        """
        # Imported here: the module needs async-upnp-client, which Home
        # Assistant installs for ssdp, a declared dependency, before this runs.
        from homeassistant.components import ssdp

        candidates: list[str | None] = []
        for target in RENDERER_SEARCH_TARGETS:
            candidates.extend(
                info.ssdp_location
                for info in await ssdp.async_get_discovery_info_by_st(self.hass, target)
            )
        candidates.extend(
            entry.data.get(CONF_URL)
            for entry in self.hass.config_entries.async_entries(DLNA_DMR_DOMAIN)
        )
        locations: list[str] = []
        for location in candidates:
            if (
                location
                and location not in locations
                and URL(location).host == self.client.host
            ):
                locations.append(location)
        return locations

    @property
    def diagnostics_summary(self) -> dict[str, Any]:
        """Return non-sensitive coordinator state for diagnostics."""
        return {
            "host": self.config_entry.data.get(CONF_HOST),
            "port": self.config_entry.data.get(CONF_PORT),
            "last_update_success": self.last_update_success,
            "device_info": self.device_info,
            "available_data": sorted(self.data),
            "library_prefix": self.client.library_prefix,
            "dsp": self._dsp,
        }

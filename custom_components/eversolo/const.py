"""Constants for eversolo."""

from dataclasses import dataclass
from logging import Logger, getLogger

LOGGER: Logger = getLogger(__package__)

NAME = "Eversolo"
DOMAIN = "eversolo"
ATTRIBUTION = ""

DEFAULT_PORT = 9529
DEFAULT_UPDATE_INTERVAL = 2
SETTINGS_UPDATE_INTERVAL = 30
# A streamer busy decoding can miss a two-second poll; keep the last state for
# a few of them instead of flapping the entities and logging an error.
TOLERATED_FAILED_POLLS = 3
# Once a power-down was asked for, a missed poll is the device leaving rather
# than a glitch to ride out, for as long as it takes to shut down.
POWER_DOWN_SETTLE = 60

DEFAULT_POWER_BEHAVIOR = "poweroff"
POWER_BEHAVIOR_STANDBY = "standby"
POWER_BEHAVIORS = (DEFAULT_POWER_BEHAVIOR, POWER_BEHAVIOR_STANDBY)
CONF_POWER_BEHAVIOR = "power_behavior"
# Look up a radio track's cover on Deezer from its artist and title. Off by
# default: it sends what is playing to a service outside the home.
CONF_ARTWORK_LOOKUP = "artwork_lookup"

WOL_PORTS = (9517, 9)

CONF_NET_MAC = "net_mac"
CONF_MODEL = "model"
CONF_FIRMWARE = "firmware"
CONF_ABLE_REMOTE_BOOT = "able_remote_boot"
CONF_ABLE_REMOTE_SLEEP = "able_remote_sleep"
CONF_ABLE_REMOTE_SHUTDOWN = "able_remote_shutdown"
CONF_ABLE_REMOTE_REBOOT = "able_remote_reboot"


@dataclass(frozen=True)
class DspKind:
    """One of the two processing chains a source can be assigned to."""

    is_dsp: bool
    """Ask the DSP endpoints with isDSP=true (the processor) or false (the EQ)."""
    model_flag: str
    """getModel flag saying the device has this chain at all."""
    offered_flag: str
    """getState flag saying the current source and output offer it."""
    active_flag: str
    """getState flag saying it is on for the current source."""


# The full processor, which some models have on their analog outputs, and the
# equalizer, where the DMP-A6 keeps its room correction. getModel spells the
# EQ flag hasEqSetting, getState hasEQSetting.
DSP_KINDS: dict[str, DspKind] = {
    "dsp": DspKind(True, "hasDspSetting", "hasDspSetting", "dspActive"),
    "eq": DspKind(False, "hasEqSetting", "hasEQSetting", "eqActive"),
}

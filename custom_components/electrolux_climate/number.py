"""On and off timers for an Electrolux/Kelvinator AC, as number entities.

The unit reports both timers in its status as a countdown:
    "timer": "0028|01|0058|00"
i.e. HHMM left on the on-timer (tag 01) and on the off-timer (tag 00);
0000 means that timer isn't set. Setting one sends {"timer": "HHMM|0X"}
(electrolux.set_timer) with the same tags. Values here are minutes left.
"""
import json
import logging
import typing as t
from datetime import timedelta

import broadlink

from .electrolux import electrolux, DEVICE_TYPE

from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant
from homeassistant.helpers import device_registry as dr
from homeassistant.helpers.entity import async_generate_entity_id
from homeassistant.exceptions import ConfigEntryNotReady, HomeAssistantError
from homeassistant.util import slugify

from .const import DOMAIN, DEVICE_NAME, MANUFACTURER

from broadlink.const import DEFAULT_TIMEOUT
from broadlink.exceptions import AuthenticationError, NetworkTimeoutError, BroadlinkException

from homeassistant.components.number import NumberEntity, NumberMode
from homeassistant.const import CONF_HOST, CONF_MAC, CONF_NAME, UnitOfTime

_LOGGER = logging.getLogger(__name__)

# A countdown in minutes doesn't need the 5 s poll the climate entity uses,
# and the units' Wi-Fi is flaky enough that extra traffic is worth avoiding.
SCAN_INTERVAL = timedelta(seconds=30)

MAX_MINUTES = 23 * 60 + 59  # electrolux.set_timer clamps hours to 0-23

TAG_ON = "01"
TAG_OFF = "00"


def parse_timers(raw: str) -> dict[str, int]:
    """Parse "HHMM|01|HHMM|00" into {"01": minutes, "00": minutes}.

    Goes by the tags rather than position, so a reply with the slots in
    the other order, or only one slot, still parses. Raises ValueError on
    anything it doesn't understand.
    """
    parts = raw.split("|")
    if len(parts) % 2:
        raise ValueError(f"unexpected timer format: {raw!r}")
    timers = {}
    for value, tag in zip(parts[0::2], parts[1::2]):
        if len(value) != 4 or not value.isdigit():
            raise ValueError(f"unexpected timer value: {raw!r}")
        timers[tag] = int(value[:2]) * 60 + int(value[2:])
    return timers


async def async_setup_entry(hass: HomeAssistant, entry: ConfigEntry, add_entities_async) -> bool:
    """Set up the on and off timers for one AC."""

    host = entry.data[CONF_HOST]
    mac = bytes.fromhex(entry.data[CONF_MAC])
    location = entry.title

    # Discovered once in __init__.py's async_setup_entry, shared by all platforms.
    sn = hass.data[DOMAIN][entry.entry_id]["sn"]

    # One connection for both timers: each poll reads both from one status reply.
    device = electrolux(
        (host, broadlink.DEFAULT_PORT), mac, DEVICE_TYPE, DEFAULT_TIMEOUT,
        entry.data[CONF_NAME] + " Timers", "", MANUFACTURER, False)
    try:
        await hass.async_add_executor_job(device.auth)
    except AuthenticationError:
        return False
    except (NetworkTimeoutError, OSError) as err:
        raise ConfigEntryNotReady from err
    except BroadlinkException:
        return False

    location_slug = slugify(location) or "electrolux"
    entities = []
    for on_timer, key in ((True, "on_timer"), (False, "off_timer")):
        ent = ElectroluxTimerEntity(device, sn, location, mac, on_timer)
        # Same caveat as climate.py: only affects never-registered entities.
        ent.entity_id = async_generate_entity_id(
            "number.{}", f"{location_slug}_air_conditioner_{key}", hass=hass
        )
        entities.append(ent)

    add_entities_async(entities, True)

    return True


class ElectroluxTimerEntity(NumberEntity):
    """Minutes left on the unit's on- or off-timer; 0 means not set."""

    _attr_has_entity_name = True
    _attr_native_min_value = 0
    _attr_native_max_value = MAX_MINUTES
    _attr_native_step = 1
    _attr_native_unit_of_measurement = UnitOfTime.MINUTES
    _attr_mode = NumberMode.BOX

    def __init__(self, device: electrolux, sn: str, location: str, mac: t.Union[bytes, str], on_timer: bool):
        super().__init__()
        self.device = device
        self.sn = sn
        self.location = location
        self.mac = mac
        self.on_timer = on_timer
        self.tag = TAG_ON if on_timer else TAG_OFF

        self._attr_unique_id = sn + ("-on-timer" if on_timer else "-off-timer")
        # Displays as "Air Conditioner On timer" / "Air Conditioner Off timer".
        self._attr_name = "On timer" if on_timer else "Off timer"
        self._attr_icon = "mdi:timer-play-outline" if on_timer else "mdi:timer-off-outline"

    def update(self):
        try:
            state = json.loads(self.device.get_status())
        except (NetworkTimeoutError, OSError, BroadlinkException) as err:
            # Same expected Wi-Fi reconnect window as the other entities.
            _LOGGER.debug("%s Air Conditioner timers unreachable during poll: %s", self.location, err)
            self._attr_available = False
            return

        if "sn" in state and state["sn"] != self.sn:
            self._attr_available = False
            return

        try:
            minutes = parse_timers(state["timer"])[self.tag]
        except (KeyError, ValueError) as err:
            _LOGGER.debug("%s Air Conditioner: can't read %s timer from status: %s",
                          self.location, "on" if self.on_timer else "off", err)
            self._attr_available = False
            return

        self._attr_available = True
        self._attr_native_value = minutes

    def set_native_value(self, value: float) -> None:
        minutes = max(0, min(int(round(value)), MAX_MINUTES))
        try:
            if minutes == 0:
                self.device.clear_timer(self.on_timer)
            else:
                self.device.set_timer(self.on_timer, minutes // 60, minutes % 60)
        except (NetworkTimeoutError, OSError, BroadlinkException) as err:
            raise HomeAssistantError(
                f"Couldn't reach {self.location} Air Conditioner: {err}"
            ) from err

    @property
    def device_info(self) -> dr.DeviceInfo:
        """Must match climate.py's and switch.py's device_info exactly."""
        return dr.DeviceInfo(
            connections={(dr.CONNECTION_NETWORK_MAC, self.mac.hex())},
            identifiers={(DOMAIN, self.sn)},
            name=DEVICE_NAME,
            manufacturer=MANUFACTURER,
            suggested_area=self.location,
        )

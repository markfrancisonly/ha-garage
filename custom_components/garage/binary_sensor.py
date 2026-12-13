"""Binary sensors for the garage integration: open (the door contact) and traveling."""

from __future__ import annotations

from homeassistant.components.binary_sensor import (
    BinarySensorDeviceClass,
    BinarySensorEntity,
)
from homeassistant.core import HomeAssistant, callback
from homeassistant.helpers.device_registry import DeviceInfo
from homeassistant.helpers.dispatcher import async_dispatcher_connect
from homeassistant.helpers.entity_platform import AddEntitiesCallback

from . import GarageConfigEntry
from .const import DOMAIN, SIGNAL_UPDATE


async def async_setup_entry(
    hass: HomeAssistant,
    entry: GarageConfigEntry,
    async_add_entities: AddEntitiesCallback,
) -> None:
    """Set up the open and traveling sensors."""
    async_add_entities([GarageOpenSensor(entry), GarageTravelingSensor(entry)])


class GarageOpenSensor(BinarySensorEntity):
    """The door as a contact: on while it is not confirmed closed.

    What alarms, groups and scripts read instead of the raw tilt sensor. It
    needs only the tilt sensor, so a relay that is offline does not blind it.
    """

    _attr_device_class = BinarySensorDeviceClass.GARAGE_DOOR
    _attr_has_entity_name = True
    _attr_name = None  # the door itself, like the cover: binary_sensor.<name>
    _attr_should_poll = False

    def __init__(self, entry: GarageConfigEntry) -> None:
        self._door = entry.runtime_data
        self._attr_unique_id = f"{entry.entry_id}_open"
        self._attr_device_info = DeviceInfo(
            identifiers={(DOMAIN, entry.entry_id)}, name=entry.title
        )

    async def async_added_to_hass(self) -> None:
        self.async_on_remove(
            async_dispatcher_connect(
                self.hass,
                SIGNAL_UPDATE.format(self._door.entry_id),
                self._handle_update,
            )
        )

    @callback
    def _handle_update(self) -> None:
        self.async_write_ha_state()

    @property
    def available(self) -> bool:
        return self._door.tilt_available

    @property
    def is_on(self) -> bool:
        return self._door.confirmed_open


class GarageTravelingSensor(BinarySensorEntity):
    """On while the door is (believed to be) in motion. Timer-accurate."""

    _attr_device_class = BinarySensorDeviceClass.MOVING
    _attr_has_entity_name = True
    _attr_translation_key = "traveling"
    _attr_should_poll = False

    def __init__(self, entry: GarageConfigEntry) -> None:
        self._door = entry.runtime_data
        self._attr_unique_id = f"{entry.entry_id}_traveling"
        self._attr_device_info = DeviceInfo(
            identifiers={(DOMAIN, entry.entry_id)}, name=entry.title
        )

    async def async_added_to_hass(self) -> None:
        self.async_on_remove(
            async_dispatcher_connect(
                self.hass,
                SIGNAL_UPDATE.format(self._door.entry_id),
                self._handle_update,
            )
        )

    @callback
    def _handle_update(self) -> None:
        self.async_write_ha_state()

    @property
    def available(self) -> bool:
        return self._door.available

    @property
    def is_on(self) -> bool:
        return self._door.motion is not None

    @property
    def extra_state_attributes(self) -> dict[str, str | None]:
        return {"direction": self._door.motion}

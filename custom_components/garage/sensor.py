"""Diagnostic sensors for the garage integration."""

from __future__ import annotations

from homeassistant.components.sensor import (
    RestoreSensor,
    SensorDeviceClass,
    SensorEntity,
)
from homeassistant.const import EntityCategory, UnitOfTime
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
    """Set up the press-gap and closed-spell sensors."""
    async_add_entities(
        [
            GaragePressGapSensor(entry),
            GarageClosedSpellSensor(entry),
        ]
    )


class GarageSecondsSensor(RestoreSensor, SensorEntity):
    """Base: a restored seconds value pushed from the door state machine."""

    _attr_device_class = SensorDeviceClass.DURATION
    _attr_native_unit_of_measurement = UnitOfTime.SECONDS
    _attr_suggested_display_precision = 1
    _attr_entity_category = EntityCategory.DIAGNOSTIC
    _attr_has_entity_name = True
    _attr_should_poll = False

    def __init__(self, entry: GarageConfigEntry, key: str) -> None:
        self._door = entry.runtime_data
        self._attr_unique_id = f"{entry.entry_id}_{key}"
        self._attr_translation_key = key
        self._attr_device_info = DeviceInfo(
            identifiers={(DOMAIN, entry.entry_id)}, name=entry.title
        )

    async def async_added_to_hass(self) -> None:
        await super().async_added_to_hass()
        if self._current() is None:
            data = await self.async_get_last_sensor_data()
            if data is not None and type(data.native_value) in (int, float):
                self._restore(float(data.native_value))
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
    def native_value(self) -> float | None:
        return self._current()

    def _current(self) -> float | None:
        raise NotImplementedError

    def _restore(self, value: float) -> None:
        raise NotImplementedError


class GaragePressGapSensor(GarageSecondsSensor):
    """Seconds between the last two relay presses (<13 = collision)."""

    def __init__(self, entry: GarageConfigEntry) -> None:
        super().__init__(entry, "press_gap")

    def _current(self) -> float | None:
        return self._door.press_gap

    def _restore(self, value: float) -> None:
        self._door.press_gap = value


class GarageClosedSpellSensor(GarageSecondsSensor):
    """Seconds the door stayed closed before its last reopen (<=5 = reversal)."""

    def __init__(self, entry: GarageConfigEntry) -> None:
        super().__init__(entry, "last_closed_spell")

    def _current(self) -> float | None:
        return self._door.last_closed_spell

    def _restore(self, value: float) -> None:
        self._door.last_closed_spell = value

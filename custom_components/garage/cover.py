"""Cover entity for the garage integration."""

from __future__ import annotations

from statistics import median
from typing import Any

from homeassistant.components.cover import (
    CoverDeviceClass,
    CoverEntity,
    CoverEntityFeature,
)
from homeassistant.core import HomeAssistant, callback
from homeassistant.helpers import entity_platform
from homeassistant.helpers.device_registry import DeviceInfo
from homeassistant.helpers.dispatcher import async_dispatcher_connect
from homeassistant.helpers.entity_platform import AddEntitiesCallback
from homeassistant.helpers.restore_state import RestoredExtraData, RestoreEntity

from . import GarageConfigEntry
from .const import DIR_DOWN, DIR_UP, DOMAIN, SERVICE_PRESS, SIGNAL_UPDATE

ATTR_AMBIGUOUS = "ambiguous"
ATTR_LAST_OPERATION = "last_operation"
ATTR_PREDICTED = "predicted_press_direction"
ATTR_PRESS_GAP = "last_press_gap"
ATTR_STOPPED_MID_TRAVEL = "stopped_mid_travel"
ATTR_DOOR_POSITION = "door_position"
ATTR_SENSOR_AVAILABLE = "sensor_available"
ATTR_RELAY_AVAILABLE = "relay_available"
ATTR_TRAVEL_TIME = "travel_time"
ATTR_TRAVEL_TIME_CONFIGURED = "travel_time_configured"
ATTR_OPEN_SECONDS = "sensor_on_seconds"
ATTR_OPEN_SAMPLES = "sensor_on_samples"
ATTR_CLOSE_SECONDS = "sensor_off_seconds"
ATTR_CLOSE_SAMPLES = "sensor_off_samples"
ATTR_POSITION_MIN = "position_min"
ATTR_POSITION_MAX = "position_max"
ATTR_POSITION_ESTIMATE = "position_estimate"
ATTR_MODEL_RESIDUAL = "model_residual"


async def async_setup_entry(
    hass: HomeAssistant,
    entry: GarageConfigEntry,
    async_add_entities: AddEntitiesCallback,
) -> None:
    """Set up the garage cover."""
    platform = entity_platform.async_get_current_platform()
    platform.async_register_entity_service(SERVICE_PRESS, None, "async_press")
    async_add_entities([GarageCover(entry)])


class GarageCover(CoverEntity, RestoreEntity):
    """Momentary-button garage door cover, timer-driven."""

    _attr_device_class = CoverDeviceClass.GARAGE
    _attr_supported_features = (
        CoverEntityFeature.OPEN | CoverEntityFeature.CLOSE | CoverEntityFeature.STOP
    )
    _attr_has_entity_name = True
    _attr_name = None
    _attr_should_poll = False

    def __init__(self, entry: GarageConfigEntry) -> None:
        self._door = entry.runtime_data
        self._attr_unique_id = entry.entry_id
        self._attr_device_info = DeviceInfo(
            identifiers={(DOMAIN, entry.entry_id)},
            name=entry.title,
            manufacturer="ha-garage",
            model="Momentary-button garage door",
        )

    async def async_added_to_hass(self) -> None:
        """Restore opener memory, then subscribe to door updates."""
        await super().async_added_to_hass()
        extra = await self.async_get_last_extra_data()
        last = await self.async_get_last_state()
        if extra is not None and "last_operation" in (kept := extra.as_dict()):
            self._door.restore(
                kept.get("last_operation"),
                kept.get("ambiguous"),
                kept.get("door_position"),
                kept.get("open_times"),
                kept.get("close_times"),
            )
        elif last is not None:  # stored before the door kept its own memory
            self._door.restore(
                last.attributes.get(ATTR_LAST_OPERATION),
                last.attributes.get(ATTR_AMBIGUOUS),
                last.attributes.get(ATTR_DOOR_POSITION),
            )
        self._door.cover_entity_id = self.entity_id
        self.async_on_remove(
            async_dispatcher_connect(
                self.hass,
                SIGNAL_UPDATE.format(self._door.entry_id),
                self._handle_update,
            )
        )

    @property
    def extra_restore_state_data(self) -> RestoredExtraData:
        """The door's memory, kept whatever state the cover is in."""
        return RestoredExtraData(self._door.memory())

    @callback
    def _handle_update(self) -> None:
        self.async_write_ha_state()

    @property
    def available(self) -> bool:
        return self._door.available

    @property
    def is_opening(self) -> bool:
        return self._door.motion == DIR_UP

    @property
    def is_closing(self) -> bool:
        return self._door.motion == DIR_DOWN

    @property
    def is_closed(self) -> bool | None:
        if self._door.motion is not None:
            return False
        if self._door.door_position == "mid":
            # Confirmed mid-travel: the door is demonstrably not closed even
            # when the binary sensor reads closed (its blind zone).
            return False
        return not self._door.tilt_on

    @property
    def extra_state_attributes(self) -> dict[str, Any]:
        bounds = self._door.position_bounds
        return {
            ATTR_AMBIGUOUS: self._door.ambiguous,
            ATTR_LAST_OPERATION: self._door.last_operation,
            ATTR_PREDICTED: self._door.predicted_press_direction,
            ATTR_PRESS_GAP: self._door.press_gap,
            ATTR_STOPPED_MID_TRAVEL: self._door.stopped_mid_travel,
            ATTR_DOOR_POSITION: self._door.door_position,
            ATTR_POSITION_MIN: bounds[0] if bounds else None,
            ATTR_POSITION_MAX: bounds[1] if bounds else None,
            ATTR_POSITION_ESTIMATE: self._door.position_estimate,
            ATTR_MODEL_RESIDUAL: self._door.model_residual,
            ATTR_SENSOR_AVAILABLE: self._door.sensor_available,
            ATTR_RELAY_AVAILABLE: self._door.relay_available,
            ATTR_TRAVEL_TIME: self._door.travel_time,
            ATTR_TRAVEL_TIME_CONFIGURED: self._door._travel_time_config,
            ATTR_OPEN_SECONDS: median(opens) if (opens := self._door.open_times) else None,
            ATTR_OPEN_SAMPLES: len(self._door.open_times),
            ATTR_CLOSE_SECONDS: median(closes) if (closes := self._door.close_times) else None,
            ATTR_CLOSE_SAMPLES: len(self._door.close_times),
        }

    async def async_open_cover(self, **kwargs: Any) -> None:
        await self._door.async_open()

    async def async_close_cover(self, **kwargs: Any) -> None:
        await self._door.async_close()

    async def async_stop_cover(self, **kwargs: Any) -> None:
        await self._door.async_stop()

    async def async_toggle(self, **kwargs: Any) -> None:
        """Dispatch on raw sensor + motion, not on is_closed.

        is_closed honors the confirmed-mid confidence override for display;
        routing taps through it would let the confidence layer steer presses
        (SPEC invariant 6) and dead-tap on a stuck door. Wall-button truth
        instead: moving -> stop, sensor closed-side -> open, else -> close.
        """
        if self._door.motion is not None:
            await self._door.async_stop()
        elif self._door.tilt_on:
            await self._door.async_close()
        else:
            await self._door.async_open()

    async def async_press(self) -> None:
        """garage.press — explicit raw wall-button press."""
        await self._door.async_raw_press()

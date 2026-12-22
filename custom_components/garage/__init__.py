"""Garage: momentary-button garage door with a tilt sensor.

One config entry models one door. See SPEC.md for the contract.
"""

from __future__ import annotations

from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant

from .const import (
    CONF_BUTTON,
    CONF_SELF_TUNING,
    CONF_THRESHOLD_OFF,
    CONF_THRESHOLD_ON,
    CONF_TILT,
    CONF_TRAVEL_TIME,
    CONF_TRIP,
    DEFAULT_TRIP,
    PLATFORMS,
)
from .door import GarageDoor

type GarageConfigEntry = ConfigEntry[GarageDoor]


def _opt(entry: ConfigEntry, key: str, default=None):
    return entry.options.get(key, entry.data.get(key, default))


def trip_points(entry: ConfigEntry) -> tuple[float, float]:
    """Where the sensor flips (on above, off below).

    Old entries hold the two as separate legacy keys; a trip point saved in the
    options since then replaces both.
    """
    if CONF_TRIP in entry.options:
        return entry.options[CONF_TRIP], entry.options[CONF_TRIP]
    trip = _opt(entry, CONF_TRIP, DEFAULT_TRIP)
    return _opt(entry, CONF_THRESHOLD_ON, trip), _opt(entry, CONF_THRESHOLD_OFF, trip)


async def async_setup_entry(hass: HomeAssistant, entry: GarageConfigEntry) -> bool:
    """Set up one garage door from a config entry."""
    door = GarageDoor(
        hass,
        entry.entry_id,
        entry.title,
        _opt(entry, CONF_BUTTON),
        _opt(entry, CONF_TILT),
        _opt(entry, CONF_TRAVEL_TIME, 12.0),
        *trip_points(entry),
        bool(_opt(entry, CONF_SELF_TUNING, True)),
    )
    entry.runtime_data = door

    await hass.config_entries.async_forward_entry_setups(entry, PLATFORMS)
    # The cover platform restores last_operation/ambiguous during its setup;
    # attach listeners only after that so restore wins over live seeding.
    await door.async_setup()

    entry.async_on_unload(entry.add_update_listener(_async_update_listener))
    return True


async def _async_update_listener(hass: HomeAssistant, entry: GarageConfigEntry) -> None:
    """Reload the entry when options change."""
    await hass.config_entries.async_reload(entry.entry_id)


async def async_unload_entry(hass: HomeAssistant, entry: GarageConfigEntry) -> bool:
    """Unload a config entry."""
    unload_ok = await hass.config_entries.async_unload_platforms(entry, PLATFORMS)
    if unload_ok:
        entry.runtime_data.async_shutdown()
    return unload_ok

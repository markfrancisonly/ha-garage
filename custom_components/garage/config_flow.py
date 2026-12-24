"""Config flow for the garage integration."""

from __future__ import annotations

from typing import Any

import voluptuous as vol

from homeassistant.config_entries import (
    ConfigEntry,
    ConfigFlow,
    ConfigFlowResult,
    OptionsFlow,
)
from homeassistant.const import CONF_NAME
from homeassistant.core import callback
from homeassistant.helpers.selector import (
    BooleanSelector,
    EntitySelector,
    EntitySelectorConfig,
    NumberSelector,
    NumberSelectorConfig,
    NumberSelectorMode,
    TextSelector,
)

from .const import (
    CONF_BUTTON,
    CONF_SELF_TUNING,
    CONF_THRESHOLD_ON,
    CONF_TILT,
    CONF_TRAVEL_TIME,
    CONF_TRIP,
    DEFAULT_TRIP,
    DEFAULT_TRAVEL_TIME,
    DOMAIN,
    MAX_TRAVEL_TIME,
    MIN_TRAVEL_TIME,
)
from .tuning import MIN_SAMPLES

_TRAVEL_SELECTOR = NumberSelector(
    NumberSelectorConfig(
        min=MIN_TRAVEL_TIME,
        max=MAX_TRAVEL_TIME,
        step=0.1,  # as fine as a tuned value
        unit_of_measurement="s",
        mode=NumberSelectorMode.BOX,
    )
)

_PERCENT_SELECTOR = NumberSelector(
    NumberSelectorConfig(
        min=0,
        max=100,
        step=0.1,
        unit_of_measurement="%",
        mode=NumberSelectorMode.BOX,
    )
)


def _schema(defaults: dict[str, Any]) -> vol.Schema:
    return vol.Schema(
        {
            vol.Required(
                CONF_BUTTON, default=defaults.get(CONF_BUTTON, vol.UNDEFINED)
            ): EntitySelector(EntitySelectorConfig(domain="switch")),
            vol.Required(
                CONF_TILT, default=defaults.get(CONF_TILT, vol.UNDEFINED)
            ): EntitySelector(EntitySelectorConfig(domain="binary_sensor")),
            vol.Required(
                CONF_TRAVEL_TIME,
                default=defaults.get(CONF_TRAVEL_TIME, DEFAULT_TRAVEL_TIME),
            ): _TRAVEL_SELECTOR,
            vol.Required(
                CONF_TRIP, default=defaults.get(CONF_TRIP, DEFAULT_TRIP)
            ): _PERCENT_SELECTOR,
            vol.Required(
                CONF_SELF_TUNING, default=defaults.get(CONF_SELF_TUNING, True)
            ): BooleanSelector(),
        }
    )


class GarageConfigFlow(ConfigFlow, domain=DOMAIN):
    """Handle a config flow for one garage door."""

    VERSION = 1

    async def async_step_user(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Ask for name, relay switch, tilt sensor and travel time."""
        errors: dict[str, str] = {}
        if user_input is not None:
            await self.async_set_unique_id(user_input[CONF_BUTTON])
            self._abort_if_unique_id_configured()
            if user_input[CONF_BUTTON] == user_input[CONF_TILT]:
                errors["base"] = "same_entity"
            else:
                name = user_input.pop(CONF_NAME)
                return self.async_create_entry(title=name, data=user_input)

        schema = vol.Schema(
            {vol.Required(CONF_NAME): TextSelector()}
        ).extend(_schema(user_input or {}).schema)
        return self.async_show_form(
            step_id="user", data_schema=schema, errors=errors
        )

    @staticmethod
    @callback
    def async_get_options_flow(config_entry: ConfigEntry) -> GarageOptionsFlow:
        """Get the options flow."""
        return GarageOptionsFlow()


class GarageOptionsFlow(OptionsFlow):
    """Adjust a door; the entry reloads on save.

    The form shows the travel time and trip point the door uses, and uses what is
    saved: a changed number replaces the setting and starts self-tuning over.
    """

    _shown: dict[str, float] | None = None

    async def async_step_init(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Manage options (stored wholesale; options win over data)."""
        errors: dict[str, str] = {}
        entry = self.config_entry
        door = getattr(entry, "runtime_data", None)  # None: not loaded

        def opt(key: str, default: Any = None) -> Any:
            return entry.options.get(key, entry.data.get(key, default))

        numbers = {
            CONF_TRAVEL_TIME: opt(CONF_TRAVEL_TIME, DEFAULT_TRAVEL_TIME),
            CONF_TRIP: opt(CONF_TRIP, opt(CONF_THRESHOLD_ON, DEFAULT_TRIP)),
        }
        if self._shown is None:
            self._shown = numbers if door is None else {
                CONF_TRAVEL_TIME: door.travel_time,
                CONF_TRIP: door.trip_point,
            }
        if user_input is not None:
            button = user_input[CONF_BUTTON]
            owner = self.hass.config_entries.async_entry_for_domain_unique_id(
                DOMAIN, button
            )
            if button == user_input[CONF_TILT]:
                errors["base"] = "same_entity"
            elif owner is not None and owner.entry_id != entry.entry_id:
                errors["base"] = "already_configured"
            else:
                if any(user_input[key] != self._shown[key] for key in numbers):
                    if door is not None:
                        door.tuning.forget()
                elif user_input[CONF_SELF_TUNING]:
                    # Tuned numbers are not a new setting to tune from.
                    user_input = {**user_input, **numbers}
                # The relay is the entry's unique id. Both in one update, so
                # the entry reloads once; the options below change nothing more.
                self.hass.config_entries.async_update_entry(
                    entry, unique_id=button, options=user_input
                )
                return self.async_create_entry(title="", data=user_input)

        def timed(times: str) -> str:
            if door is None:
                return "–"
            return str(min(MIN_SAMPLES, len(getattr(door.tuning, times))))

        return self.async_show_form(
            step_id="init",
            data_schema=_schema(
                user_input
                or {
                    CONF_BUTTON: opt(CONF_BUTTON),
                    CONF_TILT: opt(CONF_TILT),
                    **self._shown,
                    CONF_SELF_TUNING: opt(CONF_SELF_TUNING, True),
                }
            ),
            errors=errors,
            description_placeholders={
                "openings": timed("open_times"),
                "closes": timed("close_times"),
            },
        )

"""Garage door state machine.

Models one momentary-button garage door observed through a binary position
sensor. SPEC.md is the contract; the invariants there are law: no autonomous
presses, at most one press per command, stop is unconditional, ambiguity is
surfaced not hidden, and the confidence layer never controls actuation.

Deliberately simple: ONE observation window (travel_time + 0.5s), armed by
every press and every motion-changing sensor edge, judged once when it
expires. Wrong-direction commands are plain no-ops — re-attempts belong to
the policy layer, on its own fresh events.
"""

from __future__ import annotations

import logging
from statistics import median
import time
from typing import Any, Callable

from homeassistant.const import STATE_OFF, STATE_ON, STATE_UNAVAILABLE, STATE_UNKNOWN
from homeassistant.core import Event, EventStateChangedData, HomeAssistant, callback
from homeassistant.helpers.dispatcher import async_dispatcher_send
from homeassistant.helpers.event import async_call_later, async_track_state_change_event

from .const import (
    DIR_DOWN,
    DIR_UP,
    EVENT_COLLISION,
    EVENT_REVERSAL,
    EVENT_STOPPED_MID_TRAVEL,
    LATE_REVERSAL_WINDOW,
    MIN_PRESS_INTERVAL,
    MODEL_TOLERANCE,
    SIGNAL_UPDATE,
)

_LOGGER = logging.getLogger(__name__)

_BAD_STATES = (None, STATE_UNKNOWN, STATE_UNAVAILABLE)

# Self-tuning: the seconds from an idle press to the matching sensor edge are
# kept for the last LEARN_KEEP clean runs each way. A plausible sample lies
# between LEARN_MIN_S and LEARN_MAX_S. Nothing is tuned on fewer than
# LEARN_MIN_SAMPLES. From then on the configured value counts as PRIOR_WEIGHT
# samples against the measured ones, so evidence has to outweigh it.
# The sensor drops near the end of a close, so the typical close plus
# TRAVEL_TAIL is what the evidence says the travel time is.
LEARN_KEEP = 20
LEARN_MIN_SAMPLES = 5
LEARN_MIN_S = 1.0
LEARN_MAX_S = 40.0
PRIOR_WEIGHT = 3.0
TRAVEL_TAIL = 0.5


def _times(values: Any) -> list[float]:
    """Sanitised list of learned seconds (from memory)."""
    if not isinstance(values, list):
        return []
    good = [
        float(v)
        for v in values
        if isinstance(v, (int, float)) and LEARN_MIN_S <= v <= LEARN_MAX_S
    ]
    return good[-LEARN_KEEP:]


def _reverse(direction: str) -> str:
    return DIR_DOWN if direction == DIR_UP else DIR_UP


class GarageDoor:
    """State machine for a single momentary-button garage door."""

    def __init__(
        self,
        hass: HomeAssistant,
        entry_id: str,
        name: str,
        button_entity_id: str,
        tilt_entity_id: str,
        travel_time: float,
        threshold_on: float = 40.0,
        threshold_off: float = 60.0,
    ) -> None:
        self.hass = hass
        self.entry_id = entry_id
        self.name = name
        self.button_entity_id = button_entity_id
        self.tilt_entity_id = tilt_entity_id
        self._travel_time_config = float(travel_time)
        # Percent-open flip points of the binary sensor (geometry metadata):
        # reads ON above threshold_on while opening, OFF below threshold_off
        # while closing. Tilt ~40/60; reed at the sill ~1/1.
        self._threshold_on_config = float(threshold_on)
        self._threshold_off_config = float(threshold_off)
        # Self-tuning (see LEARN_KEEP): what the door has timed for itself.
        self.self_tuning = True
        self.open_times: list[float] = []
        self.close_times: list[float] = []
        self._timing: tuple[float, str] | None = None  # press not yet timed

        self.motion: str | None = None  # DIR_UP | DIR_DOWN | None
        self.last_operation: str | None = None
        self.ambiguous: bool = False
        self.stopped_mid_travel: bool = False
        self.door_position: str | None = None  # "closed" | "mid" | "open" | None
        # The sensor's last reading, held while it (or the relay) is
        # unavailable: a silent sensor is no news, not a door that vanished.
        self._tilt: bool | None = None
        self.press_gap: float | None = None
        self.last_closed_spell: float | None = None
        # Reporting-only linear model (invariant 6): percent open, integrated
        # at the door's linear rate while moving, frozen on stops, resynced
        # at every matching sensor crossing (the validity checkpoints).
        self.modeled_position: float | None = None
        self.model_residual: float | None = None

        self.cover_entity_id: str | None = None  # set by the cover entity

        self._last_press_mono: float | None = None
        self._tilt_off_since: float | None = None
        self._interrupted_direction: str | None = None
        self._run_tilt_crossed: bool = True  # True = "mid" may NOT be claimed
        self._down_complete_mono: float | None = None
        self._motion_from: float | None = None
        self._motion_started_mono: float | None = None
        self._window_unsub: Callable[[], None] | None = None
        self._unsubs: list[Callable[[], None]] = []

    # ------------------------------------------------------------- lifecycle

    async def async_setup(self) -> None:
        """Attach listeners and seed state from current entity states."""
        tilt = self.hass.states.get(self.tilt_entity_id)
        if tilt is not None and tilt.state in (STATE_ON, STATE_OFF):
            self._tilt = tilt.state == STATE_ON
            self._seed(self._tilt)

        self._unsubs.append(
            async_track_state_change_event(
                self.hass, [self.button_entity_id], self._button_changed
            )
        )
        self._unsubs.append(
            async_track_state_change_event(
                self.hass, [self.tilt_entity_id], self._tilt_changed
            )
        )
        # The entities wrote their first state before this seeding ran.
        self._push()

    def _seed(self, tilt_on: bool) -> None:
        """Fill what is still unknown from a sensor reading at rest.

        At setup, and again when the sensor first reports after being
        unavailable (at a restart it usually arrives after this door).
        """
        if self.motion is not None:
            return
        if self.last_operation is None:
            self.last_operation = DIR_UP if tilt_on else DIR_DOWN
        if not tilt_on and self._tilt_off_since is None:
            self._tilt_off_since = time.monotonic()
        if self.door_position is None:
            self.door_position = "open" if tilt_on else "closed"
        if self.modeled_position is None:
            self.modeled_position = 100.0 if tilt_on else 0.0

    @callback
    def async_shutdown(self) -> None:
        """Detach listeners and cancel the window."""
        for unsub in self._unsubs:
            unsub()
        self._unsubs.clear()
        self._cancel_window()

    def restore(
        self,
        last_operation: str | None,
        ambiguous: bool | None,
        door_position: str | None = None,
        open_times: Any = None,
        close_times: Any = None,
    ) -> None:
        """Apply state restored by the cover entity (called before setup)."""
        self.open_times = _times(open_times) or self.open_times
        self.close_times = _times(close_times) or self.close_times
        if last_operation in (DIR_UP, DIR_DOWN):
            self.last_operation = last_operation
        if ambiguous is not None:
            self.ambiguous = bool(ambiguous)
        # A confirmed "mid" survives restarts; endpoints re-derive from the
        # sensor at setup.
        if self.ambiguous and door_position == "mid":
            self.door_position = "mid"

    def memory(self) -> dict[str, Any]:
        """What survives a restart (the cover stores it, restore() takes it)."""
        return {
            "last_operation": self.last_operation,
            "ambiguous": self.ambiguous,
            "door_position": self.door_position,
            "open_times": list(self.open_times),
            "close_times": list(self.close_times),
        }

    # ------------------------------------------------------------ self-tuning

    @property
    def travel_time(self) -> float:
        """Seconds of full travel: the configured value weighed against evidence.

        Configured alone until LEARN_MIN_SAMPLES clean closes are timed. Then
        the configured value counts as PRIOR_WEIGHT samples and each timed
        close as one, so the travel time moves only as far as the evidence
        outweighs the setting, in either direction.
        """
        n = len(self.close_times)
        if n < LEARN_MIN_SAMPLES:
            return self._travel_time_config
        evidence = median(self.close_times) + TRAVEL_TAIL
        return round(
            (PRIOR_WEIGHT * self._travel_time_config + n * evidence)
            / (PRIOR_WEIGHT + n),
            1,
        )

    @property
    def threshold_on(self) -> float:
        """Percent open where the sensor tips on while opening."""
        if len(self.open_times) < LEARN_MIN_SAMPLES:
            return self._threshold_on_config
        return round(min(99.0, 100.0 * median(self.open_times) / self.travel_time), 1)

    @property
    def threshold_off(self) -> float:
        """Percent open where the sensor drops off while closing."""
        if len(self.close_times) < LEARN_MIN_SAMPLES:
            return self._threshold_off_config
        return round(
            max(0.0, 100.0 * (1 - median(self.close_times) / self.travel_time)), 1
        )

    def _learn(self, rising: bool, now: float) -> None:
        """Time the run that the last idle press started, at its sensor edge."""
        timing, self._timing = self._timing, None
        if not self.self_tuning or timing is None:
            return
        started, direction = timing
        elapsed = round(now - started, 1)
        if (direction == DIR_UP) != rising or not LEARN_MIN_S <= elapsed <= LEARN_MAX_S:
            return
        times = self.open_times if rising else self.close_times
        times.append(elapsed)
        del times[:-LEARN_KEEP]

    # ------------------------------------------------------------ properties

    @property
    def available(self) -> bool:
        """The door is known once the sensor has reported, and stays known."""
        return self._tilt is not None

    def _alive(self, entity_id: str) -> bool:
        state = self.hass.states.get(entity_id)
        return state is not None and state.state not in _BAD_STATES

    @property
    def sensor_available(self) -> bool:
        return self._alive(self.tilt_entity_id)

    @property
    def relay_available(self) -> bool:
        return self._alive(self.button_entity_id)

    @property
    def tilt_on(self) -> bool:
        return self._tilt is True

    @property
    def predicted_press_direction(self) -> str:
        """Direction the opener would take on the next idle press."""
        if self.last_operation is None:
            return DIR_UP
        return _reverse(self.last_operation)

    @property
    def is_open(self) -> bool:
        return self.motion is None and self.tilt_on

    @property
    def is_closed(self) -> bool:
        return self.motion is None and not self.tilt_on

    @property
    def confirmed_open(self) -> bool:
        """Not closed, as far as the door can confirm (the contact to consume).

        On from the moment the sensor shows the door off the floor, through a
        close until it settles closed, and while stopped at a confirmed mid.
        A press alone proves nothing: an opening is off until the sensor tips.
        """
        return (
            self.tilt_on or self.motion == DIR_DOWN or self.door_position == "mid"
        )

    @property
    def position_bounds(self) -> tuple[float, float] | None:
        """Percent-open interval the current knowledge guarantees.

        From sensor geometry only, never timing. None while moving. The
        sensor proves negatives: ON = at least partially open (not closed),
        OFF = at least partially closed (not fully open).
        """
        if self.motion is not None:
            return None
        if self.door_position == "closed" and not self.ambiguous:
            return (0.0, 0.0)
        if self.door_position == "open" and not self.ambiguous:
            return (100.0, 100.0)
        if self.door_position == "mid":
            if self._interrupted_direction == DIR_UP:
                return (0.0, self.threshold_on)
            if self._interrupted_direction == DIR_DOWN:
                return (self.threshold_off, 100.0)
            return (0.0, 100.0)  # restored mid without run context
        if self.tilt_on:
            return (min(self.threshold_on, self.threshold_off), 100.0)
        return (0.0, max(self.threshold_on, self.threshold_off))

    @property
    def position_estimate(self) -> float | None:
        """Exact-percent linear model (reporting only)."""
        cur = self._current_modeled()
        return None if cur is None else round(cur, 1)

    # ----------------------------------------------------------- linear model

    def _current_modeled(self) -> float | None:
        if (
            self.motion is None
            or self._motion_from is None
            or self._motion_started_mono is None
        ):
            return self.modeled_position
        delta = (
            100.0
            * (time.monotonic() - self._motion_started_mono)
            / self.travel_time
        )
        pos = (
            self._motion_from + delta
            if self.motion == DIR_UP
            else self._motion_from - delta
        )
        return min(100.0, max(0.0, pos))

    def _model_run(self, start: float | None = None) -> None:
        """(Re)anchor the linear model for the current motion."""
        cur = start if start is not None else self._current_modeled()
        if cur is None:
            cur = 0.0 if self.motion == DIR_UP else 100.0
        self.modeled_position = cur
        self._motion_from = cur
        self._motion_started_mono = time.monotonic()

    def _model_freeze(self, value: float | None = None) -> None:
        self.modeled_position = (
            value if value is not None else self._current_modeled()
        )
        self._motion_from = None
        self._motion_started_mono = None

    # -------------------------------------------------------------- commands

    async def async_open(self) -> None:
        """cover.open_cover — sensor-pure, one press or none (invariant 6)."""
        if self.motion is not None or self.tilt_on:
            return
        await self._async_press("open_cover")

    async def async_close(self) -> None:
        """cover.close_cover — sensor-pure, one press or none."""
        if self.motion is not None or not self.tilt_on:
            return
        await self._async_press("close_cover")

    async def async_stop(self) -> None:
        """cover.stop_cover — unconditional wall-button press (invariant 3)."""
        await self._async_press("stop_cover", force=True)

    async def async_raw_press(self) -> None:
        """garage.press service — explicit wall-button press."""
        await self._async_press("press", force=True)

    async def _async_press(self, source: str, force: bool = False) -> None:
        """Press the relay once. The observed switch edge drives the model."""
        now = time.monotonic()
        if not self.relay_available:
            _LOGGER.warning(
                "%s: press (%s) not sent, the relay is unavailable", self.name, source
            )
            return
        if (
            not force
            and self._last_press_mono is not None
            and now - self._last_press_mono < MIN_PRESS_INTERVAL
        ):
            _LOGGER.debug("%s: press (%s) refused, relay just cycled", self.name, source)
            return
        _LOGGER.debug("%s: pressing relay (%s)", self.name, source)
        await self.hass.services.async_call(
            "switch",
            "turn_on",
            {"entity_id": self.button_entity_id},
            blocking=True,
        )

    # --------------------------------------------------------------- observers

    @callback
    def _button_changed(self, event: Event[EventStateChangedData]) -> None:
        old = event.data["old_state"]
        new = event.data["new_state"]
        if (
            new is not None
            and old is not None
            and old.state == STATE_OFF
            and new.state == STATE_ON
        ):
            self._handle_press()
        self._push()

    @callback
    def _handle_press(self) -> None:
        """Any observed relay press — ours, a script's, anyone's."""
        now = time.monotonic()
        gap = None
        if self._last_press_mono is not None:
            gap = now - self._last_press_mono
            self.press_gap = round(gap, 1)
        self._last_press_mono = now

        if self.motion is not None:
            # Press during travel stops the door somewhere unknown.
            self._model_freeze()
            self._interrupted_direction = self.motion
            self.motion = None
            self.ambiguous = True
            self.stopped_mid_travel = True
            self._timing = None  # an interrupted run times nothing
            if gap is not None and gap < self.travel_time + 1:
                self._fire(
                    EVENT_COLLISION,
                    gap_seconds=round(gap, 1),
                    interrupted_direction=self._interrupted_direction,
                )
                _LOGGER.warning(
                    "%s: press landed %.1fs after the previous one — door "
                    "stopped mid-travel, position ambiguous",
                    self.name,
                    gap,
                )
        else:
            # Idle press starts travel: reverse of the last operation.
            direction = self.predicted_press_direction
            self._timing = (now, direction)
            self.motion = direction
            self.last_operation = direction
            self.stopped_mid_travel = False
            self._run_tilt_crossed = False
            self.door_position = None
            self._model_run()
        # Every press arms the SAME observation window: it times out travel
        # for a fresh run, and doubles as the stop-confirmation window for a
        # mid-travel press (silence = the stop was real).
        self._arm_window()

    @callback
    def _tilt_changed(self, event: Event[EventStateChangedData]) -> None:
        new = event.data["new_state"]
        if new is None or new.state not in (STATE_ON, STATE_OFF):
            self._push()  # silent sensor: the last reading holds
            return
        rising = new.state == STATE_ON
        known, self._tilt = self._tilt, rising
        if known is None:
            self._seed(rising)  # first reading since start
        if known is None or known == rising:
            self._push()
            return
        # A reading that differs from the last one is an edge, whenever it
        # arrives - also when the sensor was silent in between.
        now = time.monotonic()
        self._learn(rising, now)

        if rising and self._tilt_off_since is not None:
            self.last_closed_spell = round(now - self._tilt_off_since, 1)
            self._tilt_off_since = None
        if not rising:
            self._tilt_off_since = now

        if self.motion is not None:
            self._run_tilt_crossed = True
            if (rising and self.motion == DIR_UP) or (
                not rising and self.motion == DIR_DOWN
            ):
                # Matching crossing = validity checkpoint: grade the linear
                # model against the configured threshold, then resync to it.
                # (Linear travel: a consistent residual means travel_time is
                # mis-set.) Window stays as armed by the press.
                expected = self.threshold_on if rising else self.threshold_off
                pre = self._current_modeled()
                if pre is not None:
                    self.model_residual = round(pre - expected, 1)
                    if abs(self.model_residual) > MODEL_TOLERANCE:
                        _LOGGER.warning(
                            "%s: position model off by %.1f%% at a checkpoint "
                            "— check travel_time/thresholds",
                            self.name,
                            self.model_residual,
                        )
                self._model_run(start=expected)
            elif rising:  # rising while closing: obstruction auto-reverse
                self.motion = DIR_UP
                self.last_operation = DIR_UP
                self._model_run(start=self.threshold_on)
                self._arm_window()
                self._fire(EVENT_REVERSAL, spell_seconds=self.last_closed_spell)
                _LOGGER.warning("%s: close auto-reversed (obstruction?)", self.name)
            else:  # falling while "opening": our direction model was wrong
                self.motion = DIR_DOWN
                self.last_operation = DIR_DOWN
                self._model_run(start=self.threshold_off)
                self._arm_window()
                _LOGGER.warning(
                    "%s: sensor dropped while the model said opening — "
                    "reinterpreted as closing (unseen wall press?)",
                    self.name,
                )
        else:
            # Edge at rest: adopt the motion it reveals (wall button/remote).
            # Every edge carries information and leaves a window running.
            direction = DIR_UP if rising else DIR_DOWN
            self.motion = direction
            self.last_operation = direction
            self.stopped_mid_travel = False
            self._run_tilt_crossed = True  # adopted mid-run: no mid claim
            self.door_position = None
            self._model_run(
                start=self.threshold_on if rising else self.threshold_off
            )
            self._arm_window()
            if (
                rising
                and self._down_complete_mono is not None
                and now - self._down_complete_mono <= LATE_REVERSAL_WINDOW
            ):
                # Reopened seconds after a completed close: the opener hit an
                # obstruction at the floor. The "closed" claim is revised.
                self._fire(EVENT_REVERSAL, spell_seconds=self.last_closed_spell)
                _LOGGER.warning(
                    "%s: reopened %.1fs after a completed close — late "
                    "auto-reverse (obstruction?)",
                    self.name,
                    now - self._down_complete_mono,
                )
        self._push()

    # ------------------------------------------------------ observation window

    def _arm_window(self) -> None:
        self._cancel_window()
        self._window_unsub = async_call_later(
            self.hass, self.travel_time + 0.5, self._settle
        )

    def _cancel_window(self) -> None:
        if self._window_unsub is not None:
            self._window_unsub()
            self._window_unsub = None

    @callback
    def _settle(self, _now: Any) -> None:
        """The window expired quietly — judge what the run or stop meant."""
        self._window_unsub = None
        tilt_on = self.tilt_on
        direction = self.motion
        pre = self._current_modeled()
        self.motion = None

        if direction == DIR_UP:
            if tilt_on:
                self.ambiguous = False
                self.door_position = "open"
                self._model_freeze(100.0)
            else:
                self.ambiguous = True
                self.door_position = "closed"  # sensor fallback
                self._model_freeze(
                    None
                    if pre is None
                    else min(pre, max(self.threshold_on, self.threshold_off))
                )
                _LOGGER.warning(
                    "%s: open finished but sensor still reads closed — "
                    "position ambiguous",
                    self.name,
                )
        elif direction == DIR_DOWN:
            if tilt_on:
                # The sensor never dropped: the opener auto-reversed.
                self.last_operation = DIR_UP
                self.ambiguous = False
                self.door_position = "open"
                self._model_freeze(100.0)
                self._fire(EVENT_REVERSAL, spell_seconds=None)
                _LOGGER.warning(
                    "%s: close finished with sensor still open — auto-reverse",
                    self.name,
                )
            else:
                # "Closed" is an inference (the sensor cannot see 100%):
                # full quiet window, no press, no reversal — and the next
                # LATE_REVERSAL_WINDOW seconds stay watched.
                self.ambiguous = False
                self.door_position = "closed"
                self._down_complete_mono = time.monotonic()
                self._model_freeze(0.0)
        elif self.stopped_mid_travel:
            # A mid-travel press, then one quiet window: the stop is real.
            # "Mid" only for the two directly-confirmable cases (the sensor
            # HAD to cross if the door had kept going, and it didn't).
            if not self._run_tilt_crossed and (
                (self._interrupted_direction == DIR_UP and not tilt_on)
                or (self._interrupted_direction == DIR_DOWN and tilt_on)
            ):
                self.door_position = "mid"
            else:
                self.door_position = "open" if tilt_on else "closed"
            bounds = self.position_bounds
            if bounds is not None and self.modeled_position is not None:
                self.modeled_position = min(
                    bounds[1], max(bounds[0], self.modeled_position)
                )
            self._fire(
                EVENT_STOPPED_MID_TRAVEL,
                interrupted_direction=self._interrupted_direction,
                position=self.door_position,
                confirmed_mid=self.door_position == "mid",
                position_min=bounds[0] if bounds else None,
                position_max=bounds[1] if bounds else None,
                position_estimate=self.position_estimate,
            )
            _LOGGER.info(
                "%s: stop confirmed — static, position %s (bounds %s)",
                self.name,
                self.door_position,
                bounds,
            )
        self._push()

    # ---------------------------------------------------------------- helpers

    def _fire(self, event_type: str, **data: Any) -> None:
        self.hass.bus.async_fire(
            event_type,
            {
                "entry_id": self.entry_id,
                "name": self.name,
                "cover_entity_id": self.cover_entity_id,
                "button_entity_id": self.button_entity_id,
                "tilt": STATE_ON if self.tilt_on else STATE_OFF,
                **data,
            },
        )

    @callback
    def _push(self) -> None:
        async_dispatcher_send(self.hass, SIGNAL_UPDATE.format(self.entry_id))

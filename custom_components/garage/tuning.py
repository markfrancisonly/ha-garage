"""Optional self-tuning for a garage door: it watches, and it answers lookups.

The door (door.py) runs on its configured travel time and sensor trip point.
This module only times what the door tells it about and, when switched on,
answers what those values should be. It never presses, decides or holds door
state. Switched off, or with too little evidence, every lookup returns the
configured value; it keeps timing either way, so the evidence can be read
before it is trusted.

Built to make the door steadier, never touchier:

- Preponderance of evidence. Nothing is tuned on fewer than MIN_SAMPLES
  timings in a direction. From then on the configured travel time counts as
  PRIOR_WEIGHT samples against the measured ones, so the answer moves only as
  far as the evidence outweighs the setting, in either direction.
- It errs long. What a set of closes says is its slowest close, setting aside
  the single slowest (one freak timing changes nothing), plus TRAVEL_TAIL. A
  travel time that is too long only confirms "closed" a little later; one
  that is too short reads a good close as a reversal.
- A close proves the travel is at least that long, never that it is shorter: a
  tilt sensor can drop halfway down. Closes shorten the travel time only when
  the sensor drops close to the end of the configured travel (NEAR_FLOOR), so
  the window never ends more than 0.8 s before that travel does.
- The sensor has one trip point: it is fixed to the door. A timing also holds
  the opener's start-up and the sensor's delay, about the same each way, so it
  takes both directions to tell them from travel: their difference places the
  trip point, their sum less the travel time is twice the delay. If the door
  opens faster or slower than it closes, that hardly shows: 2 s in 14 moves a
  trip point at 20 % by 1.4.
- It is steady during a run. Answers change only when the door reports it has
  settled, or on restore, never while it is moving.
"""

from __future__ import annotations

from statistics import median
from typing import Any

from .const import DIR_UP, MAX_TRAVEL_TIME

KEEP = 20  # timings kept per direction
MIN_SAMPLES = 5
PRIOR_WEIGHT = 3.0
MIN_SECONDS = 1.0  # a plausible press-to-edge time lies between these
MAX_SECONDS = MAX_TRAVEL_TIME
# The travel is taken as this much longer than the slowest trusted close, so
# the window has room to spare.
TRAVEL_TAIL = 1.0
# Longer than this is no delay: the travel time is too short, and the door's
# model_residual has to show it.
MAX_DELAY = 3.0
NEAR_FLOOR = 2.5  # seconds before the end of the configured travel ...
NEAR_FLOOR_PART = 0.25  # ... and at most this part of it
# An edge later than this many configured travels after the press belongs to
# some other movement (a wall button), not to that press.
LONGEST_RUN = 1.5


def _times(values: Any, longest: float) -> list[float]:
    """Sanitised list of timings (from memory)."""
    if not isinstance(values, list):
        return []
    good = [
        float(v)
        for v in values
        if isinstance(v, (int, float)) and MIN_SECONDS <= v <= longest
    ]
    return good[-KEEP:]


def _median(times: list[float]) -> float | None:
    """For display."""
    return round(median(times), 2) if times else None


class Tuning:
    """Timings of one door's clean runs, and what they say."""

    def __init__(
        self,
        travel_time: float,
        trip_point: float,
        enabled: bool = True,
    ) -> None:
        self.enabled = enabled
        self.configured_travel_time = float(travel_time)
        self.configured_trip_point = float(trip_point)
        self.open_times: list[float] = []
        self.close_times: list[float] = []
        self._started: tuple[float, str] | None = None  # a run not yet timed
        self._partway = False  # a press stopped the door: its next run is partial
        self._longest = min(MAX_SECONDS, LONGEST_RUN * self.configured_travel_time)
        self.travel_time = self.configured_travel_time
        self.trip_point = self.configured_trip_point
        self.delay = 0.0  # seconds in a timing that are not travel

    # ------------------------------------------------- what the door reports

    def run_started(self, now: float, direction: str) -> None:
        """An idle press started a run, with the sensor edge still ahead."""
        self._started = None if self._partway else (now, direction)
        self._partway = False

    def run_untimed(self) -> None:
        """A run without a usable edge: none ahead of it, or not seen live."""
        self._started = None
        self._partway = False

    def run_stopped(self) -> None:
        """A press landed during travel."""
        self._started = None
        self._partway = True

    def sensor_edge(self, rising: bool, now: float) -> None:
        """The sensor flipped: time the run it belongs to, if it is clean."""
        started, self._started = self._started, None
        self._partway = False
        if started is None:
            return
        began, direction = started
        elapsed = round(now - began, 1)
        if (direction == DIR_UP) != rising or not MIN_SECONDS <= elapsed <= self._longest:
            return
        times = self.open_times if rising else self.close_times
        times.append(elapsed)
        del times[:-KEEP]

    def run_settled(self) -> None:
        """The door is at rest: the answers may follow the evidence now."""
        self._refresh()

    # --------------------------------------------------------------- lookups
    # travel_time, trip_point and delay are plain attributes: what the door reads.
    # _refresh() is the only place they change.

    def _tuned(self, times: list[float]) -> bool:
        return self.enabled and len(times) >= MIN_SAMPLES

    def _refresh(self) -> None:
        travel = self.configured_travel_time
        if self._tuned(self.close_times):
            n = len(self.close_times)
            slowest = sorted(self.close_times)[-2]
            if self.configured_travel_time - slowest <= min(
                NEAR_FLOOR, NEAR_FLOOR_PART * self.configured_travel_time
            ):
                travel = round(
                    (
                        PRIOR_WEIGHT * self.configured_travel_time
                        + n * (slowest + TRAVEL_TAIL)
                    )
                    / (PRIOR_WEIGHT + n),
                    1,
                )
        self.travel_time = travel
        self.trip_point, self.delay = self.configured_trip_point, 0.0
        if self._tuned(self.open_times) and self._tuned(self.close_times):
            up, down = median(self.open_times), median(self.close_times)
            trip = 50.0 + 50.0 * (up - down) / travel
            self.trip_point = round(min(99.0, max(1.0, trip)), 1)
            self.delay = round(min(MAX_DELAY, max(0.0, (up + down - travel) / 2)), 2)

    def summary(self) -> dict[str, Any]:
        """For display: what it uses and what it measured."""
        return {
            "self_tuning": self.enabled,
            "travel_time": self.travel_time,
            "sensor_trip_pct": self.trip_point,
            "sensor_on_seconds": _median(self.open_times),
            "sensor_on_samples": len(self.open_times),
            "sensor_off_seconds": _median(self.close_times),
            "sensor_off_samples": len(self.close_times),
        }

    # ---------------------------------------------------------------- memory

    def memory(self) -> dict[str, list[float]]:
        return {
            "open_times": list(self.open_times),
            "close_times": list(self.close_times),
        }

    def forget(self) -> None:
        """Start over from the setting."""
        self.open_times, self.close_times = [], []
        self._refresh()

    def restore(self, open_times: Any = None, close_times: Any = None) -> None:
        self.open_times = _times(open_times, self._longest) or self.open_times
        self.close_times = _times(close_times, self._longest) or self.close_times
        self._refresh()

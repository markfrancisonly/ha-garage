"""Constants for the garage integration."""

from __future__ import annotations

DOMAIN = "garage"

CONF_BUTTON = "button_switch"
CONF_TILT = "tilt_sensor"
CONF_TRAVEL_TIME = "travel_time"
CONF_SELF_TUNING = "self_tuning"

DEFAULT_TRAVEL_TIME = 12.0
MIN_TRAVEL_TIME = 5.0
MAX_TRAVEL_TIME = 60.0

# Sensor geometry metadata (percent open). The position sensor is binary;
# a single trip point partitions the range: reads ON above it, OFF below
# it. Tilt sensor: ~40. Reed contact on the sill: ~1 — its OFF genuinely
# means closed. (Internals keep separate on/off thresholds for possible
# future hysteresis; the config flow asks for one number.)
CONF_TRIP = "sensor_trip_pct"
DEFAULT_TRIP = 40.0
CONF_THRESHOLD_ON = "sensor_on_above_pct"  # legacy key, still honored
CONF_THRESHOLD_OFF = "sensor_off_below_pct"  # legacy key, still honored

# Relay cannot physically cycle faster than this; presses closer together
# than MIN_PRESS_INTERVAL are refused (not queued).
MIN_PRESS_INTERVAL = 1.0
# A press sent but not yet seen on the relay may still move the door: no other
# open or close is sent until the relay answers, or for this long.
RELAY_ANSWER_TIME = 10.0

# A reopen this soon after a completed close is the opener auto-reversing
# off an obstruction at the floor — not a person. Reclassified as a (late)
# reversal, not a wall-open. (Keyed to completion time, not to the closed
# spell: the spell includes descent time below the sensor threshold, which
# varies with sensor geometry.)
LATE_REVERSAL_WINDOW = 7.0

# Continuous position model: at each sensor crossing the modeled percent is
# compared against the configured threshold (the validity checkpoint). A
# residual within this many percent-points means the model is truthful;
# either way the model resyncs to the checkpoint.
MODEL_TOLERANCE = 15.0

DIR_UP = "up"
DIR_DOWN = "down"

SIGNAL_UPDATE = f"{DOMAIN}_update_{{}}"

EVENT_COLLISION = f"{DOMAIN}_collision"
EVENT_REVERSAL = f"{DOMAIN}_reversal"
EVENT_STOPPED_MID_TRAVEL = f"{DOMAIN}_stopped_mid_travel"

SERVICE_PRESS = "press"

PLATFORMS = ["cover", "binary_sensor", "sensor"]

# ha-garage

Home Assistant integration for a garage door driven by a **momentary button**
(relay wired parallel to the opener's wall button) and observed by a **tilt
sensor**. One config entry = one door.

Born from a real system where template covers + scripts inferred door state
from a tilt sensor and relay timestamps. This integration keeps the same
physical model but with a timer-driven state machine: accurate
`opening`/`closing` for the full travel, crisp end-of-travel state, opener
intent memory, collision detection, and honest ambiguity — with **zero
autonomous behavior**. The full contract is in [SPEC.md](SPEC.md); the
invariants there (no retry loops, one press per command, stop always works,
never fight a human) are the point of the project.

## Install

Copy `custom_components/garage/` into your HA `config/custom_components/`
(or add this repo to HACS as a custom repository), restart Home Assistant,
then **Settings → Devices & services → Add integration → Garage**. Pick the
relay switch, the position sensor, the max travel time (default 12s), and
the sensor's trip point in percent open (tilt sensor: ~40; reed contact on
the sill: ~1). Add one entry per door.

## Entities per door

- `cover.<name>` — garage cover (open/close/stop/toggle). Attributes:
  `ambiguous`, `last_operation`, `predicted_press_direction`,
  `last_press_gap`, `door_position` (closed/mid/open, `mid` only when
  directly confirmed), `position_min`/`position_max` (guaranteed
  percent-open interval from sensor geometry — a reed's closed is `0..1`,
  a tilt's closed is only `0..40`), `position_estimate` (exact-percent
  linear model, graded and resynced at every matching sensor crossing),
  `model_residual` (checkpoint truthfulness; a consistent residual means
  travel_time needs calibration).
- `binary_sensor.<name>` — the door as a contact: on while it is not
  confirmed closed. Point alarms, groups and scripts at this, not at the raw
  tilt sensor: it stays on through a close until the door settles, and it is
  on for a door stopped at a confirmed mid, where the tilt sensor reads closed.
- `binary_sensor.<name>_traveling` — on while the door is in motion.
- `sensor.<name>_press_gap` ("Time between last two presses") — seconds between the last two presses
  (< travel time ⇒ a press landed mid-travel).
- `sensor.<name>_last_closed_spell` ("Closed time before last opening") — seconds the door stayed closed before
  its last reopen (≤5s ⇒ obstruction auto-reverse flicker).

## Behavior in one paragraph

`open`/`close` press at most once, and only when it makes sense: satisfied
commands no-op, and commands against a moving door no-op too — nothing is
ever queued, so there is nothing that could fight a human. `stop` and
`garage.press` are unconditional single presses, exactly like the wall
button. When a press lands mid-travel the door's position becomes
ambiguous; the entity says so and fires `garage_collision` instead of
guessing or retrying. Obstruction
auto-reversals fire `garage_reversal`.

## Self-tuning (optional)

Set the travel time roughly. The door times its own closes and opens from
press to sensor edge. After five timed closes it weighs them against your
setting (which counts as three samples), so the travel time in use moves
toward what the door actually does, and only as far as the evidence
outweighs the setting. It errs long, ignores a single freak timing, never
changes a value while the door is moving, and never shortens the travel time on
a sensor that drops partway down. Switch it off per door in the
door's settings: the travel time is then used exactly as set, and the
measurements are still shown. The cover's `self_tuning`, `travel_time`,
`travel_time_configured`, `sensor_on_seconds`, `sensor_off_seconds` and
`..._samples` attributes show what it uses and what it measured.

## Events

| Event | When | Extra data |
|---|---|---|
| `garage_collision` | a press landed mid-travel | `gap_seconds`, `interrupted_direction` |
| `garage_stopped_mid_travel` | a presumed stop was confirmed by a quiet travel-length observation window | `interrupted_direction`, `position`, `confirmed_mid`, `position_min`, `position_max` |
| `garage_reversal` | a close auto-reversed (obstruction) | `spell_seconds` |

All payloads include `entry_id`, `name`, `cover_entity_id`,
`button_entity_id`, and the current `tilt` state. Build your policy
(auto-close on departure, delayed collision assessment, notifications) as
normal automations on these events — that layer deliberately does not live
in the integration.

## Limitations (physics, not bugs)

- Wall-button/RF presses are electrically invisible; motion they start is
  adopted late, from the tilt edge.
- The tilt sensor is blind below ~75% open: a door stopped mid-travel can
  read "closed". The `ambiguous` attribute exists precisely for this.
- If real position matters, use position-reporting hardware (e.g. ratgdo);
  this integration models a dumb opener honestly rather than cleverly.

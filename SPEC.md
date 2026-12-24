# ha-garage — SPEC

Custom Home Assistant integration (`garage` domain) modeling **one garage door**
driven by a **momentary button** (relay wired parallel to the opener's wall
button) and observed by a **tilt sensor**. It replaces the template-cover
inference layer with a timer-driven state machine, without changing any house
policy. This document is the contract; code follows it.

## 1. Physical model (ground truth)

- The opener has a single-button interface. A press:
  - while the door is **idle**: starts travel in the **reverse of the last
    operation** (closed → opens, open → closes, stopped-mid-travel → reverses
    the interrupted direction);
  - while the door is **in motion**: **stops** it, mid-travel.
- Travel takes up to `travel_time` seconds (configurable, default 15).
- An obstruction during a **close** makes the opener **auto-reverse to open**
  on its own (no press).
- The tilt sensor only distinguishes *mostly open* (`on`) from *at least
  partially closed* (`off`). It flips a few seconds into travel and is
  **blind below ~75% open**: a door stopped mid-travel can read `off`
  ("closed") while physically half-open.
- Presses on the physical wall button or RF remotes are **electrically
  invisible** to Home Assistant. Only relay presses are observable.

## 2. Invariants (non-negotiable)

These encode 20+ years of the owner's operational experience. Violating any of
them is a bug regardless of what else works:

1. **No autonomous presses.** The integration never presses the relay except
   in direct response to a service call (`cover.open_cover`, `close_cover`,
   `stop_cover`, `garage.press`). No retry loops, no watchdogs, no
   self-healing presses. Re-attempts belong to the policy layer (user
   automations reacting to fresh real-world events).
2. **One service call → at most one press, now or never.** A call results
   in zero presses (already satisfied per the sensor, or the door is
   moving) or exactly one, immediately. Nothing is queued or deferred —
   re-attempts belong to the policy layer, on its own next real-world
   event.
3. **Stop always works.** `stop_cover` presses unconditionally, immediately —
   wall-button semantics. It is never gated, debounced away, or deferred.
4. **Never fight anyone.** All observed presses are treated identically —
   the machine observes presses, it does not own them, and it holds no
   queued intent that could collide with a human's.
5. **Honesty about ambiguity.** When the door position cannot be known (press
   landed mid-travel, stop mid-travel, incomplete travel), the entity says so
   (`ambiguous: true`) instead of guessing silently. Events are fired so
   policy automations/notifications can react; the integration itself does
   nothing about it (see invariant 1).
6. **Confidence is not control.** The stopped/mid confidence layer —
   `door_position`, position bounds, `stopped_mid_travel`,
   `ambiguous` — is reporting only: a confidence rating, not a state for
   decisions. Actuation consumes exactly two inputs: observed motion and the
   sensor binary. No press is ever caused, redirected, or suppressed by the
   confidence layer. (`is_closed`'s confirmed-mid override is display-only;
   `toggle` dispatches on sensor + motion directly, so the override can
   neither dead-tap nor steer a press.)

## 3. Configuration (config flow, one entry per door)

| Field | Selector | Notes |
|---|---|---|
| `name` | text | e.g. "Right Garage Door" |
| `button_switch` | entity, domain `switch` | the momentary relay |
| `tilt_sensor` | entity, domain `binary_sensor` | position sensor, `on` = open side |
| `travel_time` | number 5–60 s, default 15 | max full-travel time |
| `sensor_trip_pct` | number 0–100, default 40 | % open at which the sensor flips: ON above, OFF below (tilt ~40, reed on the sill ~1) |
| `self_tuning` | on/off, default on | correct the travel time and trip point from the door's own timed runs (section 4) |

Unique id = button switch entity id (a relay drives exactly one door); it
follows a relay changed in the options, and another door's relay is refused.
Options flow allows changing all fields except name; changes reload the entry.
It shows the travel time and trip point in use, so there is one number for each.
Saved unchanged with self-tuning on, the setting it tunes from stays; with
self-tuning off, the shown numbers become the setting. Changing a number, the
relay or the sensor makes the shown numbers the setting and clears the timings,
which belonged to the old ones: the door uses them until five new ones.
Older entries hold `sensor_on_above_pct` and `sensor_off_below_pct` instead; the
first is their trip point.

## 4. State machine

Internal state: `motion` (`up` / `down` / `None`), `last_operation`
(`up`/`down`; what the opener last did — the next idle press reverses it),
`ambiguous` (bool), and timestamps of the last press and last tilt-off.

### One observation window

There is exactly **one timer**: the observation window
(`travel_time + 0.5s`). Every observed press and every motion-changing
sensor edge (re)arms it; when it expires quietly, the door is judged once
(**settle**). Matching crossings during a run do not re-arm it — the
window times the run from its press.

**Observed relay press** (any source — all presses are equal):

- Record `press_gap` = seconds since the previous press.
- If moving → the press **stopped** the door: `motion = None`,
  `ambiguous = true`, `stopped_mid_travel = true`, `last_operation` keeps
  the interrupted direction (the next press reverses it). If
  `press_gap < travel_time + 1` → fire **`garage_collision`**. The re-armed
  window doubles as the stop-confirmation window: silence for one full
  window proves the stop (a stopped door emits nothing — only absence of
  edges can confirm it); an edge inside the window instead means the press
  had actually started reverse travel (boundary race) and is adopted as
  live motion.
- If idle → travel starts: direction = reverse of `last_operation`.

**Settle** (window expired quietly):

| was | sensor | verdict |
|---|---|---|
| moving up | on | open, confident |
| moving up | off | didn't make it — sensor fallback `closed`, ambiguous (log) |
| moving down | off | closed, confident (an inference — see below) |
| moving down | on | opener auto-reversed → open, fire `garage_reversal` |
| stopped by a press | — | stop confirmed: classify `mid` vs sensor fallback, fire **`garage_stopped_mid_travel`** |

### Confirmable position: closed / mid / open (owner doctrine)

Stop tracking exists for three purposes: display, knowing where the door is
(closed / mid / open), and predicting the next press's direction. Position
claims are limited to **what observation directly supports** — timing-based
estimates (dead reckoning from run duration) were considered and REJECTED:
relay latency, opener response and travel variance make them unreliable.

Only two stop cases are directly confirmable as **`mid`**, both by a
*negative observation* (the sensor HAD to flip if the door had kept
traveling, and it didn't):

1. Door closed → open press → second press → sensor never crossed ON
   through the run and the quiet window ⇒ the door demonstrably did not
   open, and it left closed ⇒ **mid** (low zone).
2. Door open → close press → second press → sensor never crossed OFF ⇒
   demonstrably did not close ⇒ **mid** (high zone).

Every other stop (sensor crossed during the run, wall-adopted runs, sensor
reading inconsistent with the run's starting side) is **not reliable**: no
`mid` claim — `door_position` falls back to the sensor's binary reading and
`ambiguous` stays true.

A confirmed `mid` overrides the display: `is_closed` reports **false** even
when the sensor reads closed (its blind zone) — the dashboard shows a
not-closed door instead of a false "Closed". This matches the state
doctrine: **open means not-closed; closed means 100% closed.** A confirmed
`mid` survives restarts; endpoints re-derive from the sensor.

`door_position` and the bounds are a **confidence rating, not a decision
input** (invariant 6): nothing in actuation reads them.

### Why "closed" is claimable at all (the sensor cannot see 100%)

With a tilt sensor, `off` only proves "below the threshold". Confident
closed after a down-run is therefore an **inference from the process**, not
a sensor reading — three observations over the full motion window:

1. **No press landed** — a press would have stopped the door mid-travel,
   and every relay press is observed (wall presses are the known blind
   spot).
2. **No reversal signature** — an obstruction makes the opener auto-reverse
   on its own, which produces an `off → on` crossing. Watched during the
   window (early reversal, flips the model to `up` immediately), and for
   `LATE_REVERSAL_WINDOW` (7s) **after** completion: a reopen that soon
   after a completed close is reclassified as a **late auto-reverse** —
   `garage_reversal` fires and the earlier "confident closed" is revised,
   instead of being misread as someone opening the door. (Keyed to
   completion time, not to the closed-spell length — the spell includes
   descent time below the sensor threshold, which varies with geometry.) A
   relay press ends the watch: what reopens after it is not the obstruction.
3. **The window ran to completion** with the sensor on the closed side.

Known corner: a human wall-press reopening the door within ~5s of a
completed close is indistinguishable from a late reversal and will be
labeled one — the resulting state (opening, adopted) is identical either
way; only the event label differs.

### Sensor geometry metadata → position bounds

The position sensor is binary, but *where it flips* is configurable
metadata (`sensor_trip_pct`, default 40 for a mid-mounted tilt sensor; ~1 for
a reed contact that only closes at fully-closed). It is one point, the same for
opening and closing: the sensor is fixed to the door. Every non-moving state
then carries an interval `position_min..position_max` (percent open), derived
from the trip point. It is as exact as that value, which is an estimate once
tuned:

| Knowledge | Bounds |
|---|---|
| confident closed / open | `0..0` / `100..100` |
| confirmed mid, interrupted open | `0..trip` |
| confirmed mid, interrupted close | `trip..100` |
| fallback, sensor on | `trip..100` |
| fallback, sensor off | `0..trip` |

This is why a reed contact's "closed" is trustworthy (`0..1`) while a tilt
sensor's is not (`0..40`) — the same integration models both honestly, and
the bounds ride along in attributes and the `garage_stopped_mid_travel`
event to inform downstream calculations.

The doctrine generalizes across sensor placements purely through these
numbers. Example, reed at the sill (~1): the sensor staying "closed"
through a quiet window confirms closed-and-not-open (its bounds are
`0..1` — decision-grade by geometry, no special case needed); the sensor
changing opens a full motion window during which additional presses may
manifest (stop/collision machinery).

### Continuous position model (linear) with validity checkpoints

Alongside the confirmable buckets, the integration always maintains an
**percent-open model** (`position_estimate`). The door advances at a
linear rate, so while moving:
`position = start ± 100 × elapsed / travel_time` (clamped 0..100),
computed on read; frozen on stops; snapped to 0/100 at confident
endpoints.

The sensor trip point is the model's **validity checkpoint**: every
crossing that matches the motion direction happens at a known percent, so
the model is *graded* there (`model_residual` = modeled − expected; over
±15 logs a warning) and *resynced* to the checkpoint either way — the
crossing is ground truth. Crossings that contradict the motion (reversals,
bounces) re-anchor without grading: they are physics, not model error.
Because travel is linear, the residual doubles as a calibration aid: with a
wrong `travel_time`, openings and closes are off in opposite directions; with a
wrong trip point, both are off the same way. At a confirmed stop the estimate is clamped into the confirmable
bounds.

Hierarchy of truth, weakest last: sensor crossings and completed travels
(anchors) → confirmable buckets and bounds → the linear estimate between
anchors. The model is part of the confidence layer: **reporting only,
never an actuation input** (invariant 6).

### Self-tuning (optional, `tuning.py`)

The door runs on its configured travel time and sensor trip point. Tuning is
a separate module the door only reports to (run started, run untimed, run
stopped, sensor edge, run settled) and looks values up from. It never presses, decides
or holds door state; a failure in it is logged and the door carries on with
its configured values. The `self_tuning` option (default on) switches the
lookups; off, they return the configured values, and timing continues so the
evidence can be read first.

An idle press starts a stopwatch; the matching sensor edge stops it (rising
for an opening, falling for a close), also when that edge arrives after the
window closed, up to 1.5 configured travels after the press. Only whole runs
count: a press during travel cancels the stopwatch, the run after such a stop
never starts it, and an edge found when a silent sensor returns is not timed.
What is timed follows from presses and edges alone, never from `ambiguous`
(invariant 6). The last 20 timings each way are kept across restarts.

- **Minimum evidence.** Nothing is tuned on fewer than 5 timings in that
  direction.
- **The travel time in use is the longest of three**, rounded up to 0.1 s and at
  most 60 s:
  - the configured travel time;
  - the slowest close plus 1 s. The single slowest is set aside, and up to one in
    five if they take more than 1.25 times the median: a late edge after a press
    that did nothing, for example;
  - `up + down - min(3 s, up, down)`, with 5 timings in both directions, up and
    down being their medians: together they hold one full travel and two delays,
    and no start-up or sensor delay is longer than 3 s.
- **It never shortens.** A close proves the travel is at least that long, not that
  it is no longer: a tilt sensor can drop halfway down. Too long only confirms
  "closed" a little later; too short reads a good close as a reversal.
- **Timings belong to the settings they were taken with** (relay, sensor, travel
  time, trip point), stored beside them. With other settings they are dropped.
- **Damaged memory.** Stored timings that are no numbers, or not between 0.1 s
  and 1.5 configured travels, are dropped. With fewer than 5 left the door runs
  on its settings.
- **Steady during a run.** Answers change only when the door has settled, or
  on restore.
- **One trip point.** With 5 timings in both directions, up and down being their
  medians, the trip point is `50 % + 50 % x (up - down) / travel_time`. A timing
  also holds the opener's start-up and the sensor's delay; taken as equal each
  way, they cancel in that difference and are `(up + down - travel_time) / 2`
  each, at most 3 s. The trip point stays within 1..99 %. A door that opens
  faster or slower than it closes shifts the result only slightly (2 s in 14, at
  a trip point of 20 %: 1.4 points). The trip point feeds the position bounds and
  the model checkpoints only, and the delay the linear model of a run that starts
  with a press.

Cover attributes: `self_tuning`, `travel_time` and `sensor_trip_pct` (in use),
`sensor_on_seconds` / `sensor_off_seconds` (medians) and their `_samples`
counts.

### Tilt edges

**Every sensor edge carries information — always — even when the motion was
started externally (wall button, remote), because the edge itself reveals
the direction of travel at a known position. Every edge therefore leaves
the door with a running observation window** (the completion timer): edges
during modeled motion validate or correct the model; edges at rest adopt
the motion they reveal.

- `off → on`: update `last_closed_spell` = seconds the door stayed closed
  (the ≤5s "flicker" is the physically trustworthy obstruction signature).
  - `motion == down` → obstruction auto-reverse detected early: flip to
    `motion = up`, `last_operation = up`, restart the completion timer, fire
    **`garage_reversal`**. No press (invariant 1).
  - `motion == None` → wall-initiated opening (invisible press): adopt
    `motion = up`, `last_operation = up`, start completion timer.
- `on → off`:
  - `motion == None` → wall-initiated closing: adopt `motion = down`,
    `last_operation = down`, start completion timer.
  - `motion == up` → impossible for true upward travel (openers never
    auto-reverse an opening): the direction model was wrong (unseen wall
    press). The edge wins: reinterpret as `motion = down`, restart the
    window.

Wall-initiated adoption is best-effort: the press moment is unknown, so the
completion timer runs a full `travel_time` from the flip (slightly long,
never short).

### Restart

`last_operation`, `ambiguous`, a confirmed `mid`, a stop (a press during travel,
with the sensor's reading there) and a run still inside its window are restored.
The rest settles from the tilt sensor's first reading:

- Back before the window of the run ends (a reload, a quick restart): the run
  goes on and ends when it would have. It is not timed, and `position_estimate`
  is empty until the sensor changes or the run ends.
- Back later, not stopped partway: `last_operation` is taken from tilt (`on` →
  `up`, `off` → `down`). If that differs from what was restored, the door was
  moved while Home Assistant was down.
- Stopped partway, sensor unchanged: everything restored holds.
- Stopped partway, sensor changed: the door has moved past it since. It is no
  longer stopped or `mid`; the position falls back to the sensor and stays
  `ambiguous`.
- What is restored follows from observed presses and readings, never from
  `ambiguous` (invariant 6).
- `last_closed_spell` of the first reopening is unknown if the door was already
  closed at the start.
- **A press before the first reading** is taken like any other, with the
  direction from memory. It is not timed, and if not one reading arrives during
  the run there is no verdict: the first reading places the door.
- A door left partway by presses nobody saw (the wall button while Home Assistant
  was down) looks like one at the end its sensor shows. The next press may then
  go the other way than predicted; the first edge corrects it.

## 5. Services

- **`cover.open_cover`** / **`cover.close_cover`** — sensor-pure
  (invariant 6): only observed motion and the sensor binary decide.
  - moving (either direction) → no-op (never press a moving door; if the
    policy layer still wants the door moved, its own next event will ask
    again against a settled door);
  - sensor already on the requested side → no-op (`open` on a sensor-on
    door, `close` on a sensor-off door — even when confirmed `mid`: the
    press could move the door the wrong way, and recovering a stuck door is
    the human's or the policy layer's call via stop/toggle/press);
  - idle otherwise → one press now. What the opener then does is physics
    (reverse-of-last-operation); the model tracks it and the window
    re-resolves truth.
- **`cover.stop_cover`** — unconditional immediate press (invariant 3).
- **`cover.toggle`** — entity override, dispatching on **raw sensor +
  motion** (NOT on `is_closed`, which carries the display-only mid
  override): moving → stop; sensor off → open; sensor on → close. A tap
  always acts, exactly like the wall button. This is what dashboards and
  watch scripts call.
- **`garage.press`** (entity service on the cover) — explicit raw press,
  wall-button semantics, for scripts that want exactly that.

A 1-second internal rate limit refuses presses closer together than the relay
can physically cycle (returns without pressing, logs at debug). After a press is
sent, `open_cover` and `close_cover` are refused with a warning until the relay's
edge comes back, for at most one window: the door may already be moving, and a
second press would stop it. Each edge answers one press, or all of them if they
were sent closer together than the relay can cycle. `stop_cover` and
`garage.press` are exempt from both.

## 6. Entities (one device per entry)

| Entity | Type | Content |
|---|---|---|
| `cover.<name>` | cover, device_class `garage` | `opening`/`closing` timer-accurate for the full travel — no template minute-tick lag; else `open`/`closed` from tilt. Attributes: `sensor_available`, `relay_available`, `ambiguous`, `last_operation`, `predicted_press_direction`, `last_press_gap`, `stopped_mid_travel`, `door_position` (closed/mid/open), `position_min`, `position_max`, `position_estimate` (linear model), `model_residual` |
| `binary_sensor.<name>` | binary_sensor, device_class `garage_door` | the door as a contact, for alarms, groups and scripts: on while the door is not confirmed closed. On when the sensor shows it off the floor, through a close until it settles closed, and at a confirmed `mid`; an opening stays off until the sensor tips (a press alone proves nothing). Available from the sensor's first reading after a start |
| `binary_sensor.<name>_traveling` | binary_sensor | on while `motion` is active |
| `sensor.<name>_press_gap` | sensor, s | seconds between the last two presses (<13 = collision) |
| `sensor.<name>_last_closed_spell` | sensor, s | seconds closed before last reopen (≤5 = obstruction flicker) |

Until the tilt sensor's first reading after a start every entity is
`unavailable`, and Home Assistant drops all commands to an unavailable entity,
`stop_cover` and `garage.press` included. From then on the last reading is held
while the sensor or the relay entity is unavailable: a silent sensor is no news,
not a door that vanished. The cover's `sensor_available` and `relay_available` attributes say
which input is missing. A reading that differs when the sensor returns is
taken as an edge then. A command while the relay is unavailable sends nothing
and logs a warning.

## 7. Events (for the policy layer)

All on the HA event bus, payload `{entry_id, name, cover_entity_id, tilt,
...}`:

- `garage_collision` — press landed mid-travel (`gap_seconds`,
  `interrupted_direction`). Policy example: delayed assessment + at most one
  corrective close, as in the existing `garage_press_collision_assessment`
  automation.
- `garage_stopped_mid_travel` — a mid-travel stop survived a quiet
  observation window (`interrupted_direction`, `position`, `confirmed_mid`,
  `position_min`, `position_max`, `position_estimate`). This, not
  `garage_collision`, is the right trigger for a delayed assessment: it
  already embeds the settling wait, has filtered out boundary races, and
  carries both the confirmable position knowledge and the model's best
  estimate.
- `garage_reversal` — obstruction auto-reverse during a close (early, at
  settle, or within 7s after a completed close).

## 8. What this integration is NOT (non-goals)

- **No policy.** When to open (Tesla arrival ≤15 mph), when to close
  (departure, neighborhood exit, 3-hour timer), notifications — all stay in
  YAML automations/scripts, now consuming honest entities and events.
- **No composite door.** One entry = one door. The "all garage doors"
  aggregate stays a template cover (or a future tiny group), by owner
  decision.
- **No retries, ever.** See invariant 1.
- **No timing-based position CLAIMS.** The linear estimate is reporting
  only — graded and resynced at sensor checkpoints, clamped into the
  confirmable bounds, and never consumed by actuation or claimed as truth
  (`mid` claims and `is_closed` come from direct observation alone). If
  decision-grade position is wanted, the answer is hardware (ratgdo), not
  more inference.

## 9. Mirror deployment

Runs **alongside** the existing template covers — nothing in
`template.yaml` / `scripts.yaml` / `automations.yaml` is removed or altered.
The config entries point at the same relay switches and tilt sensors; the new
entities get distinct names (suggested: "<X> Garage Door v2" during the
trial). Both layers observe the same relay, so press-gap/collision accounting
stays consistent whichever layer issued the press. After the trial, repoint
dashboards/scripts at the new covers and retire the template ones.

## 10. Hardened-timing summary vs the YAML layer

| Concern | YAML layer | This component |
|---|---|---|
| opening/closing shown | render-hook capped 13s | exact, timer-driven, ends at `travel_time` |
| end-of-travel state | next render | immediate |
| mid-travel press guard | 13s idle-guard condition | full state machine; a command against a moving door does nothing and is not queued |
| intent knowledge | none (inferred from tilt) | tracked `last_operation` / `predicted_press_direction` |
| wall-initiated motion | invisible | adopted from tilt edges (best-effort) |
| collision handling | gap sensor + automation | `garage_collision` event with direction context |

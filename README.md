# Garage

A Home Assistant integration for a garage door that is controlled by a **momentary relay**, wired to
the wall button of the opener, and watched by a **position sensor**, such as a tilt sensor or a reed
contact. Add one entry per door.

Garage works out what the door is doing from relay presses, sensor changes and the travel time. It
never presses the button on its own, and says so when it isn't sure of the position.
[SPEC.md](SPEC.md) describes the behavior exactly.

## Install

1. In HACS, add this repository as a custom repository of the type **Integration** and download
   **Garage**. Or copy `custom_components/garage/` into `<config>/custom_components/`.
2. Restart Home Assistant and go to **Settings → Devices & services → Add integration → Garage**.
3. Fill in the form:
   - **Button relay**: the momentary switch wired to the opener.
   - **Position sensor**: a binary sensor that is on when the door is open.
   - **Travel time**: seconds for a full opening or closing, 5 to 60. Default: 15.
   - **Sensor trip point**: how far the door is open when the sensor changes, in percent. About 40 for
     a tilt sensor, about 1 for a reed contact on the sill.
   - **Self-tuning**: on by default. See [Self-tuning](#self-tuning).

## Controls

- **Open** and **Close** press the button once at most. Nothing is sent if the sensor already shows the
  door on that side, if the door is moving, or if it may still be responding to an earlier press.
  Garage never tries again by itself.
- **Stop** and the action `garage.press` always press the button once. If the door is standing still,
  that press starts it, just like the wall button.
- While the relay is unavailable, nothing is sent.

## Entities

- `cover.<name>`: the door, with open, close, stop and toggle.
- `binary_sensor.<name>`: the door as a contact. **Use this for alarms, groups and scripts**, not the
  position sensor itself. It is on when the position sensor shows the door open, stays on until a
  close has finished, and is on when Garage confirms that the door stopped partway. When the door
  opens, it turns on as soon as the position sensor does.
- `binary_sensor.<name>_traveling`: on while the door is moving.
- `sensor.<name>_press_gap` ("Time between last two presses"): seconds.
- `sensor.<name>_last_closed_spell` ("Closed time before last opening"): how many seconds the position
  sensor read closed.

The entities become available with the first reading of the position sensor. If the sensor or the relay
goes offline later, they keep the last reading; the cover's `sensor_available` and `relay_available` show
which one is missing.

The cover also has these attributes:

- `door_position`: `closed`, `mid` or `open`. It is `mid` only when that is certain.
- `ambiguous`: `true` when Garage isn't sure of the position.
- `position_estimate`: percent open, estimated from the time the door has been moving. Empty when Garage
  has nothing to go on, for example just after a restart during a run.
- `position_min` and `position_max`: while the door stands still, the range it should be in, judging by
  the trip point.
- `model_residual`: how far the estimate was off when the sensor changed, in percentage points.
  If openings and closes are off in opposite directions, check the travel time. If both are off the
  same way, check the trip point.
- `last_operation` and `predicted_press_direction`: what the opener did last, and which way the next
  press will move the door.

## Self-tuning

Garage times each run, from the press until the sensor changes, and corrects two of your settings:

- **Travel time**, after five closes. It moves gradually from your setting to what the door really
  needs, and stays a little long on purpose. If the sensor changes well before the door reaches the
  floor, your setting is kept.
- **Sensor trip point**, after five openings and five closes. The sensor is fixed to the door, so there
  is one trip point for both directions. Each timing also contains the delays of the opener and the
  sensor; comparing openings with closes takes them out.

The door's settings show the values in use now below yours. To use your own values exactly, switch
self-tuning off there; the door is still timed.

The cover's attributes show the same: `travel_time` and `sensor_trip_pct` are in use,
`travel_time_configured` and `sensor_trip_pct_configured` are your settings. `sensor_on_seconds` and
`sensor_off_seconds` are the typical times of an opening and a close, and `sensor_on_samples` and
`sensor_off_samples` how many were timed, up to 20.

## Events

| Event | When | Extra data |
|---|---|---|
| `garage_collision` | a second press stopped the door while it was moving | `gap_seconds`, `interrupted_direction` |
| `garage_stopped_mid_travel` | the door is confirmed to have stopped, about one travel time after such a press | `interrupted_direction`, `position`, `confirmed_mid`, `position_min`, `position_max`, `position_estimate` |
| `garage_reversal` | the door reopened during or just after a close, probably because of an obstruction | `spell_seconds` |

All events include `entry_id`, `name`, `cover_entity_id`, `button_entity_id` and `tilt`, the state of the
position sensor. Use them in your own automations, for example to close the door when you leave or to
send a notification. Garage does none of that by itself.

## Limitations

- A press on the wall button or a remote is not visible to Garage. It notices the movement when the
  position sensor changes.
- A door that stopped below the trip point reads closed. Check `ambiguous`.
- If you need the exact position, use an opener or controller that reports it, such as ratgdo.

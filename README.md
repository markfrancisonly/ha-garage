# Garage

A Home Assistant integration for a garage door that is controlled by a **momentary relay**, wired to
the wall button of the opener, and watched by a **position sensor**, such as a tilt sensor or a reed
contact. Add one entry per door.

Garage works out what the door is doing from relay presses, sensor changes and the travel time. It
never presses the button on its own, and says so when it isn't sure of the position.
[SPEC.md](SPEC.md) describes the behavior exactly.

<!-- ha-marketplace:exclude-start -->

## Installation

### Home Assistant Marketplace

[![Open Garage in Home Assistant Marketplace](https://my.home-assistant.io/badges/marketplace_repository.svg)](https://my.home-assistant.io/redirect/marketplace_repository/?owner=markfrancisonly&repository=ha-garage&category=integration)

1. Open the button above as a Home Assistant administrator. The Marketplace
   button requires Home Assistant 2026.11 or later.
2. Connect GitHub if prompted, then add **markfrancisonly/ha-garage** as a
   custom **Integration** repository and select **Install**.
3. Restart Home Assistant if prompted, then [set up Garage](#set-up-garage).

You can also use **Settings → Marketplace → Add from link** and paste
`https://github.com/markfrancisonly/ha-garage`.

<details>
<summary>HACS or manual installation</summary>

- **HACS** (Home Assistant before 2026.11) — Open **Custom repositories**, add
  `https://github.com/markfrancisonly/ha-garage` as an **Integration**,
  then download **Garage**.
- **Manual** — Copy the `custom_components/garage` directory from this
  repository into `config/custom_components/`.

Restart Home Assistant, then continue with setup.

</details>

<!-- ha-marketplace:exclude-end -->

## Set up Garage

1. Go to **Settings → Devices & services → Add integration → Garage**.
2. Set up one garage door at a time.
   - Under **Door name**, enter a name such as *Left garage door*.
   - For **Opener switch**, select the switch wired to the wall button. It must turn itself off
     after a brief pulse.
   - For **Position sensor**, select a binary sensor that turns on above the trip point and off
     below it.
   - Set **Door travel time** to the number of seconds it takes to open or close the door all the
     way. The default is 15 seconds.
   - For **Sensor trip point**, enter how far open the door is when the sensor changes state.
     Try the default of 40% for a tilt sensor or 1% for a reed switch at floor level.
   - Leave [**Automatic tuning**](#automatic-tuning) on to let Garage adjust both values as you
     use the door.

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

## Automatic tuning

Garage measures how long it takes the position sensor to change after the opener switch turns on.
It keeps the last 20 timings in each direction.

Set **Door travel time** to the time it takes the door to open or close fully (5 to 60 seconds).
Garage can allow more time, up to 60 seconds. As it records new timings, the travel time can
come back down, but never below the value you entered.

- After 5 timed closes, Garage sets aside the slowest close and adds 1 second to the longest
  of the remaining times. If several closes take more than 25% longer than the median, Garage
  can set aside up to 1 in 5 closes in total.
- After 5 timed openings and 5 timed closes, Garage also uses the median time in each direction
  to check whether the door needs more time. The difference between the two medians gives Garage
  an estimate of the **Sensor trip point**. Any delay common to both directions cancels out.
  Garage uses the same estimate, between 1% and 99%, for opening and closing.

Open the door's settings to see the current values and the count in each direction, up to 5.
You can save changes even if the counts show dashes. Changing the switch, sensor, travel time,
or trip point starts timing from scratch. To keep the values shown, turn off **Automatic tuning**.
Garage will still record timings.

On the cover, `self_tuning` tells you whether automatic tuning is on. The current values are
`travel_time` and `sensor_trip_pct`. You can also check the timings behind them.

| Direction | Median time to the sensor change | Timings saved |
| --- | --- | --- |
| Opening | `sensor_on_seconds` | `sensor_on_samples` |
| Closing | `sensor_off_seconds` | `sensor_off_samples` |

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

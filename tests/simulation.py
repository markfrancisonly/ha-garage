"""Offline simulation of the GarageDoor state machine invariants.

Runs against a real Home Assistant runtime without starting one — mock hass,
mock timers, controllable clock. Exercises the SPEC scenarios under the
simplified single-window design: sensor-pure one-shot commands, collision,
unconditional stop, early/late/edge-wins reversals, confirmable mid with
geometry bounds, linear model checkpoints.

Run inside a HA container (or venv with `homeassistant` installed):

    python3 tests/simulation.py /path/to/custom_components
"""

import asyncio
import json
import pathlib
import sys
import types

CC_PATH = sys.argv[1] if len(sys.argv) > 1 else "/config/custom_components"
sys.path.insert(0, CC_PATH)

import voluptuous as vol  # noqa: E402

import garage.cover as cm  # noqa: E402
import garage.door as dm  # noqa: E402
import garage.sensor as sm  # noqa: E402
from garage import trip_point  # noqa: E402
from garage.config_flow import GarageOptionsFlow  # noqa: E402
from garage.cover import GarageCover  # noqa: E402
from garage.sensor import GaragePressGapSensor  # noqa: E402
from garage.const import (  # noqa: E402
    DIR_DOWN,
    DIR_UP,
    EVENT_COLLISION,
    EVENT_REVERSAL,
    EVENT_STOPPED_MID_TRAVEL,
)

# ---- harness ----------------------------------------------------------
clock = types.SimpleNamespace(t=1000.0)
dm.time = types.SimpleNamespace(monotonic=lambda: clock.t, time=lambda: clock.t)
timers = []


def fake_call_later(hass, delay, cb):
    e = {"delay": delay, "cb": cb, "cancelled": False}
    timers.append(e)

    def cancel():
        e["cancelled"] = True

    return cancel


def fire_timers():
    live = [t for t in timers if not t["cancelled"]]
    timers.clear()
    for t in live:
        t["cb"](None)


dm.async_call_later = fake_call_later
dm.async_dispatcher_send = lambda *a, **k: None
dm.async_track_state_change_event = lambda *a, **k: (lambda: None)

S = {"switch.btn": "off", "binary_sensor.tilt": "off"}
presses, events = [], []


class Hass:
    class states:
        @staticmethod
        def get(eid):
            return types.SimpleNamespace(state=S[eid]) if eid in S else None

    class bus:
        @staticmethod
        def async_fire(t, d):
            events.append((t, d))

    class services:
        @staticmethod
        async def async_call(dom, svc, data, blocking=False):
            presses.append((dom, svc))

    @staticmethod
    def async_create_task(coro):
        return asyncio.get_event_loop().create_task(coro)


hass = Hass()


def press(door):
    """Any relay press edge reaching the handler (all presses are equal)."""
    door._handle_press()


def tilt(door, new):
    old = S["binary_sensor.tilt"]
    S["binary_sensor.tilt"] = new
    ev = types.SimpleNamespace(
        data={
            "old_state": types.SimpleNamespace(state=old),
            "new_state": types.SimpleNamespace(state=new),
        }
    )
    door._tilt_changed(ev)


def count(event_type):
    return sum(1 for e in events if e[0] == event_type)


def ok(cond, msg):
    print(("PASS " if cond else "FAIL ") + msg)
    if not cond:
        sys.exit(1)


async def main():
    # A) closed -> open command -> travel -> confident open
    d = dm.GarageDoor(hass, "e1", "Test", "switch.btn", "binary_sensor.tilt", 12)
    d._tilt = False  # the sensor has reported: closed
    d.tuning.enabled = False  # scenarios A-L use the configured timing as given
    d.last_operation = DIR_DOWN
    d._tilt_off_since = clock.t - 3600
    d.modeled_position = 0.0
    await d.async_open()
    ok(len(presses) == 1, "A1 open pressed once")
    press(d)
    ok(d.motion == DIR_UP and d.last_operation == DIR_UP, "A2 motion up")
    clock.t += 4
    tilt(d, "on")
    ok(d.last_closed_spell == 3604.0, "A3 closed spell recorded")
    ok(d.model_residual == -6.7, "A4 checkpoint residual graded (33.3 vs 40)")
    clock.t += 8.5
    fire_timers()
    ok(d.motion is None and d.is_open and not d.ambiguous, "A5 confident open")
    ok(d.position_bounds == (100.0, 100.0), "A6 point bounds open")
    ok(d.modeled_position == 100.0, "A7 model anchored at 100")

    # B) collision mid-close -> confirmed mid at settle; sensor-pure recovery
    await d.async_close()
    ok(len(presses) == 2, "B1 close pressed once")
    press(d)
    ok(d.motion == DIR_DOWN, "B2 motion down")
    clock.t += 5
    press(d)  # a second press mid-travel (any source)
    ok(d.motion is None and d.ambiguous and d.stopped_mid_travel, "B3 stopped")
    ok(count(EVENT_COLLISION) == 1 and d.press_gap == 5.0, "B4 collision + gap")
    clock.t += 12.6
    fire_timers()  # the same window doubles as the stop confirmation
    ok(count(EVENT_STOPPED_MID_TRAVEL) == 1, "B5 stopped event at settle")
    ok(d.door_position == "mid" and d.position_bounds == (40.0, 100.0),
       "B6 confirmed mid 40..100 (sensor never dropped)")
    ok(abs(d.modeled_position - 58.3) < 0.1, "B7 estimate 58.3% within bounds")
    n = len(presses)
    await d.async_open()
    ok(len(presses) == n, "B8 open no-ops on sensor-on door (confidence != control)")
    await d.async_close()
    ok(len(presses) == n + 1, "B9 close presses once")
    press(d)
    ok(d.motion == DIR_UP, "B10 opener reverses the interrupted close (physics)")
    clock.t += 12.6
    fire_timers()
    ok(d.is_open and not d.ambiguous, "B11 recovered confident open")

    # C) wall adoption; close-while-opening is a plain NO-OP (no deferral)
    clock.t += 30
    tilt(d, "off")  # wall press we never saw: adopt closing
    ok(d.motion == DIR_DOWN, "C1 wall close adopted, window running")
    clock.t += 12.6
    fire_timers()
    ok(d.is_closed and not d.ambiguous, "C2 settled closed")
    n = len(presses)
    await d.async_open()
    press(d)
    ok(d.motion == DIR_UP, "C3 opening")
    await d.async_close()
    ok(len(presses) == n + 1, "C4 close during opening: no press, nothing queued")
    clock.t += 4
    tilt(d, "on")
    clock.t += 8.5
    fire_timers()
    ok(d.is_open and not d.ambiguous, "C5 settled open, command long forgotten")

    # D) stop mid-close; stop service is unconditional; settle says mid
    await d.async_close()
    press(d)
    ok(d.motion == DIR_DOWN, "D1 closing")
    clock.t += 2
    press(d)
    ok(d.motion is None and d.stopped_mid_travel, "D2 stopped by a press")
    n = len(presses)
    clock.t += 0.3
    await d.async_stop()
    ok(len(presses) == n + 1, "D3 stop bypasses the rate limit")
    clock.t += 12.6
    fire_timers()
    ok(d.door_position == "mid" and count(EVENT_STOPPED_MID_TRAVEL) == 2,
       "D4 settle: confirmed mid + stopped event")

    # E) early obstruction auto-reverse during close
    await d.async_close()  # sensor on -> press; opener reverses interrupted close
    press(d)
    ok(d.motion == DIR_UP, "E1 physics: reverse of interrupted close is up")
    clock.t += 12.6
    fire_timers()
    ok(d.is_open, "E2 open again")
    await d.async_close()
    press(d)
    ok(d.motion == DIR_DOWN, "E3 closing")
    n_rev = count(EVENT_REVERSAL)
    n = len(presses)
    clock.t += 6
    tilt(d, "off")
    ok(d.model_residual == 10.0, "E4 falling checkpoint graded (50 vs 40)")
    clock.t += 2
    tilt(d, "on")  # flicker back mid-window = early reversal
    ok(d.motion == DIR_UP and count(EVENT_REVERSAL) == n_rev + 1, "E5 reversal")
    ok(d.last_closed_spell == 2.0, "E6 flicker spell 2s")
    ok(len(presses) == n, "E7 no autonomous press")
    clock.t += 12.6
    fire_timers()
    ok(d.is_open and not d.ambiguous, "E8 settled open")

    # F) boundary race: press at the end of travel, then the edge wins
    await d.async_close()
    press(d)
    clock.t += 11.9
    press(d)  # reads as a stop...
    ok(d.stopped_mid_travel, "F1 stop presumed at boundary")
    n_stopped = count(EVENT_STOPPED_MID_TRAVEL)
    clock.t += 5
    tilt(d, "off")  # ...but the close was completing: edge adopts live motion
    ok(d.motion == DIR_DOWN and not d.stopped_mid_travel, "F2 edge wins, adopted")
    clock.t += 12.6
    fire_timers()
    ok(d.is_closed and not d.ambiguous, "F3 settled closed")
    ok(count(EVENT_STOPPED_MID_TRAVEL) == n_stopped, "F4 no false stopped event")
    ok(d.position_bounds == (0.0, 0.0), "F5 point bounds closed")

    # G) canonical mid-low: open interrupted before the sensor tipped
    await d.async_open()
    press(d)
    clock.t += 3
    press(d)
    clock.t += 12.6
    fire_timers()
    ok(d.door_position == "mid" and d.position_bounds == (0.0, 40.0),
       "G1 confirmed mid 0..40 (did not open)")
    ok(d.modeled_position == 25.0, "G2 estimate 25% within bounds")
    ev = [e for e in events if e[0] == EVENT_STOPPED_MID_TRAVEL][-1]
    ok(ev[1]["position_min"] == 0.0 and ev[1]["position_max"] == 40.0
       and ev[1]["confirmed_mid"], "G3 event carries mid + bounds")
    n = len(presses)
    await d.async_close()
    ok(len(presses) == n, "G4 close no-ops on sensor-off door")
    await d.async_open()
    press(d)
    ok(d.motion == DIR_DOWN, "G5 physics: reverse of interrupted open is down")
    clock.t += 12.6
    fire_timers()
    ok(d.is_closed and not d.ambiguous, "G6 settled closed")

    # H) sensor crossed during the run -> no mid claim, sensor fallback
    await d.async_open()
    press(d)
    clock.t += 4
    tilt(d, "on")  # crossing (resyncs the model to 40)
    clock.t += 4
    press(d)  # stop after the crossing
    clock.t += 12.6
    fire_timers()
    ok(d.door_position == "open" and d.ambiguous, "H1 fallback open, ambiguous")
    ok(d.position_bounds == (40.0, 100.0), "H2 fallback bounds 40..100")
    ok(d.position_estimate is not None and abs(d.position_estimate - 73.3) < 0.2,
       "H3 estimate 73.3% after checkpoint resync")

    # I) late reversal: reopen seconds after a completed close
    await d.async_close()  # sensor on -> press; reverse of interrupted up = down
    press(d)
    ok(d.motion == DIR_DOWN, "I1 closing")
    clock.t += 6
    tilt(d, "off")
    clock.t += 6.6
    fire_timers()
    ok(d.is_closed and not d.ambiguous, "I2 declared confident closed")
    n_rev = count(EVENT_REVERSAL)
    n = len(presses)
    clock.t += 3
    tilt(d, "on")  # pops back open 3s after completion
    ok(count(EVENT_REVERSAL) == n_rev + 1, "I3 late reversal reclassified")
    ok(d.motion == DIR_UP and len(presses) == n, "I4 adopted, no press")
    clock.t += 12.6
    fire_timers()
    ok(d.is_open and not d.ambiguous, "I5 settled open")

    # J) a reopen long after a close is a wall-open, NOT a reversal
    await d.async_close()
    press(d)
    clock.t += 6
    tilt(d, "off")
    clock.t += 6.6
    fire_timers()
    ok(d.is_closed, "J1 closed")
    n_rev = count(EVENT_REVERSAL)
    clock.t += 60
    tilt(d, "on")
    ok(count(EVENT_REVERSAL) == n_rev and d.motion == DIR_UP, "J2 plain adoption")
    clock.t += 12.6
    fire_timers()
    ok(d.is_open, "J3 settled open")

    # K) falling edge during a modeled opening = wrong direction model:
    # the edge wins, reinterpreted as closing
    d.last_operation = DIR_DOWN  # simulate a desynced phase (door is open)
    await d.async_close()  # model predicts UP (wrongly)
    press(d)
    ok(d.motion == DIR_UP, "K1 model believes opening")
    clock.t += 6
    tilt(d, "off")  # reality: closing through the threshold
    ok(d.motion == DIR_DOWN, "K2 edge wins: reinterpreted as closing")
    clock.t += 12.6
    fire_timers()
    ok(d.is_closed and not d.ambiguous, "K3 settled closed")

    # L) the open contact: confirmed, never claimed from a press alone
    ok(not d.confirmed_open, "L1 off at rest, closed")
    await d.async_open()
    press(d)
    ok(d.motion == DIR_UP and not d.confirmed_open, "L2 opening: off until the sensor tips")
    clock.t += 4
    tilt(d, "on")
    ok(d.confirmed_open, "L3 on at the sensor edge")
    clock.t += 8.6
    fire_timers()
    await d.async_close()
    press(d)
    clock.t += 5
    tilt(d, "off")
    ok(d.motion == DIR_DOWN and d.confirmed_open, "L4 closing: still on after the sensor drops")
    clock.t += 7.6
    fire_timers()
    ok(d.is_closed and not d.confirmed_open, "L5 off once settled closed")
    await d.async_open()
    press(d)
    clock.t += 2
    press(d)  # stopped low, before the sensor could tip
    ok(not d.confirmed_open, "L6 stop below the sensor: off until confirmed")
    clock.t += 12.6
    fire_timers()
    ok(d.door_position == "mid" and not d.tilt_on and d.confirmed_open,
       "L7 confirmed mid: on although the sensor reads closed")

    # M) a restart: the sensor reports only after the door is set up
    S["binary_sensor.tilt"] = "unavailable"
    m = dm.GarageDoor(hass, "e2", "Late", "switch.btn", "binary_sensor.tilt", 12)
    await m.async_setup()
    ok(m.door_position is None and m.last_operation is None, "M1 nothing known yet")
    S["binary_sensor.tilt"] = "off"
    m._tilt_changed(types.SimpleNamespace(data={
        "old_state": types.SimpleNamespace(state="unavailable"),
        "new_state": types.SimpleNamespace(state="off")}))
    ok(m.door_position == "closed" and m.last_operation == DIR_DOWN and m.motion is None,
       "M2 seeded when the sensor first reports, with no motion claimed")
    m.last_operation = DIR_UP
    m._tilt_changed(types.SimpleNamespace(data={
        "old_state": types.SimpleNamespace(state="unavailable"),
        "new_state": types.SimpleNamespace(state="off")}))
    ok(m.last_operation == DIR_UP, "M3 a later return overwrites nothing known")

    # N) silent inputs: the last reading holds, nothing goes unavailable
    n = dm.GarageDoor(hass, "e3", "Hold", "switch.btn", "binary_sensor.tilt", 12)
    await n.async_setup()
    ok(n.available and n.is_closed, "N1 known closed")
    tilt(n, "unavailable")
    ok(n.available and n.is_closed and not n.confirmed_open and not n.sensor_available,
       "N2 sensor unavailable: still closed, and said to be silent")
    tilt(n, "off")
    ok(n.motion is None and n.sensor_available, "N3 same reading back: no edge")
    tilt(n, "unavailable")
    tilt(n, "on")
    ok(n.motion == DIR_UP and n.confirmed_open, "N4 a different reading back is an edge")
    clock.t += 12.6
    fire_timers()
    ok(n.is_open, "N5 settled open")
    S["switch.btn"] = "unavailable"
    before = len(presses)
    await n.async_close()
    await n.async_stop()
    ok(n.available and not n.relay_available and len(presses) == before,
       "N6 relay unavailable: door still known, no press sent")
    S["switch.btn"] = "off"
    tilt(n, "off")

    # O) self-tuning by preponderance of evidence: a door slower than its
    # setting (the sensor drops 13.1 s into a close, the window is 12.5 s)
    S["binary_sensor.tilt"] = "on"
    o = dm.GarageDoor(hass, "e4", "Slow", "switch.btn", "binary_sensor.tilt", 12)
    await o.async_setup()

    async def slow_close():
        """One close of that door; True when it was misread as a reversal."""
        before = count(EVENT_REVERSAL)
        window = o.travel_time + 0.5
        await o.async_close()
        press(o)
        if window < 13.1:
            clock.t += window
            fire_timers()  # the window closes first
            clock.t += 13.1 - window
            tilt(o, "off")  # the late edge is still timed from its press
            clock.t += o.travel_time + 0.6
            fire_timers()
        else:
            clock.t += 13.1
            tilt(o, "off")
            clock.t += window - 13.1 + 0.1
            fire_timers()
        return count(EVENT_REVERSAL) > before

    async def reopen():
        await o.async_open()
        press(o)
        clock.t += 4.3
        tilt(o, "on")
        clock.t += o.travel_time
        fire_timers()

    misread = []
    for _ in range(4):
        misread.append(await slow_close())
        await reopen()
    ok(all(misread) and len(o.tuning.close_times) == 4 and o.travel_time == 12,
       "O1 four samples tune nothing: the setting stands")
    misread.append(await slow_close())
    ok(o.tuning.close_times == [13.1] * 5 and o.travel_time == 14.1,
       "O2 five samples: 13.1 s and a second to spare")
    ok(o.is_closed, "O3 settled closed")
    await reopen()
    ok(not await slow_close() and o.is_closed and not o.ambiguous,
       "O4 tuned: the same close is now a clean close")
    ok(abs(o.model_residual) <= 0.1, "O4b ... and the position model meets the sensor where it flips")
    ok(len(o.tuning.open_times) == 5 and o.travel_time == 14.4 and o.trip_point == 19.4
       and o.tuning.delay == 1.5,
       "O6 one trip point, and the delay, from openings and closes together")
    await o.async_open()
    press(o)
    clock.t += 2
    press(o)  # stopped
    clock.t += 3
    tilt(o, "on")
    ok(len(o.tuning.open_times) == 5, "O7 an interrupted run times nothing")
    clock.t += 14
    fire_timers()
    kept = dm.GarageDoor(hass, "e5", "Kept", "switch.btn", "binary_sensor.tilt", 12)
    kept.restore(**o.memory())
    ok(kept.tuning.close_times == o.tuning.close_times and kept.travel_time == o.travel_time,
       "O8 what was learned survives a restart")
    fast = dm.GarageDoor(hass, "e6", "Fast", "switch.btn", "binary_sensor.tilt", 12)
    fast.restore(None, None, None, [], [9.7] * 4)
    ok(fast.travel_time == 12, "O9 four fast closes: the setting stands")
    fast.restore(None, None, None, [], [9.7] * 5)
    ok(fast.travel_time == 12, "O10 ... and after five: it is never shortened")
    fast.restore(None, None, None, [], [9.7] * 4 + [17.0])
    ok(fast.travel_time == 12, "O11 one freak timing changes nothing")
    fast.restore(None, None, None, [], [12.8, 13.0, 13.1, 13.2, 13.3, 13.9])
    ok(fast.travel_time == 14.3 and fast.travel_time + 0.5 > 13.9,
       "O12 it errs long: the window still covers the slowest close seen")

    # P) self-tuning is optional and outside the operation
    off = dm.GarageDoor(hass, "e7", "Off", "switch.btn", "binary_sensor.tilt", 12,
                        self_tuning=False)
    off.restore(None, None, None, [4.3] * 6, [13.1] * 6)
    ok(off.travel_time == 12 and off.trip_point == 40 and off.tuning.delay == 0,
       "P1 switched off: the configured values are used as set")
    ok([d.tuning.summary()["sensor_trip_pct"] for d in (o, off)] == [19.4, 40],
       "P1b the cover shows the trip point in use, tuned or as set")
    ok(off.tuning.summary()["sensor_off_samples"] == 6 and off.tuning.summary()["sensor_off_seconds"] == 13.1,
       "P2 ... while the evidence is still kept and shown")

    class Broken:
        def __getattr__(self, name):
            raise RuntimeError("tuning is broken")

    S["binary_sensor.tilt"] = "off"
    b = dm.GarageDoor(hass, "e8", "Broken", "switch.btn", "binary_sensor.tilt", 12)
    await b.async_setup()
    steady = b.travel_time
    b.tuning.close_times = [20.0] * 6
    await b.async_open()
    press(b)
    clock.t += 4
    tilt(b, "on")
    ok(b.travel_time == steady, "P3 no answer changes while the door is moving")
    clock.t += 8.6
    fire_timers()
    ok(b.travel_time > steady, "P4 ... only once it has settled")
    await b.async_close()
    press(b)
    clock.t += 13
    tilt(b, "off")
    clock.t += 9
    fire_timers()
    b.tuning = Broken()
    dm._LOGGER.exception = lambda *a, **k: None
    before = len(presses)
    await b.async_open()
    press(b)
    clock.t += 4
    tilt(b, "on")
    clock.t += 8.6
    fire_timers()
    ok(len(presses) == before + 1 and b.is_open and b.travel_time == 12,
       "P5 a failing tuning stops nothing: the door runs on its configured timing")

    # Q) commands that overlap: the relay is slow to answer, and its edge comes
    # after the call returns
    S["binary_sensor.tilt"] = "off"
    q = dm.GarageDoor(hass, "e9", "Overlap", "switch.btn", "binary_sensor.tilt", 12)
    await q.async_setup()
    answer = asyncio.Event()
    sent = Hass.services.async_call

    async def slow_call(dom, svc, data, blocking=False):
        presses.append((dom, svc))
        await answer.wait()

    Hass.services.async_call = staticmethod(slow_call)
    before = len(presses)
    first = asyncio.create_task(q.async_open())
    await asyncio.sleep(0)
    clock.t += 3  # longer than the rate limit, the relay has not answered yet
    second = asyncio.create_task(q.async_open())
    await asyncio.sleep(0)
    ok(len(presses) == before + 1, "Q1 a second open while the first is being sent: one press")
    stop = asyncio.create_task(q.async_stop())
    await asyncio.sleep(0)
    ok(len(presses) == before + 2, "Q2 stop still presses")
    answer.set()
    await asyncio.gather(first, second, stop)
    Hass.services.async_call = staticmethod(sent)
    clock.t += 0.2
    await q.async_open()
    ok(len(presses) == before + 2, "Q3 sent, but its edge not seen yet: no second press")
    clock.t += 1.1
    await q.async_open()
    ok(len(presses) == before + 2, "Q4 ... nor after the rate limit: the door may be moving")
    clock.t += 10.5
    await q.async_open()
    ok(len(presses) == before + 2, "Q5 ... nor while an unanswered press could still be moving it")
    clock.t += 1
    await q.async_open()
    ok(len(presses) == before + 3, "Q5b a relay that never answers does not block commands for good")

    S["binary_sensor.tilt"] = "on"
    q = dm.GarageDoor(hass, "e9", "Hanging", "switch.btn", "binary_sensor.tilt", 12)
    await q.async_setup()
    answer.clear()
    Hass.services.async_call = staticmethod(slow_call)
    first = asyncio.create_task(q.async_close())
    await asyncio.sleep(0)
    press(q)  # the relay clicked, only its call has not returned
    clock.t += 2
    press(q)  # stopped
    clock.t += 12
    answer.set()
    await first
    Hass.services.async_call = staticmethod(sent)
    clock.t += 0.6
    fire_timers()
    before = len(presses)
    await q.async_close()
    ok(len(presses) == before + 1, "Q6 a call that returns late does not hold up a later close")

    q = dm.GarageDoor(hass, "e9", "Two", "switch.btn", "binary_sensor.tilt", 12)
    await q.async_setup()
    press(q)
    ok(q.motion == DIR_DOWN, "Q7 closing")
    clock.t += 2
    await q.async_stop()
    clock.t += 1.2
    await q.async_raw_press()
    clock.t += 0.1
    press(q)  # the relay answers the stop; the second press is still on its way
    before = len(presses)
    clock.t += 1.1
    await q.async_close()
    ok(len(presses) == before, "Q8 one answer settles one press: the other is still awaited")

    # R) what a close may say about the travel time
    def tuned(configured, closes, opens=()):
        r = dm.GarageDoor(hass, "e10", "Tune", "switch.btn", "binary_sensor.tilt", configured)
        r.restore(None, None, None, list(opens), list(closes))
        return r

    r = tuned(12, [7.2] * 20, [5.4] * 20)
    ok(r.travel_time == 12 and r.trip_point == 42.5,
       "R1 a sensor that drops partway cannot shorten the travel, only place its trip point")
    ok(tuned(12, [13.1] * 20).trip_point == tuned(12, [], [4.3] * 20).trip_point == 40,
       "R1b one direction alone does not place it")
    # a door of 14 s that trips at 20 %, with 1.5 s of delay in every timing
    ok(abs(tuned(14, [1.5 + 0.8 * 14] * 20, [1.5 + 0.2 * 14] * 20).trip_point - 20) < 1,
       "R1c the delay is not taken for travel")
    ok(abs(tuned(14, [1.5 + 0.8 * 14] * 20, [1.5 + 0.2 * 12] * 20).trip_point - 20) < 2.5,
       "R1d opening 2 s faster than closing hardly moves it")
    ends = tuned(12, [17.0] * 6, [1.0] * 6).trip_point, tuned(12, [1.0] * 6, [17.0] * 6).trip_point
    ok(ends == (5.6, 97.1), "R1e the sensor flips between the ends, never at one")
    # a door of 20 s, set to 12: at most 3 s of each timing is not travel
    short = tuned(12, [11.0] * 20, [11.0] * 20)
    ok((short.travel_time, short.trip_point, short.tuning.delay) == (19, 50, 1.5),
       "R1f openings and closes together prove a shortest travel time")
    ok(tuned(15, [14.0] * 20, [0.7] * 20).trip_point < 7,
       "R1g a contact at the floor is timed too, under a second after the press")
    ok(tuned(5, [3.0] * 20).travel_time == 5, "R2 ... on a fast door too")
    ok(tuned(15, [11.0] * 6, [10.2] * 3 + [10.3] * 3).travel_time == 18.3,
       "R3 what the timings prove is rounded up, never down")
    ok(tuned(50, [54.0] * 5).travel_time == 55, "R4 a door slower than 40 s is tuned like any other")
    ok(tuned(12, [9.0] * 20).travel_time == 12 and tuned(50, [41.0] * 20).travel_time == 50,
       "R5 a drop well before the set travel does not shorten it, on a slow door either")
    ok(all(max(c, s / 10) <= tuned(c, [s / 10] * n, [o] * n).travel_time <= 60
           for c in (5, 8, 12, 14.5, 30, 60) for n in (5, 20) for o in (0.5, 4.0)
           for s in range(1, int(min(60, 1.5 * c) * 10))),
       "R6 whatever the closes say, it is never shorter than the setting or than those closes")
    ok(tuned(12, [9.0, 9.0, 9.0, 30.0, 30.0]).tuning.close_times == [9.0] * 3,
       "R7 stored timings too long for one run are dropped")
    limits = [tuned(c, [t] * 20, [o] * 20).travel_time
              for c, t, o in ((60, 60.0, 1.5), (60, 60.0, 60.0), (45, 60.0, 60.0), (5, 3.8, 1.5))]
    ok(limits == [60, 60, 60, 5], "R8 no travel time that the settings would refuse")
    clean = tuned(12, [12.6] * 20, [4.0] * 20)
    late = tuned(12, [12.6] * 16 + [17.5] * 4, [4.0] * 16 + [17.5] * 4)
    ok((late.travel_time, late.trip_point) == (clean.travel_time, clean.trip_point) == (13.6, 18.4)
       and tuned(12, [12.6] * 4 + [17.5]).travel_time == tuned(12, [12.6] * 5).travel_time,
       "R9 one far slower run in five changes nothing")
    ok(tuned(12, [12.6] * 16 + [14.5] * 4).travel_time == 15.5,
       "R9b a door that is often a little slower gets the time it needs")
    ok(tuned(15, [12.4] * 7 + [12.5, 13.5, 21.0], [2.6] * 10).travel_time == 15,
       "R9c a freak close does not cut the setting short")
    async def none(self):
        return None

    cm.async_dispatcher_connect = sm.async_dispatcher_connect = lambda *a: lambda: None
    junk = [None, True, "9", "", float("nan"), float("inf"), -3, 0, 1e9, [], {}]
    for stored in (junk * 3, "9", 9, {"a": 1}, None):
        broken = dm.GarageDoor(hass, "e10", "Broken", "switch.btn", "binary_sensor.tilt", 15)
        broken.restore(stored, stored, stored, stored, stored, None, stored, stored, stored)
        ok((broken.travel_time, broken.trip_point) == (15, 40) and broken.motion is None
           and broken.tuning.open_times == broken.tuning.close_times == [],
           f"R10 damaged memory ({type(stored).__name__}): the door starts from its settings")
        S["binary_sensor.tilt"] = "off"
        broken = dm.GarageDoor(hass, "e10", "Broken", "switch.btn", "binary_sensor.tilt", 15)
        broken.restore(stored, True, "mid", stopped=True, stopped_at=stored)
        await broken.async_setup()
        ok(broken.position_bounds == (0, 40),
           f"R10b a stop in no direction ({type(stored).__name__}): the sensor places the door")
        kept = types.SimpleNamespace(as_dict=lambda: stored, native_value=stored)

        async def last(self):
            return kept

        for made, name in ((GarageCover, "async_get_last_extra_data"),
                           (GaragePressGapSensor, "async_get_last_sensor_data")):
            entity = made(types.SimpleNamespace(entry_id="e10", title="Broken", runtime_data=broken))
            entity.hass, entity.entity_id = hass, "cover.broken"
            setattr(type(entity), name, last)
            if made is GarageCover:
                type(entity).async_get_last_state = none
            await entity.async_added_to_hass()
        ok(broken.press_gap in (None, 9), f"R10c both entities still load ({type(stored).__name__})")

    # its tenth close sets two late ones aside, and the entry reloads during that run
    S["binary_sensor.tilt"] = "on"
    late = tuned(15, [6.0] * 7 + [21.0, 22.0], [10.0] * 10)
    await late.async_setup()
    press(late)
    clock.t += 6
    S["binary_sensor.tilt"] = "off"
    tilt(late, "off")
    clock.t += 0.5
    window = late.travel_time
    late.async_shutdown()
    again = dm.GarageDoor(hass, "e10", "Tune", "switch.btn", "binary_sensor.tilt", 15)
    again.restore(**late.memory())
    await again.async_setup()
    clock.t += 0.5
    before = len(presses)
    await again.async_open()
    ok(window == 22 and again.travel_time == 15 and again.motion == DIR_DOWN and len(presses) == before,
       "R11 a reload that changes the travel time does not end the run: no press on a moving door")
    fire_timers()
    ok(again.is_closed, "R11b ... it ends when it would have")

    # S) only whole runs, seen by a live sensor, are timed
    def settled(tilt_state, travel=12):
        S["binary_sensor.tilt"] = tilt_state
        s = dm.GarageDoor(hass, "e11", "Clean", "switch.btn", "binary_sensor.tilt", travel)
        s._tilt = tilt_state == "on"
        s._seed(s._tilt)
        return s

    s = settled("off")
    press(s)
    clock.t += 4
    tilt(s, "on")
    clock.t += 3
    press(s)  # stopped above the sensor
    clock.t += 12.6
    fire_timers()
    ok(s.tuning.open_times == [4.0] and s.ambiguous, "S1 a whole opening is timed, then stopped partway")
    press(s)  # closes from there
    clock.t += 6
    tilt(s, "off")
    clock.t += 7
    fire_timers()
    ok(s.is_closed and s.tuning.close_times == [], "S2 a close from partway up is not timed")
    press(s)
    clock.t += 4.2
    tilt(s, "on")
    clock.t += 9
    fire_timers()
    ok(s.tuning.open_times == [4.0, 4.2], "S2b the next whole run is timed again")

    timed = []
    for doubt in (False, True):
        s = settled("on")
        s.ambiguous = doubt
        press(s)
        clock.t += 11
        tilt(s, "off")
        clock.t += 2
        fire_timers()
        timed.append(s.tuning.close_times)
    ok(timed == [[11.0], [11.0]], "S2c the confidence flag does not decide what is timed (invariant 6)")

    s = settled("on")
    press(s)  # reverses before the sensor drops: no edge at all
    clock.t += 12.6
    fire_timers()
    clock.t += 7
    tilt(s, "off")  # a wall close, 19.6 s after that press
    ok(s.motion == DIR_DOWN and s.tuning.close_times == [],
       "S3 a wall close is not timed from an old press")
    clock.t += 12.6
    fire_timers()

    s = settled("on")
    press(s)
    clock.t += 5
    tilt(s, "unavailable")
    clock.t += 10
    tilt(s, "off")  # dropped at some point while silent
    ok(s.motion == DIR_DOWN and s.tuning.close_times == [],
       "S4 a sensor that was silent when the door passed times nothing")
    clock.t += 12.6
    fire_timers()
    S["binary_sensor.tilt"] = "unknown"
    s = dm.GarageDoor(hass, "e11", "Clean", "switch.btn", "binary_sensor.tilt", 12)
    press(s)
    clock.t += 1
    tilt(s, "off")
    clock.t += 3
    tilt(s, "on")
    ok(s.tuning.open_times == [], "S5 a run that began before the first reading is not timed")
    clock.t += 12.6
    fire_timers()

    # T) a press after a completed close ends the watch for a late reversal
    s = settled("on")
    press(s)
    clock.t += 11
    tilt(s, "off")
    clock.t += 1.6
    fire_timers()
    ok(s.is_closed, "T1 closed")
    before = count(EVENT_REVERSAL)
    press(s)  # opened on purpose
    clock.t += 2
    press(s)  # stopped below the sensor
    clock.t += 3
    tilt(s, "on")  # opened from the wall, 5 s after the close completed
    ok(count(EVENT_REVERSAL) == before and s.motion == DIR_UP, "T2 no obstruction reported")
    clock.t += 12.6
    fire_timers()

    # U) a failing tuning takes neither the cover's attributes nor its memory
    b.last_operation = DIR_UP
    try:
        kept, shown = b.memory(), b.tuning_summary()
    except RuntimeError:
        kept, shown = {}, None
    ok(kept.get("last_operation") == DIR_UP and "ambiguous" in kept, "U1 the door's own memory is still saved")
    ok(shown == {}, "U2 the cover shows no tuning, and still updates")
    r = tuned(12, [13.1, 13.2] * 3, [4.2, 4.3] * 3)
    ok(r.tuning_summary()["sensor_off_seconds"] == 13.15 and r.tuning_summary()["sensor_on_seconds"] == 4.25,
       "U3 the measured medians are shown rounded")

    # V) a restart: what was known is kept whole, unless the sensor says the door
    # moved while Home Assistant was down
    async def restarted(old, tilt_state):
        S["binary_sensor.tilt"] = tilt_state
        v = dm.GarageDoor(hass, "e12", "Boot", "switch.btn", "binary_sensor.tilt", 12)
        v.restore(*old)
        await v.async_setup()
        return v

    v = await restarted((DIR_DOWN, True, "mid"), "on")
    ok(v.door_position == "mid" and v.stopped_mid_travel and v.position_bounds == (40.0, 100.0),
       "V1 stopped high: still mid, stopped, 40..100")
    v = await restarted((DIR_UP, True, "mid"), "off")
    ok(v.door_position == "mid" and v.stopped_mid_travel and v.position_bounds == (0.0, 40.0),
       "V2 stopped low: still mid, stopped, 0..40")
    v = await restarted((DIR_DOWN, True, "mid"), "off")
    ok(v.door_position == "closed" and not v.stopped_mid_travel and not v.confirmed_open and v.ambiguous,
       "V3 stopped high, closed meanwhile: no longer mid, contact off, still ambiguous")
    v = await restarted((DIR_UP, True, "mid"), "on")
    ok(v.door_position == "open" and not v.stopped_mid_travel and v.ambiguous,
       "V4 stopped low, opened meanwhile: no longer mid")
    v = await restarted((DIR_UP, False, "open"), "off")
    ok(v.last_operation == DIR_DOWN, "V5 open before, closed now: the next press opens it")
    before = count(EVENT_REVERSAL)
    clock.t += 2
    press(v)
    ok(v.motion == DIR_UP, "V6 ... and is seen as an opening")
    clock.t += 2
    tilt(v, "on")
    ok(count(EVENT_REVERSAL) == before, "V7 ... not as an obstruction")
    ok(v.last_closed_spell is None, "V8 closed since before the start: the closed time is unknown, not 4 s")
    clock.t += 12.6
    fire_timers()

    # what survives a restart is what was observed, not how sure the door was
    for doubt in (False, True):
        v = await restarted((DIR_UP, doubt, "open"), "off")
        before, n = count(EVENT_REVERSAL), len(presses)
        press(v)
        clock.t += 4
        tilt(v, "on")
        clock.t += 8.6
        fire_timers()
        await v.async_close()
        ok(count(EVENT_REVERSAL) == before and v.is_open and len(presses) == n + 1,
           f"V9 closed while down, then opened and closed: the same with ambiguous={doubt} (invariant 6)")

    async def rebooted(old, tilt_state):
        S["binary_sensor.tilt"] = tilt_state
        v = dm.GarageDoor(hass, "e12", "Boot", "switch.btn", "binary_sensor.tilt", 12)
        v.restore(**old.memory())
        await v.async_setup()
        return v

    s = settled("off")
    press(s)
    clock.t += 4
    tilt(s, "on")
    clock.t += 3
    press(s)  # stopped above the sensor: no confirmed mid
    clock.t += 12.6
    fire_timers()
    v = await rebooted(s, "on")
    ok(v.stopped_mid_travel and v.last_operation == DIR_UP and v.ambiguous, "V10 a stop above the sensor is remembered")
    press(v)
    clock.t += 3
    tilt(v, "off")
    ok(v.motion == DIR_DOWN and v.tuning.close_times == [], "V11 ... so the partial close after it is not timed")
    v = await rebooted(s, "off")
    ok(not v.stopped_mid_travel and v.last_operation == DIR_DOWN, "V12 moved past the sensor while down: not stopped there any more")
    v = await rebooted(await rebooted(s, "unknown"), "on")
    ok(v.stopped_mid_travel and v.last_operation == DIR_UP, "V13 a second restart before any reading loses nothing")

    # W) presses before the sensor's first reading: memory says which way, the
    # sensor corrects it
    v = await restarted((DIR_DOWN, False, "closed"), "unavailable")
    before = len(events)
    press(v)
    ok(v.motion == DIR_UP and v.position_bounds is None, "W1 the run goes by memory")
    clock.t += 12.6
    fire_timers()
    ok(v.motion is None and v.door_position is None and v.ambiguous and len(events) == before,
       "W2 not one reading in the whole run: no verdict")
    tilt(v, "off")
    ok(v.door_position == "closed" and v.last_operation == DIR_DOWN and v.ambiguous, "W3 the first reading places it")

    v = await restarted((DIR_UP, False, "open"), "unavailable")
    press(v)  # another script closes it
    clock.t += 1
    tilt(v, "on")
    clock.t += 10.4
    tilt(v, "off")
    clock.t += 1.2
    fire_timers()
    ok(v.is_closed and v.motion is None and v.tuning.close_times == [], "W4 the run ends counted from its press, and is not timed")
    clock.t += 7
    n = len(presses)
    press(v)
    clock.t += 2
    await v.async_open()
    ok(v.motion == DIR_UP and len(presses) == n, "W5 so a press after it opens, and an open command adds none")
    clock.t += 12.6
    fire_timers()

    v = await restarted((DIR_DOWN, False, "closed"), "unknown")
    press(v)
    clock.t += 2
    press(v)  # stopped low, not one reading yet
    clock.t += 12.6
    fire_timers()
    for tilt_state, stopped in (("off", True), ("on", False)):
        k = await rebooted(await rebooted(v, "unknown"), "unknown")
        tilt(k, tilt_state)
        ok(k.stopped_mid_travel == stopped and k.last_operation == DIR_UP and k.confirmed_open,
           f"W6 a stop before any reading outlives restarts (first reading {tilt_state})")

    # two stops closer together than the relay can cycle make one contact
    for answered_first in (True, False):
        v = settled("on")
        press(v)
        clock.t += 3
        await v.async_stop()
        if answered_first:
            press(v)
        clock.t += 0.2
        await v.async_stop()
        if not answered_first:
            press(v)
        clock.t += 2
        n = len(presses)
        await v.async_close()
        ok(len(presses) == n + 1, f"W7 a double tap on stop does not hold up the next close (relay answers {'before' if answered_first else 'after'} the second)")

    # Z) Home Assistant comes back while the door is still in the same run
    s = settled("on")
    press(s)
    clock.t += 2
    v = await rebooted(s, "on")
    ok(v.motion == DIR_DOWN, "Z1 the run goes on")
    ok(v.position_estimate is None, "Z1b where it is by now is not guessed")
    n = len(presses)
    await v.async_close()
    ok(len(presses) == n, "Z2 a close does not press a moving door")
    ok(round(timers[-1]["delay"], 1) == round(v.travel_time + 0.5 - 2, 1), "Z3 it ends when it would have")
    clock.t += 6
    tilt(v, "off")
    ok(v.position_estimate == v.trip_point and v.model_residual is None,
       "Z3b the sensor places it, and there was no estimate to grade")
    clock.t += 4.6
    fire_timers()
    ok(v.is_closed and v.door_position == "closed" and v.tuning.close_times == s.tuning.close_times,
       "Z4 settled closed, not timed")
    s = settled("off")
    press(s)
    clock.t += 1
    v = await rebooted(s, "off")
    clock.t += 1
    press(v)
    clock.t += 12.6
    fire_timers()
    ok(v.door_position == "mid" and v.confirmed_open, "Z5 stopped low after it: a confirmed mid, contact on")
    s = settled("on")
    press(s)
    clock.t += 60
    v = await rebooted(s, "off")
    ok(v.motion is None and v.is_closed and v.last_operation == DIR_DOWN, "Z6 back after the run: at rest, placed by the sensor")
    v = await rebooted(s, "on")
    ok(v.motion is None and v.last_operation == DIR_UP, "Z7 ... also when it is open again")
    clock.t -= 120  # the clock was set back while Home Assistant was down
    v = await rebooted(s, "on")
    ok(v.motion is None, "Z8 an end further ahead than one run is not believed")
    clock.t += 120

    s = settled("off")
    press(s)
    clock.t += 2
    press(s)  # stopped low
    clock.t += 12.6
    fire_timers()
    v = await rebooted(s, "on")  # opened the rest of the way meanwhile
    press(v)
    clock.t += 11
    tilt(v, "off")
    ok(v.tuning.close_times == [11.0], "V14 a door that moved on while down: its next close is timed")
    clock.t += 12.6
    fire_timers()

    # Y) commands before the first reading
    v = await restarted((DIR_DOWN, False, "closed"), "unavailable")
    before = len(presses)
    await v.async_open()
    await v.async_close()
    ok(len(presses) == before, "Y1 open and close need a reading")
    await v.async_stop()
    ok(len(presses) == before + 1, "Y2 stop does not")

    # AA) a stop is placed with the values it leaves in use
    S["binary_sensor.tilt"] = "on"
    t = tuned(14.5, [12.0] * 3 + [13.5] * 2, [4.3] * 5)
    t._tilt, t.last_operation, t.modeled_position = True, DIR_UP, 100.0
    trip = t.trip_point
    press(t)
    clock.t += 13.5
    tilt(t, "off")
    clock.t += 0.1
    press(t)
    clock.t += 15
    fire_timers()
    low, high = t.position_bounds
    ok(t.trip_point != trip and low <= t.position_estimate <= high,
       f"AA1 its close moved the trip point, and the estimate {t.position_estimate} is inside {low}..{high}")

    # X) settings: what is saved in the options is what the door uses
    def entry(options=None, unique_id="switch.btn", **data):
        return types.SimpleNamespace(
            entry_id=unique_id, unique_id=unique_id, options=options or {},
            data={"button_switch": unique_id, "tilt_sensor": "binary_sensor.tilt", **data})

    legacy = {"sensor_on_above_pct": 35.0, "sensor_off_below_pct": 60.0}
    ok(trip_point(entry(**legacy)) == 35.0, "X1 an old entry uses its opening flip point, as the form shows")
    ok(trip_point(entry({"sensor_trip_pct": 1.0}, **legacy)) == 1.0,
       "X2 a trip point saved in the options replaces it")
    ok(trip_point(entry(sensor_trip_pct=25.0)) == 25.0 and trip_point(entry()) == 40.0,
       "X3 a new entry uses its trip point, or the default")

    entries = [entry(unique_id="switch.a", travel_time=12, **legacy), entry(unique_id="switch.b")]
    updates = []

    class Entries:
        @staticmethod
        def async_entry_for_domain_unique_id(domain, unique_id):
            return next((e for e in entries if e.unique_id == unique_id), None)

        @staticmethod
        def async_update_entry(e, **changes):
            updates.append(changes)
            vars(e).update(changes)

    class Flow(GarageOptionsFlow):
        config_entry = entries[0]
        hass = types.SimpleNamespace(config_entries=Entries)

    form = await Flow().async_step_init()
    shown = {str(k): k.default() for k in form["data_schema"].schema if k.default is not vol.UNDEFINED}
    ok(shown["sensor_trip_pct"] == 35.0, "X4 the form shows the flip point that is set")
    ok(form["description_placeholders"] == {"openings": "–", "closes": "–"},
       "X4b ... and claims no timings while the door is not loaded")

    # one number per setting: the one in use
    def fields(form):
        return {str(k): k.default() for k in form["data_schema"].schema if k.default is not vol.UNDEFINED}

    async def save(**changes):
        """Open the form of a tuned door, change something and save it."""
        door = entries[0].runtime_data = tuned(12, [13.1, 13.2] * 3, [4.2, 4.3] * 3)
        flow = Flow()
        shown = fields(await flow.async_step_init())
        saved = (await flow.async_step_init({**shown, **changes}))["data"]
        del entries[0].runtime_data
        entries[0].options = {}
        updates.clear()
        return door, shown, (saved["travel_time"], saved["sensor_trip_pct"])

    door, shown_tuned, saved = await save()
    ok((shown_tuned["travel_time"], shown_tuned["sensor_trip_pct"]) == (14.4, 19.1) == (door.travel_time, door.trip_point),
       "X8 a tuned door shows the numbers it uses")
    ok(saved == (12, 35.0) and len(door.tuning.close_times) == 6,
       "X8b saving them unchanged changes nothing: same setting, same timings")
    door, _, saved = await save(self_tuning=False)
    ok(saved == (14.4, 19.1), "X9 switching self-tuning off keeps the numbers that were shown")
    again = dm.GarageDoor(hass, "e11", "Again", "switch.btn", "binary_sensor.tilt", *saved)
    again.restore(**door.memory())
    ok((again.travel_time, again.trip_point) == saved and again.tuning.close_times == [],
       "X9b ... and switching it on again does not count the same timings twice")
    door, _, saved = await save(sensor_trip_pct=30.0)
    ok(saved == (14.4, 30.0) and door.memory()["open_times"] == door.memory()["close_times"] == [],
       "X10 a changed number is the new setting, and timing starts over")
    for other in ({"tilt_sensor": "binary_sensor.new"}, {"button_switch": "switch.new"}):
        moved, _, kept = await save(**other)
        entries[0].unique_id = "switch.a"
        ok(kept == (14.4, 19.1) and moved.tuning.open_times == moved.tuning.close_times == [],
           f"X12 another {next(iter(other))}: the numbers shown stay, timing starts over")
    again = dm.GarageDoor(hass, "e11", "Again", "switch.btn", "binary_sensor.tilt", *saved)
    again.restore(**door.memory())
    ok((again.travel_time, again.trip_point) == saved, "X10b ... so the door uses what was saved")
    old = tuned(12, [13.1] * 5, [4.2] * 5).memory()
    for relay, sensor, travel, left in (("switch.btn", "binary_sensor.tilt", 12, 5), ("switch.new", "binary_sensor.tilt", 12, 0),
                                         ("switch.btn", "binary_sensor.new", 12, 0), ("switch.btn", "binary_sensor.tilt", 13, 0)):
        again = dm.GarageDoor(hass, "e11", "Again", relay, sensor, travel)
        again.restore(**json.loads(json.dumps(old)))
        ok(len(again.tuning.close_times) == left,
           f"X13 timings stay with the settings they were taken with ({relay}, {sensor}, {travel})")
    entries[0].runtime_data = tuned(12, [13.1] * 5, [4.2] * 3)
    counts = (await Flow().async_step_init())["description_placeholders"]
    del entries[0].runtime_data
    texts = json.loads((pathlib.Path(CC_PATH) / "garage/strings.json").read_text())
    helps = texts["options"]["step"]["init"]["data_description"]
    ok("3 of 5 openings and 5 of 5 closes" in " ".join(helps.values()).format(**counts),
       "X11 while self-tuning is not done, the form says how far it is")
    new = {**shown, "button_switch": "switch.b"}
    form = await Flow().async_step_init(new)
    ok(form["type"] == "form" and form["errors"] == {"base": "already_configured"} and not updates,
       "X5 another door's relay is refused")
    new["button_switch"] = "switch.c"
    done = await Flow().async_step_init(new)
    ok(done["type"] == "create_entry" and done["data"] == new
       and updates == [{"unique_id": "switch.c", "options": new}],
       "X6 a free relay is taken, and the old one is free again (one update, one reload)")
    ok((await Flow().async_step_init({**new, "travel_time": 13.0}))["type"] == "create_entry",
       "X7 saving with the same relay still works")

    print("ALL SCENARIOS PASS")


asyncio.run(main())

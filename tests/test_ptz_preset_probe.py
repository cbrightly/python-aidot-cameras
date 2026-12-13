"""The PTZ preset probe, against a simulated pan head.

``scripts/ptz_preset_probe.py`` moves a real camera, so what matters most is
that it always puts the head back where it started and never leaves a preset
slot set. These drive the whole sequence against a fake camera whose picture
is a function of its pan position, with and without working presets.
"""

import asyncio
import os
import sys
import time

import numpy as np

sys.path.insert(
    0,
    os.path.join(
        os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "scripts"
    ),
)

import ptz_preset_probe as ppp  # noqa: E402

from aidot_cameras.camera.live_still import LiveStill  # noqa: E402


def test_mad_and_thumb():
    a = np.zeros((72, 128), dtype=np.uint8)
    b = np.full((72, 128), 10, dtype=np.uint8)
    ta, tb = ppp.thumb_of(a), ppp.thumb_of(b)
    assert ta.shape == (36, 64)
    assert ppp.mad(ta, tb) == 10.0
    assert ppp.mad(ta, None) is None


def test_moved_and_returned():
    assert ppp.moved(20.0, 1.0) and not ppp.moved(3.0, 1.0) and not ppp.moved(None, 1)
    assert ppp.returned(2.0, 20.0, 1.0) is True
    assert ppp.returned(18.0, 20.0, 1.0) is False
    assert ppp.returned(2.0, 2.5, 1.0) is None  # the pan away did not move


class _Head:
    """A pan head: position in pan-time units, presets if ``presets``."""

    def __init__(self, presets=True, end_stop=None):
        self.pos = 0.0
        self.vel = 0.0
        self.presets = presets
        self.end_stop = end_stop
        self.slots = {}
        self.log = []

    def step(self, dt):
        self.pos += self.vel * dt
        if self.end_stop is not None and self.pos > self.end_stop:
            self.pos = self.end_stop


class _Shim:
    """A module with some names replaced; everything else is the real one."""

    def __init__(self, real, **over):
        self._real = real
        self.__dict__.update(over)

    def __getattr__(self, name):
        return getattr(self._real, name)


class _FakeDc:
    """A camera on simulated time: a wait moves the head by exactly that long.

    The head used to tick on a real 20 ms timer while the probe timed its pans
    by the wall clock. On a loaded runner the pan away and the pan back then
    got different numbers of ticks, and the head ended 0.2 from where it
    began: main's unit tier failed on it from the day it landed. The probe's
    clock and sleep are this object's now (see ``_run``), so the same pan time
    is the same travel in both directions whatever the machine is doing.
    """

    def __init__(self, head):
        self.head = head
        self.now = 1000.0
        self._live_still = LiveStill()
        self._stream_session = object()

    def monotonic(self):
        return self.now

    def _note_frame(self):
        self._live_still._latest = (("%.3f" % self.head.pos).encode(), self.now)

    async def sleep(self, delay, result=None):
        self.head.step(delay)
        self.now += delay
        self._note_frame()
        await asyncio.sleep(0)
        return result

    async def start_keepalive(self, rtsp_push_url, stream_idle_s):
        self._note_frame()

    async def async_stop_streaming(self):
        pass

    async def async_ptz_move(self, direction, speed=4, preset=0):
        h = self.head
        h.log.append((direction, preset))
        rate = 1.0 / float(os.environ[ppp.PAN_ENV])
        if direction == "right":
            h.vel = rate
        elif direction == "left":
            h.vel = -rate
        elif direction == "stop":
            h.vel = 0.0
        elif direction == "set_point" and h.presets:
            h.slots[preset] = h.pos
        elif direction == "clear_point" and h.presets:
            h.slots.pop(preset, None)
        elif direction == "goto" and preset in h.slots:
            h.pos = h.slots[preset]
        return True

    async def async_ptz_stop(self):
        return await self.async_ptz_move("stop", speed=0)


class _Sink:
    def url(self, name):
        return "rtsp://127.0.0.1:1/" + name


def _image_of(au):
    # The scene: a horizontal ramp, shifted with the pan position.
    pos = float(au.decode())
    x = np.arange(64) + pos * 20.0
    return np.tile((np.sin(x / 6.0) * 100 + 128), (36, 1))


def _run(monkeypatch, head, dc_cls=None):
    monkeypatch.setenv(ppp.PAN_ENV, "0.2")
    monkeypatch.setenv(ppp.SETTLE_ENV, "0.05")
    monkeypatch.setenv(ppp.GOTO_WAIT_ENV, "0.1")
    monkeypatch.setattr(ppp, "decode_keyframe", _image_of)
    monkeypatch.setattr(
        "aidot_cameras.camera.controls.control_session", lambda dc: dc._stream_session
    )
    monkeypatch.setattr(
        "aidot_cameras.camera.controls._session_is_live", lambda s: True
    )
    dc = (dc_cls or _FakeDc)(head)
    monkeypatch.setattr(ppp, "asyncio", _Shim(asyncio, sleep=dc.sleep))
    monkeypatch.setattr(ppp, "time", _Shim(time, monotonic=dc.monotonic))
    return dc, asyncio.run(ppp.probe_ptz_presets(dc, _Sink(), stream_name="t"))


def test_working_presets_are_found_and_the_head_ends_where_it_began(monkeypatch):
    head = _Head(presets=True)
    dc, res = _run(monkeypatch, head)
    assert res["verdict"] == "OK", res
    assert res["preset"]["goto_returned"] is True
    assert res["clear"]["goto_after_clear_returned"] is False
    assert res["slot_left_set"] is False and head.slots == {}
    assert abs(head.pos) < 0.15
    assert ("set_point", 8) in head.log and ("clear_point", 8) in head.log


def test_ignored_presets_are_reported_and_the_head_is_panned_back(monkeypatch):
    head = _Head(presets=False)
    dc, res = _run(monkeypatch, head)
    assert res["verdict"] == "OK", res
    assert res["preset"]["goto_returned"] is False
    assert "clear" not in res
    assert abs(head.pos) < 0.15
    assert ("clear_point", 8) in head.log  # sent in the cleanup anyway


def test_an_end_stop_flips_the_direction_and_still_restores(monkeypatch):
    head = _Head(presets=False, end_stop=0.0)
    dc, res = _run(monkeypatch, head)
    assert res.get("flipped") is True and res["direction"] == "left"
    assert abs(head.pos) < 0.15, (head.pos, res)


class _RefusesGoto(_FakeDc):
    async def async_ptz_move(self, direction, speed=4, preset=0):
        if direction == "goto":
            self.head.log.append((direction, preset))
            return False
        return await super().async_ptz_move(direction, speed, preset)


def test_a_refused_command_stops_and_restores(monkeypatch):
    head = _Head(presets=True)
    dc, res = _run(monkeypatch, head, _RefusesGoto)
    assert res["verdict"] == "ERROR" and "goto" in res["error"]
    assert res["slot_left_set"] is False and head.slots == {}
    assert abs(head.pos) < 0.15

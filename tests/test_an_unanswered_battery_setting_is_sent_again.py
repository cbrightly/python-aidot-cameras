"""A setting a battery camera did not answer is sent once more after a wake.

Seen once in 83 changes on an A001513: written half a second before a live view
closed, the setting was not kept. The wake that goes ahead of a write grants
30 s under the same mark as a live stream; the end of the stream clears it and
the camera sleeps, before the write has left. The camera answers every write it
gets with the write's seq, so silence says that it did not get this one.
"""

from __future__ import annotations

import asyncio
import json

import pytest

import aidot_cameras.camera.client as cc

RESP = "iot/v1/c/u/device/setDevAttrResp"
OK = {"connected": True, "error": None}


class _Broker:
    """Collects the publishes; answers the write whose number is ``answers_at``."""

    def __init__(self, answers_at=None, code=200, other=None):
        self.answers_at, self.code, self.other = answers_at, code, other
        self.wakes = 0
        self.writes = []
        self.on_write = None

    async def __call__(self, items, topics, timeout, *, until=None):
        await asyncio.sleep(0)
        write = [json.loads(p) for t, p in items if t.endswith("/setDevAttrReq")]
        if not write:
            self.wakes += 1
            return [], OK
        self.writes += write
        if self.on_write:
            await self.on_write(write[0])
        messages = []
        if self.other:
            messages.append((RESP, json.dumps(self.other)))
        if len(self.writes) == self.answers_at:
            reply = {"seq": write[0]["seq"], "ack": {"code": self.code}}
            messages.append((RESP, json.dumps(reply)))
            assert until is None or until(*messages[-1])
        return messages, OK


@pytest.fixture
def setup(make_camera_device_client, monkeypatch):
    slept = []

    async def _sleep(d, _real=asyncio.sleep):
        if d:
            slept.append(d)
        await _real(0)

    monkeypatch.setattr(cc.asyncio, "sleep", _sleep)

    def _make(broker, model="A001513"):
        cam = make_camera_device_client(model)
        cam.http_wakes = 0

        async def _http(retries=2):
            cam.http_wakes += 1
            return True

        cam._persistent_request = broker
        cam.async_wake_camera = _http
        cam.slept = slept
        return cam

    return _make


def test_silence_wakes_the_camera_and_sends_the_same_write_again(setup):
    broker = _Broker(answers_at=2)
    cam = setup(broker)
    assert asyncio.run(cam.async_set_device_attribute("nightVisionMode", 2)) is True
    assert len(broker.writes) == 2
    assert broker.writes[0] == broker.writes[1]  # same seq: either answer counts
    assert broker.wakes == 2
    assert cam.http_wakes == 1
    assert cam.slept == [cc.WAKE_SETTLE_S, cc.WAKE_SETTLE_S]


def test_the_second_wake_goes_out_inside_the_warm_window(setup):
    """The camera is known to be gone, however fresh the last wake is."""
    broker = _Broker(answers_at=2)
    cam = setup(broker)
    cam._last_wake_mono = cc.time.monotonic()
    asyncio.run(cam.async_set_device_attribute("nightVisionMode", 2))
    assert broker.wakes == 1
    assert len(broker.writes) == 2


def test_an_answered_write_is_sent_once(setup):
    broker = _Broker(answers_at=1)
    cam = setup(broker)
    assert asyncio.run(cam.async_set_device_attribute("nightVisionMode", 2)) is True
    assert len(broker.writes) == 1
    assert broker.wakes == 1
    assert cam.http_wakes == 0


def test_a_refusal_is_an_answer(setup):
    broker = _Broker(answers_at=1, code=-1)
    cam = setup(broker)
    assert asyncio.run(cam.async_set_device_attribute("nightVisionMode", 2)) is False
    assert len(broker.writes) == 1


def test_a_refusal_of_the_second_is_one_too(setup):
    broker = _Broker(answers_at=2, code=-1)
    cam = setup(broker)
    assert asyncio.run(cam.async_set_device_attribute("nightVisionMode", 2)) is False


def test_another_writes_answer_is_not_ours(setup):
    broker = _Broker(answers_at=2, other={"seq": "ap0", "ack": {"code": 200}})
    cam = setup(broker)
    assert asyncio.run(cam.async_set_device_attribute("nightVisionMode", 2)) is True
    assert len(broker.writes) == 2


def test_no_answer_at_all_is_reported_as_before_and_ends(setup):
    broker = _Broker()
    cam = setup(broker)
    assert asyncio.run(cam.async_set_device_attribute("nightVisionMode", 2)) is True
    assert len(broker.writes) == 2


def test_a_mains_camera_is_not_asked_twice(setup):
    broker = _Broker()
    cam = setup(broker, "A001064")
    assert asyncio.run(cam.async_set_device_attribute("nightVisionMode", 2)) is True
    assert len(broker.writes) == 1
    assert broker.wakes == cam.http_wakes == 0


def test_a_value_written_over_meanwhile_is_not_sent_again(setup):
    """The older value going out last would undo the newer one."""
    broker = _Broker()
    cam = setup(broker)

    async def _newer(write):
        if write["payload"]["attr"] == {"nightVisionMode": 1}:
            broker.on_write = None
            broker.answers_at = 2
            await cam.async_set_device_attribute("nightVisionMode", 2)

    broker.on_write = _newer
    noted = []
    cam._note_attribute_written = lambda a, v: noted.append(v)
    asyncio.run(cam.async_set_device_attribute("nightVisionMode", 1))
    assert [w["payload"]["attr"]["nightVisionMode"] for w in broker.writes] == [1, 2]
    assert noted == [2]


def test_an_action_is_never_sent_twice(setup):
    """An action is not a value: a second one could sound or run again."""
    broker = _Broker()
    cam = setup(broker)
    sent = []

    async def _request(items, topics, timeout, *, until=None):
        sent.extend(t for t, _ in items if t.endswith("/devActionReq"))
        return [], OK

    cam._persistent_request = _request
    assert asyncio.run(cam.async_trigger_device_action("someAction", [])) is True
    assert len(sent) == 1


def test_a_write_that_never_left_is_not_sent_again(setup):
    cam = setup(_Broker())
    asked = []

    async def _down(items, topics, timeout, *, until=None):
        asked.append(items)
        return [], {"error": "persistent mqtt closed"}

    cam._persistent_request = _down
    assert asyncio.run(cam.async_set_device_attribute("nightVisionMode", 2)) is False
    assert len(asked) == 2  # the wake and the write


def test_the_light_is_not_switched_a_second_time(setup):
    """It would come on half a minute late, and each step would wait for that."""
    broker = _Broker()
    cam = setup(broker)
    assert asyncio.run(cam.async_set_floodlight(True, brightness=50)) is True
    sent = [next(iter(w["payload"]["attr"])) for w in broker.writes]
    assert sent == ["LightOnOff", "Dimming"]


def test_switching_the_light_off_is_sent_again(setup):
    """Off half a minute late surprises nobody; a light left on does."""
    broker = _Broker()
    cam = setup(broker)
    asyncio.run(cam.async_set_floodlight(False))
    assert [w["payload"]["attr"] for w in broker.writes] == [{"LightOnOff": 0}] * 2


@pytest.mark.parametrize("model", ["A000088", "A001064", "A001513"])
def test_only_the_answer_to_this_write_ends_the_wait(setup, model):
    """The wait was 8 s with the answer in hand, and the light that a new
    brightness lights stayed on as long."""
    seen = []

    async def _request(items, topics, timeout, *, until=None):
        write = [json.loads(p) for t, p in items if t.endswith("/setDevAttrReq")]
        if write:
            seen.append((until, write[0]["seq"]))
        return [], OK

    cam = setup(_request, model)
    asyncio.run(cam.async_set_device_attribute("Dimming", 50))
    ((until, seq),) = seen

    def reply(seq, code=200):
        return json.dumps({"seq": seq, "ack": {"code": code}})

    assert until(RESP, reply(seq))
    assert until(RESP, reply(seq, -1))
    assert not until(RESP, reply("ap0"))
    assert not until(RESP, json.dumps({"ack": {"code": 200}}))
    assert not until("iot/v1/cb/x/IPC/lowPowerActiveStateResp", reply(seq))
    assert not until(RESP, "not json")

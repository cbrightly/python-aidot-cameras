"""The camera's own reports of its settings (setDevAttrNotif), read as they come."""

from __future__ import annotations

import asyncio
import json

import pytest


class _Pm:
    def __init__(self) -> None:
        self.handlers: list = []
        self.topics: list = []

    def add_handler(self, cb):
        self.handlers.append(cb)
        return cb

    def remove_handler(self, cb):
        self.handlers.remove(cb)

    async def subscribe(self, topics):
        self.topics += topics

    def deliver(self, dev, attr, *, method="setDevAttrNotif", src=None, topic=None):
        # As the firmware writes it: "method" need not come first, and after a
        # connect the attributes are the whole set.
        body = {
            "payload": {"attr": attr},
            "srcAddr": src or f"2.{dev}",
            "method": method,
        }
        for h in list(self.handlers):
            h(topic or f"iot/v1/cb/{dev}/device/{method}", json.dumps(body))


@pytest.fixture
def cam(make_camera_device_client):
    camera = make_camera_device_client("A001064")
    camera.pm = _Pm()

    async def _pm():
        return camera.pm

    camera._get_persistent_mqtt = _pm
    return camera


def _watched(cam, *deliveries):
    """The states the callback saw, one for each time it was called."""
    seen = []

    async def go():
        assert await cam.async_watch_attributes(
            lambda: seen.append((cam.status.siren, cam.status.motion_detection))
        )
        for deliver in deliveries:
            deliver()
            await asyncio.sleep(0.01)

    asyncio.run(go())
    return seen


def test_a_change_made_elsewhere_is_in_the_status_when_the_callback_runs(cam):
    dev = cam.device_id
    filler = {f"other{i}": "x" * 50 for i in range(40)}
    seen = _watched(
        cam, lambda: cam.pm.deliver(dev, {**filler, "MotionDetection_Enable": 0})
    )
    assert cam.pm.topics == [f"iot/v1/cb/{dev}/#"]
    assert seen == [(False, False)]


def test_the_siren_stops_when_the_camera_says_so(cam):
    dev = cam.device_id
    seen = _watched(
        cam,
        lambda: cam.pm.deliver(dev, {"sirenRing": 1, "alarmType": 2}),
        lambda: cam.pm.deliver(dev, {"LedOnOff": 1}),
        lambda: cam.pm.deliver(dev, {"sirenRing": "0"}),
    )
    assert [siren for siren, _ in seen] == [True, True, False]


def test_the_clouds_copy_of_the_siren_is_not_believed(cam):
    cam.status.update_from_camera_attributes({"sirenRing": 1})
    assert cam.status.siren is False


def test_nothing_else_calls_back(cam):
    dev = cam.device_id
    pm = cam.pm
    assert not _watched(
        cam,
        lambda: pm.deliver("another", {"sirenRing": 1}),
        lambda: pm.deliver(dev, {"sirenRing": 1}, src="2.another"),
        lambda: pm.deliver(dev, {"sirenRing": 1}, method="getDevAttrResp"),
        lambda: pm.deliver(dev, {"sirenRing": 1}, topic="iot/v1/c/u1/device/x"),
        lambda: pm.deliver(dev, {}),
        lambda: pm.deliver(dev, "sirenRing"),
        lambda: [h(f"iot/v1/cb/{dev}/x", "setDevAttrNotif{") for h in pm.handlers],
    )
    assert cam.status.siren is False


def test_the_watch_is_replaced_and_stopped(cam):
    async def go():
        await cam.async_watch_attributes(lambda: None)
        await cam.async_watch_attributes(lambda: None)
        assert len(cam.pm.handlers) == 1
        await cam.async_stop_watching_attributes()
        assert cam.pm.handlers == []
        await cam.async_stop_watching_attributes()

    asyncio.run(go())


def test_without_a_connection_there_is_no_watch(cam):
    async def _none():
        return None

    cam._get_persistent_mqtt = _none
    assert asyncio.run(cam.async_watch_attributes(lambda: None)) is False


@pytest.mark.parametrize("sent", [True, False])
def test_the_siren_is_on_only_when_the_command_went_out(cam, sent):
    async def _action(name, params):
        assert (name, params) == ("playSound", [1, 1, 30])
        return sent

    cam.async_trigger_device_action = _action
    assert asyncio.run(cam.async_set_siren(True)) is sent
    assert cam.status.siren is sent


def test_the_cameras_word_on_its_power_ends_the_grace_of_our_write(cam):
    """Switched on here, then off in the app: the camera says so at once, and
    our own write must not outrank that for the rest of its minute."""
    import time

    from aidot_cameras.camera.models import _camera_powered_off
    from aidot_cameras.camera.stream_health import _tracker_of

    cam._power_write = (time.monotonic(), True)
    told = []
    _tracker_of(cam)._listeners.append(lambda: told.append(_camera_powered_off(cam)))
    _watched(cam, lambda: cam.pm.deliver(cam.device_id, {"TurnOnOff": 0}))
    assert told == [True]

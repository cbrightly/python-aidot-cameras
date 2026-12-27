"""Settings and commands in the form the cameras' firmware acts on."""

from __future__ import annotations

import asyncio
import json
from types import SimpleNamespace

import pytest

from aidot_cameras.camera import controls
from aidot_cameras.camera.client import CameraMixin
from aidot_cameras.camera.constants import IOTYPE_USER_IPCAM_PTZ_COMMAND


@pytest.fixture
def camera(make_camera_device_client):
    """A client of one model that records what it writes."""

    def _make(model="A001064"):
        cam = make_camera_device_client(model)
        cam.writes = []

        async def _set(name, value, **kw):
            cam.writes.append((name, value))
            cam.status.update_from_camera_attributes({name: value})
            return True

        async def _action(name, params, **kw):
            cam.writes.append((name, params))
            return True

        cam.async_set_device_attribute = _set
        cam.async_trigger_device_action = _action
        return cam

    return _make


# --- the speaker's five steps --------------------------------------------- #


@pytest.mark.parametrize(
    "asked, step, reads",
    [(0, 0, 0), (12, 0, 0), (13, 1, 25), (50, 2, 50), (60, 2, 50), (100, 4, 100)]
    + [(-5, 0, 0), (250, 4, 100)],
)
def test_volume_goes_to_the_nearest_step_and_reads_back_as_it(
    camera, asked, step, reads
):
    cam = camera()
    asyncio.run(cam.async_set_speaker_volume(asked))
    assert cam.writes == [("SoundLevel", step)]
    assert cam.status.speaker_volume == reads


@pytest.mark.parametrize("model, plays", [("A001064", 50), ("A001513", 100)])
def test_a_number_an_older_version_stored_reads_as_what_it_plays(camera, model, plays):
    cam = camera(model)
    cam.status.update_from_camera_attributes({"SoundLevel": 52})
    assert cam.status.speaker_volume == plays


# --- the picture and the light --------------------------------------------- #


def test_the_picture_is_flipped_by_180_degrees(camera):
    cam = camera()
    asyncio.run(cam.async_set_picture_flipped(True))
    assert cam.status.picture_flipped is True
    asyncio.run(cam.async_set_picture_flipped(False))
    assert cam.status.picture_flipped is False
    assert cam.writes == [("VideoAngle", 180), ("VideoAngle", 0)]


def test_the_automatic_light_has_three_durations(camera):
    cam = camera()
    asyncio.run(cam.async_set_auto_light_duration(90))
    assert cam.writes == [("autoLightTimer", 2)]
    assert cam.status.auto_light_duration == 90
    with pytest.raises(ValueError):
        asyncio.run(cam.async_set_auto_light_duration(45))


def test_only_the_ptz_has_a_colour_night_mode(camera):
    cam = camera("A001064")
    asyncio.run(cam.async_set_night_vision("color"))
    assert cam.writes == [("nightVisionMode", 3)]
    assert cam.status.night_vision_mode == "color"
    for model in ("A000088", "A001513"):
        cam = camera(model)
        with pytest.raises(ValueError):
            asyncio.run(cam.async_set_night_vision("color"))
        assert cam.writes == []


@pytest.mark.parametrize(
    "asked, sent", [(None, 30), (1, 30), (31, 60), (600, 600), (9999, 600)]
)
def test_the_siren_sounds_for_whole_half_minutes(camera, asked, sent):
    cam = camera()
    extra = {} if asked is None else {"duration": asked}
    asyncio.run(cam.async_set_siren(True, **extra))
    assert cam.writes == [("playSound", [1, 1, sent])]


# --- holding the pan button ------------------------------------------------- #


def _held(cam, monkeypatch, *, fail_after=None, sends=True):
    codes = []

    def _cmd(command, payload):
        assert command == IOTYPE_USER_IPCAM_PTZ_COMMAND and len(payload) == 8
        codes.append(payload[0])
        return sends

    cam._control_session = lambda: SimpleNamespace(_avio_cmd=_cmd)

    async def _sleep(_seconds):
        if fail_after is not None and len(codes) > fail_after:
            raise asyncio.CancelledError

    monkeypatch.setattr(controls, "asyncio", SimpleNamespace(sleep=_sleep))
    return codes


def test_a_hold_is_a_start_the_direction_repeated_and_a_stop(camera, monkeypatch):
    cam = camera()
    codes = _held(cam, monkeypatch)
    assert asyncio.run(cam.async_ptz_hold("right", 1.0)) is True
    assert codes == [0x14] + [6] * 5 + [0]


def test_a_cancelled_hold_still_stops(camera, monkeypatch):
    cam = camera()
    codes = _held(cam, monkeypatch, fail_after=2)
    with pytest.raises(asyncio.CancelledError):
        asyncio.run(cam.async_ptz_hold("left", 30))
    assert codes == [0x14, 3, 3, 0]


@pytest.mark.parametrize("command", ["stop", "right", "hold"])
def test_another_command_ends_a_hold(camera, monkeypatch, command):
    """A stop that the hold's next repeat undid left the camera turning."""
    cam = camera()
    codes = _held(cam, monkeypatch)
    waits = []

    async def _sleep(_seconds):
        waits.append(1)
        if len(waits) == 3:
            if command == "hold":
                await cam.async_ptz_hold("right", 0.4)
            elif command == "stop":
                await cam.async_ptz_stop()
            else:
                await cam.async_ptz_move(command)

    monkeypatch.setattr(controls, "asyncio", SimpleNamespace(sleep=_sleep))
    assert asyncio.run(cam.async_ptz_hold("left", 10)) is True
    after = {"stop": [0], "right": [6], "hold": [0x14, 6, 6, 0]}[command]
    assert codes == [0x14, 3, 3, 3, *after]


def test_a_hold_is_bounded_and_refuses_what_the_camera_ignores(camera, monkeypatch):
    cam = camera()
    codes = _held(cam, monkeypatch)
    asyncio.run(cam.async_ptz_hold("left", 1e6))
    assert codes.count(3) == 150
    with pytest.raises(ValueError):
        asyncio.run(cam.async_ptz_hold("up", 1))


def test_a_hold_without_a_way_to_the_camera_is_false(camera, monkeypatch):
    cam = camera()
    codes = _held(cam, monkeypatch, sends=False)
    assert asyncio.run(cam.async_ptz_hold("left", 1)) is False
    assert codes == [0x14]
    cam._control_session = lambda: None
    assert asyncio.run(cam.async_ptz_hold("left", 1)) is False


# --- a refusal is one --------------------------------------------------------- #


@pytest.mark.parametrize("code, ok", [(200, True), (-1, False), (400, False)])
def test_a_command_the_camera_refuses_is_not_reported_as_done(code, ok):
    reply = json.dumps({"seq": "s1", "ack": {"code": code, "desc": "x"}})

    async def _request(items, topics, timeout):
        return [("iot/v1/c/u/device/setDevAttrResp", reply)], {"connected": True}

    cam = SimpleNamespace(
        user_id="u",
        device_id="d",
        is_battery_camera=False,
        _persistent_request=_request,
    )
    sent = CameraMixin._mqtt_device_cmd(cam, "topic", "{}", seq="s1")
    assert asyncio.run(sent) is ok


@pytest.mark.parametrize(
    "reply, ok",
    [
        ({"method": "setDevAttrResp", "ack": {"code": 200}}, True),
        ({"method": "setDevAttrResp"}, True),
        ({"method": "setDevAttrResp", "ack": {"code": -1}}, False),
        ({"method": "pong"}, False),
    ],
)
def test_a_refusal_over_the_lan_is_one_too(reply, ok):
    from aidot_cameras.camera.lan_control import CameraLanClient

    async def _session(_build):
        return [reply]

    lan = SimpleNamespace(_session=_session)
    done = CameraLanClient.async_set_attributes(lan, {"LedOnOff": 1})
    assert asyncio.run(done) is ok

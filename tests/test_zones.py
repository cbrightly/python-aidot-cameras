"""Privacy and detection zones: what is sent, and what an answer means."""

from __future__ import annotations

import asyncio
import json

import pytest

from aidot_cameras.camera.zones import MAX_ZONES, Zone
from aidot_cameras.camera.zones import positions_from_zones, zones_from_positions

DOOR = Zone(0.1, 0.2, 0.4, 0.6)
DOOR_SENT = {
    "id": 1,
    "point1": ["0.10", "0.20"],
    "point2": ["0.40", "0.20"],
    "point3": ["0.40", "0.60"],
    "point4": ["0.10", "0.60"],
}


@pytest.fixture
def camera(make_camera_device_client):
    def _make(answer, model="A001064"):
        cam = make_camera_device_client(model)
        cam.sent = []

        async def _query(action, params=None, **kw):
            cam.sent.append((action, None))
            return answer

        async def _action(action, params, **kw):
            cam.sent.append((action, params["roi"][0]))
            return True

        async def _awake(**kw):
            """Not what is tested here."""

        cam.async_query_device_action = _query
        cam.async_trigger_device_action = _action
        cam._wake_to_answer = _awake
        return cam

    return _make


def test_a_zone_is_sent_as_the_app_sends_it_and_reads_back_the_same():
    assert positions_from_zones([DOOR]) == [DOOR_SENT]
    assert zones_from_positions([DOOR_SENT]) == [DOOR]


@pytest.mark.parametrize(
    "corners",
    [(0.5, 0, 0.5, 1), (0.6, 0, 0.5, 1), (-0.1, 0, 1, 1), (0, 0, 1.1, 1)]
    + [(0, 0, float("nan"), 1), ("0", 0, 1, 1), (0.501, 0, 0.504, 1)],
)
def test_a_zone_that_is_no_part_of_the_picture_is_refused(corners):
    with pytest.raises(ValueError):
        Zone(*corners)


@pytest.mark.parametrize(
    "position",
    [None, "x", {}, {"point1": ["0", "0"]}, {"point1": ["a", "0"], "point3": [1, 1]}]
    + [{f"point{n}": ["0.00", "0.00"] for n in range(1, 5)}],
)
def test_an_unused_or_broken_place_is_no_zone(position):
    assert zones_from_positions([position, DOOR_SENT]) == [DOOR]


@pytest.mark.parametrize("answer", [None, [], {}, {"roi": None}, {"roi": []}])
def test_no_answer_is_unknown_and_not_no_zones(camera, answer):
    cam = camera(answer)
    assert asyncio.run(cam.async_get_privacy_zones()) is None
    assert asyncio.run(cam.async_get_detection_zones()) is None


GET, SET = "getRoiPrivacy", "setRoiPrivacy"


def test_reading_the_privacy_zones_puts_the_cover_back_at_once(camera):
    """The question itself takes the cover off, on every model."""
    cam = camera({"roi": [{"position": [DOOR_SENT]}]})
    assert asyncio.run(cam.async_get_privacy_zones()) == [DOOR]
    assert cam.sent == [(GET, None), (SET, {"position": [DOOR_SENT]})]


def test_a_picture_without_zones_has_no_cover_to_put_back(camera):
    cam = camera({"roi": [{}]})  # what all three models answer then
    assert asyncio.run(cam.async_get_privacy_zones()) == []
    assert cam.sent == [(GET, None)]


def test_a_question_that_was_heard_and_not_answered_leaves_the_cover_on(camera):
    cam = camera(None)
    asyncio.run(cam.async_set_privacy_zones([DOOR]))
    cam.sent.clear()
    assert asyncio.run(cam.async_get_privacy_zones()) is None
    assert cam.sent == [(GET, None), (SET, {"position": [DOOR_SENT]})]


def test_a_cover_that_may_be_off_is_said_in_the_log(camera, caplog):
    cam = camera({"roi": [{"position": [DOOR_SENT]}]})

    async def _refused(action, params, **kw):
        return False

    cam.async_trigger_device_action = _refused
    asyncio.run(cam.async_get_privacy_zones())
    assert "may not cover the picture" in caplog.text


@pytest.mark.parametrize("answer", [None, {"roi": [{}]}])
def test_setting_privacy_zones_takes_the_old_cover_off_first(camera, answer):
    """The A001064 does not draw a new cover over an old one."""
    cam = camera(answer)
    asyncio.run(cam.async_set_privacy_zones([DOOR]))
    asyncio.run(cam.async_set_privacy_zones([]))
    assert cam.sent == [
        (GET, None),
        (SET, {"position": [DOOR_SENT]}),
        (GET, None),
        (SET, {"position": []}),
    ]


def test_more_zones_than_a_camera_keeps_are_refused_before_anything_is_sent(camera):
    """They overrun a buffer in the camera, which keeps them over a restart."""
    cam = camera({"roi": [{"humanDetect": 1}]})
    many = [DOOR] * (MAX_ZONES + 1)
    with pytest.raises(ValueError):
        asyncio.run(cam.async_set_privacy_zones(many))
    with pytest.raises(ValueError):
        asyncio.run(cam.async_set_detection_zones(many))
    assert cam.sent == []


@pytest.mark.parametrize("switch", [0, 1])
def test_detection_zones_leave_the_detection_types_as_they_are(camera, switch):
    kept = {"humanDetect": 1, "petDetect": 0}
    cam = camera({"roi": [{**kept, "publicZone": switch}]})
    asyncio.run(cam.async_set_detection_zones([DOOR]))
    asyncio.run(cam.async_set_detection_zones([]))
    assert [params for _, params in cam.sent if params] == [
        {**kept, "publicZone": 1, "position": [DOOR_SENT]},
        {**kept, "publicZone": switch, "position": []},
    ]


@pytest.mark.parametrize(
    "model, switch, used",
    [("A001064", 0, True), ("A001513", 0, True), ("A000088", 0, False)]
    + [("A000088", 1, True)],
)
def test_only_the_zones_a_camera_uses_are_its_detection_zones(
    camera, model, switch, used
):
    cam = camera({"roi": [{"publicZone": switch, "position": [DOOR_SENT]}]}, model)
    zones = asyncio.run(cam.async_get_detection_zones())
    assert zones == ([DOOR] if used else [])


def test_a_camera_that_does_not_answer_keeps_its_detection_settings(camera):
    cam = camera(None)
    assert asyncio.run(cam.async_set_detection_zones([DOOR])) is False
    assert [params for _, params in cam.sent if params] == []


def test_a_detection_type_is_changed_with_the_zones_in_a_safe_form(camera):
    """A corner that is a number, sent back as one, is read as an address."""
    numbers = {f"point{n}": [float(v) for v in DOOR_SENT[f"point{n}"]] for n in "1234"}
    cam = camera({"roi": [{"humanDetect": 0, "position": [numbers]}]})
    asyncio.run(cam.async_set_detection_type("humanDetect", True))
    assert cam.sent[-1] == (
        "setRoiHuman",
        {"humanDetect": 1, "position": [DOOR_SENT]},
    )


def test_the_answer_ends_the_wait_and_only_this_cameras_does(
    make_camera_device_client,
):
    """While the camera waits for its zones the picture is uncovered."""
    cam = make_camera_device_client("A001064")

    def _message(device, action=GET, out=None):
        body = {"devId": device, "action": action, "out": out}
        return "iot/v1/c/u/device/devActionResp", json.dumps({"payload": body})

    zones = {"roi": [{"position": [DOOR_SENT]}]}
    heard = [
        ("iot/v1/c/u/x", "{"),
        _message("other", out=zones),
        _message(cam.device_id, "getRoiHuman", zones),
        _message(cam.device_id),
        _message(cam.device_id, out=zones),
        _message(cam.device_id, out={"roi": []}),
    ]
    taken = []

    async def _request(items, topics, timeout, *, until=None):
        for message in heard:
            taken.append(message)
            if until(*message):
                break
        return taken, {}

    cam._persistent_request = _request
    out = asyncio.run(cam.async_query_device_action(GET, first_answer=True))
    assert out == zones
    assert len(taken) == 5

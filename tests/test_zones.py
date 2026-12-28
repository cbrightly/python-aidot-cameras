"""Privacy and detection zones: what is sent, and what an answer means."""

from __future__ import annotations

import asyncio

import pytest

from aidot_cameras.camera.zones import MAX_ZONES, DetectionZones, Zone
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
    def _make(answer):
        cam = make_camera_device_client("A001064")
        cam.sent = []

        async def _query(action, params=None, **kw):
            return answer

        async def _action(action, params, **kw):
            cam.sent.append((action, params))
            return True

        cam.async_query_device_action = _query
        cam.async_trigger_device_action = _action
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


def test_privacy_zones_read_and_write(camera):
    cam = camera({"roi": [{"position": [DOOR_SENT]}]})
    assert asyncio.run(cam.async_get_privacy_zones()) == [DOOR]
    asyncio.run(cam.async_set_privacy_zones([DOOR]))
    asyncio.run(cam.async_set_privacy_zones([]))
    assert cam.sent == [
        ("setRoiPrivacy", {"roi": [{"position": [DOOR_SENT]}]}),
        ("setRoiPrivacy", {"roi": [{"position": []}]}),
    ]


def test_more_zones_than_a_camera_keeps_are_refused_before_anything_is_sent(camera):
    cam = camera({"roi": [{"humanDetect": 1}]})
    many = [DOOR] * (MAX_ZONES + 1)
    with pytest.raises(ValueError):
        asyncio.run(cam.async_set_privacy_zones(many))
    with pytest.raises(ValueError):
        asyncio.run(cam.async_set_detection_zones(many))
    assert cam.sent == []


def test_detection_zones_leave_the_detection_types_as_they_are(camera):
    kept = {"humanDetect": 1, "petDetect": 0, "chan": 0}
    cam = camera({"roi": [{**kept, "publicZone": 0, "position": [DOOR_SENT]}]})
    assert asyncio.run(cam.async_get_detection_zones()) == DetectionZones(
        active=False, zones=(DOOR,)
    )
    asyncio.run(cam.async_set_detection_zones([DOOR]))
    asyncio.run(cam.async_set_detection_zones([DOOR], active=False))
    asyncio.run(cam.async_set_detection_zones([]))
    assert [params["roi"][0] for _, params in cam.sent] == [
        {**kept, "publicZone": 1, "position": [DOOR_SENT]},
        {**kept, "publicZone": 0, "position": [DOOR_SENT]},
        {**kept, "publicZone": 0, "position": []},
    ]


def test_a_camera_that_does_not_answer_keeps_its_detection_settings(camera):
    cam = camera(None)
    assert asyncio.run(cam.async_set_detection_zones([DOOR])) is False
    assert cam.sent == []

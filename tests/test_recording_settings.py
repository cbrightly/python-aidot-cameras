"""Record now, the battery modes, and what goes on the card."""

from __future__ import annotations

import asyncio

import pytest


@pytest.fixture
def camera(make_camera_device_client):
    def _make(model):
        cam = make_camera_device_client(model)
        cam.sent = []

        async def _set(name, value, **kw):
            cam.sent.append((name, value))
            return True

        cam.async_set_device_attribute = _set
        cam.async_trigger_device_action = _set
        return cam

    return _make


@pytest.mark.parametrize(
    "model, does", [("A001064", True), ("A000088", False), ("A001513", False)]
)
def test_record_now_is_only_asked_of_a_camera_that_does_it(camera, model, does):
    """The A001513 would confirm it and record nothing; the A000088 goes on
    reporting an event every minute until it is restarted."""
    cam = camera(model)
    assert cam.can_record_now is does
    assert asyncio.run(cam.async_record_now()) is does
    assert cam.sent == ([("startEventRecord", [])] if does else [])


def test_a_camera_that_is_switched_off_records_nothing(camera):
    """It would confirm the request all the same."""
    cam = camera("A001064")
    cam.status.update_from_camera_attributes({"TurnOnOff": 0})
    assert asyncio.run(cam.async_record_now()) is False
    assert cam.sent == []


@pytest.mark.parametrize(
    "sent, reads", [("1", "custom"), ("2", "saver"), (3, "standard"), (7, "7")]
)
def test_the_battery_mode_reads_by_what_it_does(camera, sent, reads):
    cam = camera("A001513")
    cam.status.update_from_camera_attributes({"batteryMode": sent})
    assert cam.status.battery_mode == reads


def test_the_mode_that_stops_motion_detection_cannot_be_set(camera):
    cam = camera("A001513")
    asyncio.run(cam.async_set_battery_mode("standard"))
    assert cam.sent == [("batteryMode", 3)]
    for bad in ("0", "off", ""):
        with pytest.raises(ValueError):
            asyncio.run(cam.async_set_battery_mode(bad))


def test_clip_length_and_pause_stay_inside_limits_the_camera_does_not_check(camera):
    cam = camera("A001513")
    asyncio.run(cam.async_set_clip_length(30))
    asyncio.run(cam.async_set_clip_pause(0))
    assert cam.sent == [("videoRecordDuration", 30), ("videoRecordInterval", 0)]
    for setter, bad in (
        (cam.async_set_clip_length, 9),
        (cam.async_set_clip_length, 61),
        (cam.async_set_clip_pause, -1),
        (cam.async_set_clip_pause, 301),
    ):
        with pytest.raises(ValueError):
            asyncio.run(setter(bad))
    assert len(cam.sent) == 2


def test_what_goes_on_the_card(camera):
    cam = camera("A001064")
    cam.status.update_from_camera_attributes(
        {"SdcardRecord_Type": "0", "videoRecordDuration": "60"}
    )
    assert cam.status.card_recording == "continuous"
    assert cam.status.clip_length == 60
    asyncio.run(cam.async_set_card_recording("events"))
    asyncio.run(cam.async_set_card_recording("continuous"))
    assert cam.sent == [("SdcardRecord_Type", 1), ("SdcardRecord_Type", 0)]
    with pytest.raises(ValueError):
        asyncio.run(cam.async_set_card_recording("both"))


def test_a_battery_camera_is_not_set_to_record_all_day(camera):
    cam = camera("A001513")
    with pytest.raises(ValueError):
        asyncio.run(cam.async_set_card_recording("continuous"))
    asyncio.run(cam.async_set_card_recording("events"))
    assert cam.sent == [("SdcardRecord_Type", 1)]

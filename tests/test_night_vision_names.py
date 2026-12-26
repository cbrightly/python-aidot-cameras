"""nightVisionMode: 1 is the day picture and 2 the night one, on every model."""

import asyncio

import pytest

from aidot_cameras.camera.models import CameraStatusData


@pytest.mark.parametrize("mode, sent", [("auto", 0), ("on", 2), ("off", 1), ("ON", 2)])
def test_the_name_and_the_number_agree_both_ways(make_camera_device_client, mode, sent):
    cam = make_camera_device_client("A001064")
    writes = []

    async def _set(name, value, **kw):
        writes.append((name, value))
        return True

    cam.async_set_device_attribute = _set
    assert asyncio.run(cam.async_set_night_vision(mode)) is True
    assert writes == [("nightVisionMode", sent)]
    status = CameraStatusData()
    status.update({"nightVisionMode": str(sent)})
    assert status.night_vision_mode == mode.lower()


def test_a_mode_without_a_name_is_shown_as_its_number():
    status = CameraStatusData()
    status.update({"nightVisionMode": 7})
    assert status.night_vision_mode == "7"


def test_an_unknown_name_is_refused(make_camera_device_client):
    cam = make_camera_device_client("A001064")
    with pytest.raises(ValueError):
        asyncio.run(cam.async_set_night_vision("dusk"))

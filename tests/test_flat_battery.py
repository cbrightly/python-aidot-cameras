"""A battery camera that only charging wakes is not woken over and over."""

from __future__ import annotations

import pytest

from aidot_cameras.camera.models import _cloud_says_unavailable


@pytest.mark.parametrize(
    "reported, futile",
    [
        ({}, False),
        ({"lowPowerStatus": "0", "Battery_remaining": 4}, False),
        ({"lowPowerStatus": "1", "Battery_remaining": 0}, True),
        ({"lowPowerStatus": 1, "charging": "0"}, True),
        # On the charger: the camera takes the report back only once it is awake.
        ({"lowPowerStatus": 1, "charging": "1"}, False),
    ],
)
def test_opening_a_stream_is_futile_on_a_flat_battery(
    make_camera_device_client, reported, futile
):
    cam = make_camera_device_client("A001513")
    cam.status.update_from_camera_attributes(reported)
    assert _cloud_says_unavailable(cam) is futile


def test_a_partial_update_leaves_the_battery_report_as_it_was(
    make_camera_device_client,
):
    cam = make_camera_device_client("A001513")
    cam.status.update_from_camera_attributes({"lowPowerStatus": 1, "batteryMode": "2"})
    cam.status.update_from_camera_attributes({"MotionDetection_Enable": 1})
    assert cam.status.battery_flat is True
    assert cam.status.battery_mode == "saver"

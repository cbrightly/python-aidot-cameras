"""The camera's "light up when someone appears" settings.

The vendor app calls the master toggle "When Someone Appears" and it is the
`autoLightEnable` attribute this library already exposes. The three settings
that sit UNDER it in the app were missing:

  lightBehavior   enum   Constant=0, Flash=1        (default 0)
  LingerDuration  enum   20 / 30 / 40 / 50 seconds  (default 30)
  Dimming         int    10..100 step 1             (default 100)

Read from the cloud device profile 2026-09-07 (LK.IPC.A001513, the L2), and
every one of the three is carried as a live property value by the L2 and by the
A000088 alike. Of the three, `LingerDuration` and `Dimming` were confirmed on
hardware to land (written, read back changed, restored); `lightBehavior` appeared not to land at all
until 2026-09-08, when the cause turned out to be a battery camera never given
time to wake before the command arrived (fixed in `1.0.0rc18`). It lands now,
and Home Assistant ships a control for it gated on the model profile - only the
A001513 declares it. The A001064 has neither `lightBehavior` nor `LingerDuration` in
its profile or its properties, so those controls must stay absent there rather
than appear reading "unknown" -- which is why every getter here answers None
for a camera that never reported the key.
"""

import asyncio

import pytest

from aidot_cameras.camera import controls
from aidot_cameras.camera.controls import (
    LIGHT_BEHAVIORS,
    LIGHT_LINGER_DURATIONS,
    _CameraControlsMixin,
)
from aidot_cameras.camera.models import CameraStatusData


class _Cam(_CameraControlsMixin):
    device_id = "cam1"

    def __init__(self):
        self.attrs: list = []

    async def async_set_device_attribute(self, attr, value, **kw):
        self.attrs.append((attr, value))
        return True


@pytest.fixture(autouse=True)
def _a_lamp_lit_at_once(monkeypatch):
    monkeypatch.setattr(controls, "_LAMP_LIT_S", 0.005)


# --- reading -----------------------------------------------------------------


def test_light_behavior_reads_as_a_name_not_a_number():
    s = CameraStatusData()
    s.update_from_camera_attributes({"lightBehavior": "1"})
    assert s.light_behavior == "flash"
    s.update_from_camera_attributes({"lightBehavior": "0"})
    assert s.light_behavior == "constant"


def test_an_unmodelled_behavior_value_is_carried_through_not_dropped():
    """A firmware that grows a third mode must not read as one we know."""
    s = CameraStatusData()
    s.update_from_camera_attributes({"lightBehavior": "7"})
    assert s.light_behavior == "7"


def test_linger_duration_reads_as_seconds():
    s = CameraStatusData()
    s.update_from_camera_attributes({"LingerDuration": "40"})
    assert s.light_linger_duration == 40


def test_trigger_brightness_reads_from_dimming():
    s = CameraStatusData()
    s.update_from_camera_attributes({"Dimming": "80"})
    assert s.light_brightness == 80


def test_dimming_still_does_not_become_the_light_entity_brightness():
    """The camera's Dimming is its floodlight level, and it has its own field.

    It must not leak into `dimming`, which is the LIGHT platform's brightness
    and is why _LIGHT_ONLY_ATTR_KEYS filters the key in the first place.
    """
    s = CameraStatusData()
    s.update_from_camera_attributes({"Dimming": "80"})
    assert s.dimming is None


def test_a_camera_that_never_reported_them_is_unknown_not_defaulted():
    s = CameraStatusData()
    s.update_from_camera_attributes({"MotionDetection_Enable": "1"})
    assert s.light_behavior is None
    assert s.light_linger_duration is None
    assert s.light_brightness is None


def test_a_partial_push_does_not_clear_what_a_full_poll_established():
    s = CameraStatusData()
    s.update_from_camera_attributes(
        {"lightBehavior": "1", "LingerDuration": "50", "Dimming": "60"}
    )
    s.update_from_camera_attributes({"Occupancy": "1"})
    assert (s.light_behavior, s.light_linger_duration, s.light_brightness) == (
        "flash",
        50,
        60,
    )


# --- writing -----------------------------------------------------------------


def test_setting_the_behavior_sends_the_camera_its_own_number():
    cam = _Cam()
    assert asyncio.run(cam.async_set_light_behavior("flash")) is True
    assert cam.attrs == [("lightBehavior", 1)]


def test_an_unknown_behavior_is_refused_and_nothing_is_sent():
    cam = _Cam()
    with pytest.raises(ValueError):
        asyncio.run(cam.async_set_light_behavior("strobe"))
    assert cam.attrs == []


def test_setting_the_linger_duration_sends_seconds():
    cam = _Cam()
    assert asyncio.run(cam.async_set_light_linger_duration(20)) is True
    assert cam.attrs == [("LingerDuration", 20)]


def test_a_duration_the_camera_does_not_offer_is_refused():
    """The camera enumerates exactly four; 35 would be accepted and ignored."""
    cam = _Cam()
    with pytest.raises(ValueError):
        asyncio.run(cam.async_set_light_linger_duration(35))
    assert cam.attrs == []


def test_trigger_brightness_is_clamped_to_the_range_the_camera_declares():
    """The profile's minimum is 10, not 0 -- 0 is not "off", it is out of range."""
    cam = _Cam()
    cam.status = CameraStatusData()
    asyncio.run(cam.async_set_light_brightness(0))
    asyncio.run(cam.async_set_light_brightness(150))
    asyncio.run(cam.async_set_light_brightness(55))
    levels = [value for attr, value in cam.attrs if attr == "Dimming"]
    assert levels == [10, 100, 55]


def _lamp_cam(floodlight, *, refuses=()):
    cam = _Cam()
    cam.status = CameraStatusData()
    cam.status.floodlight = floodlight
    sent = cam.attrs

    async def _set(attr, value, **kw):
        sent.append((attr, value))
        if attr in refuses:
            return False
        if attr == "Dimming":
            # What the camera reports by itself once the write has lit it.
            cam.status.update_from_camera_attributes({"LightOnOff": "1"})
        cam.status.update_from_camera_attributes({attr: value})
        return True

    cam.async_set_device_attribute = _set
    return cam


@pytest.mark.parametrize("before", [False, None])
def test_setting_the_brightness_leaves_the_light_off(before):
    """The camera lights its lamp at the new level (2026-12-28, five of six
    cameras); the vendor's page says so too. A setting must not."""
    cam = _lamp_cam(before)
    assert asyncio.run(cam.async_set_light_brightness(80)) is True
    assert cam.attrs == [("Dimming", 80), ("LightOnOff", 0)]
    assert cam.status.floodlight is False


def test_setting_the_brightness_of_a_light_that_is_on_leaves_it_on():
    cam = _lamp_cam(True)
    assert asyncio.run(cam.async_set_light_brightness(80)) is True
    assert cam.attrs == [("Dimming", 80)]
    assert cam.status.floodlight is True


def test_a_brightness_the_camera_refused_does_not_touch_the_light():
    cam = _lamp_cam(False, refuses=("Dimming",))
    assert asyncio.run(cam.async_set_light_brightness(80)) is False
    assert cam.attrs == [("Dimming", 80)]


def test_a_light_that_could_not_be_put_out_again_reads_on():
    cam = _lamp_cam(False, refuses=("LightOnOff",))
    assert asyncio.run(cam.async_set_light_brightness(80)) is False
    assert cam.status.floodlight is True


def _slow_lamp(floodlight):
    """As ``_lamp_cam``, with a camera that takes a moment to answer."""
    cam = _lamp_cam(floodlight)
    at_once = cam.async_set_device_attribute

    async def _set(attr, value, **kw):
        await asyncio.sleep(0.01)
        return await at_once(attr, value)

    cam.async_set_device_attribute = _set
    return cam


@pytest.mark.parametrize("first", [0, 0.005])
def test_a_light_switched_on_while_the_brightness_is_set_stays_on(first):
    """Before the level went out, or while the camera answers it."""
    cam = _slow_lamp(False)

    async def _run():
        on = cam.async_set_floodlight(True)
        level = cam.async_set_light_brightness(80)
        calls = (on, level) if not first else (level, on)
        await asyncio.gather(*calls)

    asyncio.run(_run())
    assert ("LightOnOff", 0) not in cam.attrs
    assert cam.status.floodlight is True


def test_a_light_switched_off_while_the_brightness_is_set_goes_off():
    cam = _slow_lamp(True)

    async def _run():
        level = asyncio.create_task(cam.async_set_light_brightness(80))
        await asyncio.sleep(0.005)
        await cam.async_set_floodlight(False)
        await level

    asyncio.run(_run())
    assert cam.attrs[-1] == ("LightOnOff", 0)
    assert cam.status.floodlight is False


def test_two_levels_in_a_row_leave_the_light_off():
    """The second must not take the light the first lit for one that was on."""
    cam = _slow_lamp(False)

    async def _run():
        first = asyncio.create_task(cam.async_set_light_brightness(50))
        await asyncio.sleep(0.015)
        await cam.async_set_light_brightness(80)
        await first

    asyncio.run(_run())
    assert cam.attrs[-1] == ("LightOnOff", 0)
    assert cam.status.floodlight is False


def test_a_lamp_reported_lit_after_the_answer_goes_off_too(monkeypatch):
    """The answer ends the wait, and the report of the lit lamp may follow it."""
    monkeypatch.setattr(controls, "_LAMP_LIT_S", 0.03)
    cam = _Cam()
    cam.status = CameraStatusData()
    cam.status.floodlight = False
    lit = []

    async def _set(attr, value, **kw):
        cam.attrs.append((attr, value))
        if attr == "Dimming":

            def _light():
                lit.append(True)
                cam.status.update_from_camera_attributes({"LightOnOff": "1"})

            asyncio.get_running_loop().call_later(0.01, _light)
        else:
            lit.clear()
            cam.status.update_from_camera_attributes({attr: value})
        return True

    cam.async_set_device_attribute = _set

    async def _run():
        await asyncio.gather(
            cam.async_set_light_brightness(50), cam.async_set_light_brightness(80)
        )
        await asyncio.sleep(0.03)

    asyncio.run(_run())
    assert cam.attrs == [
        ("Dimming", 50),
        ("LightOnOff", 0),
        ("Dimming", 80),
        ("LightOnOff", 0),
    ]
    assert not lit
    assert cam.status.floodlight is False


def test_a_cancelled_brightness_still_puts_the_light_out():
    cam = _slow_lamp(False)

    async def _run():
        level = asyncio.create_task(cam.async_set_light_brightness(80))
        await asyncio.sleep(0.005)
        level.cancel()
        await asyncio.sleep(0.05)

    asyncio.run(_run())
    assert cam.attrs == [("Dimming", 80), ("LightOnOff", 0)]


def test_the_offered_values_match_what_the_camera_profile_declares():
    assert LIGHT_BEHAVIORS == {"constant": 0, "flash": 1}
    assert LIGHT_LINGER_DURATIONS == (20, 30, 40, 50)

"""A stalled battery open cannot hold up every other camera's open.

``async_open_webrtc_stream`` holds a place on the global open gate
(``AIDOT_MAX_CONCURRENT_OPENS``, default 2) for the whole open, which spaces out
the signalling burst on the shared MQTT connection when Home Assistant opens
every camera at once. A battery open spends most of its time not signalling but
waiting on the camera - up to 17 s to wake, then up to 75 s for first media -
so two stalled battery cameras held both places and every other camera's open
waited behind them for over a minute.

A battery open now gives its place back after ``_BATTERY_OPEN_GATE_HOLD_S`` and
carries on without it. A mains open keeps its place for the whole open, and a
battery open keeps it until then, so the gate still limits the opens that are
starting at the same time.
"""

import asyncio

import pytest

import aidot_cameras.camera.client as cc

HOLD_S = 0.3


@pytest.fixture(autouse=True)
def _fresh_gate(monkeypatch):
    monkeypatch.delenv("AIDOT_MAX_CONCURRENT_OPENS", raising=False)
    monkeypatch.setattr(cc, "_WEBRTC_OPEN_GATE", None)
    monkeypatch.setattr(cc, "_BATTERY_OPEN_GATE_HOLD_S", HOLD_S)


def _stalled(cam):
    """The camera's open never finishes until ``release`` is set."""
    release = asyncio.Event()
    entered = asyncio.Event()

    async def _impl(*_a, **_k):
        entered.set()
        await release.wait()
        return object()

    cam._async_open_webrtc_stream_impl = _impl
    return entered, release


def _instant(cam):
    async def _impl(*_a, **_k):
        return object()

    cam._async_open_webrtc_stream_impl = _impl


def _gate_value():
    return cc._get_webrtc_open_gate()._value


async def test_two_stalled_battery_opens_do_not_hold_up_a_mains_camera(
    make_camera_device_client,
):
    batteries = [make_camera_device_client("A001513") for _ in range(2)]
    assert all(b.is_battery_camera for b in batteries)
    stalls = [_stalled(b) for b in batteries]
    opens = [asyncio.create_task(b.async_open_webrtc_stream()) for b in batteries]
    for entered, _release in stalls:
        await asyncio.wait_for(entered.wait(), 2)

    mains = make_camera_device_client("A001064")
    assert not mains.is_battery_camera
    _instant(mains)
    loop = asyncio.get_running_loop()
    started = loop.time()
    await asyncio.wait_for(mains.async_open_webrtc_stream(), 5)
    assert loop.time() - started < HOLD_S + 1.0
    assert not any(t.done() for t in opens), "the battery opens are still going"

    for _entered, release in stalls:
        release.set()
    await asyncio.gather(*opens)
    assert _gate_value() == 2, "every place went back exactly once"


async def test_a_battery_open_keeps_its_place_until_the_hold_runs_out(
    make_camera_device_client,
):
    batteries = [make_camera_device_client("A001513") for _ in range(2)]
    stalls = [_stalled(b) for b in batteries]
    opens = [asyncio.create_task(b.async_open_webrtc_stream()) for b in batteries]
    for entered, _release in stalls:
        await asyncio.wait_for(entered.wait(), 2)

    mains = make_camera_device_client("A001064")
    _instant(mains)
    third = asyncio.create_task(mains.async_open_webrtc_stream())
    await asyncio.sleep(HOLD_S / 3)
    assert not third.done(), "the gate still spaces out opens that are starting"
    await asyncio.wait_for(third, 5)

    for _entered, release in stalls:
        release.set()
    await asyncio.gather(*opens)
    assert _gate_value() == 2


async def test_stalled_mains_opens_still_hold_the_gate(make_camera_device_client):
    """The protection is unchanged for mains cameras: no hold limit."""
    stalled = [make_camera_device_client("A001064") for _ in range(2)]
    stalls = [_stalled(c) for c in stalled]
    opens = [asyncio.create_task(c.async_open_webrtc_stream()) for c in stalled]
    for entered, _release in stalls:
        await asyncio.wait_for(entered.wait(), 2)

    third_cam = make_camera_device_client("A000088")
    _instant(third_cam)
    third = asyncio.create_task(third_cam.async_open_webrtc_stream())
    await asyncio.sleep(HOLD_S * 3)
    assert not third.done(), "two mains opens fill the gate for as long as they run"

    stalls[0][1].set()
    await asyncio.wait_for(third, 5)
    stalls[1][1].set()
    await asyncio.gather(*opens)
    assert _gate_value() == 2


async def test_a_battery_open_that_fails_after_the_hold_gives_back_nothing_twice(
    make_camera_device_client,
):
    cam = make_camera_device_client("A001513")
    entered, release = asyncio.Event(), asyncio.Event()

    async def _impl(*_a, **_k):
        entered.set()
        await release.wait()
        raise RuntimeError("camera never answered")

    cam._async_open_webrtc_stream_impl = _impl
    task = asyncio.create_task(cam.async_open_webrtc_stream())
    await asyncio.wait_for(entered.wait(), 2)
    await asyncio.sleep(HOLD_S * 2)
    assert _gate_value() == 2, "the place went back when the hold ran out"
    release.set()
    with pytest.raises(RuntimeError):
        await task
    assert _gate_value() == 2


async def test_a_quick_battery_open_gives_its_place_back_once(
    make_camera_device_client,
):
    cam = make_camera_device_client("A001513")
    _instant(cam)
    await cam.async_open_webrtc_stream()
    assert _gate_value() == 2
    await asyncio.sleep(HOLD_S * 2)  # the cancelled hold timer must not fire
    assert _gate_value() == 2


async def test_a_cancelled_battery_open_gives_its_place_back(
    make_camera_device_client,
):
    cam = make_camera_device_client("A001513")
    entered, _release = _stalled(cam)
    task = asyncio.create_task(cam.async_open_webrtc_stream())
    await asyncio.wait_for(entered.wait(), 2)
    assert _gate_value() == 1
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert _gate_value() == 2
    await asyncio.sleep(HOLD_S * 2)
    assert _gate_value() == 2

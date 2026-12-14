"""How long a camera's opens waited for their turn is counted, and readable.

Opens go through a gate a few at a time across all cameras
(``AIDOT_MAX_CONCURRENT_OPENS``, default 2), so the third camera asked for at
the same moment waits on the first two. A consumer timing a view from the
outside could not tell that wait from a camera slow to start, and a dashboard
that opens every camera at once made the last ones look stalled.
``open_queue_wait_s`` is the running total of that waiting per camera: read
twice and subtracted, it is the part of an interval the camera spent queued.
"""

import asyncio
import time
import types

import pytest

import aidot_cameras.camera.client as cc


@pytest.fixture(autouse=True)
def _fresh_gate(monkeypatch):
    monkeypatch.delenv("AIDOT_MAX_CONCURRENT_OPENS", raising=False)
    monkeypatch.setattr(cc, "_WEBRTC_OPEN_GATE", None)


def _dev():
    return types.SimpleNamespace(
        _open_queue_waited_s=0.0, _open_queue_waiters=0, _open_queue_since=None
    )


def test_a_finished_wait_is_added_to_the_total():
    dev = _dev()
    cc._note_open_queue_wait(dev, +1, 100.0)
    assert dev._open_queue_since == 100.0
    cc._note_open_queue_wait(dev, -1, 112.5)
    assert dev._open_queue_waited_s == 12.5
    assert dev._open_queue_since is None and dev._open_queue_waiters == 0
    cc._note_open_queue_wait(dev, +1, 200.0)
    cc._note_open_queue_wait(dev, -1, 203.0)
    assert dev._open_queue_waited_s == 15.5


def test_two_opens_waiting_side_by_side_count_the_seconds_once():
    """A snapshot's open beside the keepalive's: the camera was queued for
    the stretch either was waiting, not for the sum of both."""
    dev = _dev()
    cc._note_open_queue_wait(dev, +1, 10.0)
    cc._note_open_queue_wait(dev, +1, 14.0)
    cc._note_open_queue_wait(dev, -1, 16.0)
    assert dev._open_queue_waited_s == 0.0, "one of them is still waiting"
    cc._note_open_queue_wait(dev, -1, 30.0)
    assert dev._open_queue_waited_s == 20.0


def test_an_open_without_a_device_counts_nothing():
    cc._note_open_queue_wait(None, +1, 1.0)
    cc._note_open_queue_wait(None, -1, 2.0)


def test_a_wait_in_progress_is_in_the_reading(make_camera_device_client):
    cam = make_camera_device_client("A001064")
    assert cam.open_queue_wait_s == 0.0
    cam._open_queue_waited_s = 4.0
    cam._open_queue_since = time.monotonic() - 3.0
    assert 6.9 < cam.open_queue_wait_s < 8.0
    cam._open_queue_since = None
    assert cam.open_queue_wait_s == 4.0


async def test_the_camera_behind_a_full_gate_is_the_one_that_waited(
    make_camera_device_client,
):
    first, second, third = (make_camera_device_client("A001064") for _ in range(3))
    release = asyncio.Event()
    entered = []

    async def _held(*_a, **_k):
        entered.append(1)
        await release.wait()
        return object()

    async def _instant(*_a, **_k):
        return object()

    first._async_open_webrtc_stream_impl = _held
    second._async_open_webrtc_stream_impl = _held
    third._async_open_webrtc_stream_impl = _instant
    holders = [
        asyncio.create_task(cam.async_open_webrtc_stream()) for cam in (first, second)
    ]
    while len(entered) < 2:
        await asyncio.sleep(0.01)

    queued = asyncio.create_task(third.async_open_webrtc_stream())
    await asyncio.sleep(0.3)
    assert not queued.done()
    assert third.open_queue_wait_s >= 0.25, "a wait in progress is counted"
    release.set()
    await asyncio.gather(queued, *holders)

    waited = third.open_queue_wait_s
    assert 0.25 <= waited < 2.0
    assert third._open_queue_waiters == 0
    await asyncio.sleep(0.05)
    assert third.open_queue_wait_s == waited, "it stops when the turn comes"
    assert first.open_queue_wait_s < 0.2 and second.open_queue_wait_s < 0.2


async def test_an_open_cancelled_in_the_queue_closes_its_wait(
    make_camera_device_client,
):
    first, second, third = (make_camera_device_client("A001064") for _ in range(3))
    release = asyncio.Event()
    entered = []

    async def _held(*_a, **_k):
        entered.append(1)
        await release.wait()
        return object()

    first._async_open_webrtc_stream_impl = _held
    second._async_open_webrtc_stream_impl = _held
    third._async_open_webrtc_stream_impl = _held
    holders = [
        asyncio.create_task(cam.async_open_webrtc_stream()) for cam in (first, second)
    ]
    while len(entered) < 2:
        await asyncio.sleep(0.01)
    queued = asyncio.create_task(third.async_open_webrtc_stream())
    await asyncio.sleep(0.1)
    queued.cancel()
    with pytest.raises(asyncio.CancelledError):
        await queued

    assert third._open_queue_waiters == 0 and third._open_queue_since is None
    assert 0.05 <= third.open_queue_wait_s < 1.0
    assert cc._get_webrtc_open_gate()._value == 0, "it never took a place"
    release.set()
    await asyncio.gather(*holders)
    assert cc._get_webrtc_open_gate()._value == 2

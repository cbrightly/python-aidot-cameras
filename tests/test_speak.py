"""Unit tests for CameraDeviceClient.async_speak - deterministic, no network.

Validates that async_speak reuses a warm talk-capable session, drives the PCM
provider through to exhaustion (None), and stops talk afterwards; and that it
returns False when no talk-capable session is available.

Runs under pytest, or standalone:  python tests/test_speak.py
"""

import asyncio
import contextlib
import os
import sys
import types

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from aidot_cameras.device_client import CameraDeviceClient


class _FakeSession:
    """Stand-in for WebRTCSession that drains the provider like the real track."""

    def __init__(self, talk_supported=True):
        self.talk_supported = talk_supported
        self.frames = []
        self.started = False
        self.stopped = False
        self.session_stopped = False

    async def async_start_talk(self, provider):
        if not self.talk_supported:
            return False
        self.started = True
        frame = provider()
        while frame is not None:  # simulate aiortc polling the track
            self.frames.append(frame)
            frame = provider()
        return True

    async def async_stop_talk(self):
        self.stopped = True
        return True

    async def stop(self):
        self.session_stopped = True


class _SlowStart(_FakeSession):
    """The speaker's answer never comes; ``fails`` raises in its place."""

    def __init__(self, fails=False):
        super().__init__()
        self.waiting = asyncio.Event()
        self.fails = fails

    async def async_start_talk(self, provider):
        self.waiting.set()
        if self.fails:
            raise OSError("the camera went away")
        await asyncio.Event().wait()


def test_a_talk_cancelled_while_it_starts_is_stopped():
    """The start has already set the talk going: left there, the bridge opens
    the speaker and the audio plays on with nobody holding ``max_seconds``."""

    async def run():
        fake = _SlowStart()
        dc = types.SimpleNamespace(_stream_session=fake)
        task = asyncio.create_task(
            CameraDeviceClient.async_speak(dc, lambda: b"", max_seconds=5)
        )
        await fake.waiting.wait()
        task.cancel()
        with contextlib.suppress(asyncio.CancelledError):
            await task
        return fake

    assert asyncio.run(run()).stopped


def test_a_start_that_raised_is_stopped():
    async def run():
        fake = _SlowStart(fails=True)
        dc = types.SimpleNamespace(_stream_session=fake)
        with contextlib.suppress(OSError):
            await CameraDeviceClient.async_speak(dc, lambda: b"", max_seconds=5)
        return fake

    assert asyncio.run(run()).stopped


def _run(dc, provider, **kw):
    return asyncio.run(CameraDeviceClient.async_speak(dc, provider, **kw))


def test_reuses_warm_session_and_drives_provider():
    fake = _FakeSession()
    dc = types.SimpleNamespace(_stream_session=fake)
    frames = [b"\x01" * 320, b"\x02" * 320, b"\x03" * 320]
    it = iter(frames)
    ok = _run(dc, lambda: next(it, None), max_seconds=5)
    assert ok is True
    assert fake.frames == frames  # every frame reached the session
    assert fake.started and fake.stopped  # talk started + stopped
    assert fake.session_stopped is False  # warm session is NOT closed (reused)


def test_returns_false_when_no_talkable_session_and_open_fails():
    # No warm session; opening one always fails -> async_speak returns False.
    async def _open_fails(**kw):
        raise RuntimeError("camera busy")

    dc = types.SimpleNamespace(
        _stream_session=None,
        async_open_webrtc_stream=_open_fails,
        device_id="dev-test",
    )
    it = iter([b"\x00" * 320])
    ok = _run(dc, lambda: next(it, None), retries=2)
    assert ok is False


def test_skips_warm_session_without_talk_support_then_opens():
    # Warm session exists but cannot talk -> async_speak opens a fresh one and
    # closes it afterwards.
    warm = _FakeSession(talk_supported=False)
    fresh = _FakeSession(talk_supported=True)

    async def _open(**kw):
        return fresh

    dc = types.SimpleNamespace(
        _stream_session=warm,
        async_open_webrtc_stream=_open,
        device_id="dev-test",
    )
    it = iter([b"\x05" * 320, b"\x06" * 320])
    ok = _run(dc, lambda: next(it, None), max_seconds=5)
    assert ok is True
    assert fresh.frames == [b"\x05" * 320, b"\x06" * 320]
    assert fresh.session_stopped is True  # owned session IS closed afterwards
    assert warm.started is False


@contextlib.contextmanager
def _quick_session_checks():
    """Look at the session every 20 ms, so the tests need not wait."""
    import aidot_cameras.camera.client as cc

    before = cc._TALK_SESSION_CHECK_S
    cc._TALK_SESSION_CHECK_S = 0.02
    try:
        yield
    finally:
        cc._TALK_SESSION_CHECK_S = before


class _HeldSession(_FakeSession):
    """A session whose talk track is polled only while the session is up."""

    def __init__(self):
        super().__init__()
        self._stop_task = None  # set once a teardown has begun

    async def async_start_talk(self, provider):
        self.started = True
        return True


def test_a_session_that_closes_under_the_talk_ends_it():
    """A closed session polls the provider no more, so the provider's own end
    never comes. The talk used to sit out ``max_seconds`` (measured
    2026-12-14: an idle release 0.5 s into a talk, which then ran 300 s and
    kept every later one from starting)."""
    import time

    session = _HeldSession()
    dc = types.SimpleNamespace(_stream_session=session, device_id="dev-test")

    async def go():
        loop = asyncio.get_running_loop()
        loop.call_later(0.1, setattr, session, "_stop_task", object())
        started = time.monotonic()
        ok = await CameraDeviceClient.async_speak(dc, lambda: b"", max_seconds=30)
        return ok, time.monotonic() - started

    with _quick_session_checks():
        ok, took = asyncio.run(go())
    assert ok is False
    assert took < 2.0, took
    assert session.stopped  # the speaker is still told to close


def test_a_talk_on_a_live_session_runs_to_its_time_limit():
    """The check must not end a talk whose session is simply still up."""
    session = _HeldSession()
    dc = types.SimpleNamespace(_stream_session=session, device_id="dev-test")
    with _quick_session_checks():
        ok = _run(dc, lambda: b"", max_seconds=0.2)
    assert ok is True
    assert session.stopped


if __name__ == "__main__":
    fns = [
        v for k, v in sorted(globals().items()) if k.startswith("test_") and callable(v)
    ]
    for fn in fns:
        fn()
        print(f"PASS {fn.__name__}")
    print(f"\nALL {len(fns)} TESTS PASSED")

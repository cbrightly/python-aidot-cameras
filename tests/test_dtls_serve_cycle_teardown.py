"""A DTLS serve cycle's teardown stops the session whatever interrupts it.

The teardown waits up to two seconds, off the loop, for the mux thread. A
second cancel arriving during that wait left the block right there: the
session stayed recorded as the stream's and was never stopped, so the camera
kept a viewer that nothing would ever release.
"""

from __future__ import annotations

import asyncio
import threading
import types

from aidot_cameras.camera.client import _dtls_serve_cycle_teardown


class _Session:
    def __init__(self) -> None:
        self.stopped = 0

    async def stop(self) -> None:
        self.stopped += 1


class _Thread:
    """A mux thread whose join blocks until released."""

    def __init__(self) -> None:
        self.release = threading.Event()
        self.joining = threading.Event()

    def is_alive(self) -> bool:
        return True

    def join(self, timeout=None) -> None:
        self.joining.set()
        self.release.wait(10)


def _state(mux_thread=None):
    return types.SimpleNamespace(
        stop_flag=threading.Event(),
        wfile=None,
        mux_thread=mux_thread,
        session=_Session(),
        cancelled=False,
    )


def _client(session):
    return types.SimpleNamespace(device_id="cam", _stream_session=session)


def test_the_session_is_stopped_and_forgotten():
    ps = _state()
    dev = _client(ps.session)
    asyncio.run(_dtls_serve_cycle_teardown(dev, ps))
    assert ps.stop_flag.is_set()
    assert ps.session.stopped == 1 and dev._stream_session is None


def test_a_cancel_during_the_mux_join_still_stops_the_session():
    thread = _Thread()
    ps = _state(thread)
    dev = _client(ps.session)

    async def _run():
        task = asyncio.ensure_future(_dtls_serve_cycle_teardown(dev, ps))
        await asyncio.get_running_loop().run_in_executor(None, thread.joining.wait, 5)
        task.cancel()  # the second cancel, mid-join
        try:
            await task
        finally:
            thread.release.set()

    asyncio.run(_run())
    assert ps.session.stopped == 1
    assert dev._stream_session is None
    assert ps.cancelled is True  # noted like the first, for the serve loop

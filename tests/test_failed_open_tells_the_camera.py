"""An open that fails or is cancelled tells the camera the session is over.

A normal stop sends the camera an SCTP ABORT (the SDES bridge's own sender;
aiortc's close on the DTLS path), so it frees its viewer slot at once. An SDES
open that failed or was cancelled after its data channel came up - a snapshot
at its budget, a Home Assistant stop - only closed its sockets, and left the
camera to time the session out; a reopen in that window is refused with
-50002. The DTLS open's teardown already closed the peer connection, but
unbounded, so a stalled close held up the cancellation, and silently.
"""

import asyncio
import inspect
import logging
from contextlib import ExitStack

import pytest

from aidot_cameras.camera import client as cc
from aidot_cameras.camera import sdes_open as so
from aidot_cameras.camera import webrtc_open as wo


# --- SDES: the cleanup stack sends the ABORT ------------------------------ #


def test_sdes_abort_is_sent_and_logged_on_a_cancelled_open(caplog):
    sent = []
    chan = [lambda: sent.append("abort") or True]
    with caplog.at_level(logging.INFO, logger=so._LOGGER.name):
        assert so._abort_failed_open(chan, "dev", asyncio.CancelledError) is False
    assert sent == ["abort"]
    assert (
        "camera dev: open cancelled - told the camera to close the session"
        in caplog.text
    )


def test_sdes_abort_says_failed_for_any_other_exception(caplog):
    chan = [lambda: True]
    with caplog.at_level(logging.INFO, logger=so._LOGGER.name):
        so._abort_failed_open(chan, "dev", RuntimeError)
    assert "camera dev: open failed - told the camera" in caplog.text


def test_sdes_no_data_channel_yet_sends_nothing(caplog):
    with caplog.at_level(logging.INFO, logger=so._LOGGER.name):
        assert so._abort_failed_open([None], "dev", RuntimeError) is False
    assert "told the camera" not in caplog.text


def test_sdes_abort_with_no_socket_is_not_logged(caplog):
    # The sender returns False when it has nowhere to send.
    with caplog.at_level(logging.INFO, logger=so._LOGGER.name):
        so._abort_failed_open([lambda: False], "dev", RuntimeError)
    assert "told the camera" not in caplog.text


def test_sdes_abort_never_raises():
    def _boom():
        raise OSError("socket closed")

    assert so._abort_failed_open([_boom], "dev", RuntimeError) is False


def _sdes_wrapper_for(impl):
    import types

    obj = types.SimpleNamespace(_open_sdes_stream_impl=impl)
    return cc.CameraMixin._open_sdes_stream.__get__(obj)


@pytest.mark.parametrize(
    "exc", [asyncio.CancelledError(), RuntimeError("serve would not start")]
)
def test_sdes_wrapper_hands_the_exception_to_the_abort_before_the_sockets_close(
    exc,
):
    order = []

    async def impl(_cleanup=None, **kwargs):
        _cleanup.callback(lambda: order.append("sockets closed"))
        _cleanup.push(lambda et, e, tb: order.append(("abort", et, e)) and False)
        raise exc

    with pytest.raises(type(exc)) as info:
        asyncio.run(_sdes_wrapper_for(impl)(peer_id="x"))
    assert info.value is exc
    assert order == [("abort", type(exc), exc), "sockets closed"]


def test_sdes_wrapper_leaves_a_handed_off_session_alone():
    order = []
    session = object()

    async def impl(_cleanup=None, **kwargs):
        _cleanup.push(lambda *a: order.append("abort"))
        return session

    assert asyncio.run(_sdes_wrapper_for(impl)(peer_id="x")) is session
    assert order == []


def test_sdes_open_registers_the_abort_on_its_cleanup_stack():
    src = inspect.getsource(so._SdesOpenMixin._open_sdes_stream_impl)
    assert "_abort_failed_open, _abort_chan, self.device_id" in src
    assert "ps._cleanup.push(" in src
    # Registered where the channel is created, after the camera sockets
    # (allocated in an earlier phase), so LIFO sends it before they close.
    assert src.index("_abort_chan: list = [None]") < src.index("_abort_failed_open")


def test_an_exit_stack_closed_with_the_exception_still_raises_it():
    # The wrapper closes the stack through __exit__ with the open's exception;
    # the abort returns False, so it never suppresses it.
    stack = ExitStack()
    stack.push(lambda et, e, tb: so._abort_failed_open([lambda: True], "d", et))
    exc = asyncio.CancelledError()
    assert not stack.__exit__(type(exc), exc, None)


# --- DTLS: the peer connection's close, bounded -------------------------- #


class _T:
    def __init__(self, state):
        self.state = state


class _Tr:
    def __init__(self, state):
        self.receiver = type("R", (), {"transport": _T(state)})()


class _Pc:
    def __init__(self, tr_states=(), sctp_state=None):
        self._tr = [_Tr(s) for s in tr_states]
        self.sctp = (
            None
            if sctp_state is None
            else type("S", (), {"transport": _T(sctp_state)})()
        )

    def getTransceivers(self):
        return self._tr


@pytest.mark.parametrize(
    "pc, told",
    [
        (_Pc(), False),
        (_Pc(["new", "connecting"]), False),
        (_Pc(["connected"]), True),
        (_Pc(["closed"], sctp_state="connected"), True),
        (_Pc(["failed"], sctp_state="closed"), False),
    ],
)
def test_dtls_close_reaches_the_camera_only_over_a_connected_transport(pc, told):
    assert wo._pc_reaches_the_camera(pc) is told


def test_dtls_reach_check_never_raises():
    assert wo._pc_reaches_the_camera(object()) is False


def test_dtls_abort_open_reports_whether_it_told_the_camera():
    src = inspect.getsource(wo)
    at = src.index("async def _abort_open() -> bool:")
    body = src[at : src.index("ps._abort_open = _abort_open", at)]
    # Read before the close moves every transport to "closed".
    assert body.index("_pc_reaches_the_camera(ps.pc)") < body.index(
        "await ps.pc.close()"
    )
    assert "return _aborted[1]" in body


def _run(coro):
    return asyncio.run(coro)


@pytest.mark.parametrize(
    "exc, word", [(asyncio.CancelledError(), "cancelled"), (TimeoutError(), "failed")]
)
def test_run_open_abort_logs_when_the_camera_was_told(caplog, exc, word):
    async def abort():
        return True

    with caplog.at_level(logging.INFO, logger=cc._LOGGER.name):
        _run(cc._run_open_abort(abort, "dev", exc))
    assert (
        f"camera dev: open {word} - told the camera to close the session" in caplog.text
    )


def test_run_open_abort_is_quiet_when_nothing_reached_the_camera(caplog):
    async def abort():
        return False

    with caplog.at_level(logging.INFO, logger=cc._LOGGER.name):
        _run(cc._run_open_abort(abort, "dev", RuntimeError()))
    assert "told the camera" not in caplog.text


def test_run_open_abort_never_raises():
    async def abort():
        raise RuntimeError("close failed")

    _run(cc._run_open_abort(abort, "dev", RuntimeError()))


def test_run_open_abort_is_bounded_and_the_teardown_finishes_anyway():
    finished = []

    async def main():
        release = asyncio.Event()

        async def abort():
            await release.wait()
            finished.append(True)
            return True

        loop = asyncio.get_running_loop()
        t0 = loop.time()
        await cc._run_open_abort(abort, "dev", None, wait_s=0.05)
        waited = loop.time() - t0
        assert finished == []  # not cut short: still running
        release.set()
        for _ in range(20):
            await asyncio.sleep(0)
        return waited

    waited = _run(main())
    assert waited < 1.0
    assert finished == [True]


def test_run_open_abort_survives_a_second_cancellation():
    finished = []

    async def main():
        release = asyncio.Event()

        async def abort():
            await release.wait()
            finished.append(True)
            return True

        waiter = asyncio.ensure_future(cc._run_open_abort(abort, "dev", None))
        await asyncio.sleep(0.01)
        waiter.cancel()
        await asyncio.gather(waiter, return_exceptions=True)
        release.set()
        for _ in range(20):
            await asyncio.sleep(0)

    _run(main())
    assert finished == [True]


def test_the_gated_open_logs_the_teardown(caplog):
    cls = next(
        v
        for v in vars(cc).values()
        if isinstance(v, type) and "async_open_webrtc_stream" in v.__dict__
    )
    cam = cls.__new__(cls)
    cam.device_id = "dev-test"

    async def _impl(*args, _abort_holder=None, **kwargs):
        async def _abort():
            return True

        _abort_holder.append(_abort)
        raise asyncio.CancelledError()

    cam._async_open_webrtc_stream_impl = _impl
    with caplog.at_level(logging.INFO, logger=cc._LOGGER.name):
        with pytest.raises(asyncio.CancelledError):
            asyncio.run(cam.async_open_webrtc_stream())
    assert (
        "camera dev-test: open cancelled - told the camera to close the session"
        in caplog.text
    )


def _gated_camera():
    cls = next(
        v
        for v in vars(cc).values()
        if isinstance(v, type) and "async_open_webrtc_stream" in v.__dict__
    )
    cam = cls.__new__(cls)
    cam.device_id = "dev-test"
    return cam


def test_a_cancel_during_a_failed_opens_teardown_is_not_lost():
    # A stop that cancels the serve loop while a failed open is still being
    # torn down has to end the loop. Seen as the open's own failure, the loop
    # went on to its backoff sleep and the stop waited that out.
    cam = _gated_camera()
    finished = []

    async def main():
        tearing_down = asyncio.Event()
        release = asyncio.Event()

        async def _impl(*args, _abort_holder=None, **kwargs):
            async def _abort():
                tearing_down.set()
                await release.wait()
                finished.append(True)
                return True

            _abort_holder.append(_abort)
            raise RuntimeError("no answer")

        cam._async_open_webrtc_stream_impl = _impl
        opening = asyncio.ensure_future(cam.async_open_webrtc_stream())
        await tearing_down.wait()
        opening.cancel()
        result = (await asyncio.gather(opening, return_exceptions=True))[0]
        release.set()
        for _ in range(20):
            await asyncio.sleep(0)
        return opening, result

    opening, result = _run(main())
    assert isinstance(result, asyncio.CancelledError)
    assert opening.cancelled()
    assert finished == [True]  # the teardown still ran to its end


def test_a_cancel_while_reaping_a_failed_opens_drain_is_not_lost():
    cam = _gated_camera()

    async def main():
        reaping = asyncio.Event()
        release = asyncio.Event()

        async def _drain():
            try:
                await asyncio.Event().wait()
            except asyncio.CancelledError:
                reaping.set()
                await release.wait()
                raise

        async def _impl(*args, **kwargs):
            cam._stream_mqtt_drain = asyncio.ensure_future(_drain())
            cam._stream_mqtt_outq = None
            await asyncio.sleep(0)
            raise RuntimeError("no answer")

        cam._async_open_webrtc_stream_impl = _impl
        opening = asyncio.ensure_future(cam.async_open_webrtc_stream())
        await reaping.wait()
        opening.cancel()
        await asyncio.sleep(0)
        release.set()
        return (await asyncio.gather(opening, return_exceptions=True))[0]

    assert isinstance(_run(main()), asyncio.CancelledError)


def test_a_failed_open_that_nobody_cancelled_still_raises_its_own_error():
    cam = _gated_camera()

    async def _impl(*args, _abort_holder=None, **kwargs):
        async def _abort():
            return True

        _abort_holder.append(_abort)
        raise RuntimeError("no answer")

    cam._async_open_webrtc_stream_impl = _impl
    with pytest.raises(RuntimeError, match="no answer"):
        asyncio.run(cam.async_open_webrtc_stream())

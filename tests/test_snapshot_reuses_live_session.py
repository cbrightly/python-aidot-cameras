"""A snapshot during a live view takes its still from the running session.

``async_snapshot`` used to open a session of its own every time. With a live
view already up that was a second session on the camera: an SDES camera
(A001064, A001513) moves its media to the newer session, freezing the live
view, and a DTLS camera (A000088) spends one of its few viewer slots on it.

Now each live session's video path notes its last complete keyframe, and a
snapshot with a live session running decodes that instead of opening one. The
old path is kept for a camera with no live session, and for one whose session
has no keyframe to give within a short wait.
"""

import asyncio
import fractions
import time

import pytest

import aidot_cameras.camera.client as cc
from aidot_cameras.camera.live_still import LiveStill, live_still_of

av = pytest.importorskip("av")
np = pytest.importorskip("numpy")

JPEG_SOI = b"\xff\xd8"


def _keyframe() -> bytes:
    """One H.264 keyframe access unit (SPS, PPS and IDR), as a camera sends it."""
    enc = av.CodecContext.create("libx264", "w")
    enc.width, enc.height, enc.pix_fmt = 64, 48, "yuv420p"
    enc.time_base = fractions.Fraction(1, 15)
    enc.options = {"preset": "ultrafast", "tune": "zerolatency"}
    frame = av.VideoFrame.from_ndarray(
        np.full((72, 64), 100, np.uint8), format="yuv420p"
    )
    frame.pts = 0
    packets = [bytes(p) for p in enc.encode(frame)]
    packets += [bytes(p) for p in enc.encode(None)]
    return packets[0]


class _LiveSession:
    """A running live session: no teardown begun, no peer connection to read."""

    _stop_task = None


class _TimingOutSession:
    """What the snapshot's own SDES open returns: a recording that times out."""

    def __init__(self):
        self.stopped = False

    async def wait_done(self):
        raise TimeoutError

    async def stop(self):
        self.stopped = True


def _count_opens(cam):
    opens = []

    async def _open(*_args, **kwargs):
        opens.append(kwargs)
        return _TimingOutSession()

    cam.async_open_webrtc_stream = _open
    return opens


@pytest.mark.parametrize("model", ["A001513", "A001064", "A000088"])
async def test_a_live_session_gives_the_still_and_no_session_is_opened(
    make_camera_device_client, tmp_path, model
):
    cam = make_camera_device_client(model)
    opens = _count_opens(cam)
    cam._stream_session = _LiveSession()
    live_still_of(cam).note(_keyframe())

    out = tmp_path / "snap.jpg"
    assert await cam.async_snapshot(str(out)) is True
    assert opens == []
    assert out.read_bytes()[:2] == JPEG_SOI


async def test_a_session_the_caller_opened_counts_as_live(
    make_camera_device_client, tmp_path
):
    """The public open's session is the one controls ride too."""
    cam = make_camera_device_client("A001064")
    opens = _count_opens(cam)
    cam._direct_session = _LiveSession()
    live_still_of(cam).note(_keyframe())

    assert await cam.async_snapshot(str(tmp_path / "snap.jpg")) is True
    assert opens == []


async def test_the_streaming_loop_jpeg_is_used_as_is(
    make_camera_device_client, tmp_path
):
    """``async_start_streaming`` already keeps a decoded JPEG of the live view."""
    cam = make_camera_device_client("A000088")
    opens = _count_opens(cam)
    cam._stream_session = _LiveSession()
    cam._streaming_active = True
    cam.latest_jpeg = JPEG_SOI + b"live-view"
    cam._last_frame_time = asyncio.get_running_loop().time()

    out = tmp_path / "snap.jpg"
    assert await cam.async_snapshot(str(out)) is True
    assert opens == []
    assert out.read_bytes() == JPEG_SOI + b"live-view"


async def test_without_a_live_session_the_snapshot_opens_its_own(
    make_camera_device_client, tmp_path, monkeypatch
):
    monkeypatch.setattr(cc, "_LIVE_STILL_WAIT_S", 5.0)
    cam = make_camera_device_client("A001064")
    opens = _count_opens(cam)
    live_still_of(cam).note(_keyframe())  # left over: no session, not used

    started = time.monotonic()
    # The fake recording delivers nothing, so the old path reports False.
    assert await cam.async_snapshot(str(tmp_path / "snap.jpg")) is False
    assert len(opens) == 1
    assert time.monotonic() - started < 2.0, "no wait without a live session"


async def test_a_stopping_session_is_not_a_live_one(
    make_camera_device_client, tmp_path
):
    cam = make_camera_device_client("A001064")
    opens = _count_opens(cam)
    session = _LiveSession()
    session._stop_task = object()
    cam._stream_session = session
    live_still_of(cam).note(_keyframe())

    await cam.async_snapshot(str(tmp_path / "snap.jpg"))
    assert len(opens) == 1


async def test_a_live_session_with_no_keyframe_waits_briefly_then_falls_back(
    make_camera_device_client, tmp_path, monkeypatch
):
    monkeypatch.setattr(cc, "_LIVE_STILL_WAIT_S", 0.5)
    cam = make_camera_device_client("A001513")
    opens = _count_opens(cam)
    cam._stream_session = _LiveSession()
    live_still_of(cam)._kept_at = time.monotonic()  # a path that keeps stills

    started = time.monotonic()
    await cam.async_snapshot(str(tmp_path / "snap.jpg"))
    assert time.monotonic() - started >= 0.5
    assert len(opens) == 1


async def test_a_live_session_that_keeps_no_stills_falls_back_at_once(
    make_camera_device_client, tmp_path, monkeypatch
):
    # An H.265 or ffmpeg-served session, or keyframes without their parameter
    # sets: nothing is ever kept, so waiting for one would only delay the
    # snapshot. It opens its own session straight away.
    monkeypatch.setattr(cc, "_LIVE_STILL_WAIT_S", 5.0)
    cam = make_camera_device_client("A001064")
    opens = _count_opens(cam)
    cam._stream_session = _LiveSession()

    started = time.monotonic()
    await cam.async_snapshot(str(tmp_path / "snap.jpg"))
    assert time.monotonic() - started < 2.0
    assert len(opens) == 1


async def test_a_keyframe_arriving_during_the_wait_is_used(
    make_camera_device_client, tmp_path, monkeypatch
):
    monkeypatch.setattr(cc, "_LIVE_STILL_WAIT_S", 5.0)
    cam = make_camera_device_client("A001513")
    opens = _count_opens(cam)
    cam._stream_session = _LiveSession()
    live_still_of(cam)._kept_at = time.monotonic()  # a path that keeps stills
    au = _keyframe()
    asyncio.get_running_loop().call_later(0.3, live_still_of(cam).note, au)

    assert await cam.async_snapshot(str(tmp_path / "snap.jpg")) is True
    assert opens == []


async def test_the_wait_never_runs_past_the_snapshot_timeout(
    make_camera_device_client, tmp_path, monkeypatch
):
    monkeypatch.setattr(cc, "_LIVE_STILL_WAIT_S", 30.0)
    cam = make_camera_device_client("A001064")
    _count_opens(cam)
    cam._stream_session = _LiveSession()
    live_still_of(cam)._kept_at = time.monotonic()  # a path that keeps stills

    started = time.monotonic()
    await cam.async_snapshot(str(tmp_path / "snap.jpg"), timeout=0.3)
    assert time.monotonic() - started < 3.0


async def test_a_stale_keyframe_is_not_the_live_picture(
    make_camera_device_client, tmp_path, monkeypatch
):
    monkeypatch.setattr(cc, "_LIVE_STILL_WAIT_S", 0.3)
    cam = make_camera_device_client("A001064")
    opens = _count_opens(cam)
    cam._stream_session = _LiveSession()
    holder = live_still_of(cam)
    holder.note(_keyframe())
    au, _at = holder._latest
    holder._latest = (au, time.monotonic() - cc._LIVE_STILL_FRESH_S - 5)

    await cam.async_snapshot(str(tmp_path / "snap.jpg"))
    assert len(opens) == 1


def test_only_a_keyframe_that_decodes_alone_is_kept():
    holder = LiveStill()
    sc = b"\x00\x00\x00\x01"
    holder.note(sc + b"\x65" + b"I" * 20)  # an IDR without its SPS and PPS
    assert holder.fresh(60) is None
    au = _keyframe()
    holder.note(au)
    assert holder.fresh(60) == au


def test_a_keyframe_that_fails_to_decode_is_discarded_once():
    holder = LiveStill()
    au = _keyframe()
    holder.note(au)
    kept = holder.fresh(60)
    holder.discard(kept)
    assert holder.fresh(60) is None


def test_the_dtls_serve_tap_hands_keyframes_to_the_still():
    """The DTLS serve's video tap notes each keyframe as it queues it."""
    import queue

    class _DecoderQueue:
        def __init__(self):
            self.got = []

        def put(self, task, *a, **k):
            self.got.append(task)

    class _Receiver:
        def __init__(self):
            self._RTCRtpReceiver__decoder_queue = _DecoderQueue()

    class _Encoded:
        def __init__(self, data, ts):
            self.data, self.timestamp = data, ts

    seen = []
    out_q = queue.Queue()
    rx = _Receiver()
    assert cc.CameraMixin._install_encoded_tap(
        rx, out_q, True, serve=True, device_id="cam", on_keyframe=seen.append
    )
    put = rx._RTCRtpReceiver__decoder_queue.put
    key = _keyframe()
    put((None, _Encoded(key, 1000)))
    put((None, _Encoded(b"\x00\x00\x00\x01\x41" + b"P" * 20, 4000)))
    assert len(seen) == 1
    assert out_q.qsize() == 2
    assert seen[0] == out_q.get_nowait()[0]

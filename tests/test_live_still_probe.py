"""The live-still probe: a snapshot taken during a live view, and where it came from.

``scripts/live_still_probe.py`` opens a camera through its keepalive serve
(RTSP publish into a local stand-in for go2rtc), waits for media, snapshots,
and reports whether the snapshot opened a session of its own. These run it
against fake cameras: the stand-in is real, and is fed by the library's own
RTSP publisher.
"""

import argparse
import asyncio
import importlib.util
import inspect
import json
import logging
import os
import sys
import threading

import pytest

sys.path.insert(
    0,
    os.path.join(
        os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "scripts"
    ),
)

import live_still_probe as lsp  # noqa: E402

from aidot_cameras.camera.live_still import LiveStill  # noqa: E402
from aidot_cameras.camera.rtsp_publish import (  # noqa: E402
    PublishTrack,
    RtspPublisher,
    build_publish_sdp,
)

_DEVICE_ID = "0123456789abcdef"
# SPS, PPS and an IDR slice: what LiveStill keeps.
_KEYFRAME = (
    b"\x00\x00\x00\x01\x67\x42"
    + b"\x00\x00\x00\x01\x68\xce"
    + (b"\x00\x00\x00\x01\x65\x88\x84")
)


def _jpeg(width=64, height=48) -> bytes:
    import fractions

    import av

    frame = av.VideoFrame(width, height, "yuvj420p")
    for plane in frame.planes:
        plane.update(bytes(plane.buffer_size))
    enc = av.CodecContext.create("mjpeg", "w")
    enc.width, enc.height, enc.pix_fmt = width, height, "yuvj420p"
    enc.time_base = fractions.Fraction(1, 25)
    return b"".join(bytes(p) for p in [*enc.encode(frame), *enc.encode(None)])


class _Publisher:
    """The library's RTSP publisher pushing RTP into the sink until stopped."""

    def __init__(self, url):
        track = PublishTrack("video", 96, 90000, "H264", 0)
        self._pub = RtspPublisher(url, build_publish_sdp([track]), [track])
        self._track = track
        self._stop = threading.Event()
        self._thread = threading.Thread(target=self._run, daemon=True)
        self._thread.start()

    def _run(self):
        self._pub.connect()
        seq = 0
        while not self._stop.wait(0.02):
            seq += 1
            self._pub.send_rtp(
                self._track, b"\x80\x60" + seq.to_bytes(2, "big") + bytes(16)
            )

    def stop(self):
        self._stop.set()
        self._thread.join(5)
        self._pub.close()


class FakeCam:
    def __init__(self, snapshot="live", publish=True, busy=False):
        self.device_id = _DEVICE_ID
        self._live_still = LiveStill()
        self._stream_session = None
        self._streaming_active = False
        self._mode = snapshot
        self._publish = publish
        self._busy = busy
        self._publisher = None
        self.keepalive_kwargs = None
        self.real_opens = 0
        self.snapshots = 0
        self.stopped = False

    async def start_keepalive(self, **kwargs):
        self.keepalive_kwargs = kwargs
        if self._busy:
            return  # the serve loop met -50002 and ended
        self._streaming_active = True
        self._stream_session = object()
        if self._publish:
            self._publisher = _Publisher(kwargs["rtsp_push_url"])
            self._live_still.note(_KEYFRAME)

    async def async_open_webrtc_stream(self, **kwargs):
        self.real_opens += 1
        return object()

    async def async_snapshot(self, path, timeout=10.0):
        self.snapshots += 1
        log = logging.getLogger(lsp.SNAPSHOT_LOGGER)
        data = _jpeg()
        if self._mode == "raises":
            raise RuntimeError("decoder said no")
        if self._mode == "fallback":
            log.debug(
                "async_snapshot: the live session of %s keeps no stills;"
                " opening a session for the still",
                self.device_id,
            )
            await self.async_open_webrtc_stream(on_frame=None, timeout=timeout)
        elif self._mode == "reconnect":
            # The serve loop reopening in the same window, from its own task.
            await asyncio.ensure_future(self.async_open_webrtc_stream())
        elif self._mode == "bad_jpeg":
            data = b"\xff\xd8 not a picture"
        else:
            log.debug(
                "async_snapshot: still taken from the live session of %s",
                self.device_id,
            )
        with open(path, "wb") as fh:
            fh.write(data)
        return True

    async def async_stop_streaming(self):
        self.stopped = True
        self._streaming_active = False
        self._stream_session = None
        if self._publisher is not None:
            self._publisher.stop()


_HOOKS = (
    lambda dc: dc._stream_session,
    lambda session: True,
    lambda dc: dc._live_still,
)


def _probe(cam, tmp_path, **kw):
    async def main():
        sink = lsp.RtspSink()
        try:
            return await lsp.probe_live_still(
                cam,
                sink,
                stream_name="live_still_0",
                out_dir=str(tmp_path),
                hooks=_HOOKS,
                **{"media_budget_s": 10.0, "keyframe_wait_s": 2.0, **kw},
            )
        finally:
            sink.close()

    return asyncio.run(main())


# --------------------------------------------------------------------------- #
# The probe
# --------------------------------------------------------------------------- #


def test_a_still_from_the_live_session_is_live(tmp_path):
    cam = FakeCam()
    res = _probe(cam, tmp_path)
    assert res["verdict"] == lsp.LIVE
    assert res["snapshot_opens"] == 0 and cam.real_opens == 0
    assert res["rtp_packets"] > 0 and res["media_s"] is not None
    assert res["keyframe_s"] is not None and res["keyframe_store"]
    assert res["jpeg"]["valid"] and (res["jpeg"]["width"], res["jpeg"]["height"]) == (
        64,
        48,
    )
    assert "fallback_reason" not in res
    assert res["library_says"] == [
        "DEBUG async_snapshot: still taken from the live session of <camera>"
    ]
    # Opened the way the integration opens it, and stopped.
    assert cam.keepalive_kwargs["rtsp_push_url"].startswith("rtsp://127.0.0.1:")
    assert cam.keepalive_kwargs["stream_idle_s"] == 0
    assert cam.stopped


def test_a_snapshot_that_opens_a_session_fell_back_and_says_why(tmp_path):
    cam = FakeCam(snapshot="fallback")
    res = _probe(cam, tmp_path)
    assert res["verdict"] == lsp.FELL_BACK
    assert res["snapshot_opens"] == 1 and cam.real_opens == 1
    assert res["fallback_reason"] == "keeps_no_stills"
    assert res["jpeg"]["valid"]  # a still, but not from the live session


def test_a_serve_loop_reopen_is_not_the_snapshots(tmp_path):
    res = _probe(FakeCam(snapshot="reconnect"), tmp_path)
    assert res["snapshot_opens"] == 0 and res["other_opens"] == 1
    assert res["verdict"] == lsp.LIVE


def test_an_unusable_still_is_reported(tmp_path):
    res = _probe(FakeCam(snapshot="bad_jpeg"), tmp_path)
    assert res["verdict"] == lsp.SNAPSHOT_FAILED
    jpeg = res["jpeg"]
    assert jpeg["soi"] and not jpeg["eoi"] and not jpeg["valid"]


def test_a_snapshot_that_raises_is_reported(tmp_path):
    res = _probe(FakeCam(snapshot="raises"), tmp_path)
    assert res["verdict"] == lsp.SNAPSHOT_FAILED
    assert "decoder said no" in res["snapshot_error"]


def test_no_media_means_no_snapshot(tmp_path):
    cam = FakeCam(publish=False)
    res = _probe(cam, tmp_path, media_budget_s=0.5)
    assert res["verdict"] == lsp.NO_MEDIA and res["rtp_packets"] == 0
    assert cam.snapshots == 0 and cam.stopped


def test_a_keepalive_that_ends_is_not_waited_out(tmp_path):
    cam = FakeCam(busy=True)
    res = _probe(cam, tmp_path, media_budget_s=60.0)
    assert res["verdict"] == lsp.NO_SESSION
    assert res["total_s"] < 10 and cam.snapshots == 0


def test_the_open_wrapper_and_log_level_are_put_back(tmp_path):
    cam = FakeCam(snapshot="fallback")
    logger = logging.getLogger(lsp.SNAPSHOT_LOGGER)
    level, handlers = logger.level, list(logger.handlers)
    _probe(cam, tmp_path)
    assert "async_open_webrtc_stream" not in vars(cam)
    assert logger.level == level and logger.handlers == handlers


def test_a_library_without_a_keyframe_store_still_runs(tmp_path):
    cam = FakeCam(snapshot="fallback")

    async def main():
        sink = lsp.RtspSink()
        try:
            return await lsp.probe_live_still(
                cam,
                sink,
                stream_name="s",
                out_dir=str(tmp_path),
                media_budget_s=10.0,
                hooks=(_HOOKS[0], _HOOKS[1], None),
            )
        finally:
            sink.close()

    async def _snap(path, timeout=10.0):
        await cam.async_open_webrtc_stream()
        with open(path, "wb") as fh:
            fh.write(_jpeg())
        return True

    cam.async_snapshot = _snap
    res = asyncio.run(main())
    assert not res["keyframe_store"]
    assert res["verdict"] == lsp.FELL_BACK
    assert res["fallback_reason"] == "no_keyframe_store"


def test_the_library_hooks_resolve():
    control_session, session_is_live, live_still_of = lsp._library_hooks()
    assert callable(control_session) and callable(session_is_live)
    assert live_still_of is not None


# --------------------------------------------------------------------------- #
# The pieces
# --------------------------------------------------------------------------- #


def test_the_sink_counts_rtp_per_stream_and_skips_rtcp():
    sink = lsp.RtspSink()
    try:
        assert sink.url("a").startswith("rtsp://127.0.0.1:")
        pub = _Publisher(sink.url("a"))
        for _ in range(100):
            if sink.rtp_packets("a") >= 5:
                break
            threading.Event().wait(0.05)
        pub.stop()
        assert sink.rtp_packets("a") >= 5
        assert sink.rtp_packets("b") == 0
        sink._count("a", 1)  # an RTCP channel
        before = sink.rtp_packets("a")
        sink._count("a", 1)
        assert sink.rtp_packets("a") == before
    finally:
        sink.close()


def test_jpeg_facts():
    good = lsp.jpeg_facts(_jpeg(32, 16))
    assert good["valid"] and (good["width"], good["height"]) == (32, 16)
    assert good["soi"] and good["eoi"]
    bad = lsp.jpeg_facts(b"GIF89a")
    assert not bad["valid"] and not bad["soi"]


@pytest.mark.parametrize(
    "line,reason",
    [
        (
            "INFO async_snapshot: the live session of <camera> gave no keyframe;"
            " opening a session for the still",
            "no_keyframe_in_time",
        ),
        (
            "DEBUG async_snapshot: the live session of <camera> keeps no stills;"
            " opening a session for the still",
            "keeps_no_stills",
        ),
        ("DEBUG async_snapshot: still taken from the live session", None),
    ],
)
def test_fallback_reason(line, reason):
    assert lsp.fallback_reason([line]) == reason


def test_summary_line():
    line = lsp.summary_line(
        {
            "verdict": "LIVE",
            "media_s": 3.2,
            "snapshot_s": 0.4,
            "snapshot_opens": 0,
            "jpeg": {"bytes": 900, "soi": True, "eoi": True, "width": 8, "height": 6},
        }
    )
    assert line == (
        "LIVE  media=3.2s  snapshot=0.4s  snapshot_opens=0  jpeg=900B 8x6 soi=y eoi=y"
    )


# --------------------------------------------------------------------------- #
# live_validate: opt-in, advisory
# --------------------------------------------------------------------------- #

SCRIPT = os.path.join(
    os.path.dirname(os.path.dirname(os.path.abspath(__file__))),
    "scripts",
    "live_validate.py",
)


@pytest.fixture(scope="module")
def lv():
    spec = importlib.util.spec_from_file_location("live_validate", SCRIPT)
    mod = importlib.util.module_from_spec(spec)
    sys.modules["live_validate"] = mod
    spec.loader.exec_module(mod)
    return mod


def test_the_mode_is_off_by_default(lv, monkeypatch):
    monkeypatch.delenv(lv.LIVE_STILL_ENV, raising=False)
    assert lv._build_parser().parse_args([]).live_still is False
    assert lv._build_parser().parse_args(["--live-still"]).live_still is True


@pytest.mark.parametrize("value,on", [("1", True), ("true", True), ("0", False)])
def test_the_environment_can_turn_it_on(lv, monkeypatch, value, on):
    monkeypatch.setenv(lv.LIVE_STILL_ENV, value)
    assert lv._build_parser().parse_args([]).live_still is on


def test_the_gating_pass_only_runs_it_when_asked(lv):
    src = inspect.getsource(lv._run)
    assert 'if getattr(args, "live_still", False):' in src
    assert "_live_still_pass" not in inspect.getsource(lv._summarize)


def test_the_pass_reports_on_each_camera_and_closes_the_sink(lv, tmp_path):
    class _Client:
        def get_device_client(self, cam):
            return argparse.Namespace(
                device_id=cam["id"], info=argparse.Namespace(model_id="A000088")
            )

    class _Sink:
        closed = False

        def close(self):
            _Sink.closed = True

    probed = []

    async def _probe_fn(dc, sink, *, stream_name, out_dir):
        probed.append((dc.device_id, stream_name, out_dir))
        return {"verdict": "LIVE" if dc.device_id == "a" else "FELL_BACK"}

    cams = [{"id": "a", "name": "x"}, {"id": "b", "name": "y"}]
    report = {"cameras": [{"device_id": "a"}, {"device_id": "b"}]}
    args = argparse.Namespace(
        out_dir=str(tmp_path), cooldown=1.0, json_out=str(tmp_path / "r.json")
    )
    cooldown = {"a": 0.0}
    asyncio.run(
        lv._live_still_pass(
            _Client(),
            cams,
            report,
            args,
            cooldown,
            probe=_probe_fn,
            sink_factory=_Sink,
        )
    )
    assert probed == [
        ("a", "live_still_0", str(tmp_path)),
        ("b", "live_still_1", str(tmp_path)),
    ]
    assert report["cameras"][0]["live_still"] == {"verdict": "LIVE"}
    assert report["cameras"][1]["live_still"] == {"verdict": "FELL_BACK"}
    assert report["live_still"] == {"FELL_BACK": 1, "LIVE": 1}
    assert set(cooldown) == {"a", "b"} and _Sink.closed
    assert json.loads((tmp_path / "r.json").read_text())["partial"] is True

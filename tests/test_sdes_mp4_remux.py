"""An SDES recording to .mp4 is captured as MPEG-TS and copied at stop.

SDES cameras record an ``output_path`` with ffmpeg (``-c copy``). Written to
an MP4 directly, the file's index (moov) comes last: a SIGKILL at stop()
loses it, and a ``+faststart`` rewrite of a long recording does not finish
inside stop()'s 5 s wait before that SIGKILL. An MP4/QuickTime target is now
recorded the way a DTLS one is: into an MPEG-TS beside it (``<path>.ts``, or
the first free ``<path>.<n>.ts``), copied into the target in process with
PyAV once the camera is released (``recording.convert_capture``), and kept,
named in a WARNING, if that copy fails. ``.ts`` and other outputs are
unchanged.
"""

import ast
import asyncio
import inspect
import logging
import os
import shutil
import signal
import subprocess
import threading
import time
from unittest.mock import MagicMock

import pytest

from aidot_cameras.camera import recording
from aidot_cameras.camera.client import _build_sdes_serve_cmd
from aidot_cameras.camera.recording import reserve_capture
from aidot_cameras.camera.sdes import SdesSession
from aidot_cameras.camera.sdes_open import (
    _drop_unused_capture,
    _sdes_recording_target,
)

from tests.ast_guards import calls_to, module_tree


def _target(path, push=None):
    return asyncio.run(_sdes_recording_target("cam", path, push))


# --------------------------------------------------------------------------- #
# Which file ffmpeg records
# --------------------------------------------------------------------------- #


@pytest.mark.parametrize("name", ["clip.mp4", "clip.m4v", "clip.mov", "CLIP.MP4"])
def test_an_mp4_target_is_captured_as_mpegts_beside_it(tmp_path, name):
    out = str(tmp_path / name)
    record_to, capture = _target(out)
    assert record_to == capture == out + ".ts"
    assert os.path.getsize(capture) == 0  # reserved, for ffmpeg's -y to fill
    assert not os.path.exists(out)


def test_a_taken_capture_name_is_never_written_over(tmp_path):
    out = str(tmp_path / "clip.mp4")
    with open(out + ".ts", "wb") as fh:
        fh.write(b"kept from an earlier failed copy")
    first = _target(out)[1]
    second = _target(out)[1]
    assert (first, second) == (out + ".1.ts", out + ".2.ts")
    with open(out + ".ts", "rb") as fh:
        assert fh.read() == b"kept from an earlier failed copy"


@pytest.mark.parametrize("name", ["clip.ts", "clip.m2ts", "clip.mkv", "clip.mp4.ts"])
def test_other_targets_are_ffmpegs_own(tmp_path, name):
    out = str(tmp_path / name)
    assert _target(out) == (out, None)
    assert os.listdir(tmp_path) == []


def test_no_recording_or_a_live_serve_reserves_nothing(tmp_path):
    out = str(tmp_path / "clip.mp4")
    assert _target(None) == (None, None)
    # The command serves rtsp_push_url over output_path; nothing is recorded.
    assert _target(out, push="http://127.0.0.1:18080/cam") == (out, None)
    assert os.listdir(tmp_path) == []


def test_a_capture_that_cannot_be_created_falls_back_to_the_target(
    tmp_path, monkeypatch, caplog
):
    def _refuse(path):
        raise PermissionError("read-only")

    monkeypatch.setattr(recording, "reserve_capture", _refuse)
    out = str(tmp_path / "clip.mp4")
    with caplog.at_level(logging.WARNING):
        assert _target(out) == (out, None)
    assert "cannot create an MPEG-TS capture" in caplog.text


def test_reserve_capture_refuses_a_ts_target(tmp_path):
    # Converting a .ts "into itself" would delete the recording.
    with pytest.raises(ValueError):
        reserve_capture(str(tmp_path / "clip.ts"))


# --------------------------------------------------------------------------- #
# The command: no +faststart on the SDES path, the capture as its output
# --------------------------------------------------------------------------- #


def _dest(argv):
    return argv[argv.index("-i") + 2 :]


@pytest.mark.parametrize("max_seconds", [None, 5])
def test_a_played_recordings_capture_is_a_plain_copy(max_seconds):
    argv = _build_sdes_serve_cmd(
        sdp_path="/x.sdp", output_path="/r/clip.mp4.ts", max_seconds=max_seconds
    )
    assert "-movflags" not in argv
    time_args = ["-t", "5"] if max_seconds else []
    assert _dest(argv) == ["-c", "copy", *time_args, "/r/clip.mp4.ts"]
    assert "-y" in argv  # it writes over the reserved, empty capture


@pytest.mark.parametrize("max_seconds", [None, 5])
def test_a_live_recordings_capture_copies_video_and_encodes_audio(max_seconds):
    # G.711 stream-copied into MPEG-TS is a private data stream, which the
    # copy into MP4 cannot see: the recording was silent.
    argv = _build_sdes_serve_cmd(
        sdp_path="/x.sdp",
        output_path="/r/clip.mp4.ts",
        max_seconds=max_seconds,
        audio_gain_db=0.0,
        capture_audio_aac=True,
    )
    dest = _dest(argv)
    assert "-movflags" not in argv
    assert dest[dest.index("-c:v") + 1] == "copy"
    assert dest[dest.index("-c:a") + 1] == "aac"
    assert "anullsrc=r=8000:cl=mono" in dest  # sparse audio cannot stall it
    time_args = ["-t", "5"] if max_seconds else []
    assert dest[-3 - len(time_args) :] == [*time_args, "-f", "mpegts", "/r/clip.mp4.ts"]


def test_a_live_serve_or_a_plain_ts_recording_is_not_given_the_capture_audio():
    serve = _build_sdes_serve_cmd(
        sdp_path="/x.sdp", rtsp_push_url="rtsp://127.0.0.1:1/x", capture_audio_aac=True
    )
    assert "anullsrc=r=8000:cl=mono" not in serve


def test_the_sdes_command_never_asks_for_faststart():
    assert "faststart" not in inspect.getsource(_build_sdes_serve_cmd)


def test_the_open_records_to_the_capture_and_hands_it_to_the_session():
    tree = module_tree("aidot_cameras.camera.sdes_open")
    (build,) = calls_to(tree, "_build_sdes_serve_cmd")
    kw = {k.arg: ast.unparse(k.value) for k in build.keywords}
    assert kw["output_path"] == "_record_to"
    # Whether the audio is encoded is decided from where the recording goes.
    assert (
        kw["capture_audio_aac"]
        == "_recording_audio_is_encoded(_record_to, _capture, ps.sd_playback)"
    )
    (session,) = calls_to(tree, "SdesSession")
    kw = {k.arg: ast.unparse(k.value) for k in session.keywords}
    assert kw["recording_capture"] == "_capture"
    assert kw["recording_output"].startswith("output_path if _capture")
    # An SD playback is put on its own clock in the file ffmpeg wrote.
    assert kw["playback_output"].startswith("_record_to if")


# --------------------------------------------------------------------------- #
# stop(): release the camera, then copy; keep the capture on failure
# --------------------------------------------------------------------------- #


def _session(tmp_path, data=b"\x47" * 188, order=None, **kw):
    out = str(tmp_path / "clip.mp4")
    capture = reserve_capture(out)
    with open(capture, "wb") as fh:
        fh.write(data)
    order = order if order is not None else []
    q = MagicMock()
    q.put_nowait.side_effect = lambda item: order.append(("mqtt-stop", item))
    s = SdesSession(
        proc=MagicMock(),
        sdp_path=str(tmp_path / "x.sdp"),
        outgoing_q=q,
        mqtt_fut=MagicMock(),
        abort_chan=[lambda: order.append("abort") or True],
        recording_capture=kw.pop("capture", capture),
        recording_output=kw.pop("output", out),
        **kw,
    )
    s._proc.poll.return_value = 0
    s._proc.stderr.read.return_value = b""
    s._proc.terminate.side_effect = lambda: order.append("terminate")
    return s, out, capture


def _fake_remux(calls, order=None, ok=True):
    def _fake(ts, final):
        calls.append((ts, final))
        if order is not None:
            order.append("copy")
        if not ok:
            raise ValueError("muxer said no")
        with open(final, "wb") as fh:
            fh.write(b"mp4")

    return _fake


def test_stop_releases_the_camera_then_copies_the_capture(tmp_path, monkeypatch):
    calls, order = [], []
    monkeypatch.setattr(recording, "remux_to_mp4", _fake_remux(calls, order))
    s, out, capture = _session(tmp_path, order=order)

    async def main():
        await s.stop()
        assert os.path.exists(out)  # there when stop() returns
        await s.stop()  # once only

    asyncio.run(main())
    assert calls == [(capture, out)]
    assert order == ["abort", "terminate", ("mqtt-stop", None), "copy"]
    assert not os.path.exists(capture)


def test_a_failed_copy_keeps_the_capture_and_says_so(tmp_path, monkeypatch, caplog):
    calls = []
    monkeypatch.setattr(recording, "remux_to_mp4", _fake_remux(calls, ok=False))
    s, out, capture = _session(tmp_path)
    with caplog.at_level(logging.WARNING):
        asyncio.run(s.stop())
    assert calls == [(capture, out)]
    assert os.path.getsize(capture) == 188
    assert not os.path.exists(out)
    assert capture in caplog.text and "muxer said no" in caplog.text


def test_an_empty_capture_is_removed_without_a_word(tmp_path, monkeypatch, caplog):
    calls = []
    monkeypatch.setattr(recording, "remux_to_mp4", _fake_remux(calls))
    s, out, capture = _session(tmp_path, data=b"")
    with caplog.at_level(logging.WARNING):
        asyncio.run(s.stop())
    assert calls == [] and not os.path.exists(capture) and not os.path.exists(out)
    assert "recording" not in caplog.text


def test_a_ts_recording_is_left_as_ffmpeg_wrote_it(tmp_path, monkeypatch):
    calls = []
    monkeypatch.setattr(recording, "remux_to_mp4", _fake_remux(calls))
    ts = tmp_path / "clip.ts"
    ts.write_bytes(b"\x47" * 188)
    s, _out, _capture = _session(tmp_path, capture=None, output=None)
    asyncio.run(s.stop())
    assert calls == []
    assert ts.read_bytes() == b"\x47" * 188


def test_an_ffmpeg_that_outlives_its_kill_is_copied_when_it_exits(
    tmp_path, monkeypatch, caplog
):
    calls = []
    monkeypatch.setattr(recording, "remux_to_mp4", _fake_remux(calls))
    s, out, capture = _session(tmp_path)
    s._proc.poll.return_value = None  # still holding the capture
    released = threading.Event()
    # stop()'s wait after SIGTERM and after SIGKILL time out; the late copy's
    # wait returns once the test lets ffmpeg go.
    waits = iter([Exception("timeout"), Exception("timeout"), None])

    def _wait(*_a):
        rv = next(waits)
        if rv is not None:
            raise rv
        released.wait(10)

    s._proc.wait.side_effect = _wait

    async def main():
        await s.stop()  # does not wait for ffmpeg
        assert calls == [] and not os.path.exists(out)
        released.set()
        for _ in range(200):
            if os.path.exists(out):
                break
            await asyncio.sleep(0.02)

    with caplog.at_level(logging.WARNING):
        asyncio.run(main())
    assert "ffmpeg has not exited" in caplog.text
    assert calls == [(capture, out)] and not os.path.exists(capture)


# --------------------------------------------------------------------------- #
# A failed open: an empty capture goes, a non-empty one is kept and named
# --------------------------------------------------------------------------- #


def test_a_failed_opens_empty_capture_is_removed(tmp_path):
    capture = reserve_capture(str(tmp_path / "clip.mp4"))
    _drop_unused_capture(capture, "cam")
    assert os.listdir(tmp_path) == []


def test_a_failed_opens_recorded_capture_is_kept(tmp_path, caplog):
    capture = reserve_capture(str(tmp_path / "clip.mp4"))
    with open(capture, "wb") as fh:
        fh.write(b"\x47" * 188)
    with caplog.at_level(logging.WARNING):
        _drop_unused_capture(capture, "cam")
    assert os.path.getsize(capture) == 188
    assert capture in caplog.text


# --------------------------------------------------------------------------- #
# Real ffmpeg and PyAV: a recording killed mid-stream still becomes an MP4
# --------------------------------------------------------------------------- #


def _ffmpeg_has(encoder):
    ff = shutil.which("ffmpeg")
    if not ff:
        return False
    out = subprocess.run([ff, "-hide_banner", "-encoders"], capture_output=True)
    return encoder.encode() in out.stdout


def _top_level_atoms(path):
    atoms = []
    with open(path, "rb") as fh:
        while True:
            head = fh.read(8)
            if len(head) < 8:
                return atoms
            size = int.from_bytes(head[:4], "big")
            atoms.append(head[4:].decode("latin-1"))
            if size == 1:
                size = int.from_bytes(fh.read(8), "big") - 8
            elif size < 8:
                return atoms
            fh.seek(size - 8, 1)


@pytest.mark.skipif(not _ffmpeg_has("libx264"), reason="needs ffmpeg with libx264")
def test_a_recording_killed_mid_stream_becomes_a_playable_mp4(tmp_path):
    import av

    src = tmp_path / "src.ts"
    subprocess.run(
        ["ffmpeg", "-hide_banner", "-loglevel", "error", "-y",
         "-f", "lavfi", "-i", "testsrc=size=320x240:rate=15:duration=30",
         "-c:v", "libx264", "-pix_fmt", "yuv420p", "-g", "15",
         "-f", "mpegts", str(src)],
        check=True, capture_output=True, timeout=120,
    )  # fmt: skip
    out = str(tmp_path / "rec.mp4")
    record_to, capture = asyncio.run(_sdes_recording_target("cam", out, None))
    # The SDES command's output options, on a real stream read in real time
    # in place of the camera's SDP; SIGKILLed part-way, as stop() does to an
    # ffmpeg that has not exited 5 s after its SIGTERM.
    dest = _dest(_build_sdes_serve_cmd(sdp_path="/x.sdp", output_path=record_to))
    proc = subprocess.Popen(
        ["ffmpeg", "-hide_banner", "-loglevel", "error", "-y", "-re",
         "-i", str(src), *dest],
        stdout=subprocess.DEVNULL, stderr=subprocess.PIPE,
    )  # fmt: skip
    try:
        deadline = time.monotonic() + 60
        while os.path.getsize(capture) < 64 * 1024 and time.monotonic() < deadline:
            assert proc.poll() is None
            time.sleep(0.1)
        assert os.path.getsize(capture) >= 64 * 1024
    finally:
        proc.send_signal(signal.SIGKILL)
        proc.wait(10)
        proc.stderr.close()

    s = SdesSession(
        proc=proc,
        sdp_path=str(tmp_path / "x.sdp"),
        outgoing_q=MagicMock(),
        mqtt_fut=MagicMock(),
        recording_capture=capture,
        recording_output=out,
    )
    asyncio.run(s._convert_recording())
    assert not os.path.exists(capture)
    atoms = _top_level_atoms(out)
    assert atoms.index("moov") < atoms.index("mdat")  # faststart
    with av.open(out) as f:
        assert f.format.name.startswith("mov")
        frames = sum(1 for _ in f.decode(video=0))
    assert frames > 0


def _record_g711_source(tmp_path, *, capture_audio_aac):
    """Record a real H.264 + G.711 A-law stream with the SDES command's output
    options into a capture, kill ffmpeg as stop() does, and convert it.
    Returns the audio streams of the finished MP4 as (codec, packets)."""
    import av

    src = tmp_path / "src.mkv"
    subprocess.run(
        ["ffmpeg", "-hide_banner", "-loglevel", "error", "-y",
         "-f", "lavfi", "-i", "testsrc=size=320x240:rate=15:duration=30",
         "-f", "lavfi", "-i", "sine=frequency=440:sample_rate=8000:duration=30",
         "-c:v", "libx264", "-pix_fmt", "yuv420p", "-g", "15",
         "-c:a", "pcm_alaw", "-ac", "1", str(src)],
        check=True, capture_output=True, timeout=120,
    )  # fmt: skip
    out = str(tmp_path / "rec.mp4")
    record_to, capture = asyncio.run(_sdes_recording_target("cam", out, None))
    dest = _dest(
        _build_sdes_serve_cmd(
            sdp_path="/x.sdp",
            output_path=record_to,
            audio_gain_db=0.0,
            capture_audio_aac=capture_audio_aac,
        )
    )
    proc = subprocess.Popen(
        ["ffmpeg", "-hide_banner", "-loglevel", "error", "-y", "-re",
         "-i", str(src), *dest],
        stdout=subprocess.DEVNULL, stderr=subprocess.PIPE,
    )  # fmt: skip
    try:
        deadline = time.monotonic() + 60
        while os.path.getsize(capture) < 96 * 1024 and time.monotonic() < deadline:
            assert proc.poll() is None, proc.stderr.read().decode()[-400:]
            time.sleep(0.1)
        assert os.path.getsize(capture) >= 96 * 1024
    finally:
        proc.send_signal(signal.SIGKILL)
        proc.wait(10)
        proc.stderr.close()

    s = SdesSession(
        proc=proc,
        sdp_path=str(tmp_path / "x.sdp"),
        outgoing_q=MagicMock(),
        mqtt_fut=MagicMock(),
        recording_capture=capture,
        recording_output=out,
    )
    asyncio.run(s._convert_recording())
    with av.open(out) as f:
        assert sum(1 for _ in f.decode(video=0)) > 0
        f.seek(0)
        return [
            (a.codec_context.name, sum(1 for _ in f.demux(a)) - 1)
            for a in f.streams.audio
        ]


@pytest.mark.skipif(not _ffmpeg_has("libx264"), reason="needs ffmpeg with libx264")
def test_a_live_recording_to_mp4_has_the_cameras_sound(tmp_path):
    ((codec, packets),) = _record_g711_source(tmp_path, capture_audio_aac=True)
    assert codec == "aac" and packets > 10


@pytest.mark.skipif(not _ffmpeg_has("libx264"), reason="needs ffmpeg with libx264")
def test_g711_copied_into_the_capture_is_lost_which_is_why_it_is_encoded(tmp_path):
    # The plain copy every capture used to be: ffmpeg writes the A-law as a
    # private data stream and the MP4 comes out with no audio track at all.
    # If this ever starts passing audio through, the encode can be dropped.
    assert _record_g711_source(tmp_path, capture_audio_aac=False) == []


@pytest.mark.parametrize(
    "record_to, capture, playback, encoded",
    [
        # Live, into MPEG-TS: the capture of an MP4/MOV target, or a .ts one.
        ("/r/clip.mp4.ts", "/r/clip.mp4.ts", None, True),
        ("/r/clip.ts", None, None, True),
        ("/r/CLIP.TS", None, None, True),
        # Another container the caller named carries G.711 as it is.
        ("/r/clip.mkv", None, None, False),
        # A played SD recording is re-timed stream by stream afterwards.
        ("/r/clip.mp4.ts", "/r/clip.mp4.ts", object(), False),
        ("/r/clip.ts", None, object(), False),
        # No recording at all.
        (None, None, None, False),
    ],
)
def test_a_live_recording_into_mpegts_has_its_audio_encoded(
    record_to, capture, playback, encoded
):
    from aidot_cameras.camera.sdes_open import _recording_audio_is_encoded

    assert _recording_audio_is_encoded(record_to, capture, playback) is encoded

"""An .mp4 DTLS recording is copied, not re-encoded.

Before 2026-11-28 only MPEG-TS outputs used the copy recorder; any other
suffix, .mp4 included, went to aiortc's MediaRecorder, which decodes and
re-encodes with libx264 and (sharing the track queues) was measured keeping
about half the frames. MP4 is the container most people can open anywhere, so
it now records through the same copy mux into ``<path>.ts`` and is copied into
MP4 (``-c copy``, ``+faststart``) when the session stops. A failed conversion
keeps the MPEG-TS rather than losing the recording.
"""

import asyncio
import json
import os
import shutil
import subprocess
import threading
import time

import pytest

from aidot_cameras.camera import recording
from aidot_cameras.camera.client import CameraMixin
from aidot_cameras.camera.recording import (
    Mp4CopyRecorder,
    TsCopyRecorder,
    copy_record_path,
    remux_argv,
    remux_to_mp4,
)


def _client():
    c = CameraMixin.__new__(CameraMixin)
    c.device_id = "0123456789abcdef"
    return c


class _PC:
    def __init__(self):
        self._handlers = []

    def on(self, event):
        def deco(fn):
            self._handlers.append((event, fn))
            return fn

        return deco

    def getReceivers(self):
        return []


# --------------------------------------------------------------------------- #
# Which file the copy mux writes, and the conversion command
# --------------------------------------------------------------------------- #


@pytest.mark.parametrize(
    "path,expected",
    [
        ("/r/a.ts", "/r/a.ts"),
        ("/r/a.M2TS", "/r/a.M2TS"),
        ("/r/a.mp4", "/r/a.mp4.ts"),
        ("/r/a.MP4", "/r/a.MP4.ts"),
        ("/r/a.m4v", "/r/a.m4v.ts"),
        ("/r/a.mov", "/r/a.mov.ts"),
        ("/r/a.mkv", None),
        ("/r/a.webm", None),
    ],
)
def test_copy_record_path(path, expected):
    assert copy_record_path(path) == expected


def test_h264_is_copied_into_a_faststart_mp4():
    argv = remux_argv("ff", "in.ts", "out.mp4", "h264")
    assert argv[0] == "ff" and argv[-1] == "out.mp4"
    assert argv[argv.index("-i") + 1] == "in.ts"
    assert argv[argv.index("-c") + 1] == "copy"
    assert argv[argv.index("-movflags") + 1] == "+faststart"
    assert argv[argv.index("-f") + 1] == "mp4"
    assert "-tag:v" not in argv
    # Nothing in the command re-encodes.
    assert not any(a in argv for a in ("libx264", "-c:v", "-vcodec", "-crf"))


@pytest.mark.parametrize("codec", ["hevc", "H265"])
def test_hevc_is_tagged_hvc1_for_apple_players(codec):
    argv = remux_argv("ff", "in.ts", "out.mp4", codec)
    assert argv[argv.index("-tag:v") + 1] == "hvc1"


def test_the_muxer_follows_the_suffix_or_is_named():
    assert remux_argv("ff", "i.ts", "o.mov", "h264")[-2] == "mov"
    assert remux_argv("ff", "i.ts", "o.m4v", "h264")[-2] == "mp4"
    assert remux_argv("ff", "i.ts", "o.mov.part", "h264", fmt="mov")[-2] == "mov"


# --------------------------------------------------------------------------- #
# The recorder the session gets
# --------------------------------------------------------------------------- #


def test_an_mp4_path_gets_the_copy_recorder(tmp_path):
    out = str(tmp_path / "live.mp4")
    rec = _client()._attach_file_recorder(_PC(), out, on_frame=None)
    try:
        assert isinstance(rec, Mp4CopyRecorder)
        assert isinstance(rec, TsCopyRecorder)
        assert rec.final_path == out
        assert rec._path == out + ".ts"
        assert os.path.exists(out + ".ts")
    finally:
        rec._file.close()


def test_a_ts_path_still_gets_the_plain_ts_recorder(tmp_path):
    rec = _client()._attach_file_recorder(
        _PC(), str(tmp_path / "live.ts"), on_frame=None
    )
    try:
        assert type(rec) is TsCopyRecorder
    finally:
        rec._file.close()


def test_the_mp4_capture_file_is_opened_off_the_loop(tmp_path):
    from aidot_cameras.camera import webrtc_open

    async def main():
        return await webrtc_open._open_ts_output(str(tmp_path / "clip.mp4"))

    fh = asyncio.run(main())
    try:
        assert fh is not None and fh.name == str(tmp_path / "clip.mp4.ts")
    finally:
        fh.close()


# --------------------------------------------------------------------------- #
# stop(): convert, keep on failure, drop an empty capture
# --------------------------------------------------------------------------- #


def _recorder_with_data(tmp_path, data=b"\x47" * 188):
    out = str(tmp_path / "clip.mp4")
    rec = Mp4CopyRecorder(out, device_id="cam")
    rec._file.write(data)
    return rec, out


def test_stop_converts_and_removes_the_capture(tmp_path, monkeypatch):
    calls = []

    def _fake(ts, final, codec="h264", binary=None):
        calls.append((ts, final, codec))
        with open(final, "wb") as fh:
            fh.write(b"mp4")
        return True

    monkeypatch.setattr(recording, "remux_to_mp4", _fake)
    rec, out = _recorder_with_data(tmp_path)
    asyncio.run(rec.stop())
    assert calls == [(out + ".ts", out, "h264")]
    assert os.path.exists(out)
    assert not os.path.exists(out + ".ts")
    asyncio.run(rec.stop())  # idempotent: no second conversion
    assert len(calls) == 1


def test_a_failed_conversion_keeps_the_capture_and_names_it(
    tmp_path, monkeypatch, caplog
):
    monkeypatch.setattr(recording, "remux_to_mp4", lambda *a, **k: False)
    rec, out = _recorder_with_data(tmp_path)
    with caplog.at_level("WARNING"):
        asyncio.run(rec.stop())
    assert os.path.getsize(out + ".ts") == 188
    assert not os.path.exists(out)
    msgs = [r.getMessage() for r in caplog.records if r.levelname == "WARNING"]
    assert any(out + ".ts" in m and "kept" in m for m in msgs)


def test_an_empty_capture_is_dropped_quietly(tmp_path, monkeypatch, caplog):
    called = []
    monkeypatch.setattr(
        recording, "remux_to_mp4", lambda *a, **k: called.append(a) or True
    )
    rec, out = _recorder_with_data(tmp_path, data=b"")
    with caplog.at_level("WARNING"):
        asyncio.run(rec.stop())
    assert called == []
    assert not os.path.exists(out + ".ts") and not os.path.exists(out)
    assert not [r for r in caplog.records if r.levelname == "WARNING"]


def test_a_late_finishing_mux_converts_after_it_closes(tmp_path, monkeypatch):
    # stop() gives the mux thread _JOIN_S to write its tail; past that it
    # returns and _finish_late closes the file. The conversion must wait for
    # that close, or it would copy a file still being written.
    monkeypatch.setattr(recording, "_JOIN_S", 0.05)
    order = []

    def _fake(ts, final, codec="h264", binary=None):
        order.append(("convert", rec._file.closed))
        return True

    monkeypatch.setattr(recording, "remux_to_mp4", _fake)
    rec, out = _recorder_with_data(tmp_path)
    gate = threading.Event()
    rec._thread = threading.Thread(target=gate.wait, args=(5,), daemon=True)
    rec._thread.start()

    async def main():
        await rec.stop()
        order.append(("stop returned", rec._file.closed))
        gate.set()
        for _ in range(200):
            if len(order) > 1:
                break
            await asyncio.sleep(0.01)

    asyncio.run(main())
    assert order == [("stop returned", False), ("convert", True)]


def test_remux_with_no_ffmpeg_fails_cleanly(tmp_path):
    ts = tmp_path / "c.ts"
    ts.write_bytes(b"\x47" * 188)
    out = tmp_path / "c.mp4"
    assert not remux_to_mp4(str(ts), str(out), binary=str(tmp_path / "nope"))
    assert not out.exists() and not (tmp_path / "c.mp4.part").exists()
    assert ts.exists()


# --------------------------------------------------------------------------- #
# Against a real ffmpeg: the file is a standard faststart MP4
# --------------------------------------------------------------------------- #


def _ffmpeg_has(encoder):
    ff = shutil.which("ffmpeg")
    if not ff or not shutil.which("ffprobe"):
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


def _make_ts(path, vcodec):
    subprocess.run(
        ["ffmpeg", "-hide_banner", "-loglevel", "error", "-y",
         "-f", "lavfi", "-i", "testsrc=size=320x240:rate=15:duration=2",
         "-f", "lavfi", "-i", "sine=frequency=440:sample_rate=48000:duration=2",
         "-c:v", vcodec, "-c:a", "aac", "-f", "mpegts", str(path)],
        check=True, capture_output=True, timeout=120,
    )  # fmt: skip


def _probe(path):
    out = subprocess.run(
        ["ffprobe", "-v", "error", "-show_entries",
         "format=format_name:stream=codec_type,codec_name,codec_tag_string",
         "-of", "json", str(path)],
        check=True, capture_output=True, timeout=60,
    )  # fmt: skip
    return json.loads(out.stdout)


@pytest.mark.skipif(not _ffmpeg_has("libx264"), reason="needs ffmpeg with libx264")
def test_real_h264_aac_recording_becomes_a_standard_mp4(tmp_path):
    ts, out = tmp_path / "rec.mp4.ts", tmp_path / "rec.mp4"
    _make_ts(ts, "libx264")
    t0 = time.monotonic()
    assert remux_to_mp4(str(ts), str(out), "h264")
    assert time.monotonic() - t0 < 30
    info = _probe(out)
    assert "mp4" in info["format"]["format_name"]
    streams = {s["codec_type"]: s for s in info["streams"]}
    assert streams["video"]["codec_name"] == "h264"
    assert streams["audio"]["codec_name"] == "aac"
    atoms = _top_level_atoms(out)
    assert atoms.index("moov") < atoms.index("mdat")  # +faststart


@pytest.mark.skipif(not _ffmpeg_has("libx265"), reason="needs ffmpeg with libx265")
def test_real_hevc_recording_is_tagged_hvc1(tmp_path):
    ts, out = tmp_path / "rec.mp4.ts", tmp_path / "rec.mp4"
    _make_ts(ts, "libx265")
    assert remux_to_mp4(str(ts), str(out), "hevc")
    video = [s for s in _probe(out)["streams"] if s["codec_type"] == "video"][0]
    assert video["codec_name"] == "hevc" and video["codec_tag_string"] == "hvc1"

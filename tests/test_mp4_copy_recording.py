"""An .mp4 DTLS recording is copied, not re-encoded.

Before 2026-11-28 only MPEG-TS outputs used the copy recorder; any other
suffix, .mp4 included, went to aiortc's MediaRecorder, which decodes and
re-encodes with libx264 and (sharing the track queues) was measured keeping
about half the frames. MP4 is the container most people can open anywhere, so
it now records through the same copy mux into an MPEG-TS beside the target and
is copied into MP4 (PyAV, in process, ``+faststart``) once the capture is
closed. The session releases the camera before it waits for that copy. A
failed conversion, or a capture that failed to write, keeps the MPEG-TS rather
than losing the recording.
"""

import asyncio
import json
import os
import shutil
import subprocess
import threading
import time
from types import SimpleNamespace

import pytest

from aidot_cameras.camera import recording
from aidot_cameras.camera.client import CameraMixin
from aidot_cameras.camera.recording import (
    Mp4CopyRecorder,
    TsCopyRecorder,
    copy_record_path,
    open_capture,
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


async def _stop_and_wait(rec):
    await rec.stop()
    await rec.wait_converted()


# --------------------------------------------------------------------------- #
# Which file the copy mux writes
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


def test_an_mp4_capture_never_writes_over_a_file_already_there(tmp_path):
    # Say an earlier conversion failed and its WARNING said the capture was
    # kept: recording to the same path again must not truncate it.
    out = tmp_path / "clip.mp4"
    kept = tmp_path / "clip.mp4.ts"
    kept.write_bytes(b"earlier recording")
    first = open_capture(str(out))
    second = open_capture(str(out))
    try:
        assert first.name == str(tmp_path / "clip.mp4.1.ts")
        assert second.name == str(tmp_path / "clip.mp4.2.ts")
        assert kept.read_bytes() == b"earlier recording"
    finally:
        first.close()
        second.close()


def test_a_ts_target_is_opened_as_it_always_was(tmp_path):
    out = tmp_path / "live.ts"
    out.write_bytes(b"old")
    fh = open_capture(str(out))
    try:
        assert fh.name == str(out)
    finally:
        fh.close()
    assert out.read_bytes() == b""  # truncated, exactly as open(path, "wb")


def test_an_mp4_recorder_refuses_a_ts_target(tmp_path):
    # Converting a .ts "into itself" would delete the recording.
    with pytest.raises(ValueError):
        Mp4CopyRecorder(str(tmp_path / "clip.ts"))
    assert not (tmp_path / "clip.ts").exists()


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


def test_a_recorder_handed_an_open_capture_records_into_that_file(tmp_path):
    # The session opens the capture in an executor and hands it over; the
    # recorder must use the name that open chose, not recompute one.
    out = str(tmp_path / "clip.mp4")
    (tmp_path / "clip.mp4.ts").write_bytes(b"x")
    fh = open_capture(out)
    rec = _client()._attach_file_recorder(_PC(), out, on_frame=None, file=fh)
    try:
        assert rec._path == fh.name == str(tmp_path / "clip.mp4.1.ts")
    finally:
        fh.close()


# --------------------------------------------------------------------------- #
# stop() and wait_converted(): convert, keep on failure, drop an empty capture
# --------------------------------------------------------------------------- #


def _recorder_with_data(tmp_path, data=b"\x47" * 188):
    out = str(tmp_path / "clip.mp4")
    rec = Mp4CopyRecorder(out, device_id="cam")
    rec._file.write(data)
    return rec, out


def _fake_remux(calls, ok=True):
    def _fake(ts, final):
        calls.append((ts, final))
        if ok:
            with open(final, "wb") as fh:
                fh.write(b"mp4")
        return ok

    return _fake


def test_stop_converts_and_removes_the_capture(tmp_path, monkeypatch):
    calls = []
    monkeypatch.setattr(recording, "remux_to_mp4", _fake_remux(calls))
    rec, out = _recorder_with_data(tmp_path)

    async def main():
        await _stop_and_wait(rec)
        await _stop_and_wait(rec)  # idempotent: no second conversion

    asyncio.run(main())
    assert calls == [(out + ".ts", out)]
    assert os.path.exists(out)
    assert not os.path.exists(out + ".ts")


def test_stop_does_not_wait_for_the_conversion(tmp_path, monkeypatch):
    # The session closes the camera between stop() and wait_converted();
    # stop() itself only finishes the capture.
    gate = threading.Event()
    started = threading.Event()

    def _slow(ts, final):
        started.set()
        gate.wait(5)
        return True

    monkeypatch.setattr(recording, "remux_to_mp4", _slow)
    rec, _out = _recorder_with_data(tmp_path)

    async def main():
        await rec.stop()
        assert rec._file.closed
        loop = asyncio.get_running_loop()
        assert await loop.run_in_executor(None, started.wait, 5)
        assert not rec._converted.done()
        gate.set()
        await rec.wait_converted()
        assert rec._converted.done()

    asyncio.run(main())


def test_every_waiter_waits_for_the_same_conversion(tmp_path, monkeypatch):
    gate = threading.Event()
    calls = []

    def _slow(ts, final):
        calls.append(ts)
        gate.wait(5)
        with open(final, "wb") as fh:
            fh.write(b"mp4")
        return True

    monkeypatch.setattr(recording, "remux_to_mp4", _slow)
    rec, out = _recorder_with_data(tmp_path)

    async def main():
        await asyncio.gather(rec.stop(), rec.stop())
        waiters = [asyncio.ensure_future(rec.wait_converted()) for _ in range(2)]
        await asyncio.sleep(0.05)
        assert not any(w.done() for w in waiters)
        gate.set()
        await asyncio.gather(*waiters)
        assert os.path.exists(out)

    asyncio.run(main())
    assert len(calls) == 1


def test_a_failed_conversion_keeps_the_capture_and_names_it(
    tmp_path, monkeypatch, caplog
):
    monkeypatch.setattr(recording, "remux_to_mp4", _fake_remux([], ok=False))
    rec, out = _recorder_with_data(tmp_path)
    with caplog.at_level("WARNING"):
        asyncio.run(_stop_and_wait(rec))
    assert os.path.getsize(out + ".ts") == 188
    assert not os.path.exists(out)
    msgs = [r.getMessage() for r in caplog.records if r.levelname == "WARNING"]
    assert any(out + ".ts" in m and "kept" in m for m in msgs)


def test_a_capture_whose_write_failed_is_kept_and_not_converted(
    tmp_path, monkeypatch, caplog
):
    calls = []
    monkeypatch.setattr(recording, "remux_to_mp4", _fake_remux(calls))
    rec, out = _recorder_with_data(tmp_path)
    rec._state["failed"] = True  # the mux reported a failed write
    with caplog.at_level("WARNING"):
        asyncio.run(_stop_and_wait(rec))
    assert calls == []
    assert os.path.getsize(out + ".ts") == 188 and not os.path.exists(out)
    msgs = [r.getMessage() for r in caplog.records if r.levelname == "WARNING"]
    assert [m for m in msgs if out + ".ts" in m and "did not complete" in m]


def test_an_empty_capture_is_dropped_quietly(tmp_path, monkeypatch, caplog):
    calls = []
    monkeypatch.setattr(recording, "remux_to_mp4", _fake_remux(calls))
    rec, out = _recorder_with_data(tmp_path, data=b"")
    with caplog.at_level("WARNING"):
        asyncio.run(_stop_and_wait(rec))
    assert calls == []
    assert not os.path.exists(out + ".ts") and not os.path.exists(out)
    assert not [r for r in caplog.records if r.levelname == "WARNING"]


def test_a_late_finishing_mux_converts_after_it_closes(tmp_path, monkeypatch):
    # stop() gives the mux thread _JOIN_S to write its tail; past that it
    # returns and _finish_late closes the file. The conversion must wait for
    # that close, or it would copy a file still being written.
    monkeypatch.setattr(recording, "_JOIN_S", 0.05)
    order = []

    def _fake(ts, final):
        order.append(("convert", rec._file.closed))
        return True

    monkeypatch.setattr(recording, "remux_to_mp4", _fake)
    rec, out = _recorder_with_data(tmp_path)
    gate = threading.Event()
    rec._thread = threading.Thread(target=gate.wait, args=(5,), daemon=True)
    rec._thread.start()

    async def main():
        await rec.stop()
        await rec.wait_converted()  # the late case is not waited for
        order.append(("stop returned", rec._file.closed))
        gate.set()
        for _ in range(200):
            if len(order) > 1:
                break
            await asyncio.sleep(0.01)

    asyncio.run(main())
    assert order == [("stop returned", False), ("convert", True)]


def test_remux_of_an_unreadable_capture_fails_cleanly(tmp_path):
    ts = tmp_path / "c.ts"
    ts.write_bytes(b"\x47" * 188)
    out = tmp_path / "c.mp4"
    assert not remux_to_mp4(str(ts), str(out))
    assert not out.exists() and not (tmp_path / "c.mp4.part").exists()
    assert ts.exists()


# --------------------------------------------------------------------------- #
# The session lets the camera go before it waits for the conversion
# --------------------------------------------------------------------------- #


def test_the_session_releases_the_camera_before_waiting_for_the_copy():
    from aidot_cameras.camera.webrtc import WebRTCSession

    order = []

    class _Rec(Mp4CopyRecorder):
        def __init__(self):  # no capture file: only the order is under test
            pass

        async def stop(self):
            order.append("capture closed")

        async def wait_converted(self):
            order.append("conversion awaited")

    class _Q:
        def put_nowait(self, item):
            order.append("mqtt stop sent")

    class _Pc:
        async def close(self):
            order.append("peer connection closed")

    async def main():
        fut = asyncio.get_running_loop().create_future()
        fut.set_result(None)
        session = SimpleNamespace(
            talk_supported=False,
            _talk_holder={},
            _track_tasks=[],
            _recorder=_Rec(),
            _outgoing_q=_Q(),
            _pc=_Pc(),
            _mqtt_fut=fut,
        )
        await WebRTCSession._stop_once(session)

    asyncio.run(main())
    assert order == [
        "capture closed",
        "mqtt stop sent",
        "peer connection closed",
        "conversion awaited",
    ]


# --------------------------------------------------------------------------- #
# Real media: the file is a standard faststart MP4 with every packet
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
         "-c:v", vcodec, "-pix_fmt", "yuv420p", "-c:a", "aac",
         "-f", "mpegts", str(path)],
        check=True, capture_output=True, timeout=120,
    )  # fmt: skip


def _probe(path):
    out = subprocess.run(
        ["ffprobe", "-v", "error", "-count_packets", "-show_entries",
         "format=format_name:stream=codec_type,codec_name,codec_tag_string,"
         "nb_read_packets", "-of", "json", str(path)],
        check=True, capture_output=True, timeout=60,
    )  # fmt: skip
    return json.loads(out.stdout)


def _packets(info):
    return {s["codec_type"]: int(s["nb_read_packets"]) for s in info["streams"]}


def _decodes_cleanly(path):
    out = subprocess.run(
        ["ffmpeg", "-v", "error", "-i", str(path), "-f", "null", "-"],
        capture_output=True, timeout=60,
    )  # fmt: skip
    return out.returncode == 0 and not out.stderr.strip()


@pytest.mark.skipif(not _ffmpeg_has("libx264"), reason="needs ffmpeg with libx264")
def test_real_h264_aac_recording_becomes_a_standard_mp4(tmp_path):
    ts, out = tmp_path / "rec.mp4.ts", tmp_path / "rec.mp4"
    _make_ts(ts, "libx264")
    t0 = time.monotonic()
    assert remux_to_mp4(str(ts), str(out))
    assert time.monotonic() - t0 < 30
    info = _probe(out)
    assert "mp4" in info["format"]["format_name"]
    streams = {s["codec_type"]: s for s in info["streams"]}
    assert streams["video"]["codec_name"] == "h264"
    assert streams["video"]["codec_tag_string"] == "avc1"
    assert streams["audio"]["codec_name"] == "aac"
    assert _packets(info) == _packets(_probe(ts))  # every packet copied
    assert _decodes_cleanly(out)
    atoms = _top_level_atoms(out)
    assert atoms.index("moov") < atoms.index("mdat")  # +faststart


@pytest.mark.skipif(not _ffmpeg_has("libx265"), reason="needs ffmpeg with libx265")
def test_real_hevc_recording_is_tagged_hvc1_from_the_stream_itself(tmp_path):
    # The tag comes from the stream, not from what the recorder was told: an
    # SD playback recorder is built with video_codec=None.
    ts, out = tmp_path / "rec.mp4.ts", tmp_path / "rec.mp4"
    _make_ts(ts, "libx265")
    assert remux_to_mp4(str(ts), str(out))
    info = _probe(out)
    video = [s for s in info["streams"] if s["codec_type"] == "video"][0]
    assert video["codec_name"] == "hevc" and video["codec_tag_string"] == "hvc1"
    assert _packets(info) == _packets(_probe(ts))
    assert _decodes_cleanly(out)


@pytest.mark.skipif(not _ffmpeg_has("libx264"), reason="needs ffmpeg with libx264")
def test_real_mov_target_is_quicktime(tmp_path):
    ts, out = tmp_path / "rec.mov.ts", tmp_path / "rec.mov"
    _make_ts(ts, "libx264")
    assert remux_to_mp4(str(ts), str(out))
    assert "mov" in _probe(out)["format"]["format_name"]
    assert _top_level_atoms(out)[0] in ("ftyp", "wide", "moov")

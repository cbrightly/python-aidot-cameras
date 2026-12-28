"""A recording that is played while it is written.

With ``growing`` the .ts of an SD playback can be read from the start at any
time: picture and AAC sound side by side, on the recording's clock. The camera
here is the one of test_sd_playback_whole_sound, sending real H.265 by its
rules, in real time; what is written is read while it grows.
"""

import asyncio
import json
import re
import shutil
import socket
import struct
import subprocess
import threading
import time
from types import SimpleNamespace

import pytest

from aidot_cameras.camera import sd_playback as sp
from aidot_cameras.camera.client import _build_sdes_serve_cmd
from aidot_cameras.camera.sdes import SdesSession
from aidot_cameras.camera.sdes_open import (
    _alloc_ffmpeg_rx_ports,
    _ffmpeg_rx_sdp,
    _MediaHold,
    narrow_sdp_payload_types,
)
from tests.test_sd_playback_whole_sound import START, _pkt

ffmpeg = pytest.mark.skipif(not shutil.which("ffmpeg"), reason="needs ffmpeg")


def _ts(pkt):
    return int.from_bytes(pkt[4:8], "big")


def _seq(pkt):
    return int.from_bytes(pkt[2:4], "big")


def test_both_streams_are_stamped_from_the_first_picture():
    feed = sp.RecordingFeed()
    # Sound comes first, though it belongs 5850 ms into the clip.
    assert feed.take(_pkt(8, 40, 777, START + 5850), 5000) == []
    out = feed.take(_pkt(97, 0, 999, START), 5002)
    assert [port for _, port in out] == [5002, 5000, 5000]
    # ffmpeg starts a stream at its first packet: both at the same instant.
    # (Not at 0, which it takes for no timestamp at all.)
    assert [_ts(p) for p, _ in out] == [90_000, 8000, 8000 + 5850 * 8]
    assert out[1][0][12:] == b"\xd5" * 320
    assert _seq(out[2][0]) == _seq(out[1][0]) + 1
    # A picture 200 ms on, stamped 50 ms on by the camera.
    ((pkt, _),) = feed.take(_pkt(97, 1, 999 + 4500, START + 200), 5002)
    assert _ts(pkt) == 1200 * 90


def test_the_sounds_own_timestamps_are_kept_within_a_pass():
    feed = sp.RecordingFeed()
    feed.take(_pkt(97, 0, 0, START), 5002)
    got = []
    for i, off in enumerate([0, 1, -1, 1, 0]):  # the camera's times, to 1 ms
        out = feed.take(_pkt(8, i, i * 512, START + 2000 + 64 * i + off), 5000)
        got.append(_ts(out[-1][0]))
    assert [b - a for a, b in zip(got, got[1:])] == [512] * 4


def test_silence_goes_out_only_for_a_recording_without_sound():
    now = [100.0]
    feed = sp.RecordingFeed(now=lambda: now[0])
    feed.silence = 5000, 8
    sound = []
    for i in range(300):
        now[0] += 0.05
        out = feed.take(_pkt(97, i, i, START + i * 50), 5002)
        sound += [p for p, port in out if port == 5000]
        if i == 60:
            assert len(sound) == 1  # 3 s: it may still come
    at = [_ts(p) for p in sound]
    assert at == list(range(8000, 8000 + 320 * len(at), 320))
    assert at[-1] >= 14_800 * 8
    # Sound that comes after all goes on from there, not over it.
    assert feed.take(_pkt(8, 7, 0, START + 1000), 5000) == []
    ((pkt, _),) = feed.take(_pkt(8, 8, 512, START + 14_900), 5000)
    assert _ts(pkt) == 15_900 * 8 and _seq(pkt) == _seq(sound[-1]) + 1


def test_silence_does_not_take_the_place_of_a_night_recordings_sound():
    """Its picture is far ahead of its sound, and the rest comes with a seek: a
    break of some seconds in the sending wrote silence over all of that."""
    now = [100.0]
    feed = sp.RecordingFeed(now=lambda: now[0])
    feed.silence = 5000, 8
    for i in range(40):  # 2 s: 8 s of picture, 2 s of sound
        now[0] += 0.05
        feed.take(_pkt(97, i, 1 + i * 4500, START + i * 200), 5002)
        feed.take(_pkt(8, i, i * 400, START + i * 50), 5000)
    now[0] += 5
    out = feed.take(_pkt(97, 40, 1 + 40 * 4500, START + 8000), 5002)
    assert [port for _, port in out] == [5002]
    ((pkt, _),) = feed.take(_pkt(8, 40, 40 * 400, START + 2000), 5000)
    assert _ts(pkt) == 3000 * 8


def test_the_sound_is_ended_with_the_picture():
    feed = sp.RecordingFeed()
    feed.silence = 5000, 8
    assert feed.finish() == []  # nothing came
    for i in range(21):  # 4.2 s of picture, 2 s of sound
        feed.take(_pkt(97, i, 1 + i * 4500, START + i * 200), 5002)
    for i in range(40):
        ((last, _),) = feed.take(_pkt(8, i, i * 400, START + 50 * i + 1), 5000)
    ((pkt, port),) = feed.finish()
    assert port == 5000 and pkt[12:] == b"\xd5" * 320
    assert _ts(pkt) == (1000 + 4200 - 40) * 8 and _seq(pkt) == _seq(last) + 1
    assert feed.finish() == []


def _plain(pt, seq, ts):
    return bytes([0x80, pt]) + struct.pack("!HII", seq, ts & 0xFFFFFFFF, 7) + b"data"


def test_a_camera_without_recording_times_is_taken_at_its_timestamps():
    """Every packet was dropped, and the recording could not be played."""
    feed = sp.RecordingFeed()
    base = 0xFFFFFF00  # wraps on the way
    assert feed.take(_plain(8, 0, 50), 5000) == []  # before the picture
    video, sound = [], []
    for i in range(20):
        video += [_ts(p) for p, port in feed.take(_plain(97, i, base + i * 4500), 5002)]
        out = feed.take(_plain(8, 1 + i, 370 + i * 400), 5000)
        sound += [_ts(p) for p, _ in out]
    assert [b - a for a, b in zip(video, video[1:])] == [4500] * 19
    assert video[0] == 90_000 and sound[0] == 8000  # the silence that leads it
    assert [b - a for a, b in zip(sound[1:], sound[2:])] == [400] * 19


def _annexb_units(path):
    """The access units of an Annex B H.265 file, split at their first slice."""
    data, units, cur = path.read_bytes(), [], []
    for nal in data.replace(b"\0\0\0\1", b"\0\0\1").split(b"\0\0\1")[1:]:
        t = (nal[0] >> 1) & 0x3F
        if (t >= 32 or nal[2] & 0x80) and any((n[0] >> 1) & 0x3F < 32 for n in cur):
            units.append(cur)
            cur = []
        cur.append(nal)
    return [*units, cur]


class Camera:
    """Sends ``units`` as an A001064 does: ``speed`` times too fast with its
    sound in real time, landing on the keyframe at or before a seek, deaf to
    one once it is at the end."""

    def __init__(
        self, sink, units, *, fps, speed, sound=True, stall_at=None, stall=3.0
    ):
        self.sink, self.units, self.step = sink, units, round(1000 / fps)
        self.speed, self.sound = speed, sound
        self.stall_at, self.stall = stall_at, stall
        self.first, self.jump, self.at_end, self.stop = START - 4000, None, False, False
        self.seq, self.ts = {97: 0, 8: 0}, {97: 0, 8: 0}
        self.keys = [
            i for i, u in enumerate(units) if any((n[0] >> 1) & 0x3F == 32 for n in u)
        ]
        self.thread = threading.Thread(target=self.run, daemon=True)

    async def seek(self, offset_s):
        want = START + offset_s * 1000 - self.first
        if not self.at_end:
            self.jump = max(k for k in self.keys if k * self.step <= max(want, 0))

    def _send(self, pt, ms, body, last):
        pkt = _pkt(pt, self.seq[pt], self.ts[pt], ms, body)
        if last and pt == 97:
            pkt = pkt[:1] + bytes([pkt[1] | 0x80]) + pkt[2:]
        self.sink(pkt, pt)
        self.seq[pt] += 1

    def _unit(self, unit, ms):
        parts = []
        for nal in unit:
            if len(nal) <= 1200:
                parts.append(nal)
                continue
            body, t = nal[2:], (nal[0] >> 1) & 0x3F
            cuts = [body[i : i + 1200] for i in range(0, len(body), 1200)]
            for i, cut in enumerate(cuts):
                mark = (i == 0) << 7 | (i == len(cuts) - 1) << 6
                parts.append(bytes([nal[0] & 0x81 | 98, nal[1], mark | t]) + cut)
        for i, part in enumerate(parts):
            self._send(97, ms, part, i == len(parts) - 1)
        self.ts[97] += 90000 // 20

    def run(self):
        at = 0
        while not self.stop:
            began, start, sound_ms = time.monotonic(), at, at * self.step + 2060
            stalled = 0.0
            while self.jump is None and not self.stop and at < len(self.units):
                if self.stall_at is not None and at >= self.stall_at:
                    self.stall_at = None
                    time.sleep(self.stall)
                    stalled = self.stall
                gone = (time.monotonic() - began - stalled) * 1000
                while (at - start) * self.step / self.speed <= gone:
                    if at >= len(self.units):
                        break
                    self._unit(self.units[at], self.first + at * self.step)
                    at += 1
                while (
                    self.sound
                    and sound_ms - start * self.step - 2060 <= gone
                    and sound_ms <= len(self.units) * self.step - 64
                ):
                    self._send(8, self.first + sound_ms, b"\x55\x2a" * 256, True)
                    sound_ms, self.ts[8] = sound_ms + 64, self.ts[8] + 512
                time.sleep(0.005)
            if self.jump is None:
                self.at_end = True
                self.sink(_pkt(97, self.seq[97], 0, sp.FRAME_TIME_END), 97)
                return
            at, self.jump = self.jump, None


def _probe(path):
    out = subprocess.run(
        ["ffprobe", "-v", "error", "-show_entries"]
        + ["packet=codec_type,pts_time,duration_time", "-of", "json", str(path)],
        capture_output=True,
        text=True,
    ).stdout
    at = {"video": [], "audio": []}
    for p in json.loads(out or "{}").get("packets", []):
        if "pts_time" in p:
            at[p["codec_type"]].append(float(p["pts_time"]))
    return at


def _play(tmp_path, *, seconds, fps, speed, **camera):
    """A playback of ``seconds``: what the file held each second, and at last."""
    src, ts = tmp_path / "a.hevc", tmp_path / "a.ts"
    make = ["ffmpeg", "-v", "error", "-y", "-f", "lavfi", "-i"]
    make += [f"testsrc2=s=320x180:r={fps}:d={seconds}", "-c:v", "libx265"]
    make += ["-preset", "ultrafast", "-bf", "0", "-x265-params"]
    keep = f"log-level=error:keyint={4 * fps}:min-keyint={4 * fps}:repeat-headers=1"
    subprocess.run([*make, keep, "-f", "hevc", str(src)], check=True)
    units = _annexb_units(src)
    assert len(units) == seconds * fps

    aport, vport = _alloc_ffmpeg_rx_ports()
    sdp = tmp_path / "a.sdp"
    text = _ffmpeg_rx_sdp(
        ts=1, audio_port=aport, video_port=vport, conn_ip="127.0.0.1", session_name="t"
    )
    sdp.write_text(narrow_sdp_payload_types(text, 97, 8))
    cmd = _build_sdes_serve_cmd(
        sdp_path=str(sdp),
        output_path=str(ts),
        max_seconds=120,
        keep_probe_packets=True,
        growing=True,
    )
    hold = _MediaHold(whole_sound=True, growing=True)
    hold.feed.silence = aport, 8
    sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    said = tmp_path / "ffmpeg.log"
    with said.open("wb") as log:
        writer = subprocess.Popen(cmd, stdin=subprocess.DEVNULL, stderr=log)

    def sink(pkt, pt):
        hold.send(sock, pkt, aport if pt == 8 else vport, pace=time.sleep)

    cam = Camera(sink, units, fps=fps, speed=speed, **camera)
    grown = []

    async def run():
        cam.thread.start()
        began = time.monotonic()
        await asyncio.sleep(0.5)
        hold.release()
        gather = asyncio.ensure_future(
            sp.gather_sound(cam.seek, hold.clock, START, lambda: seconds)
        )
        while not (gather.done() and hold.clock.ended):
            await asyncio.sleep(1)
            at = await asyncio.to_thread(_probe, ts)
            ends = [max(v, default=0.0) for v in at.values()]
            grown.append((round(time.monotonic() - began, 1), *ends))
            assert time.monotonic() - began < 3 * seconds + 20
        session = SimpleNamespace(
            _proc=writer, _sdp_path=str(sdp), _playback_feed=hold.feed
        )
        session._end_input = SdesSession._end_input.__get__(session)
        await SdesSession._end_playback_writer(session)

    try:
        asyncio.run(run())
        assert writer.poll() == 0, said.read_text()[-2000:]
        # Every recording left this in the log: the first picture had none.
        assert "Timestamps are unset" not in said.read_text()
    finally:
        cam.stop = True
        writer.kill()
        sock.close()
    return grown, _probe(ts), ts


def _check_whole(at, ts, seconds, fps):
    video, sound = at["video"], at["audio"]
    assert len(video) == seconds * fps
    base = video[0]
    assert [round((v - base) * fps) for v in video] == list(range(seconds * fps))
    # Sound from the first picture to the end of the last, without a break.
    assert abs(sound[0] - base) < 0.1
    assert sound[-1] - base == pytest.approx(seconds, abs=0.1)
    assert max(b - a for a, b in zip(sound, sound[1:])) < 0.05
    bad = subprocess.run(
        ["ffmpeg", "-v", "error", "-i", str(ts), "-f", "null", "-"],
        capture_output=True,
        text=True,
    ).stderr
    assert not bad, bad[:400]


@ffmpeg
def test_a_night_recording_can_be_watched_from_the_first_seconds(tmp_path):
    # Its sending breaks off for 5 s, 6 s into the picture.
    grown, at, ts = _play(tmp_path, seconds=40, fps=5, speed=4, stall_at=30, stall=5)
    _check_whole(at, ts, 40, 5)
    # Started 8 s after the open, a player never catches up with the file.
    for wall, video, sound in grown:
        if 13 <= wall:
            assert min(video, sound) - 1.4 >= min(wall - 13, 34), grown
    # And it is the camera's sound, not silence in its place.
    quiet = subprocess.run(
        ["ffmpeg", "-i", str(ts), "-af", "silencedetect=n=-50dB:d=1.5"]
        + ["-vn", "-f", "null", "-"],
        capture_output=True,
        text=True,
    ).stderr
    silent = [float(x) for x in re.findall(r"silence_duration: ([0-9.]+)", quiet)]
    # 2 s before it starts, a hole near the end, and from its end on.
    assert sum(silent) < 9 and max(silent) < 4.5, silent


@ffmpeg
@pytest.mark.parametrize("sound,stall_at", [(True, None), (True, 100), (False, None)])
def test_a_daytime_recording_grows_as_it_plays(tmp_path, sound, stall_at):
    grown, at, ts = _play(
        tmp_path, seconds=16, fps=20, speed=1, sound=sound, stall_at=stall_at
    )
    _check_whole(at, ts, 16, 20)
    behind = 6 + 3 * (stall_at is not None)
    for wall, video, sound_to in grown:
        if wall <= 16:
            assert min(video, sound_to) - 1.4 >= wall - behind, grown

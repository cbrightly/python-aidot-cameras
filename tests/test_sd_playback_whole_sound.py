"""All of a night recording's sound, not the first quarter.

An A001064 sends a night recording's video four times as fast as it was made
and its sound in real time, and stops the sound when the video has run out. A
seek starts both again (measured 2026-12-24 over 38 seeks: the video lands on
the last keyframe at or before the time asked for, the sound starts 2.05-2.09 s
after it). ``whole_sound`` goes back until the sound is had, and passes on only
what is new. The camera here behaves as that one did, ten times as fast.
"""

import asyncio
import shutil
import socket
import subprocess
import threading
import time
from types import SimpleNamespace

import pytest

from aidot_cameras.camera import sd_playback as sp
from aidot_cameras.camera.client import _build_sdes_serve_cmd
from aidot_cameras.camera.sd_events import SdEvent
from aidot_cameras.camera.sdes import SdesSession
from aidot_cameras.camera.sdes_open import _MediaHold
from tests.test_sd_playback_clock import _rtp

RECORD = SdEvent(2026, 12, 24, 6, 0, 0, 1, 1, 0)
START = sp.record_start_ms(RECORD)
_PAYLOAD = len(b"payload")
IRAP, DELTA = b"\x40\x01vps..", b"\x02\x01dlt.."


def _pkt(pt, seq, ts, ms, body=b"payload"):
    return _rtp(pt, seq & 0xFFFF, ts & 0xFFFFFFFF, ms)[:-_PAYLOAD] + body


class NightCamera:
    """60 s made at 5 fps, a keyframe every 4 s, sent at 4x with its sound. Once
    at the end it stays there."""

    LAG_MS = 2060

    def __init__(
        self, sink, *, first_ms=START - 1400, length_s=60, short_ms=0, rate=10.0
    ):
        self.sink, self.first, self.rate = sink, first_ms, rate
        self.length_ms, self.short_ms = length_s * 1000, short_ms
        self.vseq = self.aseq = 60_000  # wraps on the way
        self.vts, self.ats = 4_294_000_000, 50
        self.landings, self.stop, self.at_end = [], False, False
        self.late = None
        self._from, self._lock = 0, threading.Lock()
        self._thread = threading.Thread(target=self._run, daemon=True)

    def start(self):
        self._thread.start()
        return self

    async def seek(self, offset_s):
        assert offset_s == int(offset_s)
        want = START + offset_s * 1000 - self.first
        with self._lock:
            if self.at_end:
                return
            self._from = max(k for k in range(0, 60_000, 4000) if k <= max(want, 0))
            self.landings.append(self._from)

    def _run(self):
        while not self.stop:
            with self._lock:
                at, self._from = self._from, None
            if at is None:
                time.sleep(0.002)
                continue
            self._pass(at)

    def _pass(self, at):
        lag = 6000 if at == 0 and not self.landings else self.LAG_MS
        began, v, a = time.monotonic(), at, at + lag
        while self._from is None and not self.stop:
            gone_ms = (time.monotonic() - began) * 1000 * self.rate
            while v < self.length_ms - self.short_ms and (v - at) / 4 <= gone_ms:
                for n in range(3):
                    body = IRAP if v % 4000 == 0 and n == 0 else DELTA
                    pkt = _pkt(97, self.vseq, self.vts, self.first + v, body)
                    self.vseq += 1
                    if n == 2:  # comes late: after the next frame, or seek
                        pkt, self.late = self.late, pkt
                    if pkt:
                        self.sink(pkt)
                v, self.vts = v + 200, self.vts + 4500
            if v >= self.length_ms - self.short_ms:
                self.at_end = True
                self.sink(_pkt(97, self.vseq, self.vts, sp.FRAME_TIME_END))
                self.vseq += 1
                return
            while a - at - lag <= gone_ms:
                self.sink(_pkt(8, self.aseq, self.ats, self.first + a))
                self.aseq, a, self.ats = self.aseq + 1, a + 64, self.ats + 512
            time.sleep(0.001)


def _play(monkeypatch, **camera):
    """One recording gathered; what was passed on: (pt, seq, ts, ms)."""
    monkeypatch.setattr(sp, "_VIDEO_QUIET_S", 0.3)
    out, clock = [], sp.PlaybackClock(whole_sound=True)

    def sink(pkt):
        if not clock.end_mark(pkt) and (pkt := clock.stitch(pkt)) is not None:
            ms = sp.frame_time_ms(sp.rtp_extension(pkt, sp.EXT_FRAME_TIME_ID))
            seq, ts = int.from_bytes(pkt[2:4], "big"), int.from_bytes(pkt[4:8], "big")
            out.append((pkt[1] & 0x7F, seq, ts, ms))

    cam = NightCamera(sink, **camera).start()
    # The camera runs ten times as fast, and so does what is judged by speed.
    speed = sp.PlaybackClock.video_speed.fget
    monkeypatch.setattr(
        sp.PlaybackClock, "video_speed", property(lambda s: speed(s) / 10)
    )
    try:
        seeks = asyncio.run(
            asyncio.wait_for(
                sp.gather_sound(
                    cam.seek, clock, START, lambda: 60, poll_s=0.002, limit_s=30
                ),
                40,
            )
        )
    finally:
        cam.stop = True
    return cam, clock, out, seeks


@pytest.mark.parametrize(
    "lead_ms,short_ms", [(5400, 0), (3300, 1400), (4000, 0), (-300, 1400)]
)
def test_the_sound_reaches_the_end_of_a_night_recording(monkeypatch, lead_ms, short_ms):
    """Wherever the video begins against the time the list gives, and though
    it ends short of the length the camera gives."""
    cam, clock, out, seeks = _play(
        monkeypatch, first_ms=START - lead_ms, short_ms=short_ms
    )
    sound = [(ms - cam.first) / 1000 for pt, _, _, ms in out if pt == 8]
    assert 5 <= seeks <= 12
    assert cam.landings == sorted(set(cam.landings))  # none twice
    assert sound[-1] > 55
    assert len(sound) * 0.064 > 45  # of the 54 s there are; 15 without
    # In order, each piece once; the only holes are at the very end.
    assert sound == sorted(set(sound))
    holes = [b - a for a, b in zip(sound, sound[1:]) if b - a > 0.1]
    assert sum(holes) < 5 and all(h < 2.5 for h in holes)
    # Numbered without a break, and stamped by the recording's own time.
    for pt, per_ms in ((8, 8), (97, 22.5)):
        rows = [r for r in out if r[0] == pt]
        base = rows[0][1]
        rows.sort(key=lambda r: (r[1] - base) & 0xFFFF)
        assert all((b[1] - a[1]) & 0xFFFF == 1 for a, b in zip(rows, rows[1:]))
        first = rows[0]
        for _, _, ts, ms in rows:
            moved = (ts - first[2]) & 0xFFFFFFFF
            assert moved == pytest.approx((ms - first[3]) * per_ms, abs=8)
    # The video once only, all of it.
    video = [ms for pt, _, _, ms in out if pt == 97]
    assert len(video) in (n := 3 * (300 - short_ms // 200), n - 1)
    timing = clock.timing()
    assert timing["audio"] == (pytest.approx(1.0, abs=0.001), pytest.approx(6.0))
    assert timing["video"][0] == pytest.approx(4.0, abs=0.02)


def test_a_recording_sent_in_real_time_is_left_alone(monkeypatch):
    clock, asked = sp.PlaybackClock(whole_sound=True), []

    async def seek(offset_s):
        asked.append(offset_s)

    began = 100.0
    for i in range(150):
        clock._now = lambda i=i: began + i * 0.0666
        clock.stitch(_pkt(97, i, i * 6000, START + i * 67, IRAP if i == 0 else DELTA))
        clock.stitch(_pkt(8, i, i * 512, START + i * 64))
    clock.ended = True
    assert asyncio.run(sp.gather_sound(seek, clock, START, lambda: 10, limit_s=2)) == 0
    assert not asked


def test_a_camera_that_does_not_go_back_ends_it(monkeypatch):
    monkeypatch.setattr(sp, "_LANDING_S", 0.2)
    clock, asked = sp.PlaybackClock(whole_sound=True), []

    async def seek(offset_s):
        asked.append(offset_s)

    for i in range(300):
        clock._now = lambda i=i: 100 + i * 0.05
        body = IRAP if i % 20 == 0 else DELTA
        clock.stitch(_pkt(97, i, i * 4500, START + i * 200, body))
    for i in range(140):
        clock.stitch(_pkt(8, i, i * 512, START + 6000 + i * 64))
    clock.video_came = time.monotonic()
    began = time.monotonic()
    gather = sp.gather_sound(seek, clock, START, lambda: 60, limit_s=20)
    assert asyncio.run(gather) == 1
    assert len(asked) == 1 and time.monotonic() - began < 3


@pytest.mark.parametrize("sound", [True, False])
def test_a_stall_or_a_pause_is_not_the_end(monkeypatch, sound):
    """1.5 s without a picture, 3 s into the clip: it was reported whole."""
    monkeypatch.setattr(sp, "_VIDEO_QUIET_S", 0.05)
    clock = sp.PlaybackClock(whole_sound=True)

    async def run():
        for i in range(45):
            body = IRAP if i == 0 else DELTA
            clock.stitch(_pkt(97, i, i * 6000, START + i * 67, body))
            if sound:
                clock.stitch(_pkt(8, i, i * 512, START + i * 64))
        gather = asyncio.ensure_future(
            sp.gather_sound(None, clock, START, lambda: 60, limit_s=0.1, poll_s=0.01)
        )
        await asyncio.sleep(0.4)
        assert not gather.done() and not clock.ended
        clock.ended = True
        return await asyncio.wait_for(gather, 1)

    assert asyncio.run(run()) == 0


def test_a_callers_own_seek_is_served_as_it_comes():
    clock = sp.PlaybackClock()
    ahead = [_pkt(97, i, i * 4500, START + i * 200) for i in range(50)]
    again = [_pkt(97, 50 + i, (50 + i) * 4500, START + i * 200) for i in range(50)]
    assert [clock.stitch(p) for p in ahead + again] == ahead + again


def test_a_packet_sent_again_late_belongs_to_its_own_pass():
    """Lost before the seek, repeated after it landed."""
    clock = sp.PlaybackClock(whole_sound=True)
    late = _pkt(8, 5, 5 * 512, START + 5 * 64)
    for i in [0, 1, 2, 3, 4, 6, 7, 8]:
        clock.stitch(_pkt(8, i, i * 512, START + i * 64))
    assert clock.stitch(_pkt(8, 9, 9 * 512, START + 6 * 64)) is None  # landed
    assert clock.stitch(late) == late
    new = clock.stitch(_pkt(8, 12, 12 * 512, START + 9 * 64))
    assert int.from_bytes(new[2:4], "big") == 9
    assert int.from_bytes(new[4:8], "big") == 9 * 512


def test_the_hold_passes_on_only_what_is_new():
    sent = []

    class Sock:
        def sendto(self, pkt, addr):
            sent.append(int.from_bytes(pkt[2:4], "big"))

    hold = _MediaHold(whole_sound=True)
    hold.release()
    for i in range(4):
        hold.send(Sock(), _pkt(8, i, i * 512, START + i * 64), 5000)
    for i in range(4):
        hold.send(Sock(), _pkt(8, 4 + i, (4 + i) * 512, START + (2 + i) * 64), 5000)
    assert sent == [0, 1, 2, 3, 4, 5]


@pytest.mark.parametrize(
    "sound_ms,expected",
    [
        (20_300, 16_000),  # 18.1 s joins; the keyframe at 20 s would not
        (47_500, 44_000),
        (49_800, 48_000),  # 44 s ends where we are: a small hole, and more
        (56_000, 56_000),
        (58_700, None),
    ],
)
def test_which_keyframe_the_next_pass_starts_from(sound_ms, expected):
    keys = list(range(0, 60_000, 4000))
    assert sp.next_sound_seek(keys, sound_ms, 60_000, 4.0) == expected
    assert sp.next_sound_seek(keys, sound_ms, 60_000, 1.0) is None


@pytest.mark.skipif(not shutil.which("ffmpeg"), reason="needs ffmpeg")
def test_sound_after_the_last_picture_is_in_the_file_when_it_is_stopped(tmp_path):
    """The command the open runs, stopped as a session is: 12 s of sound alone.
    ffmpeg had to be killed, and the last 10 s of it were lost."""
    socks = [socket.socket(socket.AF_INET, socket.SOCK_DGRAM) for _ in range(2)]
    for s in socks:
        s.bind(("127.0.0.1", 0))
    vport, aport = (s.getsockname()[1] for s in socks)
    for s in socks:
        s.close()
    sdp, ts = tmp_path / "a.sdp", tmp_path / "a.ts"
    sdp.write_text(
        "v=0\no=- 0 0 IN IP4 127.0.0.1\ns=-\nc=IN IP4 127.0.0.1\nt=0 0\n"
        f"m=audio {aport} RTP/AVP 8\na=rtpmap:8 PCMA/8000\n"
        f"m=video {vport} RTP/AVP 32\na=rtpmap:32 MPV/90000\n"
    )
    cmd = _build_sdes_serve_cmd(
        sdp_path=str(sdp),
        output_path=str(ts),
        max_seconds=60,
        keep_probe_packets=True,
    )
    writer = subprocess.Popen(cmd, stdin=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    out = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    try:
        time.sleep(1)
        video = ["ffmpeg", "-v", "error", "-re", "-f", "lavfi", "-i"]
        video += ["testsrc=s=64x48:r=25:d=3", "-c:v", "mpeg2video", "-f", "rtp"]
        sender = subprocess.Popen([*video, f"rtp://127.0.0.1:{vport}"])
        began = time.monotonic()
        for i in range(15 * 25):
            hdr = bytes([0x80, 8]) + i.to_bytes(2, "big") + (i * 320).to_bytes(4, "big")
            out.sendto(hdr + b"\0\0\0\1" + b"\xd5" * 320, ("127.0.0.1", aport))
            time.sleep(max(0, began + (i + 1) / 25 - time.monotonic()))
        sender.wait(5)
        session = SimpleNamespace(_proc=writer, _sdp_path=str(sdp))
        asyncio.run(SdesSession._end_playback_writer(session))
        assert writer.poll() == 0
    finally:
        writer.kill()
        out.close()
    probe = ["ffprobe", "-v", "error", "-show_entries", "packet=codec_type,pts_time"]
    rows = subprocess.run(
        [*probe, "-of", "csv=p=0", str(ts)], capture_output=True, text=True, check=True
    ).stdout.split()
    at = {"video": [], "data": []}
    for kind, pts in (r.split(",")[:2] for r in rows):
        at["video" if kind == "video" else "data"].append(float(pts))
    assert at["data"][-1] - at["video"][-1] > 9


@pytest.mark.skipif(not shutil.which("ffmpeg"), reason="needs ffmpeg")
def test_sound_that_came_after_all_the_video_is_sorted_back_in(tmp_path):
    """Players read a file in order: 40 s of sound after the last picture is
    as good as none."""
    src, dst = tmp_path / "a.ts", tmp_path / "b.ts"
    make = ["ffmpeg", "-v", "error", "-y", "-f", "lavfi", "-i"]
    make += ["testsrc=s=64x48:r=20:d=15", "-f", "lavfi", "-i", "sine=d=60"]
    make += ["-c:v", "mpeg2video", "-c:a", "aac", "-max_interleave_delta", "1"]
    subprocess.run([*make, str(src)], check=True)
    timing = {"video": (4.0, 0.0), "audio": (1.0, 0.0)}
    subprocess.run(sp.retime_argv("ffmpeg", str(src), str(dst), timing), check=True)
    probe = ["ffprobe", "-v", "error", "-show_entries", "packet=codec_type,pts_time"]
    rows = subprocess.run(
        [*probe, "-of", "csv=p=0", str(dst)], capture_output=True, text=True, check=True
    ).stdout.split()
    at = {"video": 0.0, "audio": 0.0}
    apart = 0.0
    for kind, pts in (r.split(",")[:2] for r in rows):
        at[kind] = float(pts)
        apart = max(apart, abs(at["video"] - at["audio"]))
    assert at["video"] > 58 and at["audio"] > 58
    assert apart < 3

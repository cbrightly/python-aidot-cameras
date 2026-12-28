"""Recordings played one after the other on one session.

The camera here is a card with several recordings behind the real bridge: SRTP
over loopback, real H.265 and G.711 with the recording time in every packet, one
run of sequence numbers for the whole session, and PLAY_START, PLAY_END and seek
as the firmware has them. What is checked is what real ffmpeg wrote.
"""

import ast
import asyncio
import json
import logging
import shutil
import socket
import struct
import subprocess
import threading
import time
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest

from aidot_cameras.camera import sd_next
from aidot_cameras.camera import sd_playback as sp
from aidot_cameras.camera.client import _build_sdes_serve_cmd
from aidot_cameras.camera.protocol import AvioResponseRouter, avio_header
from aidot_cameras.camera.sd_events import SdEvent
from aidot_cameras.camera.sdes import SdesSession
from aidot_cameras.camera.sdes_open import (
    _alloc_ffmpeg_rx_ports,
    _ffmpeg_rx_sdp,
    _new_media_hold,
    _sdes_recording_target,
    _start_serve_stderr_drain,
    make_sdes_bridge,
    narrow_sdp_payload_types,
)
from aidot_cameras.camera.webrtc import WebRTCSession
from aidot_cameras.exceptions import AidotSdPlaybackUnavailable
from tests.ast_guards import calls_to, module_tree
from tests.test_sd_playback_growing import Camera, _annexb_units
from tests.test_sd_playback_whole_sound import DELTA, IRAP, _pkt
from tests.test_sdes_dedup import _bridge_kwargs, _srtp_pair, _udp

ffmpeg = pytest.mark.skipif(not shutil.which("ffmpeg"), reason="needs ffmpeg")

A = SdEvent(2026, 12, 24, 6, 0, 0, 1, 1, 0)
B = SdEvent(2026, 12, 24, 5, 0, 0, 1, 1, 0)
C = SdEvent(2026, 12, 24, 7, 0, 0, 1, 1, 0)
START_A, START_B = sp.record_start_ms(A), sp.record_start_ms(B)
END = sp.FRAME_TIME_END


# --- whose packet it is ----------------------------------------------------- #


def _filter(record=B, old=A, newest=None, **kw):
    at = sp.record_start_ms(old) + 20_000
    return sd_next.StrayFilter(
        record, old, {97: (100, at), 8: (500, at)} if newest is None else newest, **kw
    )


def test_a_packet_of_the_old_recording_is_not_taken_whenever_it_comes():
    f = _filter()
    assert not f.admit(_pkt(97, 101, 0, START_A + 20_050, IRAP))
    assert f.admit(_pkt(97, 102, 0, START_B - 4000, IRAP)) and f.begun
    # Sent before it, arriving after.
    assert not f.admit(_pkt(97, 101, 0, START_A + 20_050))
    assert not f.admit(_pkt(97, 90, 0, START_A + 19_000))
    assert not f.admit(_pkt(8, 501, 0, START_A + 20_060))
    assert f.admit(_pkt(8, 502, 0, START_B - 3900))
    assert f.admit(_pkt(97, 103, 0, START_B - 3950))


def test_an_end_mark_of_the_old_recording_does_not_end_the_new_one():
    f = _filter(old_ended=True)
    assert not f.admit(_pkt(97, 101, 0, END))
    assert f.admit(_pkt(97, 103, 0, START_B, IRAP))
    assert not f.admit(_pkt(97, 102, 0, END))  # sent before it
    assert not f.admit(_pkt(8, 501, 0, END))  # its sound has not begun
    assert f.admit(_pkt(97, 104, 0, END))


def test_the_parts_of_the_first_picture_may_come_in_any_order():
    f = _filter()
    assert f.admit(_pkt(97, 104, 0, START_B, IRAP))
    assert f.admit(_pkt(97, 102, 0, START_B, IRAP))
    assert f.admit(_pkt(97, 103, 0, START_B, IRAP))
    assert not f.admit(_pkt(97, 101, 0, START_B - 50))


def test_numbers_that_wrap_and_a_long_recording():
    f = _filter(newest={97: (65_530, START_A), 8: (3, START_A)})
    for i in range(140_000):
        assert f.admit(_pkt(97, 65_531 + i, 0, START_B + 50 * i, IRAP)), i
    # Back to a number from before the change, one lap on.
    assert f.admit(_pkt(97, 65_520, 0, START_B + 1, DELTA))


@pytest.mark.parametrize("ended", [True, False])
def test_the_same_recording_again_begins_at_its_first_picture(ended):
    f = _filter(record=A, old_length_s=60, old_ended=ended)
    # What was on its way: the old run going on, a keyframe among it.
    if not ended:
        for i in range(1, 6):
            body = IRAP if i == 3 else DELTA
            assert not f.admit(_pkt(97, 100 + i, 0, START_A + 20_000 + 50 * i, body))
        assert not f.admit(_pkt(8, 501, 0, START_A + 20_064))
    assert f.admit(_pkt(97, 110, 0, START_A - 4000, IRAP))
    assert f.admit(_pkt(97, 111, 0, START_A - 3950, DELTA))
    assert f.admit(_pkt(8, 510, 0, START_A - 3950))


def test_one_that_begins_in_the_last_seconds_of_the_other():
    next_up = A._replace(minute=1)  # its first picture 4 s before that
    begins = sp.record_start_ms(next_up) - 4000
    f = _filter(
        record=next_up, newest={97: (100, begins + 3000)}, old_length_s=60
    )  # fmt: skip
    assert not f.admit(_pkt(97, 101, 0, begins + 3050, IRAP))
    assert f.admit(_pkt(97, 102, 0, begins, IRAP))


def test_a_first_packet_that_was_lost_is_taken_when_it_comes_again():
    f = _filter(record=A, old_length_s=60)
    assert not f.admit(_pkt(97, 111, 0, START_A - 4000, DELTA))
    assert not f.admit(_pkt(97, 112, 0, START_A - 3950, DELTA))
    assert f.admit(_pkt(97, 110, 0, START_A - 4000, IRAP))


def test_two_changes_in_a_row_remember_the_first():
    one = _filter()
    f = sd_next.StrayFilter(C, B, {97: (200, START_B)}, before=one)
    assert not f.admit(_pkt(8, 499, 0, START_A + 19_900))
    assert not f.admit(_pkt(97, 199, 0, START_A + 19_900))
    assert f.admit(_pkt(97, 201, 0, sp.record_start_ms(C), IRAP))
    assert not f.answers(sp.PLAY_START)(_reply(sp.PLAY_START, A))


def _reply(command, record, length=9):
    when = sp._pack_stimeday(*sp._record_ymdhms(record))
    payload = struct.pack("<III", command, 0, length) + when
    return SimpleNamespace(payload=payload)


def test_a_late_reply_is_not_the_new_recordings():
    f = _filter()
    start, end = f.answers(sp.PLAY_START), f.answers(sp.PLAY_END)
    assert not start(_reply(sp.PLAY_START, A)) and start(_reply(sp.PLAY_START, B))
    assert not start(_reply(sp.PLAY_END, B))
    assert not end(_reply(sp.PLAY_END, B))  # nothing of it has come yet
    f.admit(_pkt(97, 102, 0, START_B, IRAP))
    assert not end(_reply(sp.PLAY_END, A)) and end(_reply(sp.PLAY_END, B))


def test_the_channel_goes_round():
    seen, ch = [], 1
    for _ in range(27):
        seen.append(ch)
        ch = sd_next.next_sd_channel(ch)
    assert seen == [*range(1, 27), 1]


# --- a card behind the real bridge ------------------------------------------ #


@pytest.fixture(scope="module")
def clips(tmp_path_factory):
    """Each recording's access units, frame rate and picture width."""
    folder = tmp_path_factory.mktemp("card")
    out = {}
    for record, seconds, fps, size in (
        (A, 4, 10, "320x180"),
        (B, 6, 5, "256x144"),
        (C, 20, 5, "192x108"),
    ):
        src = folder / f"{record.hour}.hevc"
        make = ["ffmpeg", "-v", "error", "-y", "-f", "lavfi", "-i"]
        make += [f"testsrc2=s={size}:r={fps}:d={seconds}", "-c:v", "libx265"]
        make += ["-preset", "ultrafast", "-bf", "0", "-x265-params"]
        keep = f"log-level=error:keyint={2 * fps}:min-keyint={2 * fps}"
        subprocess.run(
            [*make, keep + ":repeat-headers=1", "-f", "hevc", str(src)], check=True
        )
        units = _annexb_units(src)
        assert len(units) == seconds * fps
        width = int(size.split("x")[0])
        out[record[:6]] = SimpleNamespace(
            units=units, fps=fps, width=width, seconds=seconds
        )
    return out


HALT = object()


class Card(Camera):
    """A camera's card: PLAY_START plays a recording of it, whatever was on."""

    SSRC = {97: 0x51, 8: 0x52}

    def __init__(self, clips, bridge_addr, tx, router):
        super().__init__(self._out, [], fps=10, speed=1)
        # ffmpeg takes a timestamp of 0 for none.
        self.ts = {97: 90_000, 8: 8000}
        self.clips, self.to, self.tx, self.router = clips, bridge_addr, tx, router
        self.sock = _udp()
        self.commands, self.speeds = [], {}
        self.deaf = self.offline = False  # to PLAY_START; to every command
        self.delay = 0.05
        self.reply_after = 0.1
        self.order = threading.Event()
        self.playing, self.next = None, None
        self.mute = False  # does not answer PLAY_STOP
        self.last = {}
        self.thread = threading.Thread(target=self.serve, daemon=True)
        self.thread.start()

    def _out(self, pkt, pt):
        pkt = pkt[:8] + struct.pack("!I", self.SSRC[pt]) + pkt[12:]
        self.last[pt] = pkt
        self.sock.sendto(self.tx.protect(pkt), self.to)

    def say(self, command, record, length=0):
        payload = _reply(command, record, length).payload
        self.router.dispatch(avio_header(9, 0x31B, 0, len(payload), 0) + payload)

    def command(self, cmd, payload):
        if self.offline:
            return False
        _zero, what, _param = struct.unpack_from("<III", payload)
        y, mo, d, _w, h, mi, s = struct.unpack_from("<HBBBBBB", payload, 12)
        record = SdEvent(y, mo, d, h, mi, s, 1, 1, 0)
        self.commands.append((what, record[:6], payload[20]))
        if what == sp.PLAY_SEEKTIME:
            want = sp.record_start_ms(record) - self.first
            if not self.at_end:
                keys = [k for k in self.keys if k * self.step <= max(want, 0)]
                self.jump = max(keys)
        elif what == sp.PLAY_START and not self.deaf:
            self.next = record
            self.order.set()
        elif what == sp.PLAY_STOP:
            self.next = HALT
            self.order.set()
            if not self.mute:
                self.say(sp.PLAY_STOP, record)
        return True

    def serve(self):
        while True:
            self.order.wait()
            self.order.clear()
            if self.next is None:
                return
            time.sleep(self.delay)
            if (record := self.next) is None:
                return
            if record is HALT:
                continue
            clip = self.clips[record[:6]]
            self.playing, self.units = record, clip.units
            self.step, self.speed = round(1000 / clip.fps), self.speeds.get(record, 1)
            self.first = sp.record_start_ms(record) - 1000
            self.keys = [
                i
                for i, u in enumerate(clip.units)
                if any((n[0] >> 1) & 0x3F == 32 for n in u)
            ]
            self.jump, self.at_end = None, False
            threading.Timer(
                self.reply_after, self.say, (sp.PLAY_START, record, clip.seconds)
            ).start()
            self.play(record)

    def play(self, record):
        at = 0
        while not self.order.is_set():
            began, start, sound_ms = time.monotonic(), at, at * self.step
            while self.jump is None and not self.order.is_set():
                gone = (time.monotonic() - began) * 1000
                while (at - start) * self.step / self.speed <= gone:
                    if at >= len(self.units):
                        break
                    self._unit(self.units[at], self.first + at * self.step)
                    at += 1
                while (
                    sound_ms - start * self.step <= gone
                    and sound_ms <= len(self.units) * self.step - 64
                ):
                    self._send(8, self.first + sound_ms, b"\x55\x2a" * 256, True)
                    sound_ms, self.ts[8] = sound_ms + 64, self.ts[8] + 512
                if at >= len(self.units) and gone >= (at - start) * (
                    self.step / self.speed
                ):
                    self.at_end = True
                    self._send(97, END, b"", False)
                    self.say(sp.PLAY_END, record)
                    return
                time.sleep(0.005)
            if self.jump is None:
                return
            at, self.jump = self.jump, None

    def close(self):
        self.next = None
        self.order.set()
        self.thread.join(5)
        self.sock.close()


class Rig:
    """A session as the open hands it out, on a Card."""

    def __init__(self, tmp_path, clips):
        self.dir, self.procs, self.resent = tmp_path, [], []
        tx, build_rx, key = _srtp_pair()
        self.media, self.other = _udp(), _udp()
        self.router, self.holder = AvioResponseRouter(), [None]
        self.card = Card(clips, self.media.getsockname(), tx, self.router)
        self.ports = _alloc_ffmpeg_rx_ports()
        self.sdp = tmp_path / "session.sdp"
        self.sdp_text = _ffmpeg_rx_sdp(
            ts=1,
            audio_port=self.ports[0],
            video_port=self.ports[1],
            conn_ip="127.0.0.1",
            session_name="t",
        )
        self.sdp.write_text(narrow_sdp_payload_types(self.sdp_text, 97, 8))
        self.counts, self.progress, self.ice = [0, 0], [0.0], [0.0]
        self.video_pt, self.audio_pt = [None], [None]
        self.teardown, self.sctp, self.said = [False], {"state": "DONE"}, []
        self.relay = sd_next.MediaRelay(None)
        nothing = lambda *_a, **_k: None  # noqa: E731
        self.bridge_fn = make_sdes_bridge(
            **_bridge_kwargs(
                _audio_sock=self.media,
                _video_sock=self.other,
                _socket_br=socket,
                _abort_chan=[None],
                _cmd_chan=[None],
                _answer_pt_kinds={97: "video", 8: "audio"},
                _answer_video_pt=[97],
                _avio_responses=self.router,
                _bridge_turn_ips=set(),
                _bridge_uc_info={"sent": True},
                _first_audio_pt=self.audio_pt,
                _first_video_pt=self.video_pt,
                _ice_progress=self.ice,
                _lo_audio_port=self.ports[0],
                _lo_video_port=self.ports[1],
                _media_counts=self.counts,
                _media_path=[None],
                _media_progress=self.progress,
                _our_tx_srtp_key_audio=key,
                _proc_holder=self.holder,
                _relay_addrs={},
                _sctp=self.sctp,
                _status=self.said.append,
                _teardown_holder=self.teardown,
                _trace=nothing,
                _turn_install_permissions=nothing,
                _turn_refresh_allocation=nothing,
                _turn_send_indication=nothing,
                _build_srtp_rx=build_rx,
                _on_srtp_rx_built=nothing,
                _on_srtp_rx_error=nothing,
                get_srtp_key_audio=lambda: key,
                get_cam_key_audio=lambda: key,
                get_dc_answer_has_app=lambda: True,
                _session_mode=2,
                _media_hold=self.relay,
            )
        )
        self.bridge = threading.Thread(target=self.bridge_fn, daemon=True)

    def command(self, path, max_seconds, growing):
        return _build_sdes_serve_cmd(
            sdp_path=str(self.sdp),
            output_path=str(path),
            max_seconds=max_seconds,
            keep_probe_packets=True,
            growing=growing,
        )

    def resend(self):
        self.resent.append(time.monotonic())
        self.sctp["resend"] = True

    async def spawn(self, argv):
        quiet = {"stdin": subprocess.DEVNULL, "stdout": subprocess.DEVNULL}
        proc = subprocess.Popen(argv, **quiet, stderr=subprocess.PIPE)
        _start_serve_stderr_drain(proc)
        self.procs.append(proc)
        return proc

    @staticmethod
    def is_bound(port):
        with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as sock:
            try:
                sock.bind(("127.0.0.1", port))
                return False
            except OSError:
                return True

    async def open(self, record, name, *, growing=False, max_seconds=120):
        out = str(self.dir / name)
        start = sp.SdPlaybackStart(
            request=sp.playcontrol_payload(sp.PLAY_START, record),
            record=record,
            growing=growing,
        )
        hold = self.relay.hold = _new_media_hold(start)
        if growing:
            hold.feed.silence = self.ports[0], 8
        self.bridge.start()
        waiter = self.router.expect(0x31B, sp.answers(sp.PLAY_START))
        ended = sp.play_end_waiter(self.router)
        self.card.command(0x31A, start.request)
        record_to, capture = await _sdes_recording_target("cam", out, None)
        proc = await self.spawn(self.command(record_to, max_seconds, growing))
        self.holder[0] = proc
        while not all(map(self.is_bound, self.ports)):
            await asyncio.sleep(0.02)
        while self.video_pt[0] is None:
            await asyncio.sleep(0.02)
        hold.release()
        done = asyncio.get_running_loop().create_future()
        done.set_result(None)
        serve = sd_next.PlaybackServe(
            relay=self.relay,
            proc_holder=self.holder,
            bridge=self.bridge,
            command=self.command,
            spawn=self.spawn,
            new_hold=_new_media_hold,
            is_bound=self.is_bound,
            ports=self.ports,
            sdp=self.sdp_text,
            video_pt=97,
            audio_pt=8,
            resend=self.resend,
        )
        self.session = SdesSession(
            proc=proc,
            sdp_path=str(self.sdp),
            outgoing_q=MagicMock(),
            mqtt_fut=done,
            audio_sock=self.media,
            video_sock=self.other,
            cmd_chan=[self.card.command],
            media_progress=self.progress,
            ice_progress=self.ice,
            media_counts=self.counts,
            teardown_requested=self.teardown,
            first_video_pt=self.video_pt,
            first_audio_pt=self.audio_pt,
            responses=self.router,
            playback_waiter=waiter,
            playback_end_waiter=ended,
            playback=start,
            playback_clock=hold.clock,
            playback_output=None if growing else record_to,
            playback_feed=hold.feed,
            playback_serve=serve,
            recording_capture=capture,
            recording_output=out if capture else None,
            output_path=out,
        )
        self.session._bridge_diag = self.bridge_fn
        return self.session

    def next(self, record, name, **kw):
        return self.session.async_sd_play_next(
            record, output_path=str(self.dir / name), max_seconds=120, **kw
        )

    async def ended(self, limit_s=60):
        begun = time.monotonic()
        while not self.session.playback_ended:
            assert time.monotonic() - begun < limit_s
            assert self.session.is_alive
            await asyncio.sleep(0.05)

    def nothing_left(self, *files):
        """No process, thread, socket or file but the recordings."""
        self.bridge.join(3)
        assert not self.bridge.is_alive()
        assert all(p.poll() is not None for p in self.procs)
        assert self.media.fileno() == self.other.fileno() == -1
        assert not self.session.is_alive and not self.session.can_play_next
        assert self.session._sound_task is None or self.session._sound_task.done()
        assert not any(map(self.is_bound, [p + i for p in self.ports for i in (0, 1)]))
        assert sorted(p.name for p in self.dir.iterdir()) == sorted(files)

    def close(self):
        self.card.close()
        for sock in (self.media, self.other):
            sock.close()
        for proc in self.procs:
            if proc.poll() is None:
                proc.kill()
            proc.wait(5)
            proc.stderr.close()


@pytest.fixture
def rig(tmp_path, clips):
    folder = tmp_path / "out"
    folder.mkdir()
    made = Rig(folder, clips)
    yield made
    made.close()


def _streams(path):
    entries = "packet=codec_type,pts_time:stream=codec_type,codec_name,width"
    out = json.loads(
        subprocess.run(
            ["ffprobe", "-v", "error", "-show_entries", entries, "-of", "json"]
            + [str(path)],
            capture_output=True,
            text=True,
        ).stdout
    )
    at = {}
    for p in out["packets"]:
        if "pts_time" in p:
            at.setdefault(p["codec_type"], []).append(float(p["pts_time"]))
    (width,) = [s["width"] for s in out["streams"] if s["codec_type"] == "video"]
    return at, width


def _check(path, clip, *, pictures=None, sound="data"):
    """``path`` has every picture of ``clip`` (or the first ``pictures`` or
    more), at its time in the recording, its sound beside it, nothing else."""
    at, width = _streams(path)
    assert width == clip.width
    video, audio = at["video"], at[sound]
    if pictures is None:
        assert len(video) == len(clip.units)
    else:
        assert pictures <= len(video) < len(clip.units)
    base, n = video[0], len(video)
    assert [round((v - base) * clip.fps) for v in video] == list(range(n))
    assert video == pytest.approx([base + i / clip.fps for i in range(n)], abs=0.02)
    assert abs(audio[0] - base) < 0.15
    assert audio[-1] - base == pytest.approx(n / clip.fps, abs=0.25)
    bad = subprocess.run(
        ["ffmpeg", "-v", "error", "-i", str(path), "-map", "0:v", "-f", "null", "-"],
        capture_output=True,
        text=True,
    ).stderr
    assert not bad, bad[:400]


def _of(clips, record):
    return clips[record[:6]]


@ffmpeg
@pytest.mark.parametrize("growing", [True, False])
def test_two_recordings_make_two_whole_files(rig, clips, caplog, growing):
    async def run():
        s = await rig.open(A, "a.ts", growing=growing)
        assert s.can_play_next
        await rig.ended()
        await rig.next(B, "b.ts", growing=growing)
        # The first is finished, and the session speaks of the second.
        first = (rig.dir / "a.ts").read_bytes()
        _check(rig.dir / "a.ts", _of(clips, A), sound="audio" if growing else "data")
        assert not s.playback_ended and s.is_alive and s.can_play_next
        stats = s.media_stats()
        assert 0 < stats["packets"] < 60 and stats["video_pt"] == 97
        reply = sp.decode_playcontrol_reply((await s.playback_reply(5)).payload)
        assert reply[3:] == B[:6] and reply.clip_seconds == 6
        await rig.ended()
        assert s.media_stats()["audio_pt"] == 8
        await s.stop()
        assert (rig.dir / "a.ts").read_bytes() == first

    with caplog.at_level(logging.WARNING):
        asyncio.run(run())
    rig.nothing_left("a.ts", "b.ts")
    _check(rig.dir / "b.ts", _of(clips, B), sound="audio" if growing else "data")
    assert [c[2] for c in rig.card.commands] == [1, 2]
    # Nothing took the first ffmpeg's end for the session's, or for a crash.
    said = [r.getMessage() for r in caplog.records]
    assert not [m for m in said if "exited" in m or "bridge" in m], said


@ffmpeg
def test_mp4_files_and_a_recording_sent_too_fast(rig, clips):
    """The file before is put on its own clock, and copied into its MP4."""
    rig.card.speeds = {A: 2}
    folder = rig.dir / "new"

    async def run():
        s = await rig.open(A, "a.ts")
        await rig.ended()
        await rig.next(B, "b.mp4")
        assert (rig.dir / "b.mp4.ts").exists()
        await rig.ended()
        await rig.next(A, "new/c.mp4")
        assert not (rig.dir / "b.mp4.ts").exists()
        await rig.ended()
        await s.stop()

    asyncio.run(run())
    rig.nothing_left("a.ts", "b.mp4", "new")
    assert [p.name for p in folder.iterdir()] == ["c.mp4"]
    at, width = _streams(rig.dir / "a.ts")
    assert width == 320 and len(at["video"]) == 40
    assert at["video"][-1] - at["video"][0] == pytest.approx(3.9, abs=0.1)
    at, width = _streams(rig.dir / "b.mp4")
    assert width == 256 and len(at["video"]) == 30
    assert at["video"][-1] - at["video"][0] == pytest.approx(5.8, abs=0.1)


@ffmpeg
def test_a_change_in_the_middle_with_everything_late(rig, clips):
    """The old recording is cut where it was; what is still on its way of it - a
    packet, its end mark, its replies - does nothing to the new one."""

    async def run():
        s = await rig.open(B, "b.ts", growing=True)
        await asyncio.sleep(2)
        card, unit = rig.card, _of(clips, B).units[0]
        card.delay = 0.3
        changing = asyncio.ensure_future(rig.next(A, "a.ts", growing=True))
        await asyncio.sleep(0.1)
        # Still playing the old one, a keyframe and an end mark among it.
        assert card.playing[:6] == B[:6]
        card._unit(unit, START_B + 2600)
        card._send(97, END, b"", False)
        old = [card.last[97], card.last[8]]
        card.say(sp.PLAY_START, B, 77)
        card.say(sp.PLAY_END, B)
        await changing
        for pkt in old:  # sent again, by a request for them
            card.sock.sendto(card.tx.protect(pkt), card.to)
        card.say(sp.PLAY_END, B)
        await asyncio.sleep(0.3)
        assert not s.playback_ended
        reply = sp.decode_playcontrol_reply((await s.playback_reply(5)).payload)
        assert reply.clip_seconds == 4
        await rig.ended()
        await s.stop()

    asyncio.run(run())
    rig.nothing_left("a.ts", "b.ts")
    _check(rig.dir / "a.ts", _of(clips, A), sound="audio")
    _check(rig.dir / "b.ts", _of(clips, B), pictures=8, sound="audio")


@ffmpeg
def test_the_same_recording_again_from_its_middle(rig, clips):
    async def run():
        s = await rig.open(A, "a.ts", growing=True)
        await asyncio.sleep(1.5)
        await rig.next(A, "again.ts", growing=True)
        await rig.ended()
        await s.stop()

    asyncio.run(run())
    rig.nothing_left("a.ts", "again.ts")
    _check(rig.dir / "again.ts", _of(clips, A), sound="audio")


@ffmpeg
def test_whole_sound_on_the_second(rig, clips):
    """It goes back for its sound on its own clock and with its own channel."""
    rig.card.speeds = {C: 4}

    async def run():
        s = await rig.open(A, "a.ts", growing=True)
        await rig.ended()
        await rig.next(C, "c.ts", growing=True, whole_sound=True)
        gathered = False
        while not s.playback_ended:
            gathered = gathered or s.gathering_sound
            await asyncio.sleep(0.05)
        assert gathered and not s.gathering_sound
        await s.stop()

    asyncio.run(asyncio.wait_for(run(), 90))
    rig.nothing_left("a.ts", "c.ts")
    _check(rig.dir / "c.ts", _of(clips, C), sound="audio")
    seeks = [c for c in rig.card.commands if c[0] == sp.PLAY_SEEKTIME]
    assert seeks and {c[2] for c in seeks} == {2}


# --- finished, and kept for another ----------------------------------------- #


def test_between_two_recordings_nothing_is_kept_but_where_it_was():
    before = SimpleNamespace(_seen={})
    hold = sd_next.NoRecording(before, {97: (100, START_A + 4000)})
    for i in range(500):
        hold.send(None, _pkt(97, 101 + i, 0, END), 5002)
    hold.send(None, _pkt(97, 90, 0, START_A), 5002)
    assert hold.newest == {97: (600, START_A + 4000)}
    hold.send(None, _pkt(97, 601, 0, START_A + 4100), 5002)
    assert hold.newest == {97: (601, START_A + 4100)} and before._seen == {}
    assert not hold.pending_flush()


@ffmpeg
@pytest.mark.parametrize(
    "name,growing", [("a.ts", True), ("a.ts", False), ("a.mp4", False)]
)
def test_a_finished_file_is_handed_on_while_the_session_waits(
    rig, clips, caplog, name, growing
):
    done = rig.dir / name

    async def run():
        s = await rig.open(A, name, growing=growing)
        await rig.ended()
        await s.async_sd_finish(hold_s=20)
        assert [p.name for p in rig.dir.iterdir()].count(name) == 1
        first = done.read_bytes()
        if name.endswith(".ts"):
            _check(done, _of(clips, A), sound="audio" if growing else "data")
        for _ in range(5):  # as an A001513 does after the end
            rig.card._send(97, END, b"", False)
        await asyncio.sleep(1)
        assert s.can_play_next and s.is_alive and s.playback_ended
        assert not s.gathering_sound and rig.bridge.is_alive()
        await s.async_sd_finish(hold_s=0)  # nothing more: not even its hold
        assert await s.async_sd_pause() is None and await s.async_sd_seek(1) is None
        assert all(p.poll() == 0 for p in rig.procs)
        # Another session cannot be given its ports meanwhile.
        assert all(map(rig.is_bound, rig.ports))
        await asyncio.sleep(0.5)
        with pytest.raises(ValueError):
            await rig.next(B, name)
        await rig.next(B, "b.ts", growing=growing)
        assert not s.playback_ended and s.can_play_next
        await rig.ended()
        await s.async_sd_finish()
        second = (rig.dir / "b.ts").read_bytes()
        await s.stop()
        assert done.read_bytes() == first
        assert (rig.dir / "b.ts").read_bytes() == second

    with caplog.at_level(logging.WARNING):
        asyncio.run(run())
    rig.nothing_left(name, "b.ts")
    _check(rig.dir / "b.ts", _of(clips, B), sound="audio" if growing else "data")
    # Both had ended: nothing to stop. No pause or seek went out.
    assert [c[0] for c in rig.card.commands] == [sp.PLAY_START] * 2
    said = [r.getMessage() for r in caplog.records]
    assert not [m for m in said if "exited" in m or "bridge" in m], said


@ffmpeg
@pytest.mark.parametrize("mute", [False, True])
def test_one_cut_short_is_stopped_at_the_camera(rig, clips, mute):
    async def run():
        s = await rig.open(B, "b.ts", growing=True)
        await asyncio.sleep(2)
        rig.card.mute = mute
        begun = time.monotonic()
        first = asyncio.ensure_future(s.async_sd_finish(hold_s=20))
        await asyncio.sleep(0)
        assert not s.can_play_next and s.is_alive
        with pytest.raises(AidotSdPlaybackUnavailable):
            await rig.next(A, "a.ts")
        await asyncio.gather(first, s.async_sd_finish(hold_s=0))
        assert time.monotonic() - begun < 1.6
        assert s.playback_ended and s.can_play_next
        # A picture that was still on its way, and is again after the change.
        rig.card._unit(_of(clips, B).units[0], START_B + 2600)
        await asyncio.sleep(0.2)
        await rig.next(B, "again.ts", growing=True)
        await rig.ended()
        await s.stop()

    asyncio.run(run())
    rig.nothing_left("again.ts", "b.ts")
    _check(rig.dir / "b.ts", _of(clips, B), pictures=8, sound="audio")
    _check(rig.dir / "again.ts", _of(clips, B), sound="audio")
    said = [(c[0], c[2]) for c in rig.card.commands]
    assert said == [(sp.PLAY_START, 1), (sp.PLAY_STOP, 1), (sp.PLAY_START, 2)]


@ffmpeg
def test_a_session_does_not_wait_for_ever(rig, clips):
    async def run():
        s = await rig.open(A, "a.ts", growing=True)
        await rig.ended()
        await s.async_sd_finish(hold_s=1)
        first = (rig.dir / "a.ts").read_bytes()
        await asyncio.sleep(0.7)
        assert s.can_play_next
        await asyncio.sleep(0.6)
        assert not s.can_play_next and not s.is_alive
        with pytest.raises(AidotSdPlaybackUnavailable):
            await rig.next(B, "b.ts")
        with pytest.raises(AidotSdPlaybackUnavailable):
            await s.async_sd_finish()
        await s.stop()
        assert (rig.dir / "a.ts").read_bytes() == first

    asyncio.run(run())
    rig.nothing_left("a.ts")


@ffmpeg
def test_a_recording_asked_for_as_the_wait_ends_is_played_or_refused(rig, clips):
    async def run():
        s = await rig.open(A, "0.ts", growing=True)
        await asyncio.sleep(0.5)
        for i in range(4):  # the change goes on past the end of the wait
            await s.async_sd_finish(hold_s=0.3)
            rig.card.delay = 0.5
            await rig.next(A, f"{i + 1}.ts", growing=True)
            await asyncio.sleep(0.2)
            assert s.is_alive and s.can_play_next and not s.playback_ended
        await s.async_sd_finish(hold_s=0.3)
        while s.can_play_next:
            await asyncio.sleep(0)
        # The very moment it stops itself.
        with pytest.raises(AidotSdPlaybackUnavailable):
            await rig.next(B, "b.ts")
        await s.stop()

    asyncio.run(run())
    rig.nothing_left(*(f"{i}.ts" for i in range(5)))


@ffmpeg
def test_a_command_not_sent_while_it_waits_leaves_it_waiting(rig, clips):
    async def run():
        s = await rig.open(A, "a.ts", growing=True)
        await rig.ended()
        await s.async_sd_finish(hold_s=1)
        rig.card.offline = True
        with pytest.raises(AidotSdPlaybackUnavailable):
            await rig.next(B, "b.mp4")
        assert s.can_play_next and s.playback_ended
        await asyncio.sleep(1.3)
        assert not s.is_alive
        await s.stop()

    asyncio.run(run())
    rig.nothing_left("a.ts")


@ffmpeg
def test_a_stop_while_the_file_is_finished(rig, clips):
    async def run():
        s = await rig.open(A, "a.mp4")
        await rig.ended()
        finishing = asyncio.ensure_future(s.async_sd_finish(hold_s=20))
        await asyncio.sleep(0.03)
        assert not finishing.done()
        await s.stop()
        assert (rig.dir / "a.mp4").exists() and not s.is_alive
        await finishing

    asyncio.run(run())
    rig.nothing_left("a.mp4")
    at, _width = _streams(rig.dir / "a.mp4")
    assert len(at["video"]) == 40


@ffmpeg
def test_a_finish_that_is_cancelled_goes_on(rig, clips):
    async def run():
        s = await rig.open(A, "a.ts", growing=True)
        await rig.ended()
        with pytest.raises(asyncio.TimeoutError):
            await asyncio.wait_for(s.async_sd_finish(hold_s=1), 0.01)
        while s.is_alive:
            await asyncio.sleep(0.05)
        await s.stop()

    asyncio.run(asyncio.wait_for(run(), 20))
    rig.nothing_left("a.ts")
    _check(rig.dir / "a.ts", _of(clips, A), sound="audio")


@ffmpeg
@pytest.mark.parametrize("how", ["no answers", "the bridge ends"])
def test_a_camera_that_goes_while_the_session_waits(rig, clips, monkeypatch, how):
    monkeypatch.setattr(sd_next, "_GONE_AFTER_S", 1.0)

    async def run():
        s = await rig.open(A, "a.ts", growing=True)
        await rig.ended()
        rig.ice[0] = time.monotonic()
        await s.async_sd_finish(hold_s=60)
        assert s.can_play_next
        if how == "the bridge ends":
            rig.media.close()
        await asyncio.sleep(1.8)
        assert not s.can_play_next and not s.is_alive
        await s.stop()

    asyncio.run(run())
    rig.nothing_left("a.ts")
    _check(rig.dir / "a.ts", _of(clips, A), sound="audio")


# --- when it goes wrong ----------------------------------------------------- #


@ffmpeg
def test_one_change_at_a_time(rig, clips):
    async def run():
        s = await rig.open(A, "a.ts", growing=True)
        await rig.ended()
        first = asyncio.ensure_future(rig.next(B, "b.ts", growing=True))
        await asyncio.sleep(0)
        assert not s.can_play_next and s.is_alive
        with pytest.raises(AidotSdPlaybackUnavailable):
            await rig.next(C, "c.ts")
        await first
        await rig.ended()
        with pytest.raises(ValueError):
            await rig.next(C, "b.ts")
        assert s.can_play_next
        await s.stop()

    asyncio.run(run())
    rig.nothing_left("a.ts", "b.ts")
    _check(rig.dir / "b.ts", _of(clips, B), sound="audio")


@ffmpeg
@pytest.mark.parametrize("how", ["before a picture", "while ffmpeg starts", "cancel"])
@pytest.mark.parametrize("name", ["b.ts", "b.mp4"])
def test_a_stop_during_the_change(rig, clips, how, name):
    async def run():
        s = await rig.open(A, "a.ts", growing=True)
        await rig.ended()
        if how == "while ffmpeg starts":
            s._serve.is_bound = lambda port: False
        else:
            rig.card.delay = 2.0
        changing = asyncio.ensure_future(rig.next(B, name))
        if how == "while ffmpeg starts":
            while len(rig.procs) < 2:
                await asyncio.sleep(0.01)
        else:
            await asyncio.sleep(0.5)
        if how == "cancel":
            changing.cancel()
            with pytest.raises(asyncio.CancelledError):
                await changing
        await asyncio.wait_for(s.stop(), 8)
        if how != "cancel":
            with pytest.raises(AidotSdPlaybackUnavailable):
                await changing

    asyncio.run(run())
    rig.nothing_left("a.ts")
    _check(rig.dir / "a.ts", _of(clips, A), sound="audio")


@ffmpeg
def test_a_camera_that_says_nothing_more(rig, clips, monkeypatch):
    monkeypatch.setattr(sd_next, "NEXT_MEDIA_WAIT_S", 2.5)

    async def run():
        s = await rig.open(A, "a.ts")
        await rig.ended()
        rig.card.deaf = True
        with pytest.raises(AidotSdPlaybackUnavailable, match="sent nothing"):
            await rig.next(B, "b.mp4")
        assert not s.is_alive  # stopped: a new session can be opened

    asyncio.run(run())
    assert len(rig.resent) == 2  # and the bridge does so
    assert [m for m in rig.said if "unacknowledged command(s) again" in m]
    rig.nothing_left("a.ts")
    _check(rig.dir / "a.ts", _of(clips, A))


@ffmpeg
def test_a_session_that_ends_during_the_change(rig, clips):
    async def run():
        s = await rig.open(A, "a.ts")
        await rig.ended()
        rig.card.deaf = True
        changing = asyncio.ensure_future(rig.next(B, "b.ts"))
        await asyncio.sleep(0.3)
        rig.media.close()  # ends the bridge
        with pytest.raises(AidotSdPlaybackUnavailable, match="ended"):
            await changing
        assert not s.is_alive

    asyncio.run(run())
    rig.nothing_left("a.ts")
    _check(rig.dir / "a.ts", _of(clips, A))


@ffmpeg
@pytest.mark.parametrize("how", ["no program", "it exits"])
def test_ffmpeg_that_does_not_start(rig, clips, how):
    async def run():
        s = await rig.open(A, "a.ts")
        await rig.ended()
        bad = {"no program": ["/nonexistent"], "it exits": ["ffmpeg", "-nonsense"]}
        s._serve.command = lambda *_a: bad[how]
        with pytest.raises(AidotSdPlaybackUnavailable):
            await rig.next(B, "b.mp4")

    asyncio.run(run())
    rig.nothing_left("a.ts")
    _check(rig.dir / "a.ts", _of(clips, A))


@ffmpeg
def test_a_command_that_cannot_be_sent_changes_nothing(rig, clips):
    async def run():
        s = await rig.open(A, "a.ts", growing=True)
        await asyncio.sleep(1)
        rig.card.offline = True
        with pytest.raises(AidotSdPlaybackUnavailable):
            await rig.next(B, "b.mp4")
        rig.card.offline = False
        assert s.can_play_next
        await rig.ended()
        await s.stop()

    asyncio.run(run())
    rig.nothing_left("a.ts")
    at, _width = _streams(rig.dir / "a.ts")
    assert len(at["video"]) == 40


@ffmpeg
def test_no_next_once_ffmpeg_has_ended(rig):
    async def run():
        s = await rig.open(A, "a.ts", max_seconds=1)
        while s.is_alive:
            await asyncio.sleep(0.05)
        assert not s.can_play_next
        with pytest.raises(AidotSdPlaybackUnavailable):
            await rig.next(B, "b.ts")
        await s.stop()

    asyncio.run(run())
    rig.nothing_left("a.ts")


def test_a_recording_in_another_codec_is_named_to_ffmpeg(tmp_path):
    sdp = tmp_path / "s.sdp"
    full = _ffmpeg_rx_sdp(
        ts=1, audio_port=5000, video_port=5002, conn_ip="0.0.0.0", session_name="t"
    )
    sdp.write_text(narrow_sdp_payload_types(full, 97, 8))
    session = sd_next._PlayNext()
    session._sdp_path = str(sdp)
    session._serve = SimpleNamespace(sdp=full, video_pt=97, audio_pt=8)
    for video, codec in ((96, "H264"), (97, "H265"), (127, "H265")):
        asyncio.run(session._write_sdp(SimpleNamespace(pts={"video": video})))
        said = [ln for ln in sdp.read_text().splitlines() if "rtpmap" in ln]
        assert len(said) == 2 and "PCMA" in said[0] and codec in said[1], video


def test_a_live_view_and_a_dtls_session_take_none():
    async def run():
        live = SdesSession(
            proc=SimpleNamespace(poll=lambda: None),
            sdp_path="",
            outgoing_q=None,
            mqtt_fut=None,
        )
        assert not live.can_play_next
        with pytest.raises(AidotSdPlaybackUnavailable):
            await live.async_sd_play_next(A, output_path="/x.ts")
        with pytest.raises(AidotSdPlaybackUnavailable):
            await live.async_sd_finish()
        with pytest.raises(ValueError):
            await live.async_sd_finish(hold_s=float("inf"))
        dtls = WebRTCSession.__new__(WebRTCSession)
        assert dtls.can_play_next is False
        with pytest.raises(AidotSdPlaybackUnavailable):
            await dtls.async_sd_play_next(A, output_path="/x.ts")
        with pytest.raises(AidotSdPlaybackUnavailable):
            await dtls.async_sd_finish()

    asyncio.run(run())


def test_the_open_gives_it_to_a_playback_that_writes_a_file_only():
    tree = module_tree("aidot_cameras.camera.sdes_open")
    (made,) = calls_to(tree, "PlaybackServe")
    (guard,) = [
        n
        for n in ast.walk(tree)
        if isinstance(n, ast.If) and any(made in ast.walk(b) for b in n.body)
        and "_full_sdp" in ast.unparse(n.test)
    ]  # fmt: skip
    said = ast.unparse(guard.test)
    for needed in ("ps.sd_playback is not None", "output_path", "not ps.rtsp_push_url"):
        assert needed in said
    # The same command, spawn and port check as the open's own.
    kw = {k.arg: ast.unparse(k.value) for k in made.keywords}
    assert (kw["command"], kw["spawn"]) == ("_serve_cmd", "_spawn_serve")
    assert kw["is_bound"] == "_udp_port_bound"

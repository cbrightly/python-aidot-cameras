"""Keyframe requests (RTCP PLI) on DTLS sessions that the A000088 only
answers with a replay: aiortc's own after packet loss, and the start-of-
session prompter that never stopped on a serve.

aiortc's jitter buffer asks for a keyframe whenever it has to throw packets
away. The A000088 never makes a keyframe on request: it answers each PLI by
replaying everything since its last keyframe, which the library drops as
re-sent video. So by default the library holds that request on every DTLS
session's video receiver (webrtc_open.hold_loss_pli, installed by
dtls_on_track); NACK still goes out. AIDOT_DTLS_LOSS_PLI=1 lets it through.
The SDES path has nothing to do with it: it has no aiortc receiver and its
own AIDOT_SDES_LOSS_PLI.

The start-of-session prompter (_keyframe_prompter) stopped only on the first
decoded frame, and a serve never decodes, so it sent all its tries every
session. It now stops on the first keyframe the receiver assembles
(watch_first_keyframe).
"""

from __future__ import annotations

import asyncio
import pathlib

import pytest

from aidot_cameras import settings
from aidot_cameras._vendor.aiortc.rtcrtpparameters import RTCRtpCodecParameters
from aidot_cameras._vendor.aiortc.rtcrtpreceiver import RTCRtpReceiver
from aidot_cameras._vendor.aiortc.rtp import RtpPacket
from aidot_cameras.camera import webrtc_open
from aidot_cameras.camera.webrtc_open import (
    LOSS_PLI_HELD_ATTR,
    START_PLI_SENT_ATTR,
    dtls_on_track,
    hold_loss_pli,
    watch_first_keyframe,
)

_PT_RTPFB = 205  # NACK
_PT_PSFB = 206  # PLI
_MEDIA_SSRC = 0x1234


class _Transport:
    """What RTCRtpReceiver needs of its DTLS transport: a state and a way
    to send RTCP. Records every RTCP packet type sent."""

    state = "connected"

    def __init__(self) -> None:
        self.sent: list = []

    async def _send_rtp(self, data: bytes) -> None:
        self.sent.append(data[1])

    def count(self, pt: int) -> int:
        return sum(1 for x in self.sent if x == pt)


def _receiver():
    tr = _Transport()
    r = RTCRtpReceiver("video", tr)
    getattr(r, "_RTCRtpReceiver__codecs")[96] = RTCRtpCodecParameters(
        mimeType="video/H264", clockRate=90000, payloadType=96
    )
    r._set_rtcp_ssrc(0x5678)
    return r, tr


_P_NAL = 0x41  # non-IDR slice
_IDR_NAL = 0x65  # IDR slice


def _packet(seq: int, nal: int = _P_NAL) -> RtpPacket:
    return RtpPacket(
        payload_type=96,
        sequence_number=seq & 0xFFFF,
        timestamp=seq * 3000,
        ssrc=_MEDIA_SSRC,
        payload=bytes([nal, 0x9A, 0x00, 0x01]),  # one NAL, one frame
        marker=1,
    )


def _feed_a_wide_gap(r) -> None:
    """Packets 1..10, then one 200 later: wider than the jitter buffer's
    128-packet window, so aiortc wants a PLI, and 189 missing, so a NACK."""

    async def _run():
        for seq in range(1, 11):
            await r._handle_rtp_packet(_packet(seq), arrival_time_ms=seq)
        await r._handle_rtp_packet(_packet(210), arrival_time_ms=20)

    asyncio.run(_run())


def test_the_setting_is_off_by_default(monkeypatch):
    monkeypatch.delenv("AIDOT_DTLS_LOSS_PLI", raising=False)
    assert settings.read("AIDOT_DTLS_LOSS_PLI") is False
    monkeypatch.setenv("AIDOT_DTLS_LOSS_PLI", "1")
    assert settings.read("AIDOT_DTLS_LOSS_PLI") is True


def test_the_stall_keyframe_request_is_off_by_default(monkeypatch):
    """AIDOT_STALL_PLI_S: the A000088 answers it with a replay too, and its
    next keyframe still comes on its own schedule. A value restores it."""
    monkeypatch.delenv("AIDOT_STALL_PLI_S", raising=False)
    assert settings.read("AIDOT_STALL_PLI_S") == 0
    monkeypatch.setenv("AIDOT_STALL_PLI_S", "1.0")
    assert settings.read("AIDOT_STALL_PLI_S") == 1.0


def test_unhooked_aiortc_sends_a_pli_on_a_wide_gap():
    """Not vacuous: the gap below is one aiortc answers with a PLI."""
    r, tr = _receiver()
    _feed_a_wide_gap(r)
    assert tr.count(_PT_PSFB) == 1, tr.sent
    assert tr.count(_PT_RTPFB) >= 1, tr.sent


def test_hold_loss_pli_keeps_nack_and_drops_the_pli():
    r, tr = _receiver()
    assert hold_loss_pli(r) is True
    assert hold_loss_pli(r) is True  # idempotent: one wrapper, one count
    _feed_a_wide_gap(r)
    assert tr.count(_PT_PSFB) == 0, tr.sent
    assert tr.count(_PT_RTPFB) >= 1, tr.sent
    assert getattr(r, LOSS_PLI_HELD_ATTR) == 1


def test_the_library_s_own_pli_still_goes_out():
    """The cold-start, serve-cycle and stall requests call _send_rtcp_pli
    directly; holding aiortc's loss request does not touch them."""
    r, tr = _receiver()
    hold_loss_pli(r)
    asyncio.run(r._send_rtcp_pli(_MEDIA_SSRC))
    assert tr.count(_PT_PSFB) == 1


def test_frames_still_come_out_of_the_held_buffer():
    r, _tr = _receiver()
    jb = getattr(r, "_RTCRtpReceiver__jitter_buffer")
    seen = []
    hold_loss_pli(r)
    hooked = jb.add

    def _spy(packet):
        out = hooked(packet)
        seen.append(out)
        return out

    jb.add = _spy

    async def _run():
        for seq in range(1, 6):
            await r._handle_rtp_packet(_packet(seq), arrival_time_ms=seq)

    asyncio.run(_run())
    assert all(flag is False for flag, _f in seen)
    assert sum(1 for _flag, f in seen if f is not None) >= 3


def test_a_receiver_without_the_buffer_is_left_alone():
    class _Other:
        pass

    o = _Other()
    assert hold_loss_pli(o) is False
    assert not hasattr(o, LOSS_PLI_HELD_ATTR)


class _Track:
    kind = "video"
    id = "v"


class _Pc:
    def __init__(self, receiver) -> None:
        self._r = receiver

    def getReceivers(self):
        return [self._r]


def _on_track(r, track, spawned=None):
    traces: list = []

    def _spawn(coro):
        if spawned is None:
            coro.close()
        else:
            spawned.append(coro)

    dtls_on_track(
        None,
        _Pc(r),
        None,  # on_frame
        None,  # talk_pcm_provider
        [],
        _spawn,
        lambda *_a: None,
        traces.append,
        track,
    )
    return traces


@pytest.mark.parametrize("env", [None, "1"], ids=["default", "AIDOT_DTLS_LOSS_PLI=1"])
def test_every_dtls_video_track_is_hooked_unless_restored(monkeypatch, env):
    if env is None:
        monkeypatch.delenv("AIDOT_DTLS_LOSS_PLI", raising=False)
    else:
        monkeypatch.setenv("AIDOT_DTLS_LOSS_PLI", env)
    r, tr = _receiver()
    track = _Track()
    r._track = track  # what pc.getReceivers() matches on
    _on_track(r, track)
    _feed_a_wide_gap(r)
    assert tr.count(_PT_RTPFB) >= 1, tr.sent  # NACK either way
    if env is None:
        assert hasattr(r, LOSS_PLI_HELD_ATTR)
        assert tr.count(_PT_PSFB) == 0, tr.sent
    else:
        assert not hasattr(r, LOSS_PLI_HELD_ATTR)
        assert tr.count(_PT_PSFB) == 1, tr.sent


def test_the_sdes_path_neither_reads_nor_installs_it():
    """SDES has no aiortc receiver; its loss keyframe request is
    AIDOT_SDES_LOSS_PLI (experimental, off), independent of this one."""
    pkg = pathlib.Path(webrtc_open.__file__).parent
    for name in ("sdes_open.py", "sdes.py"):
        src = (pkg / name).read_text(encoding="utf-8")
        assert "AIDOT_DTLS_LOSS_PLI" not in src
        assert "hold_loss_pli" not in src


def test_the_two_loss_settings_are_independent(monkeypatch):
    monkeypatch.delenv("AIDOT_SDES_LOSS_PLI", raising=False)
    monkeypatch.setenv("AIDOT_DTLS_LOSS_PLI", "1")
    assert settings.read("AIDOT_SDES_LOSS_PLI") is False
    monkeypatch.delenv("AIDOT_DTLS_LOSS_PLI", raising=False)
    monkeypatch.setenv("AIDOT_SDES_LOSS_PLI", "1")
    assert settings.read("AIDOT_DTLS_LOSS_PLI") is False


def test_the_first_keyframe_is_watched_without_a_decoder():
    r, _tr = _receiver()
    ev = asyncio.Event()
    assert watch_first_keyframe(r, ev) is True

    async def _run():
        # A frame leaves the buffer when the next one starts.
        for seq in range(1, 4):
            await r._handle_rtp_packet(_packet(seq), arrival_time_ms=seq)
        assert not ev.is_set()
        await r._handle_rtp_packet(_packet(4, _IDR_NAL), arrival_time_ms=4)
        await r._handle_rtp_packet(_packet(5), arrival_time_ms=5)
        assert ev.is_set()

    asyncio.run(_run())


@pytest.mark.parametrize("env", [None, "1"], ids=["default", "AIDOT_DTLS_LOSS_PLI=1"])
def test_the_start_prompter_stops_on_the_first_keyframe_with_no_decode(
    monkeypatch, env
):
    """A serve has no decoded frames (on_frame is not wired to the track
    here, as when _install_encoded_tap skips the decoder): the prompter must
    stop once a keyframe is in, not run all 12 tries."""
    if env is None:
        monkeypatch.delenv("AIDOT_DTLS_LOSS_PLI", raising=False)
    else:
        monkeypatch.setenv("AIDOT_DTLS_LOSS_PLI", env)

    async def _run():
        r, tr = _receiver()
        track = _Track()
        r._track = track
        spawned: list = []
        _on_track(r, track, spawned)
        assert len(spawned) == 1  # the prompter
        prompter = asyncio.ensure_future(spawned[0])
        await asyncio.sleep(0)  # first try: no SSRC yet, nothing sent
        await r._handle_rtp_packet(_packet(1), arrival_time_ms=1)
        await asyncio.sleep(0.6)  # one retry, now with an SSRC
        assert tr.count(_PT_PSFB) >= 1, tr.sent
        await r._handle_rtp_packet(_packet(2, _IDR_NAL), arrival_time_ms=2)
        await r._handle_rtp_packet(_packet(3), arrival_time_ms=3)
        sent = await asyncio.wait_for(prompter, 2.0)
        assert sent <= 3, sent
        assert tr.count(_PT_PSFB) <= 2, tr.sent
        assert getattr(r, START_PLI_SENT_ATTR) == tr.count(_PT_PSFB)

    asyncio.run(_run())

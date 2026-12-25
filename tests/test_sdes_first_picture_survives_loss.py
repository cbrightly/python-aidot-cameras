"""The opening burst of an SDES camera reaches the publish whole.

An A001513 opens with everything since its last keyframe in one burst. Three
things of ours could lose the first keyframe out of it (Home Assistant log,
2026-12-23 and 24, 47 opens):

- the serve is launched on the first video packet, and its port was bound 9 to
  105 ms later in every open; what came in between went to a port nobody read;
- a request for lost packets named 17 at most, and none at all when more than
  250 were gone, so of a wide gap much was answered after the publisher had
  moved on, or never asked for;
- a resent packet more than 127 behind the newest was refused by our own SRTP
  session and passed on encrypted, into the picture.

Here the real bridge thread and the real publisher run on loopback against a
camera that answers requests after a round trip, as fast as its link allows.
"""

from __future__ import annotations

import base64
import os
import select
import socket
import struct
import threading
import time
import types

import pytest

from aidot_cameras.camera import rtsp_publish as rp
from aidot_cameras.camera.protocol import (
    LOSS_PATIENCE_S,
    START_PATIENCE_S,
    START_WINDOW_S,
    NackTracker,
)
from aidot_cameras.camera.sdes_open import (
    _LiveMediaHold,
    _new_media_hold,
    _send_video_nack,
    _srtp_rx_session,
    _video_loss_summary,
    make_sdes_bridge,
)
from tests.rtcp_decode import decode_nack_seqs as decode_nack
from tests.test_rtsp_publish import _serve_sdp
from tests.test_sdes_dedup import _bridge_kwargs, _rtp, _udp

SSRC = 0x1235
#: A camera's own first timestamp; from 0 the bridge would look for SCTP in it.
TS0 = 1_941_169_958
RTT = 0.126  # measured, see NackTracker
RATE = 400.0  # packets a second the camera's link carries


def _camera_srtp():
    """(sends media, reads our RTCP, the key): a camera that can resend old
    packets, as libsrtp's own window would not let it."""
    pylibsrtp = pytest.importorskip("pylibsrtp")
    key = os.urandom(30)

    def session(direction):
        pol = pylibsrtp.Policy(
            key=key,
            ssrc_type=direction,
            srtp_profile=pylibsrtp.Policy.SRTP_PROFILE_AES128_CM_SHA1_80,
        )
        pol.allow_repeat_tx = True
        pol.window_size = 8192
        return pylibsrtp.Session(policy=pol)

    return (
        session(pylibsrtp.Policy.SSRC_ANY_OUTBOUND),
        session(pylibsrtp.Policy.SSRC_ANY_INBOUND),
        base64.b64encode(key).decode(),
    )


class _Camera:
    """Sends its burst, then 15 frames a second; resends what it is asked for,
    in the order asked, behind whatever it is still resending."""

    def __init__(self, tx, rx, dest, lost: range, burst: int, total: int) -> None:
        self.sock = _udp()
        self.requests: list[list[int]] = []
        self._tx, self._rx, self._dest = tx, rx, dest
        self._lost = lost
        self._due = []
        t = 0.0
        for seq in range(total):
            if seq < burst:
                t += 1 / RATE
            elif seq % 8 == 0:
                t += 1 / 15
            self._due.append((t, seq))
        self._ends = t
        self.first_sent = threading.Event()

    def _send(self, seq: int) -> None:
        pkt = _rtp(
            seq, ts=TS0 + seq // 8 * 6000, ssrc=SSRC, payload=struct.pack("!I", seq)
        )
        self.sock.sendto(self._tx.protect(pkt), self._dest)

    def run(self) -> None:
        start = time.monotonic()
        resend: list = []
        free = 0.0
        while self._due or resend or time.monotonic() - start < self._ends + 0.5:
            now = time.monotonic() - start
            while self._due and self._due[0][0] <= now:
                seq = self._due.pop(0)[1]
                if seq not in self._lost:
                    self._send(seq)
                self.first_sent.set()
            while resend and resend[0][0] <= now:
                self._send(resend.pop(0)[1])
            while select.select([self.sock], [], [], 0.001)[0]:
                pkt = self.sock.recv(2048)
                if len(pkt) < 12 or pkt[1] != 205:
                    continue
                asked = decode_nack(self._rx.unprotect_rtcp(pkt))
                self.requests.append(asked)
                for seq in asked:
                    free = max(free, now + RTT) + 1 / RATE
                    resend.append((free, seq))

    def start(self) -> threading.Thread:
        th = threading.Thread(target=self.run, daemon=True)
        th.start()
        return th


class _Published:
    """Stands in for the RTSP connection: keeps what would go to go2rtc."""

    def __init__(self, url, sdp, tracks) -> None:
        self.payloads: list[int] = []
        self.packets_sent = self.bytes_sent = 0
        self.alive, self.error = True, None

    def connect(self) -> None:
        pass

    def keepalive_due(self, _now) -> bool:
        return False

    def send_rtp(self, _track, pkt) -> None:
        self.payloads.append(struct.unpack("!I", pkt[12:])[0])

    def close(self, teardown=False) -> None:
        self.alive = False


def _open(lost: range, bind_after_s: float = 0.0, burst: int = 700, total: int = 820):
    """Run one open; returns the packets published and the camera."""
    tx, rx, key_b64 = _camera_srtp()
    media, other, spare_a, spare_v = _udp(), _udp(), _udp(), _udp()
    a_port, v_port = spare_a.getsockname()[1], spare_v.getsockname()[1]
    spare_a.close()
    spare_v.close()
    hold = _new_media_hold(None)
    statuses: list[str] = []
    bridge = make_sdes_bridge(
        **_bridge_kwargs(
            self=types.SimpleNamespace(device_id="first-picture-test"),
            _answer_pt_kinds={96: "video", 8: "audio"},
            _answer_video_pt=[96],
            _audio_sock=media,
            _video_sock=other,
            _avio_responses={},
            _bridge_turn_ips=set(),
            _bridge_uc_info={
                "ufrag": None,
                "pwd": None,
                "cands": [],
                "sent": True,
                "prflx": [],
            },
            _cam_ice_cands=[],
            _cmd_chan=[None],
            _first_audio_pt=[None],
            _first_video_pt=[None],
            _ice_progress=[0.0],
            _lo_audio_port=a_port,
            _lo_video_port=v_port,
            _media_counts=[0, 0],
            _media_path=[None],
            _media_progress=[0.0],
            _our_tx_srtp_key_audio=key_b64,
            _proc_holder=[None],
            _relay_addrs=[],
            _sctp={"state": "CLOSED"},
            _session_mode=1,
            _socket_br=socket,
            _status=statuses.append,
            _talk_state=None,
            _teardown_holder=[False],
            _trace=lambda *_a, **_k: None,
            _turn_send_indication=lambda *_a, **_k: False,
            _build_srtp_rx=_srtp_rx_session,
            _is_self_peer_ip=lambda *_a, **_k: False,
            _on_srtp_rx_built=lambda *_a: None,
            _on_srtp_rx_error=lambda *_a: None,
            get_srtp_key_audio=lambda: key_b64,
            get_cam_key_audio=lambda: key_b64,
            get_dc_answer_has_app=lambda: False,
            _media_hold=hold,
        )
    )
    thread = threading.Thread(target=bridge, daemon=True)
    thread.start()
    camera = _Camera(tx, rx, media.getsockname(), lost, burst, total)
    sending = camera.start()
    proc = None
    try:
        assert camera.first_sent.wait(5)
        time.sleep(bind_after_s)  # what the open does before the serve is bound
        proc = rp.LoopbackRtpPublisher(
            _serve_sdp(a_port, v_port),
            "rtsp://127.0.0.1:1/x",
            include_audio=False,
            publisher_factory=_Published,
        )
        if hold is not None:
            hold.release()
        sending.join(timeout=30)
        assert not sending.is_alive()
        time.sleep(0.3)
        return list(proc._publisher.payloads), camera, statuses
    finally:
        for s in (media, other):
            s.close()
        thread.join(timeout=5)
        if proc is not None:
            proc.kill()
        camera.sock.close()


def test_what_arrives_before_the_serve_is_bound_is_published():
    published, _camera, _ = _open(range(0), bind_after_s=0.1, burst=100, total=140)
    assert published == list(range(140))


@pytest.mark.parametrize("gap", [200, 400])
def test_a_wide_hole_in_the_opening_burst_is_filled(gap):
    published, camera, statuses = _open(range(40, 40 + gap))
    assert published == list(range(820))
    # In the form the cameras are known to answer: one entry a packet.
    assert max(map(len, camera.requests)) == 17
    # A congested link is not asked for anything twice while it is answering.
    assert sum(map(len, camera.requests)) <= 1.2 * gap
    assert any(f"NACK #1 for {gap} packet(s)" in s for s in statuses)
    assert any(f"missing this session: {gap} (" in s for s in statuses)


# --- the parts ------------------------------------------------------------- #


def test_a_late_answer_far_behind_does_not_restart_the_tracker():
    t = NackTracker()
    t.observe(0, now=0.0)
    assert len(t.observe(1000, now=0.0)) == 999
    for i in range(600):
        t.observe(1001 + i, now=0.001)
    t.observe(1, now=0.13)  # 1599 behind
    assert t.stats()["jumps"] == 0
    assert 1602 not in t.observe(1601, now=0.14)
    assert t.observe(1603, now=0.2)[-1] == 1602


def test_a_jump_too_wide_to_ask_about_is_counted():
    t = NackTracker()
    t.observe(0, now=0.0)
    assert t.observe(5000, now=0.1) == []
    assert t.stats()["jumps"] == 1
    assert "too wide to ask about: 1" in _video_loss_summary(t)


def test_a_session_that_lost_nothing_says_nothing():
    t = NackTracker()
    for seq in range(50):
        t.observe(seq, now=seq / 100)
    assert _video_loss_summary(t) is None
    assert _video_loss_summary(None) is None


def test_a_number_the_camera_passed_over_is_asked_for_again():
    t = NackTracker()
    t.observe(0, now=0.0)
    assert t.observe(6, now=0.0) == [1, 2, 3, 4, 5]
    t.observe(1, now=0.12)
    # 2 was passed over: 3 came after it. 4 and 5 may still be on their way.
    assert t.observe(3, now=0.16) == [2]
    # Nothing more for retry_after: now they are lost as well.
    assert t.observe(7, now=0.32) == [2, 4, 5]


def test_nothing_is_asked_for_once_nobody_waits_for_it():
    t = NackTracker()
    t.observe(0, now=0.0)
    t.observe(1, now=START_WINDOW_S + 1)
    assert t.observe(3, now=START_WINDOW_S + 1) == [2]
    assert t.observe(4, now=START_WINDOW_S + 1.1 + LOSS_PATIENCE_S) == []
    assert t.stats()["abandoned"] == 1


def test_every_request_of_a_report_is_sent_though_one_is_refused():
    sent = []

    def send(pkt):
        sent.append(decode_nack(pkt))
        if len(sent) == 1:
            raise OSError("no buffer space")

    assert _send_video_nack(send, None, 1, 2, list(range(40)))
    assert sent == [
        list(range(17)),
        list(range(17, 34)),
        list(range(34, 40)),
    ]


def test_the_start_waits_longer_for_a_gap_and_only_the_start():
    b = rp.RtpReorderBuffer(patient_start=True)
    assert b.push(0, 0, 10.0, 1) == [0]
    b.push(2, 2, 10.1, 1)
    assert b.expire(10.1 + START_PATIENCE_S - 0.01) == []
    assert b.expire(10.1 + START_PATIENCE_S) == [2]
    late = 10.0 + START_WINDOW_S
    b.push(4, 4, late, 1)
    assert b.expire(late + LOSS_PATIENCE_S - 0.01) == []
    assert b.expire(late + LOSS_PATIENCE_S) == [4]


def test_the_opening_burst_does_not_push_past_a_gap():
    b = rp.RtpReorderBuffer(patient_start=True)
    b.push(0, 0, 0.0, 1)
    assert [x for s in range(2, 702) for x in b.push(s, s, 0.1, 1)] == []
    assert b.push(1, 1, 0.3, 1) == list(range(1, 702))


def test_a_new_sender_gets_a_start_of_its_own():
    b = rp.RtpReorderBuffer(patient_start=True)
    b.push(0, 0, 0.0, 1)
    b.push(500, 500, 100.0, 2)
    b.push(502, 502, 100.1, 2)
    assert b.expire(100.1 + LOSS_PATIENCE_S) == []


def test_sound_is_not_held_longer_at_the_start():
    # Nothing asks for lost sound again.
    b = rp.RtpReorderBuffer()
    b.push(0, 0, 0.0, 1)
    b.push(2, 2, 0.1, 1)
    assert b.expire(0.1 + LOSS_PATIENCE_S) == [2]


def test_a_live_hold_that_overflows_starts_at_what_is_live():
    sent = []
    sock = types.SimpleNamespace(sendto=lambda pkt, _addr: sent.append(pkt))
    hold = _LiveMediaHold(limit=3)
    for i in range(5):
        hold.send(sock, b"%d" % i, 1)
    hold.release()
    hold.send(sock, b"new", 1)
    assert sent == [b"3", b"4", b"new"]
    assert hold.dropped == 3


# What the review of 1.7.0 found ------------------------------------------------


@pytest.mark.parametrize("answer_s", [0.126, 0.2, 0.31])
def test_a_wide_gap_is_asked_for_once_while_its_answers_are_under_way(answer_s):
    """Twice or three times the lost data, on the link that just lost it."""
    t, asked, now = NackTracker(), 0, 0.0
    t.observe(0, now)
    seq = 501
    while now < answer_s:
        asked += len(t.observe(seq, now))
        seq, now = seq + 1, now + 0.01
    assert asked == 500


def test_a_small_loss_is_still_repeated_in_time_to_be_of_use():
    t = NackTracker()
    t.observe(0, 0.0)
    assert t.observe(4, 0.0) == [1, 2, 3]
    assert t.observe(5, 0.16) == [1, 2, 3]


def test_the_late_answers_to_a_gap_given_up_on_do_not_move_the_picture_back():
    """300 lost mid-session: the wait ends at 0.5 s, the answers come after it.
    They were taken for a sender that had started over, and the live pictures
    then for a new gap, waited for once more and for longer."""
    b, out, now = rp.RtpReorderBuffer(patient_start=True), [], 0.0
    for seq in range(1000):  # 10 s of a healthy start
        out += b.push(seq, seq, now, ssrc=1)
        now += 0.01
    live = 1300
    stalls, last = [], now
    for step in range(200):
        got = b.push(live, live, now, ssrc=1) + b.expire(now)
        live += 1
        if step == 70:  # the answers in one run, as a slow link delivers them
            for late in range(1000, 1300):
                got += b.push(late, late, now, ssrc=1)
        if got:
            stalls.append(round(now - last, 2))
            last = now
            out += got
        now += 0.01
    assert out[:1000] == list(range(1000)) and out[1000:] == list(range(1300, live))
    assert max(stalls) < 0.6 and b.resyncs == 0


def test_a_sender_that_starts_over_is_still_followed():
    b = rp.RtpReorderBuffer(patient_start=True)
    for seq in range(2000):
        b.push(seq, seq, seq * 0.01, ssrc=1)
    got = [b.push(seq, seq, 20 + seq * 0.01, ssrc=1) for seq in range(80)]
    assert b.resyncs == 1 and got[-1] == [79]

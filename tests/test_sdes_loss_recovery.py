"""Recovering the picture after video loss the bridge could not repair.

Live (python-aidot-cameras-ci run 47562211553) one A001513 lost about a third
of its video in 30 s with most retransmission requests unanswered. Two
experimental settings, both off by default:

- AIDOT_SDES_LOSS_PLI: the bridge asks for a keyframe as soon as it gives up
  on a lost video packet, at most once a second;
- AIDOT_PUBLISH_DROP_DAMAGED: the direct publisher holds back the H.264
  video a given-up gap damaged until the next keyframe (at most 3 s).
"""

import socket
import time

import pytest

from aidot_cameras.camera import rtsp_publish as rp
from aidot_cameras.camera.protocol import NackTracker
from aidot_cameras.camera.rtsp_publish import h264_rtp_starts_keyframe
from aidot_cameras.camera.sdes_open import _loss_keyframe_due

from tests.test_rtsp_publish import FakeGo2rtc, _free_udp_ports, _serve_sdp, _wait


@pytest.fixture
def go2rtc():
    srv = FakeGo2rtc()
    yield srv
    srv.stop()


# -- what starts a keyframe ------------------------------------------------- #


def test_keyframe_starts_in_every_rtp_shape():
    assert h264_rtp_starts_keyframe(b"\x65abc")  # IDR
    assert h264_rtp_starts_keyframe(b"\x67abc")  # SPS
    assert not h264_rtp_starts_keyframe(b"\x41abc")  # P slice
    assert not h264_rtp_starts_keyframe(b"\x68abc")  # PPS alone
    stap = b"\x18" + b"\x00\x02\x67\x42" + b"\x00\x02\x68\xce"  # STAP-A SPS+PPS
    assert h264_rtp_starts_keyframe(stap)
    assert not h264_rtp_starts_keyframe(b"\x18" + b"\x00\x02\x41\x9a")
    assert h264_rtp_starts_keyframe(b"\x7c\x85" + b"x" * 10)  # FU-A IDR start
    assert not h264_rtp_starts_keyframe(b"\x7c\x05" + b"x" * 10)  # FU-A IDR middle
    assert not h264_rtp_starts_keyframe(b"\x7c\x81" + b"x" * 10)  # FU-A P start
    assert not h264_rtp_starts_keyframe(b"")
    assert not h264_rtp_starts_keyframe(b"\x18\x00\x09\x67")  # truncated STAP-A


# -- the bridge asks for a keyframe ----------------------------------------- #


class _Bridge:
    pass


def _bridge_with_tracker():
    b = _Bridge()
    b._nack_tracker = NackTracker()
    return b


def test_off_by_default_never_asks():
    b = _bridge_with_tracker()
    b._nack_tracker.abandoned = 3
    assert _loss_keyframe_due(b, 100.0, enabled=False) is False


def test_one_given_up_loss_asks_once():
    b = _bridge_with_tracker()
    assert _loss_keyframe_due(b, 100.0, enabled=True) is False  # nothing lost
    b._nack_tracker.abandoned = 1
    assert _loss_keyframe_due(b, 100.0, enabled=True) is True
    b._last_pli_ts = 100.0
    assert _loss_keyframe_due(b, 102.0, enabled=True) is False  # same loss
    assert b._loss_pli_count == 1


def test_at_most_once_a_second_however_much_is_lost():
    b = _bridge_with_tracker()
    b._last_pli_ts = 100.0
    b._nack_tracker.pruned = 5
    assert _loss_keyframe_due(b, 100.5, enabled=True) is False  # too soon
    assert _loss_keyframe_due(b, 101.0, enabled=True) is True
    b._last_pli_ts = 101.0
    b._nack_tracker.cleared = 2  # more lost since
    assert _loss_keyframe_due(b, 101.4, enabled=True) is False
    assert _loss_keyframe_due(b, 102.1, enabled=True) is True


def test_no_tracker_yet_means_nothing_to_ask_for():
    assert _loss_keyframe_due(_Bridge(), 100.0, enabled=True) is False


# -- the publisher holds damaged video -------------------------------------- #

_IDR = b"\x65" + b"\x00" * 40
_P = b"\x41" + b"\x00" * 40


def _video_payloads(go2rtc):
    """First payload byte of each video RTP packet go2rtc received (PT 96)."""
    out = []
    for _ch, data in list(go2rtc.frames):
        if len(data) > 12 and data[1] & 0x7F == 96:
            out.append(data[12])
    return out


def _publish_with_a_gap(go2rtc, monkeypatch, drop):
    """IDR, P, [lost], P, P - expired - then an IDR and a P."""
    monkeypatch.setenv("AIDOT_PUBLISH_DROP_DAMAGED", "1" if drop else "0")
    a_port, v_port = _free_udp_ports(2)
    proc = rp.LoopbackRtpPublisher(
        _serve_sdp(a_port, v_port), go2rtc.url(), device_id="cam"
    )
    tx = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)

    def send(seq, payload):
        tx.sendto(
            rp.build_rtp(96, True, seq, 3000 * seq, 0xCAFE, payload),
            ("127.0.0.1", v_port),
        )
        time.sleep(0.02)

    try:
        assert _wait(lambda: "RECORD" in go2rtc.requests)
        send(1, _IDR)
        send(2, _P)
        send(4, _P)  # 3 never comes
        send(5, _P)
        assert _wait(lambda: proc.publish_stats()["reorder_skipped"] == 1, 5.0)
        send(6, _P)
        send(7, _IDR)
        send(8, _P)
        want = 4 if drop else 7
        assert _wait(lambda: len(_video_payloads(go2rtc)) >= want, 5.0)
        time.sleep(0.2)
        return proc.publish_stats(), _video_payloads(go2rtc)
    finally:
        tx.close()
        proc.terminate()
        proc.wait(3)


def test_off_forwards_the_damaged_frames(go2rtc, monkeypatch):
    stats, video = _publish_with_a_gap(go2rtc, monkeypatch, drop=False)
    assert stats["damaged_dropped"] == 0
    assert video == [0x65, 0x41, 0x41, 0x41, 0x41, 0x65, 0x41]


def test_on_holds_the_damaged_frames_until_the_keyframe(go2rtc, monkeypatch):
    stats, video = _publish_with_a_gap(go2rtc, monkeypatch, drop=True)
    # 4, 5 and 6 followed the given-up gap; 7 is the keyframe, 8 follows it.
    assert stats["damaged_episodes"] == 1
    assert stats["damaged_dropped"] == 3
    assert video == [0x65, 0x41, 0x65, 0x41]  # 1, 2, 7, 8

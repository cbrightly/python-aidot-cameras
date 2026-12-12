"""The SDES bridge forwards each RTP packet once (AIDOT_SDES_DEDUP).

A camera reached by two routes (the TURN relay and a NAT path) delivers every
packet twice. libsrtp's replay check rejects the second copy, and the bridge
used to forward it as it came - ciphertext under a sequence number ffmpeg
already had: ``RTP: missed 65534 packets``, hundreds of decode errors a pass,
and audio about twice its length, clipped at full scale.

The filter itself is tested on its own; the last tests drive the real bridge
thread over loopback UDP with a duplicated SRTP stream and read what reached
the serve's loopback ports.
"""

from __future__ import annotations

import base64
import inspect
import os
import socket
import struct
import threading
import time
import types

import pytest

from aidot_cameras import settings
from aidot_cameras.camera import health
from aidot_cameras.camera import sdes_open
from aidot_cameras.camera.sdes import SdesSession
from aidot_cameras.camera.sdes_open import (
    _RtpDuplicateFilter,
    _sdes_dedup_enabled,
    make_sdes_bridge,
)


def _rtp(seq, ts=1000, ssrc=0x11223344, pt=96, payload=b"x" * 20):
    return struct.pack("!BBHII", 0x80, pt, seq & 0xFFFF, ts, ssrc) + payload


def _pass(f, kind, pkt):
    """What the bridge does: ask first, remember once it has decrypted."""
    if f.repeat(kind, pkt):
        return False
    f.remember(kind, pkt)
    return True


# --- the filter ------------------------------------------------------------ #


def test_a_duplicate_is_dropped_and_counted():
    f = _RtpDuplicateFilter()
    out = [_pass(f, "video", _rtp(s, ts=s * 10)) for s in (1, 1, 2, 2, 2, 3)]
    assert out == [True, False, True, False, False, True]
    assert f.dropped == {"video": 2 + 1, "audio": 0}


def test_audio_and_video_are_counted_apart():
    f = _RtpDuplicateFilter()
    for kind, pt in (("video", 96), ("audio", 8)):
        for s in (5, 5, 6):
            _pass(f, kind, _rtp(s, ts=s, pt=pt))
    _pass(f, "audio", _rtp(6, ts=6, pt=8))
    assert f.dropped == {"video": 1, "audio": 2}


def test_a_late_packet_seen_for_the_first_time_passes():
    f = _RtpDuplicateFilter()
    order = [10, 11, 13, 14, 12, 15, 9]
    assert all(_pass(f, "video", _rtp(s, ts=s * 3000)) for s in order)
    assert f.dropped["video"] == 0
    # ...and its own later copy is a repeat.
    assert _pass(f, "video", _rtp(12, ts=12 * 3000)) is False


def test_the_sixteen_bit_wrap():
    f = _RtpDuplicateFilter()
    seqs = [65533, 65534, 65535, 0, 1, 2]
    assert all(_pass(f, "audio", _rtp(s, ts=i * 160, pt=8)) for i, s in enumerate(seqs))
    # Copies on both sides of the wrap are repeats.
    assert _pass(f, "audio", _rtp(65535, ts=2 * 160, pt=8)) is False
    assert _pass(f, "audio", _rtp(0, ts=3 * 160, pt=8)) is False
    # The next lap's packet in the same slot, with its own timestamp, is not.
    assert _pass(f, "audio", _rtp(65535 + 2048, ts=99 * 160, pt=8)) is True


def test_a_forward_jump_forwards_the_fresh_packets():
    f = _RtpDuplicateFilter()
    for s in range(100, 200):
        _pass(f, "video", _rtp(s, ts=s * 3000))
    # A resync 30000 ahead, then on from there.
    fresh = [_rtp(s, ts=900000 + s) for s in range(30100, 30300)]
    assert all(_pass(f, "video", p) for p in fresh)
    assert f.dropped["video"] == 0


def test_a_restart_back_over_numbers_already_seen_is_not_a_repeat():
    # The camera restarts its numbering inside the window just used: same
    # sequence numbers, but a clock that has moved on. Fresh packets, all.
    f = _RtpDuplicateFilter()
    for s in range(1000, 1500):
        _pass(f, "video", _rtp(s, ts=s * 3000))
    restarted = [_rtp(s, ts=10_000_000 + s * 3000) for s in range(1000, 1500)]
    assert all(_pass(f, "video", p) for p in restarted)
    assert f.dropped["video"] == 0


def test_a_first_time_retransmission_fills_the_gap_and_its_copy_does_not():
    f = _RtpDuplicateFilter()
    for s in (50, 51, 53, 54, 55):  # 52 lost on the air
        _pass(f, "video", _rtp(s, ts=s * 3000))
    repair = _rtp(52, ts=52 * 3000)  # NACK repair: original SSRC and seq
    assert _pass(f, "video", repair) is True
    assert _pass(f, "video", repair) is False  # the other route's copy


def test_two_ssrcs_are_independent():
    f = _RtpDuplicateFilter()
    a = _rtp(7, ts=700, ssrc=0xAAAA0001)
    b = _rtp(7, ts=700, ssrc=0xBBBB0002)
    assert _pass(f, "video", a) is True
    assert _pass(f, "video", b) is True
    assert _pass(f, "video", a) is False
    assert _pass(f, "video", b) is False


def test_a_copy_that_was_never_remembered_passes():
    # The first copy failed to decrypt, so the bridge did not remember it; the
    # other route's copy is the good one and must get through.
    f = _RtpDuplicateFilter()
    pkt = _rtp(3, ts=3)
    assert f.repeat("video", pkt) is False
    assert f.repeat("video", pkt) is False
    assert f.dropped["video"] == 0


@pytest.mark.parametrize(
    "pkt",
    [
        b"",
        b"\x80\x60\x00",  # short
        struct.pack("!BBHII", 0x81, 200, 6, 1, 2) + b"\0" * 20,  # RTCP SR
        struct.pack("!BBHII", 0x81, 201, 7, 1, 2),  # RTCP RR
        b"\x00\x01\x00\x00\x21\x12\xa4\x42" + b"\0" * 12,  # STUN
        b"\xc8\x00\x00\x10" + b"\0" * 16,  # SCTP-in-0xC8 / TUTK
    ],
)
def test_anything_not_rtp_is_never_a_repeat(pkt):
    f = _RtpDuplicateFilter()
    for _ in range(3):
        f.remember("video", pkt)
        assert f.repeat("video", pkt) is False
    assert f.dropped["video"] == 0


def test_streams_past_the_cap_forget_the_oldest():
    f = _RtpDuplicateFilter()
    for i in range(sdes_open._DEDUP_MAX_STREAMS + 3):
        f.remember("video", _rtp(1, ssrc=i))
    assert len(f._windows) == sdes_open._DEDUP_MAX_STREAMS
    assert f.repeat("video", _rtp(1, ssrc=0)) is False  # forgotten
    assert f.repeat("video", _rtp(1, ssrc=sdes_open._DEDUP_MAX_STREAMS + 2))


@pytest.mark.parametrize("window", [0, 3, 1000, 131072])
def test_the_window_must_divide_the_sequence_space(window):
    with pytest.raises(ValueError):
        _RtpDuplicateFilter(window)


def test_a_packet_costs_constant_work():
    # A sliding window that scanned would show here; the ring does not.
    f = _RtpDuplicateFilter()
    pkts = [_rtp(s, ts=s) for s in range(20000)]
    t0 = time.perf_counter()
    for p in pkts:
        _pass(f, "video", p)
        f.repeat("video", p)
    per_pkt = (time.perf_counter() - t0) / len(pkts)
    assert per_pkt < 50e-6


# --- the switch ------------------------------------------------------------ #


def test_on_by_default(monkeypatch):
    monkeypatch.delenv("AIDOT_SDES_DEDUP", raising=False)
    assert _sdes_dedup_enabled() is True


@pytest.mark.parametrize("val", ["0", "false", "no", "off"])
def test_it_can_be_turned_off(monkeypatch, val):
    monkeypatch.setenv("AIDOT_SDES_DEDUP", val)
    assert _sdes_dedup_enabled() is False


def test_the_knob_is_registered_on():
    knob = settings.KNOBS["AIDOT_SDES_DEDUP"]
    assert knob.default is True
    assert settings.read_knob(knob, {"AIDOT_SDES_DEDUP": "0"}) is False
    assert settings.read_knob(knob, {}) is True


def _bridge_kwargs(**over):
    """Every keyword make_sdes_bridge requires, as inert stand-ins."""
    sig = inspect.signature(make_sdes_bridge)
    kw = {
        name: None
        for name, p in sig.parameters.items()
        if p.default is inspect.Parameter.empty
    }
    kw["self"] = types.SimpleNamespace(device_id="dedup-test")
    kw.update(over)
    return kw


def test_the_bridge_has_a_filter_by_default(monkeypatch):
    monkeypatch.delenv("AIDOT_SDES_DEDUP", raising=False)
    fn = make_sdes_bridge(**_bridge_kwargs())
    assert isinstance(fn._rtp_dedup, _RtpDuplicateFilter)


def test_zero_leaves_the_bridge_without_one(monkeypatch):
    monkeypatch.setenv("AIDOT_SDES_DEDUP", "0")
    fn = make_sdes_bridge(**_bridge_kwargs())
    assert fn._rtp_dedup is None


# --- where the counts show ------------------------------------------------- #


def _bare_session(bridge):
    sess = SdesSession.__new__(SdesSession)
    sess._proc = object()
    sess._media_counts = [10, 1000]
    sess._media_progress = [0.0]
    sess._first_video_pt = [None]
    sess._first_audio_pt = [None]
    sess._media_path = [None]
    if bridge is not None:
        sess._bridge_diag = bridge
    return sess


def test_media_stats_carries_the_duplicates_per_kind():
    f = _RtpDuplicateFilter()
    f.dropped.update(video=6326, audio=40)
    stats = _bare_session(types.SimpleNamespace(_rtp_dedup=f)).media_stats()
    assert stats["duplicate"] == 6366
    assert (stats["duplicate_video"], stats["duplicate_audio"]) == (6326, 40)


def test_media_stats_says_nothing_with_the_filter_off_or_no_bridge():
    for bridge in (None, types.SimpleNamespace(_rtp_dedup=None)):
        stats = _bare_session(bridge).media_stats()
        assert "duplicate" not in stats and stats["packets"] == 10


def _snap(**kw):
    base = {"packets": 0, "bytes": 0, "last_media_monotonic": 0.0}
    base.update(kw)
    return base


def test_the_health_line_shows_a_periods_duplicates():
    prev = _snap(packets=100, duplicate=10, duplicate_video=8, duplicate_audio=2)
    cur = _snap(packets=200, duplicate=110, duplicate_video=90, duplicate_audio=20)
    line = health.format_health_line("dev1", 60.0, prev, cur, 0.0)
    assert "dup=100 (video=82 audio=18)" in line


def test_the_health_line_omits_a_period_without_duplicates():
    prev = _snap(packets=100, duplicate=10, duplicate_video=8, duplicate_audio=2)
    cur = _snap(packets=200, duplicate=10, duplicate_video=8, duplicate_audio=2)
    assert "dup=" not in health.format_health_line("dev1", 60.0, prev, cur, 0.0)


# --- the real bridge, fed a duplicated stream ------------------------------ #


def _srtp_pair():
    pylibsrtp = pytest.importorskip("pylibsrtp")
    key = os.urandom(30)

    def session(direction):
        pol = pylibsrtp.Policy(
            key=key,
            ssrc_type=direction,
            srtp_profile=pylibsrtp.Policy.SRTP_PROFILE_AES128_CM_SHA1_80,
        )
        pol.allow_repeat_tx = True
        return pylibsrtp.Session(policy=pol)

    def build_rx(key_b64):
        assert base64.b64decode(key_b64) == key
        return session(pylibsrtp.Policy.SSRC_ANY_INBOUND)

    return (
        session(pylibsrtp.Policy.SSRC_ANY_OUTBOUND),
        build_rx,
        base64.b64encode(key).decode(),
    )


def _udp(timeout=None):
    s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    s.setsockopt(socket.SOL_SOCKET, socket.SO_RCVBUF, 1 << 20)
    s.bind(("127.0.0.1", 0))
    if timeout is not None:
        s.settimeout(timeout)
    return s


def _drain(sock, quiet_s=0.5):
    got = []
    sock.settimeout(quiet_s)
    while True:
        try:
            got.append(sock.recv(4096))
        except (TimeoutError, BlockingIOError):
            return got


def _run_bridge(monkeypatch, dedup: str, stream):
    """Send ``stream`` (plaintext RTP) through a real bridge thread as SRTP,
    each packet twice, and return (video, audio) as the serve received them."""
    monkeypatch.setenv("AIDOT_SDES_DEDUP", dedup)
    monkeypatch.setenv("AIDOT_SDES_NACK", "0")
    tx, build_rx, key_b64 = _srtp_pair()
    cam_media = _udp()  # the bridge's camera-facing socket (BUNDLE: one)
    cam_other = _udp()
    lo_video, lo_audio = _udp(), _udp()
    camera = _udp()  # the camera's own socket, and a second route
    second_route = _udp()
    statuses = []
    fn = make_sdes_bridge(
        **_bridge_kwargs(
            _answer_pt_kinds={96: "video", 8: "audio"},
            _answer_video_pt=[96],
            _audio_sock=cam_media,
            _video_sock=cam_other,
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
            _lo_audio_port=lo_audio.getsockname()[1],
            _lo_video_port=lo_video.getsockname()[1],
            _media_counts=[0, 0],
            _media_path=[None],
            _media_progress=[0.0],
            _our_tx_srtp_key_audio=key_b64,
            _proc_holder=[None],
            _relay_addrs=[],
            _sctp={"state": "CLOSED"},
            _socket_br=socket,
            _status=statuses.append,
            _talk_state=None,
            _teardown_holder=[False],
            _trace=lambda *_a, **_k: None,
            _turn_send_indication=lambda *_a, **_k: False,
            _build_srtp_rx=build_rx,
            _is_self_peer_ip=lambda *_a, **_k: False,
            _on_srtp_rx_built=lambda *_a: None,
            _on_srtp_rx_error=lambda *_a: None,
            get_srtp_key_audio=lambda: key_b64,
            get_cam_key_audio=lambda: key_b64,
            get_dc_answer_has_app=lambda: False,
        )
    )
    thread = threading.Thread(target=fn, daemon=True)
    thread.start()
    try:
        dest = cam_media.getsockname()
        for i, pkt in enumerate(stream):
            wire = tx.protect(pkt)
            camera.sendto(wire, dest)
            second_route.sendto(wire, dest)  # the same packet, again
            if i % 16 == 15:
                time.sleep(0.005)
        video, audio = _drain(lo_video), _drain(lo_audio)
    finally:
        for s in (cam_media, cam_other):
            s.close()
        thread.join(timeout=5)
        for s in (lo_video, lo_audio, camera, second_route):
            s.close()
    assert not thread.is_alive()
    return fn, video, audio, statuses


def _seqs(pkts):
    return [struct.unpack_from("!H", p, 2)[0] for p in pkts]


def _stream():
    out = []
    for i in range(120):
        out.append(_rtp(65500 + i, ts=1_000_000 + i * 3000, pt=96, ssrc=0x5075))
        if i % 3 == 0:
            out.append(
                _rtp(
                    40000 + i // 3,
                    ts=5000 + (i // 3) * 160,
                    pt=8,
                    ssrc=0x5073,
                    payload=b"\xd5" * 160,
                )
            )
    return out


def test_the_bridge_forwards_each_packet_of_a_duplicated_stream_once(monkeypatch):
    stream = _stream()
    fn, video, audio, statuses = _run_bridge(monkeypatch, "1", stream)
    sent_v = _seqs(p for p in stream if p[1] & 0x7F == 96)
    sent_a = _seqs(p for p in stream if p[1] & 0x7F == 8)
    assert _seqs(video) == sent_v  # in order, every one, once (across the wrap)
    assert _seqs(audio) == sent_a
    # Plaintext: the payload the camera encrypted, not ciphertext.
    assert all(p[12:] == b"\xd5" * 160 for p in audio)
    assert fn._rtp_dedup.dropped == {"video": len(sent_v), "audio": len(sent_a)}
    assert any("arrive twice" in s for s in statuses)


def test_with_the_filter_off_the_copies_reach_the_serve(monkeypatch):
    # What the field saw: the second copy fails the SRTP replay check and is
    # forwarded as it came, ciphertext under a sequence number already sent.
    stream = _stream()
    fn, video, audio, _ = _run_bridge(monkeypatch, "0", stream)
    assert fn._rtp_dedup is None
    n_audio = sum(1 for p in stream if p[1] & 0x7F == 8)
    assert len(audio) == 2 * n_audio
    assert sum(1 for p in audio if p[12:] != b"\xd5" * 160) == n_audio

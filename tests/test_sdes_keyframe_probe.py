"""The SDES keyframe probe: what it parses, what its bridge hooks do, and what
its analysis concludes from a known packet stream.

``scripts/sdes_keyframe_probe.py`` measures a live SDES camera from outside
the bridge thread. These run its pure parts and its hooks against fakes: a
fake bridge (the attributes the real one publishes), a fake SRTCP session and
socket, and synthetic RTP.
"""

import os
import struct
import sys
import types

sys.path.insert(
    0,
    os.path.join(
        os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "scripts"
    ),
)

import sdes_keyframe_probe as skp  # noqa: E402

VIDEO_SSRC = 0x11223344
AUDIO_SSRC = 0x55667788


def _rtp(
    seq, ts, payload, ssrc=VIDEO_SSRC, pt=96, marker=False, csrc=0, ext=b"", pad=0
):
    b0 = 0x80 | (csrc & 0x0F) | (0x10 if ext else 0) | (0x20 if pad else 0)
    hdr = struct.pack("!BBHII", b0, (0x80 if marker else 0) | pt, seq, ts, ssrc)
    hdr += b"\x00\x00\x00\x01" * csrc
    if ext:
        hdr += struct.pack("!HH", 0xBEDE, len(ext) // 4) + ext
    body = payload + (b"\x00" * (pad - 1) + bytes([pad]) if pad else b"")
    return hdr + body


# --------------------------------------------------------------------------- #
# Parsing
# --------------------------------------------------------------------------- #


def test_h265_single_aggregation_and_fragment_starts():
    assert skp.h265_nal_starts(bytes([19 << 1, 1, 0xAA])) == {19}
    ap = bytes([48 << 1, 1])
    for t in (32, 33, 34):
        nal = bytes([t << 1, 1, 0xFF])
        ap += struct.pack("!H", len(nal)) + nal
    assert skp.h265_nal_starts(ap) == {32, 33, 34}
    fu_start = bytes([49 << 1, 1, 0x80 | 19, 0xAA])
    fu_mid = bytes([49 << 1, 1, 19, 0xAA])
    assert skp.h265_nal_starts(fu_start) == {19}
    assert skp.h265_nal_starts(fu_mid) == set()


def test_rtp_payload_skips_csrcs_extension_and_padding():
    pkt = _rtp(1, 2, b"\x65hello", csrc=2, ext=b"\x01\x02\x03\x04", pad=3)
    assert skp.rtp_payload(pkt) == b"\x65hello"
    assert skp.rtp_header(pkt) == (96, 1, 2, VIDEO_SSRC)
    assert skp.rtp_header(b"\x00" * 12) is None


def test_rtcp_kind_reads_the_clear_header():
    assert skp.rtcp_kind(skp.build_pli(1, 2)) == "pli"
    assert skp.rtcp_kind(skp.build_fir(1, 2, 3)) == "fir"
    assert skp.rtcp_kind(struct.pack("!BBH", 0x81, 205, 3)) == "nack"
    assert skp.rtcp_kind(struct.pack("!BBH", 0x81, 201, 7)) == "rr"
    assert skp.rtcp_kind(b"\x00\x01") == "other"


def test_guess_codec_tells_h264_fragments_from_h265():
    # H.264 FU-A middles of a P slice: 0x7c then FU header 0x01 - the case a
    # naive "second byte is 0x01" check gets wrong.
    h264 = [bytes([0x7C, 0x01])] * 20 + [bytes([0x7C, 0x85])]
    h265 = [bytes([49 << 1, 0x01])] * 20 + [bytes([1 << 1, 0x01])]
    assert skp.guess_codec(h264) == "h264"
    assert skp.guess_codec(h265) == "h265"


def test_phases_and_arms_parse_and_refuse_unknowns():
    assert skp.parse_phases("none:20, pliplain:5") == [
        ("none", 20.0),
        ("pliplain", 5.0),
    ]
    assert skp.parse_arms("lib,none") == ["lib", "none"]
    for bad in (lambda: skp.parse_phases("pl1:3"), lambda: skp.parse_arms("both")):
        try:
            bad()
        except ValueError:
            continue
        raise AssertionError("an unknown name was accepted")


# --------------------------------------------------------------------------- #
# Hooks
# --------------------------------------------------------------------------- #


class _Sock:
    def __init__(self):
        self.sent = []

    def sendto(self, data, addr):
        self.sent.append((bytes(data), addr))
        return len(data)


class _Srtcp:
    # Real SRTCP keeps the first header in the clear and appends the E flag,
    # index and auth tag; what the probe classifies by is the clear part.
    def protect_rtcp(self, raw):
        return raw + b"\x80\x00\x00\x01TAG"


def _fake_module():
    calls = {"nack_seqs": 0, "sent_nacks": 0}

    def _ensure(holder, key, build, **kw):
        return build(key)

    def _nack_seqs(bridge_fn, seq, now, enabled=None):
        calls["nack_seqs"] += 1
        return []

    def _send_nack(send, srtcp_sess, sender_ssrc, media_ssrc, lost):
        calls["sent_nacks"] += 1
        return True

    mod = types.SimpleNamespace(
        _ensure_srtp_rx_session=_ensure,
        _video_nack_seqs=_nack_seqs,
        _send_video_nack=_send_nack,
    )
    return mod, calls


def _bridge(sock):
    def _bridge_fn():  # the real bridge is a function carrying attributes
        pass

    _bridge_fn._cam_srtp_sock = sock
    _bridge_fn._cam_srtp_src = ("192.0.2.1", 5000)
    _bridge_fn._cam_video_ssrc = VIDEO_SSRC
    _bridge_fn._pli_tx_sess = _Srtcp()
    return _bridge_fn


def _library_pli(bridge):
    # What the bridge's PLI tick does: protect, then the socket attribute.
    raw = skp.build_pli(skp.SENDER_SSRC, VIDEO_SSRC)
    bridge._cam_srtp_sock.sendto(
        bridge._pli_tx_sess.protect_rtcp(raw), bridge._cam_srtp_src
    )


def test_none_arm_holds_the_startup_pli_and_lib_arm_sends_it():
    for arm, expect_sent in (("none", 0), ("lib", 1)):
        mod, calls = _fake_module()
        rec = skp.SdesRecorder()
        state = skp.ProbeState(rec, arm)
        undo = skp.install_hooks(state, mod)
        sock = _Sock()
        b = _bridge(sock)
        mod._video_nack_seqs(b, 1, 0.0)  # first video packet: proxy goes in
        assert calls["nack_seqs"] == 1
        assert isinstance(b._cam_srtp_sock, skp._SockProxy)
        _library_pli(b)
        assert len(sock.sent) == expect_sent
        assert rec.lib_rtcp[-1][1:] == ("pli", arm == "none")
        state.restore()
        assert b._cam_srtp_sock is sock
        for fn in undo:
            fn()
        assert mod._video_nack_seqs.__name__ == "_nack_seqs"


def test_phases_hold_library_plis_unless_asked_not_to():
    rec = skp.SdesRecorder()
    st = skp.ProbeState(rec, "lib")
    st.mode = "phases"
    assert st.hold_library()
    st.library = True
    assert not st.hold_library()
    st.mode = "after"
    st.library = False
    assert not st.hold_library()


def test_queued_requests_go_out_from_the_bridge_thread_hook():
    mod, _ = _fake_module()
    rec = skp.SdesRecorder()
    state = skp.ProbeState(rec, "lib")
    skp.install_hooks(state, mod)
    sock = _Sock()
    b = _bridge(sock)
    state.queue.extend(["pli", "fir", "pliplain"])
    assert sock.sent == []  # nothing until the bridge thread passes by
    mod._video_nack_seqs(b, 1, 0.0)
    assert [k for _t, k, ok in rec.requests] == ["pli", "fir", "pliplain"]
    assert all(ok for _t, _k, ok in rec.requests)
    pli, fir, plain = (d for d, _a in sock.sent)
    tail = b"\x80\x00\x00\x01TAG"
    assert pli == skp.build_pli(skp.SENDER_SSRC, VIDEO_SSRC) + tail
    assert fir == skp.build_fir(skp.SENDER_SSRC, VIDEO_SSRC, 1) + tail
    assert plain == skp.build_pli(skp.SENDER_SSRC, VIDEO_SSRC)  # not protected
    assert all(a == ("192.0.2.1", 5000) for _d, a in sock.sent)


def test_a_request_without_an_srtcp_session_is_recorded_as_not_sent():
    mod, _ = _fake_module()
    rec = skp.SdesRecorder()
    state = skp.ProbeState(rec, "lib")
    skp.install_hooks(state, mod)
    b = _bridge(_Sock())
    del b._pli_tx_sess
    state.queue.append("pli")
    mod._video_nack_seqs(b, 1, 0.0)
    assert rec.requests[0][1:] == ("pli", False)
    assert state.errors


def test_rx_proxy_records_decrypted_and_failed_packets():
    mod, _ = _fake_module()
    rec = skp.SdesRecorder()
    state = skp.ProbeState(rec, "lib")
    skp.install_hooks(state, mod)

    class _Rx:
        def unprotect(self, data):
            if data[-1:] == b"!":
                raise ValueError("replay")
            return data

    sess = mod._ensure_srtp_rx_session(object(), "k", lambda _k: _Rx())
    sess.unprotect(_rtp(10, 900, bytes([0x65, 0x88])))
    try:
        sess.unprotect(_rtp(10, 900, b"!"))
    except ValueError:
        pass
    ok, bad = rec.srtp
    assert ok[2] == 10 and ok[7] == {5} and ok[6] is not None
    assert bad[2] == 10 and bad[6] is None


def test_nacks_are_counted():
    mod, _ = _fake_module()
    rec = skp.SdesRecorder()
    state = skp.ProbeState(rec, "lib")
    skp.install_hooks(state, mod)
    mod._send_video_nack(None, None, 1, 2, [5, 6, 7])
    assert rec.nacks[0][1] == 3


# --------------------------------------------------------------------------- #
# Analysis
# --------------------------------------------------------------------------- #

FPS = 20
TICK = 90000 // FPS


def _stream(rec, *, seconds, gop_s, start_on_key=True, t_offset=0.0):
    """A synthetic H.264 stream: one packet per frame, a keyframe every
    ``gop_s``. Returns the next (seq, ts, t)."""
    seq, ts = 1000, 5000
    frames = int(seconds * FPS)
    gop = int(gop_s * FPS)
    for i in range(frames):
        key = (i % gop == 0) if start_on_key else ((i + gop // 2) % gop == 0)
        nal = 0x65 if key else 0x41
        payload = bytes([nal]) + struct.pack("!I", i) + b"x" * 40
        rec.srtp.append(
            (
                t_offset + i / FPS,
                96,
                seq,
                ts,
                VIDEO_SSRC,
                len(payload),
                hash(payload) & 0xFFFFFFFF,
                frozenset({5} if key else {1}),
                frozenset(),
                payload[:2],
            )
        )
        seq += 1
        ts += TICK
    return seq, ts


def test_startup_metrics_from_a_stream_that_does_not_open_on_a_keyframe():
    rec = skp.SdesRecorder()
    _stream(rec, seconds=10, gop_s=2.0, start_on_key=False, t_offset=1.0)
    rec.lib_rtcp = [(1.0, "pli", False), (2.5, "pli", True)]
    res = skp.analyse_sdes(rec, [("none", 4.0)], 6.0, VIDEO_SSRC, "h264")
    st = res["startup"]
    assert st["first_video_s"] == 1.0
    assert st["starts_on_keyframe"] is False
    assert st["first_keyframe_after_video_s"] == 1.0  # half a GOP in
    assert st["frames_before_first_keyframe"] == 20
    assert st["startup_kf_spacing_s"] == [2.0, 2.0]
    assert st["startup_lib_pli"] == [
        {"at_s": 0.0, "held": False},
        {"at_s": 1.5, "held": True},
    ]
    assert st["startup_pli_to_next_kf_s"] == [1.0]


def test_a_replay_and_a_prompt_keyframe_are_told_apart():
    rec = skp.SdesRecorder()
    seq, ts = _stream(rec, seconds=10, gop_s=3.0)
    t = 10.0
    # A request at 10.0 s answered by a fresh keyframe 0.1 s later...
    rec.requests.append((t, "pli", True))
    key = b"\x65" + b"fresh" * 10
    rec.srtp.append(
        (
            t + 0.1,
            96,
            seq,
            ts,
            VIDEO_SSRC,
            len(key),
            1,
            frozenset({5}),
            frozenset(),
            key[:2],
        )
    )
    seq += 1
    # ...and a request at 11.0 s answered by a replay of the first three
    # frames: new sequence numbers, the ORIGINAL timestamps and bytes.
    rec.requests.append((11.0, "pli", True))
    for i, r in enumerate(rec.srtp[:3]):
        rec.srtp.append(
            (11.2 + i * 0.01, 96, seq, r[3], VIDEO_SSRC, r[5], r[6], r[7], r[8], r[9])
        )
        seq += 1
    rec.srtp.sort(key=lambda r: r[0])
    res = skp.analyse_sdes(rec, [("pli", 3.0)], 9.5, VIDEO_SSRC, "h264")
    ph = res["phases"][0]
    assert ph["keyframes_new"] == 1
    assert ph["req_to_next_keyframe_s"][0] == 0.1
    assert ph["req_kf_within_1s"] == 1
    assert ph["replays"] == 1 and ph["replay_frames"] == 3
    assert ph["keyframes_replayed"] == 1
    assert ph["content_repeat_pkts"] == 3
    assert res["content_repeat_pkts_total"] == 3


def test_parameter_set_repeats_are_not_content_repeats():
    vp = [
        (0.0, 1, 0, 20, True, True, 96, VIDEO_SSRC, 7, False),
        (3.0, 90, 270000, 20, True, True, 96, VIDEO_SSRC, 7, False),
    ]
    assert skp.content_repeats(vp) == []


def test_the_bridge_still_calls_what_the_probe_hooks():
    """The probe patches module globals the bridge looks up per packet and
    swaps the socket attribute its PLI goes out through. If a refactor stops
    either, the probe would measure nothing while reporting zeros."""
    import inspect

    from aidot_cameras.camera import sdes_open

    src = inspect.getsource(sdes_open.make_sdes_bridge)
    for call in (
        "_ensure_srtp_rx_session(",
        "_video_nack_seqs(",
        "_send_video_nack(",
        # Read from the attribute at each send (the probe swaps it), and
        # handed to the relay-aware sender, not written to directly.
        "_bridge_fn._cam_srtp_sock,",
        "_br_send_to_cam(",
        '"_pli_tx_sess"',
        "_rtcp_tx_session(_bridge_fn,",
    ):
        assert call in src, call
    # Since 1.5.9 the SRTCP session is built by this helper, under the same
    # attribute the probe reads, whether or not a PLI ever goes out.
    assert "bridge_fn._pli_tx_sess = sess" in inspect.getsource(
        sdes_open._rtcp_tx_session
    )
    assert sdes_open._CAM_RTCP_SENDER_SSRC == skp.SENDER_SSRC


# --- a session that reaches the camera through our relay ------------------- #


def test_the_proxy_is_found_as_the_socket_it_stands_in_for():
    # turn_send_indication looks the allocation up by the socket it is given.
    from aidot_cameras.camera.sdes_open import turn_send_indication

    sock = _Sock()
    rec = skp.SdesRecorder()
    proxy = skp._SockProxy(sock, skp.ProbeState(rec, "lib"))
    relay_addrs = {sock: ("192.0.2.50", 50000, "realm", "nonce", "198.51.100.9", 3478)}
    assert relay_addrs.get(proxy) is relay_addrs[sock]
    raw = skp.build_pli(skp.SENDER_SSRC, VIDEO_SSRC)
    assert turn_send_indication(relay_addrs, proxy, "203.0.113.7", 40000, raw) is True
    # It went to the TURN server, wrapped, and was counted as the PLI it is.
    ((wire, addr),) = sock.sent
    assert addr == ("198.51.100.9", 3478)
    assert skp.send_indication_payload(wire) == raw
    assert rec.lib_rtcp[-1][1:] == ("pli", False)


def test_a_wrapped_library_pli_is_held_like_a_bare_one():
    from aidot_cameras.camera.sdes_open import turn_send_indication

    sock = _Sock()
    rec = skp.SdesRecorder()
    proxy = skp._SockProxy(sock, skp.ProbeState(rec, "none"))
    relay_addrs = {sock: ("192.0.2.50", 50000, "realm", "nonce", "198.51.100.9", 3478)}
    raw = skp.build_pli(skp.SENDER_SSRC, VIDEO_SSRC)
    turn_send_indication(relay_addrs, proxy, "203.0.113.7", 40000, raw)
    assert sock.sent == []
    assert rec.lib_rtcp[-1][1:] == ("pli", True)


def test_what_is_not_a_send_indication_is_classified_as_it_was():
    assert skp.send_indication_payload(b"") is None
    assert skp.send_indication_payload(skp.build_pli(1, 2)) is None
    assert skp.send_indication_payload(b"\x00\x16" + b"\x00" * 30) is None


def test_the_probes_own_request_goes_out_the_bridges_relay_aware_sender():
    rec = skp.SdesRecorder()
    state = skp.ProbeState(rec, "lib")
    sock = _Sock()
    b = _bridge(sock)
    handed = []
    b._send_to_cam = handed.append
    state.bridge, state.real_sock = b, sock
    assert state._send("pli") is True
    assert len(handed) == 1 and skp.rtcp_kind(handed[0]) == "pli"
    assert sock.sent == []
    # Without one (a bridge that has not seen video), the socket as before.
    del b._send_to_cam
    assert state._send("pli") is True
    assert len(sock.sent) == 1

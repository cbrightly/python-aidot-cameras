"""SDES sessions ask for no keyframes: live ones since 1.5.9, playback since 1.8.0.

Measured on both SDES models (python-aidot-cameras-ci run 48974975061): the
A001064 keeps a fixed 1.0 s keyframe interval and the A001513 a fixed 3.0-3.3 s
one, whatever is sent. An SRTCP-protected PLI never brought a keyframe sooner;
it made the camera replay everything since its last keyframe, which the bridge
drops as re-sent frames. With the start-up burst held every camera still opened
on a keyframe within 0.15 s of its first video packet.

A camera playing a recording jumps to its next keyframe when asked. SD playback
kept the old schedule (at 0, 1.5, 3.5 and 6.5 s, then every 30 s), and 0.5 s
after each request an A001064 left out what remained of the 4 s to the next
keyframe: 46 of a night clip's 301 pictures. An A001513's 15 s clip came with
115 of 222. Without them every picture came, on both, and all eight seeks landed
as before (2026-12-26). The A001513's firmware says why: see the comment where
the bridge builds its SRTCP session.

So no session sends one, whatever the retired settings say. NACK is unaffected
and still goes out under SRTCP.

These drive the real bridge thread over loopback UDP and read the RTCP the
camera would receive.
"""

from __future__ import annotations

import base64
import os
import socket
import threading
import time

import pytest

from aidot_cameras.camera.sdes_open import make_sdes_bridge

from tests.test_sdes_dedup import _bridge_kwargs, _drain, _rtp, _udp

_RETIRED = {
    "AIDOT_SDES_PLI_GAPS": "0,0.3",
    "AIDOT_SDES_PLI_S": "0.35",
    "AIDOT_SDES_STALL_PLI": "1",
    "AIDOT_SDES_LOSS_PLI": "1",
}


# --- the real bridge -------------------------------------------------------- #

_VIDEO_SSRC = 0x5075


def _srtp_sessions():
    """(camera's SRTP TX, bridge's RX builder, key, an SRTCP reader for what
    the bridge sends the camera)."""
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

    return (
        session(pylibsrtp.Policy.SSRC_ANY_OUTBOUND),
        lambda _key_b64: session(pylibsrtp.Policy.SSRC_ANY_INBOUND),
        base64.b64encode(key).decode(),
        session(pylibsrtp.Policy.SSRC_ANY_INBOUND),
    )


def _feedback(rtcp_rx, datagrams):
    """The (kind, protected) of each RTCP feedback packet the camera got."""
    out = []
    for d in datagrams:
        if len(d) < 8 or not 200 <= d[1] <= 206:
            continue
        try:
            plain, protected = rtcp_rx.unprotect_rtcp(d), True
        except Exception:
            plain, protected = d, False
        fmt, pt = plain[0] & 0x1F, plain[1]
        if pt == 206 and fmt == 1:
            out.append(("PLI", protected))
        elif pt == 205 and fmt == 1:
            out.append(("NACK", protected))
    return out


def _run(monkeypatch, env, *, seconds=1.2, session_mode=1, gap_at=None, pause=None):
    """Feed the real bridge ``seconds`` of video, one packet every 20 ms, and
    return (bridge, feedback the camera received, status lines). ``pause`` is
    (packet number, seconds): the camera is silent that long before it."""
    for name in _RETIRED:
        monkeypatch.delenv(name, raising=False)
    for name, value in env.items():
        monkeypatch.setenv(name, value)
    tx, build_rx, key_b64, rtcp_rx = _srtp_sessions()
    cam_media, cam_other = _udp(), _udp()
    lo_video, lo_audio = _udp(), _udp()
    camera = _udp()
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
            _session_mode=session_mode,
        )
    )
    thread = threading.Thread(target=fn, daemon=True)
    thread.start()
    got = []
    camera.setblocking(False)
    try:
        dest = cam_media.getsockname()
        n = int(seconds / 0.02)
        seq = 1000
        for i in range(n):
            if gap_at is not None and i == gap_at:
                seq += 1  # one packet lost on the air
            if pause is not None and i == pause[0]:
                time.sleep(pause[1])
            camera.sendto(
                tx.protect(_rtp(seq, ts=90_000 + i * 1800, ssrc=_VIDEO_SSRC)), dest
            )
            seq += 1
            time.sleep(0.02)
            while True:
                try:
                    got.append(camera.recv(4096))
                except (BlockingIOError, TimeoutError):
                    break
        got += _drain(camera, quiet_s=0.3)
    finally:
        for s in (cam_media, cam_other):
            s.close()
        thread.join(timeout=5)
        for s in (lo_video, lo_audio, camera):
            s.close()
    assert not thread.is_alive()
    return fn, _feedback(rtcp_rx, got), statuses


def _plis(fb):
    return [p for kind, p in fb if kind == "PLI"]


@pytest.mark.parametrize("env", [{}, _RETIRED], ids=["default", "retired settings"])
def test_a_live_session_sends_no_pli(monkeypatch, env):
    fn, fb, statuses = _run(monkeypatch, env, gap_at=20)
    assert _plis(fb) == []
    # NACK still goes out, under SRTCP: the session is built for it even
    # though no PLI ever built it.
    nacks = [p for kind, p in fb if kind == "NACK"]
    assert nacks and all(nacks)
    assert fn._pli_tx_sess is not None
    assert any("SRTP-TX-KEY sender=PLI" in s for s in statuses)


def test_sd_playback_sends_no_pli(monkeypatch):
    # Past the second request of the old schedule.
    _fn, fb, _ = _run(monkeypatch, {}, session_mode=2, seconds=1.8, gap_at=20)
    assert _plis(fb) == []
    assert any(kind == "NACK" for kind, _p in fb)

"""SDES live sessions ask for no keyframes on their own (1.5.9).

Measured on both SDES models (python-aidot-cameras-ci run 48974975061): the
A001064 keeps a fixed 1.0 s keyframe interval and the A001513 a fixed 3.0-3.3 s
one, whatever is sent. An SRTCP-protected PLI never brought a keyframe sooner;
it made the camera replay everything since its last keyframe, which the bridge
drops as re-sent frames. With the start-up burst held every camera still opened
on a keyframe within 0.15 s of its first video packet.

So by default a live session sends no start-up burst, no periodic PLI and no
PLI after a stall; each comes back with its setting. NACK is unaffected and
still goes out under SRTCP. SD playback keeps the old schedule.

The plan and the timer are tested on their own; the rest drives the real
bridge thread over loopback UDP and reads the RTCP the camera would receive.
"""

from __future__ import annotations

import base64
import os
import socket
import threading
import time

import pytest

from aidot_cameras import settings
from aidot_cameras.camera import sdes_open
from aidot_cameras.camera.sdes_open import (
    _PliPlan,
    _rearm_pli_after_stall,
    _sdes_pli_plan,
    _sdes_pli_timer_due,
    make_sdes_bridge,
)

from tests.test_sdes_dedup import _bridge_kwargs, _drain, _rtp, _udp

_OLD_GAPS = (0.0, 1.5, 2.0, 3.0)
_KNOBS = ("AIDOT_SDES_PLI_GAPS", "AIDOT_SDES_PLI_S", "AIDOT_SDES_STALL_PLI")


# --- the settings ----------------------------------------------------------- #


def test_the_knobs_default_off():
    assert settings.KNOBS["AIDOT_SDES_PLI_GAPS"].default == []
    assert settings.KNOBS["AIDOT_SDES_PLI_S"].default == 0.0
    assert settings.KNOBS["AIDOT_SDES_STALL_PLI"].default is False
    # The experimental loss PLI is untouched: still off.
    assert settings.KNOBS["AIDOT_SDES_LOSS_PLI"].default is False


def test_a_live_session_plans_no_keyframe_request_by_default():
    assert _sdes_pli_plan(playback=False, env={}) == _PliPlan((), 0.0, False)


@pytest.mark.parametrize(
    "env, want",
    [
        ({"AIDOT_SDES_PLI_GAPS": "0,1.5,2,3"}, _PliPlan(_OLD_GAPS, 0.0, False)),
        ({"AIDOT_SDES_PLI_S": "30"}, _PliPlan((), 30.0, False)),
        ({"AIDOT_SDES_STALL_PLI": "1"}, _PliPlan((), 0.0, True)),
        (
            {
                "AIDOT_SDES_PLI_GAPS": "0,1.5,2,3",
                "AIDOT_SDES_PLI_S": "30",
                "AIDOT_SDES_STALL_PLI": "1",
            },
            _PliPlan(_OLD_GAPS, 30.0, True),
        ),
    ],
)
def test_each_setting_restores_its_request(env, want):
    assert _sdes_pli_plan(playback=False, env=env) == want


@pytest.mark.parametrize(
    "env",
    [
        {"AIDOT_SDES_PLI_GAPS": "0,x"},
        {"AIDOT_SDES_PLI_GAPS": ""},
        {"AIDOT_SDES_PLI_S": "-5"},
        {"AIDOT_SDES_PLI_S": "nan"},
        {"AIDOT_SDES_STALL_PLI": "maybe"},
    ],
)
def test_a_malformed_setting_reads_as_off_on_a_live_session(env):
    assert _sdes_pli_plan(playback=False, env=env) == _PliPlan((), 0.0, False)


def test_sd_playback_keeps_the_old_schedule():
    assert _sdes_pli_plan(playback=True, env={}) == _PliPlan(_OLD_GAPS, 30.0, False)
    # An empty or malformed burst reads as the old one, as it always has.
    for gaps in ("", "0,x"):
        plan = _sdes_pli_plan(playback=True, env={"AIDOT_SDES_PLI_GAPS": gaps})
        assert plan.gaps == _OLD_GAPS


def test_sd_playback_follows_a_setting_that_is_set():
    env = {"AIDOT_SDES_PLI_GAPS": "5,5,5", "AIDOT_SDES_PLI_S": "0"}
    assert _sdes_pli_plan(playback=True, env=env) == _PliPlan(
        (5.0, 5.0, 5.0), 0.0, False
    )
    # Playback has no stall nudge, so no stall request either.
    assert not _sdes_pli_plan(playback=True, env={"AIDOT_SDES_STALL_PLI": "1"}).stall


# --- the timer -------------------------------------------------------------- #


def _due(plan, sent, last, now, first=100.0, rearmed=False):
    return _sdes_pli_timer_due(
        plan,
        sent=sent,
        last_ts=last,
        first_video_ts=first,
        now=now,
        rearmed=rearmed,
    )


def test_the_default_plan_is_never_due():
    off = _PliPlan((), 0.0, False)
    for sent, last, now in ((0, 0.0, 100.0), (0, 0.0, 1e9), (3, 50.0, 1e9)):
        assert not _due(off, sent, last, now)


def test_the_old_schedule_runs_as_before():
    old = _PliPlan(_OLD_GAPS, 30.0, False)
    assert _due(old, 0, 0.0, 100.0)  # at once, on the first video packet
    assert not _due(old, 1, 100.0, 101.4)
    assert _due(old, 1, 100.0, 101.5)
    assert _due(old, 3, 103.5, 106.5)
    assert not _due(old, 4, 106.5, 136.4)  # then every 30 s
    assert _due(old, 4, 106.5, 136.5)


def test_a_periodic_only_plan_starts_from_the_first_video_packet():
    plan = _PliPlan((), 30.0, False)
    assert not _due(plan, 0, 0.0, 110.0, first=100.0)
    assert _due(plan, 0, 0.0, 130.0, first=100.0)
    assert not _due(plan, 1, 130.0, 159.0)


def test_a_rearm_is_due_at_once_and_only_armed_when_the_plan_has_it():
    class Bridge:
        pass

    b = Bridge()
    assert _rearm_pli_after_stall(b, _PliPlan((), 0.0, False)) is False
    assert not getattr(b, "_pli_rearmed", False)
    assert _rearm_pli_after_stall(b, _PliPlan((), 0.0, True)) is True
    assert b._pli_rearmed is True
    assert _due(_PliPlan((), 0.0, True), 0, 0.0, 100.0, rearmed=True)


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


def _run(monkeypatch, env, *, seconds=1.2, session_mode=1, pre=None, gap_at=None):
    """Feed the real bridge ``seconds`` of video, one packet every 20 ms, and
    return (bridge, feedback the camera received, status lines)."""
    for name in _KNOBS + ("AIDOT_SDES_LOSS_PLI",):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv("AIDOT_SDES_NACK", "1")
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
    if pre is not None:
        pre(fn)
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


def test_a_live_session_sends_no_pli_by_default(monkeypatch):
    fn, fb, statuses = _run(monkeypatch, {}, gap_at=20)
    assert _plis(fb) == []
    assert getattr(fn, "_pli_count", 0) == 0
    assert fn._pli_plan == _PliPlan((), 0.0, False)
    # NACK still goes out, under SRTCP: the session is built for it even
    # though no PLI ever built it.
    nacks = [p for kind, p in fb if kind == "NACK"]
    assert nacks and all(nacks)
    assert fn._pli_tx_sess is not None
    assert any("SRTP-TX-KEY sender=PLI" in s for s in statuses)


def test_a_live_session_sends_no_pli_after_a_stall_by_default(monkeypatch):
    # What the resume branch does with the default plan: nothing armed.
    def resume_with_default_plan(fn):
        _rearm_pli_after_stall(fn, _sdes_pli_plan(playback=False, env={}))

    _, fb, _ = _run(monkeypatch, {}, pre=resume_with_default_plan)
    assert _plis(fb) == []


def test_the_stall_setting_sends_one_pli_on_resume(monkeypatch):
    def resume(fn):
        _rearm_pli_after_stall(fn, _sdes_pli_plan(playback=False, env=os.environ))

    fn, fb, _ = _run(monkeypatch, {"AIDOT_SDES_STALL_PLI": "1"}, pre=resume)
    assert _plis(fb) == [True]
    assert fn._pli_rearmed is False


def test_the_burst_setting_restores_the_start_up_plis(monkeypatch):
    fn, fb, _ = _run(monkeypatch, {"AIDOT_SDES_PLI_GAPS": "0,0.3"})
    assert _plis(fb) == [True, True]  # under SRTCP, then the schedule ends
    assert fn._pli_count == 2


def test_the_periodic_setting_restores_the_periodic_pli(monkeypatch):
    _, fb, _ = _run(monkeypatch, {"AIDOT_SDES_PLI_S": "0.35"}, seconds=1.3)
    # Every 0.35 s from the first video packet: 0.35, 0.7, 1.05 (and one
    # more on a slow runner) - not one per packet.
    assert 2 <= len(_plis(fb)) <= 8
    assert all(_plis(fb))


def test_sd_playback_still_starts_with_a_pli(monkeypatch):
    fn, fb, _ = _run(monkeypatch, {}, session_mode=2, seconds=0.6)
    assert fn._pli_plan == _PliPlan(_OLD_GAPS, 30.0, False)
    # Gap 0: at once, under SRTCP (the next is 1.5 s out).
    assert _plis(fb)[:1] == [True]
    assert fn._pli_count >= 1


def test_the_bridge_reads_the_plan_from_the_session_mode():
    import inspect

    src = inspect.getsource(sdes_open.make_sdes_bridge)
    assert "playback=_session_mode != 1" in src
    assert "_rearm_pli_after_stall(_bridge_fn, _pli_plan)" in src
    # The re-arm no longer pokes the timer directly.
    assert "_last_pli_ts = 0.0\n                            _status(" not in src

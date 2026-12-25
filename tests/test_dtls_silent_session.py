"""A DTLS session that brings no media at all is ended early and reopened once.

Seen on A000088 cameras on 2026-12-23 and 2026-12-24: DTLS connects, the data
channel opens, SESSION_MODE goes out, and not one RTP packet comes back. The
camera closes such a session 21 s after connect, and the serve loop then
waited 30 s more as after any failed session: over 50 s without a picture. The
next open streamed every time.

The serve cycle now rules on it when its 8 s wait for a first frame runs out.
The first silent session in a row reopens on the open gate (15 s from the last
open's start); from the second on it is paced as before.
"""

from __future__ import annotations

import asyncio
import types

import pytest

from aidot_cameras.camera import client as cc
from aidot_cameras.camera import stream_health as sh
from aidot_cameras.camera.client import _session_end_wait
from aidot_cameras.camera.protocol import ReconnectPacer

NOTHING = {"ice": None, "inbound": []}
AUDIO = {"ice": None, "inbound": [{"kind": "audio", "packets_received": 400}]}


def _pace(pacer, *, silent, limit=0):
    return _session_end_wait(
        pacer, 8.0, no_video=True, threshold_s=30.0, limit=limit, silent=silent
    )


def _pacer():
    return ReconnectPacer(30.0, 45.0, rand=lambda: 1.0)


def test_only_the_first_silent_session_in_a_row_skips_the_wait():
    p = _pacer()
    assert [_pace(p, silent=True, limit=4) for _ in range(4)] == [0.0, 45.0, 45.0, None]


def test_a_silent_session_after_another_failure_is_paced():
    p = _pacer()
    assert _pace(p, silent=False) == 30.0
    assert _pace(p, silent=True) == 45.0


def test_a_silent_session_counts_against_the_next_failure():
    p = _pacer()
    assert _pace(p, silent=True) == 0.0
    assert _pace(p, silent=False) == 45.0


def _run(monkeypatch, make_camera_device_client, stats, *, n=1, frames=0):
    """``n`` sessions that publish nothing, whose packet counts are ``stats``."""
    from tests.keepalive_driver import DtlsServeRun, FakeDtlsSession

    proxy = types.SimpleNamespace(
        **{k: getattr(asyncio, k) for k in dir(asyncio) if not k.startswith("_")}
    )
    monkeypatch.setattr(cc, "asyncio", proxy)
    cam = make_camera_device_client("A000088")
    cam._stream_idle_opt = 0.0

    async def _stats():
        return stats

    sessions = []
    for _ in range(n):
        sess = FakeDtlsSession()
        sess.get_stats = _stats
        sessions.append(sess)
    run = DtlsServeRun(
        monkeypatch, cam, sessions, frames=False, video=False, timeout=1.5
    )
    monkeypatch.setattr(
        cc, "_live_video_canary", lambda pc, stored: {"frames": frames, "keyframes": 0}
    )
    run.sleeps = []
    scaled = proxy.sleep

    async def _sleep(delay, *a, **k):
        run.sleeps.append(delay)
        await scaled(delay)

    proxy.sleep = _sleep
    run.readies = 0
    really_set = cam._serve_ready.set

    def _ready():
        run.readies += 1
        really_set()

    cam._serve_ready.set = _ready
    run.ended = []
    tracker = type(sh._tracker_of(cam))
    really_ended = tracker.ended

    def _ended(self, reason, delay=None, **kw):
        run.ended.append((reason, delay))
        really_ended(self, reason, delay, **kw)

    monkeypatch.setattr(tracker, "ended", _ended)
    return run


def _messages(caplog):
    return [r.getMessage() for r in caplog.records]


def test_a_silent_session_is_ended_and_reopened_on_the_open_gate(
    monkeypatch, make_camera_device_client, caplog
):
    run = _run(monkeypatch, make_camera_device_client, NOTHING)
    session = run.sessions[0]
    with caplog.at_level("INFO", logger="aidot_cameras.camera.client"):
        run.run()
    msgs = _messages(caplog)
    assert run.opens == 2, msgs
    assert session.stopped == 1
    assert any("brought nothing" in m and "no media" in m for m in msgs), msgs
    assert not any("before reopening" in m for m in msgs), msgs
    assert run.ended == [(sh.END_NO_MEDIA, 0.0)]
    # Nobody is sent to a stream that never had a picture.
    assert run.readies == 0
    # The gate between two opens still holds the reopen (real time runs on a
    # scaled clock here, so nearly all of its 15 s is still owed).
    assert 14.0 < max(run.sleeps) <= 15.0, sorted(run.sleeps)[-3:]


def test_a_second_silent_session_in_a_row_is_paced(
    monkeypatch, make_camera_device_client, caplog
):
    run = _run(monkeypatch, make_camera_device_client, NOTHING, n=2)
    with caplog.at_level("DEBUG", logger="aidot_cameras.camera.client"):
        run.run()
    msgs = _messages(caplog)
    assert len([m for m in msgs if "brought nothing" in m]) == 1, msgs
    assert [r for r, _d in run.ended] == [sh.END_NO_MEDIA] * 2
    assert run.ended[1][1] >= 30.0
    assert any("(2 failed in a row)" in m for m in msgs), msgs


@pytest.mark.parametrize(
    "stats, frames, grace",
    [
        (AUDIO, 0, "30"),
        (NOTHING, 12, "30"),
        ({}, 0, "30"),
        ({**NOTHING, "error": "x"}, 0, "30"),
        (NOTHING, 0, "0"),
    ],
    ids=["audio only", "no keyframe yet", "no counts", "counts failed", "check off"],
)
def test_a_session_not_known_to_be_silent_is_kept(
    monkeypatch, make_camera_device_client, caplog, stats, frames, grace
):
    monkeypatch.setenv("AIDOT_DTLS_VIDEO_GRACE_S", grace)
    run = _run(monkeypatch, make_camera_device_client, stats, frames=frames)
    with caplog.at_level("INFO", logger="aidot_cameras.camera.client"):
        run.run()
    assert run.opens == 1
    assert run.readies == 1
    assert not any("brought nothing" in m for m in _messages(caplog))


def test_a_real_peer_connection_reads_as_silent_before_any_packet(
    make_camera_device_client,
):
    """aiortc's own shape for "nothing came in", and its data channel state."""
    from aidot_cameras._vendor.aiortc import RTCPeerConnection
    from aidot_cameras.camera.webrtc import WebRTCSession

    async def _go():
        pc = RTCPeerConnection()
        pc.addTransceiver("video", direction="recvonly")
        pc.createDataChannel("x", negotiated=True, id=0)
        session = WebRTCSession.__new__(WebRTCSession)
        session._pc = pc
        cam = make_camera_device_client("A000088")
        cam._serve_video_canary = {"frames": 0, "keyframes": 0}
        ps = types.SimpleNamespace(pc=pc, session=session)
        try:
            return await cc._dtls_session_silent(cam, ps), cc._data_channel_state(pc)
        finally:
            await pc.close()

    silent, state = asyncio.run(_go())
    assert silent is True
    assert state == "data channel closed, 0 message(s) unacknowledged"
    assert cc._data_channel_state(object()) == "data channel state unknown"

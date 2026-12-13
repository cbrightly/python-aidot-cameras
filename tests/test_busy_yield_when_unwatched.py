"""A camera nobody here is watching is let go when it says it is busy.

A camera serves a few viewers at once. When they are all taken - the AiDot
app, an Alexa screen, a Fire TV - an open is refused with -50002 (or -50015),
which the library raises as ``AidotCameraBusy``. Both keepalive loops used to
retry that forever on a flat wait (AIDOT_BUSY_RETRY_S for DTLS,
AIDOT_BUSY_BACKOFF_S for SDES), with no check for a viewer in between. A
keepalive nobody was watching - a start-up warm-up, or a view long since
closed - therefore took the camera back the moment the other viewer let go,
and that viewer was refused the next time it asked.

Now a busy refusal is checked against the same rule that releases a served
session with no viewer: with a release window set and no viewer known for
it, the keepalive goes dormant. A window of 0 (keep warm for good) still
retries as before, a viewer that is watching is never let go, and an unknown
viewer state never lets a mains camera go.
"""

from __future__ import annotations

import logging

import pytest

from aidot_cameras import settings
from aidot_cameras.camera.client import _BUSY_BACKOFF_S
from aidot_cameras.camera.protocol import _busy_yield_due
from aidot_cameras.exceptions import AidotCameraBusy

_BUSY_DTLS = settings.read("AIDOT_BUSY_RETRY_S")
_GRACE = settings.read("AIDOT_STREAM_STARTUP_GRACE_S")


# --------------------------------------------------------------------------- #
# The policy                                                                  #
# --------------------------------------------------------------------------- #


@pytest.mark.parametrize("idle", [0.0, -1.0, None])
def test_a_camera_kept_warm_for_good_keeps_retrying(idle):
    """A window of 0 is the owner's choice to hold the camera; keep it."""
    assert not _busy_yield_due(False, 0.0, 10_000.0, idle, viewer_seen=True)


def test_a_watched_camera_keeps_retrying():
    assert not _busy_yield_due(True, 0.0, 10_000.0, 30.0)


def test_an_unknown_viewer_never_lets_a_mains_camera_go():
    assert not _busy_yield_due(None, 0.0, 10_000.0, 30.0)


def test_an_unknown_viewer_lets_a_battery_camera_go_after_the_cap():
    kw = dict(battery=True, unknown_cap_s=300.0)
    assert not _busy_yield_due(None, 0.0, 299.0, 30.0, **kw)
    assert _busy_yield_due(None, 0.0, 301.0, 30.0, **kw)


def test_a_warm_up_nobody_opened_waits_out_the_start_up_grace():
    """No viewer yet: the window is at least the start-up grace, so a view
    whose first viewer is still connecting is not cut short."""
    kw = dict(viewer_seen=False, startup_grace_s=60.0)
    assert not _busy_yield_due(False, 0.0, 59.0, 30.0, **kw)
    assert _busy_yield_due(False, 0.0, 61.0, 30.0, **kw)


def test_after_a_viewer_left_the_window_alone_applies():
    kw = dict(viewer_seen=True, startup_grace_s=60.0)
    assert not _busy_yield_due(False, 100.0, 129.0, 30.0, **kw)
    assert _busy_yield_due(False, 100.0, 131.0, 30.0, **kw)


# --------------------------------------------------------------------------- #
# The SDES keepalive                                                          #
# --------------------------------------------------------------------------- #


def _sdes_busy(monkeypatch, make_camera_device_client, *, idle, viewer, n=12):
    from tests.keepalive_driver import SdesKeepaliveRun

    cam = make_camera_device_client("A001064")  # an SDES mains camera
    cam._stream_idle_opt = idle
    return SdesKeepaliveRun(
        monkeypatch, cam, [AidotCameraBusy(-50002)] * n, viewer=viewer
    ).run()


def test_sdes_an_unwatched_busy_camera_is_let_go(
    monkeypatch, make_camera_device_client, caplog
):
    caplog.set_level(logging.INFO, logger="aidot_cameras")
    run = _sdes_busy(
        monkeypatch, make_camera_device_client, idle=30.0, viewer=lambda now: False
    )
    assert [d["why"] for d in run.dormant] == ["busy with no viewer"]
    assert run.dormant[0]["release_url"] is True
    started = run.open_times[0]
    # Not before the start-up grace, and at the first refusal after it.
    assert _GRACE < run.dormant_at[0] - started <= _GRACE + _BUSY_BACKOFF_S
    assert len(run.opens) < 12
    assert "nobody here is watching - letting it go" in caplog.text
    # Stream health says why: a camera somebody else holds, not one that sat
    # idle here.
    health = run.client.stream_health
    assert (health.state, health.last_end_reason) == ("idle", "busy")


def test_sdes_a_camera_kept_warm_for_good_keeps_retrying(
    monkeypatch, make_camera_device_client
):
    run = _sdes_busy(
        monkeypatch, make_camera_device_client, idle=0.0, viewer=lambda now: False
    )
    assert run.dormant == []
    assert run.sleeps == [_BUSY_BACKOFF_S] * 12
    assert run.viewer_asks == [], "a never-release camera is not even asked"


def test_sdes_a_watched_busy_camera_keeps_retrying(
    monkeypatch, make_camera_device_client
):
    run = _sdes_busy(
        monkeypatch, make_camera_device_client, idle=30.0, viewer=lambda now: True
    )
    assert run.dormant == []
    assert len(run.opens) == 13  # every refusal retried, then the script ran out


def test_sdes_an_unknown_viewer_keeps_a_mains_camera_retrying(
    monkeypatch, make_camera_device_client
):
    run = _sdes_busy(
        monkeypatch, make_camera_device_client, idle=30.0, viewer=lambda now: None
    )
    assert run.dormant == []


def test_sdes_a_viewer_who_just_left_is_given_the_window(
    monkeypatch, make_camera_device_client
):
    """A session someone watched ends and the reopen is refused busy (the
    camera still holds the old slot for a few seconds). That refusal is
    retried; only once the window has passed with nobody back is it let go."""
    from tests.keepalive_driver import FakeSession, SdesKeepaliveRun

    cam = make_camera_device_client("A001064")
    cam._stream_idle_opt = 30.0
    start = 1000.0
    watched_until = start + 50.0
    run = SdesKeepaliveRun(
        monkeypatch,
        cam,
        [FakeSession(media=True, life=50.0)] + [AidotCameraBusy(-50002)] * 10,
        viewer=lambda now: now < watched_until,
    ).run()
    assert [d["why"] for d in run.dormant] == ["busy with no viewer"]
    assert _BUSY_BACKOFF_S in run.sleeps, "the first refusal was retried"
    # The window runs from the last check that saw the viewer, just before
    # the session ended.
    assert run.dormant_at[0] - watched_until > 25.0


# --------------------------------------------------------------------------- #
# The DTLS serve loop                                                         #
# --------------------------------------------------------------------------- #


@pytest.fixture
def dtls_cam(make_camera_device_client):
    return make_camera_device_client("A000088")  # a DTLS mains camera


def _dtls_busy(monkeypatch, cam, *, idle, viewer, n=8):
    from tests.test_dtls_serve_backoff import _Run

    cam._stream_idle_opt = idle
    return _Run(monkeypatch, cam, [AidotCameraBusy(-50002)] * n, viewer=viewer).run()


def test_dtls_an_unwatched_busy_camera_is_let_go(monkeypatch, dtls_cam, caplog):
    caplog.set_level(logging.INFO, logger="aidot_cameras")
    run = _dtls_busy(monkeypatch, dtls_cam, idle=30.0, viewer=False)
    assert run.dormant == ["busy with no viewer"]
    waited = run.opens[-1] - run.opens[0]
    assert _GRACE < waited <= _GRACE + _BUSY_DTLS
    assert len(run.opens) < 8
    assert "nobody here is watching - letting it go" in caplog.text
    assert run.dormant_reasons == ["busy"]


def test_dtls_a_camera_kept_warm_for_good_keeps_retrying(monkeypatch, dtls_cam):
    run = _dtls_busy(monkeypatch, dtls_cam, idle=0.0, viewer=False)
    assert run.dormant == []
    assert len(run.opens) == 9


def test_dtls_a_watched_busy_camera_keeps_retrying(monkeypatch, dtls_cam):
    run = _dtls_busy(monkeypatch, dtls_cam, idle=30.0, viewer=True)
    assert run.dormant == []
    assert len(run.opens) == 9


def test_dtls_an_unknown_viewer_keeps_a_mains_camera_retrying(monkeypatch, dtls_cam):
    run = _dtls_busy(monkeypatch, dtls_cam, idle=30.0, viewer=None)
    assert run.dormant == []

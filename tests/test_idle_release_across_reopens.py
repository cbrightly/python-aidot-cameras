"""The no-viewer window runs on across the sessions a serve reopens.

Measured 2026-12-02: an A000088 warmed with no viewer closed its own session
about every 20 s, and the serve loop reopened it each time. The idle window
(120 s) was counted from each serve cycle's start, so the camera was released
120 s after its last reopen, about 5 minutes after the warm-up, where the two
A000088s that held their sessions were released after 2.

The window now carries across reopens when go2rtc said "no viewer" while the
stream was flowing. A viewer that dropped because the stream did (its absence
first seen after the media stopped) may be re-attaching, and still gets the
full window from the reopen.
"""

from __future__ import annotations

import time as _real_time

from aidot_cameras.camera.protocol import _no_viewer_carries
from tests.keepalive_driver import DtlsServeRun, FakeDtlsSession


# --------------------------------------------------------------------------- #
# The rule
# --------------------------------------------------------------------------- #


def test_no_absence_seen_does_not_carry():
    assert _no_viewer_carries(None, 500.0) is False


def test_an_absence_seen_while_media_flowed_carries():
    assert _no_viewer_carries(100.0, 120.0) is True
    assert _no_viewer_carries(120.0, 120.0) is True


def test_an_absence_first_seen_after_the_media_stopped_does_not_carry():
    """The viewer may have dropped because the stream did."""
    assert _no_viewer_carries(130.0, 120.0) is False


# --------------------------------------------------------------------------- #
# The DTLS serve loop (real time, sleeps scaled down; see keepalive_driver)
# --------------------------------------------------------------------------- #


class _SelfClosingPc:
    """A peer connection the camera closes ``life`` real seconds after first use."""

    def __init__(self, life: "float | None") -> None:
        self.life = life
        self._t0: "float | None" = None

    @property
    def connectionState(self) -> str:
        now = _real_time.monotonic()
        if self._t0 is None:
            self._t0 = now
        if self.life is not None and now - self._t0 >= self.life:
            return "closed"
        return "connected"


class _SelfClosingSession(FakeDtlsSession):
    def __init__(self, life: "float | None") -> None:
        super().__init__()
        self._pc = _SelfClosingPc(life)


def _dtls_run(monkeypatch, make_camera_device_client, viewer, lives, *, idle):
    """Serve fake sessions that close after ``lives`` (real seconds) each."""
    monkeypatch.setenv("AIDOT_STREAM_STARTUP_GRACE_S", "0")
    # The session pacing runs on real seconds, which this run is scaled down
    # from: a threshold of 0 counts every session as one that lasted, so the
    # loop reopens after the open gate alone, as it does for a camera that
    # closed its session itself (the measured case).
    monkeypatch.setenv("AIDOT_DTLS_SHORT_SESSION_S", "0")
    cam = make_camera_device_client("A000088")
    cam._stream_idle_opt = idle
    holder: dict = {}

    def _viewer(elapsed):
        return viewer(elapsed, holder["run"])

    run = DtlsServeRun(
        monkeypatch,
        cam,
        [_SelfClosingSession(life) for life in lives],
        viewer=_viewer,
        timeout=4.0,
    )
    holder["run"] = run
    run.open_at = []
    _open = cam.async_open_webrtc_stream

    async def _timed_open(**kwargs):
        run.open_at.append(_real_time.monotonic() - run.started_at)
        return await _open(**kwargs)

    cam.async_open_webrtc_stream = _timed_open
    return run.run()


def test_dtls_never_viewed_self_closing_camera_is_released_on_time(
    monkeypatch, make_camera_device_client
):
    """The measured case: no viewer, the camera closing each session well
    inside the window. Counted per cycle, no session reached the window and
    the camera was held for as long as it kept closing them."""
    run = _dtls_run(
        monkeypatch,
        make_camera_device_client,
        lambda e, r: False,
        [0.2] * 40,
        idle=0.6,
    )
    assert run.opens >= 3, "the premise: the camera closed sessions and they reopened"
    assert run.dormant == [{"release_url": True, "why": "idle release"}]
    assert 0.6 <= run.dormant_after[0] < 1.6, run.dormant_after


def test_dtls_viewer_left_then_camera_kept_closing_is_released_on_time(
    monkeypatch, make_camera_device_client
):
    """The viewer leaves while the picture flows; the window counts from then."""
    run = _dtls_run(
        monkeypatch,
        make_camera_device_client,
        lambda e, r: e < 0.2,
        [0.3] * 40,
        idle=0.6,
    )
    assert run.opens >= 2
    assert run.dormant == [{"release_url": True, "why": "idle release"}]
    assert 0.75 <= run.dormant_after[0] < 1.8, run.dormant_after


def test_dtls_viewer_that_dropped_with_the_stream_gets_the_full_window(
    monkeypatch, make_camera_device_client
):
    """Watched until the camera closed the session, absent after the reopen:
    the absence was not seen while the stream flowed, so the reopened session
    counts the window from its own start, as every reopen did before."""
    run = _dtls_run(
        monkeypatch,
        make_camera_device_client,
        lambda e, r: r.opens <= 1,
        [0.3, None],
        idle=0.6,
    )
    assert run.opens == 2
    assert run.dormant == [{"release_url": True, "why": "idle release"}]
    assert run.dormant_after[0] - run.open_at[1] >= 0.6, (
        run.dormant_after,
        run.open_at,
    )


# --------------------------------------------------------------------------- #
# The SDES keepalive loop (fake clock; see keepalive_driver)
# --------------------------------------------------------------------------- #


def _sdes_run(monkeypatch, make_camera_device_client, viewer, lives):
    from tests.keepalive_driver import FakeSession, SdesKeepaliveRun

    monkeypatch.setenv("AIDOT_STREAM_IDLE_S", "120")
    cam = make_camera_device_client("A001064")
    holder: dict = {}
    run = SdesKeepaliveRun(
        monkeypatch,
        cam,
        [FakeSession(media=True, life=life) for life in lives],
        viewer=lambda now: viewer(now, holder["run"]),
    )
    holder["run"] = run
    return run.run()


def test_sdes_never_viewed_sessions_that_end_on_their_own_are_released_on_time(
    monkeypatch, make_camera_device_client
):
    """Mains camera, no viewer, every session ending on its own after 20 s:
    counted from each open, the 120 s window was never reached."""
    run = _sdes_run(
        monkeypatch, make_camera_device_client, lambda now, r: False, [20.0] * 40
    )
    assert len(run.open_times) >= 3
    assert run.dormant == [{"release_url": True, "why": "idle release"}]
    held = run.dormant_at[0] - run.open_times[0]
    assert 120.0 <= held < 150.0, run.dormant_at


def test_sdes_viewer_left_while_media_flowed_counts_across_the_reopen(
    monkeypatch, make_camera_device_client
):
    """The viewer leaves 50 s into a 100 s session: released 120 s after it
    left, inside the next session, not 120 s after that session's open."""
    t0 = 1000.0
    run = _sdes_run(
        monkeypatch,
        make_camera_device_client,
        lambda now, r: now < t0 + 50.0,
        [100.0] * 6,
    )
    assert run.dormant == [{"release_url": True, "why": "idle release"}]
    assert len(run.open_times) >= 2
    assert run.dormant_at[0] < run.open_times[1] + 120.0, run.dormant_at
    assert run.dormant_at[0] - (t0 + 50.0) >= 115.0, run.dormant_at


def test_sdes_viewer_that_dropped_with_the_stream_gets_the_full_window(
    monkeypatch, make_camera_device_client
):
    """Watched until the session ended, absent after the reopen: the window
    counts from the reopened session's open."""
    run = _sdes_run(
        monkeypatch,
        make_camera_device_client,
        lambda now, r: len(r.open_times) <= 1,
        [100.0, None],
    )
    assert len(run.open_times) == 2
    assert run.dormant == [{"release_url": True, "why": "idle release"}]
    assert run.dormant_at[0] - run.open_times[1] >= 120.0, (
        run.dormant_at,
        run.open_times,
    )

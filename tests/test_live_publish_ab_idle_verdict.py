"""scripts/live_publish_ab.py judges an idle release against the idle window.

``--idle-check`` leaves a session running with its viewer gone and times how
long the library takes to let the camera go. It used to pass as long as the
camera was let go before the budget ran out, so a window counted from the
wrong moment - a release at once, or one a minute late - still passed. The
live gate does not time the release at all, which makes this the only place a
change to that bookkeeping is measured on a real camera.
"""

import asyncio
import importlib.util
import pathlib
from types import SimpleNamespace

import pytest

_SCRIPT = (
    pathlib.Path(__file__).resolve().parent.parent / "scripts" / "live_publish_ab.py"
)


@pytest.fixture(scope="module")
def ab():
    spec = importlib.util.spec_from_file_location("live_publish_ab", _SCRIPT)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def test_a_release_about_the_window_after_the_viewer_left_is_on_time(ab):
    for after in (112.0, 120.0, 126.4, 180.0):
        assert ab._idle_verdict(after, 120.0) == "on_time", after


def test_a_release_well_before_the_window_is_early(ab):
    assert ab._idle_verdict(3.0, 120.0) == "early"
    assert ab._idle_verdict(109.9, 120.0) == "early"


def test_a_release_well_after_the_window_is_late(ab):
    assert ab._idle_verdict(180.1, 120.0) == "late"


def test_a_camera_still_up_when_the_budget_ran_out_was_never_released(ab):
    assert ab._idle_verdict(None, 120.0) == "never"


def test_the_window_counts_from_when_go2rtc_stopped_counting_the_reader(ab):
    """A reader go2rtc counts is the library's viewer, so the window starts
    when go2rtc last counted one. If that is some way into the wait, timing
    from the reader's close would read an on-time release as late."""
    assert ab._idle_verdict(158.3, 120.0) == "on_time"
    assert ab._idle_verdict(190.0, 120.0) == "late"
    assert ab._idle_verdict(190.0, 120.0, reader_gone_s=38.0) == "on_time"
    assert ab._idle_verdict(140.0, 120.0, reader_gone_s=38.0) == "early"


def test_a_camera_set_never_to_release_has_nothing_to_time(ab):
    assert ab._idle_verdict(None, 0.0) == "no_window"
    assert ab._idle_verdict(5.0, -1.0) == "no_window"


def _open(verdict):
    return {"attach_s": 5.0, "frames": 300, "idle_release": {"verdict": verdict}}


def test_only_an_on_time_release_passes_the_open(ab):
    assert ab._passes(_open("on_time"), 60) is True
    assert ab._passes(_open("no_window"), 60) is True
    for verdict in ("early", "late", "never"):
        assert ab._passes(_open(verdict), 60) is False, verdict


def test_an_open_that_was_not_asked_to_time_the_release_is_unaffected(ab):
    assert ab._passes({"attach_s": 5.0, "frames": 300}, 60) is True


def _timed(ab, monkeypatch, *, window, attached, url, state=None, reader=None):
    """Run _idle_release against a fake go2rtc/client; no real waiting.

    ``attached`` and ``reader`` say, for a time into the wait, whether go2rtc
    lists the pushed producer and whether it still counts a reader."""
    clock = [1000.0]

    async def no_sleep(_s):
        clock[0] += 2.0

    async def stream_info(_g2, _http, _name):
        t = clock[0] - 1000.0
        return {
            "producers": [{"url": "placeholder"}]
            + ([{"id": 1}] if attached(t) else []),
            "consumers": [{"id": 2}] if reader and reader(t) else None,
        }

    monkeypatch.setattr(ab.time, "monotonic", lambda: clock[0])
    monkeypatch.setattr(ab.asyncio, "sleep", no_sleep)
    monkeypatch.setattr(ab, "_stream_info", stream_info)

    class _Dc:
        def _resolve_idle_secs(self):
            return window

        @property
        def stream_rtsp_url(self):
            return url(clock[0] - 1000.0)

        @property
        def stream_health(self):
            what = (state or (lambda t: ("streaming", None)))(clock[0] - 1000.0)
            return SimpleNamespace(state=what[0], last_end_reason=what[1])

    return asyncio.run(
        ab._idle_release(_Dc(), None, None, "cam", SimpleNamespace(idle_budget_s=240.0))
    )


def test_the_release_is_timed_and_reported_with_its_window(ab, monkeypatch):
    res = _timed(
        ab,
        monkeypatch,
        window=120.0,
        attached=lambda t: t < 122.0,
        url=lambda t: "rtsp://x" if t < 122.0 else None,
    )
    assert res == {
        "released_after_s": 122.0,
        "reader_gone_s": 0.0,
        "window_s": 120.0,
        "verdict": "on_time",
        "states": [[0.0, "streaming", None]],
        "reopens": 0,
    }


def test_a_session_reopened_during_the_wait_is_on_the_record(ab, monkeypatch):
    """What tells a window that restarted at a reopen from one miscounted."""

    def state(t):
        if t < 40.0:
            return "streaming", None
        if t < 60.0:
            return "retrying", "stalled"
        return "streaming", "stalled"

    res = _timed(
        ab,
        monkeypatch,
        window=120.0,
        attached=lambda t: t < 170.0,
        url=lambda t: "rtsp://x" if t < 170.0 else None,
        state=state,
    )
    assert res["released_after_s"] == 170.0
    assert res["states"] == [
        [0.0, "streaming", None],
        [40.0, "retrying", "stalled"],
        [60.0, "streaming", "stalled"],
    ]
    assert res["reopens"] == 1


def test_a_client_that_cannot_say_its_state_is_still_timed(ab, monkeypatch):
    def state(_t):
        raise RuntimeError("no health here")

    res = _timed(
        ab,
        monkeypatch,
        window=120.0,
        attached=lambda t: t < 122.0,
        url=lambda t: "rtsp://x" if t < 122.0 else None,
        state=state,
    )
    assert res["verdict"] == "on_time"
    assert res["states"] == [[0.0, None, None]]
    assert res["reopens"] == 0


def test_a_session_that_outlasts_the_budget_is_reported_as_never(ab, monkeypatch):
    res = _timed(
        ab, monkeypatch, window=120.0, attached=lambda t: True, url=lambda t: "rtsp://x"
    )
    assert res["released_after_s"] is None
    assert res["verdict"] == "never"
    assert "240" in res["note"]


def test_a_camera_set_never_to_release_is_not_waited_on(ab, monkeypatch):
    res = _timed(
        ab, monkeypatch, window=0.0, attached=lambda t: True, url=lambda t: "rtsp://x"
    )
    assert res == {"released_after_s": None, "window_s": 0.0, "verdict": "no_window"}


def test_a_reader_go2rtc_still_counts_moves_where_the_window_starts(ab, monkeypatch):
    res = _timed(
        ab,
        monkeypatch,
        window=120.0,
        attached=lambda t: t < 190.0,
        url=lambda t: "rtsp://x" if t < 190.0 else None,
        reader=lambda t: t <= 60.0,
    )
    assert res["released_after_s"] == 190.0
    assert res["reader_gone_s"] == 60.0
    assert res["verdict"] == "on_time"


def test_go2rtc_not_answering_is_neither_a_reader_nor_a_release(ab, monkeypatch):
    assert ab._has_reader(None) is None
    assert ab._has_reader({"consumers": None}) is False
    assert ab._has_reader({"consumers": [{"id": 1}]}) is True
    assert ab._has_publisher(None) is False
    assert ab._has_publisher({"producers": [{"url": "placeholder"}]}) is False
    assert ab._has_publisher({"producers": [{"url": "x"}, {"id": 7}]}) is True

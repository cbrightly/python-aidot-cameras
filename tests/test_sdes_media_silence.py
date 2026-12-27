"""A live SDES session whose media stops says so once, and once when it is back.

These drive the real bridge thread over loopback UDP.
"""

from aidot_cameras.camera import sdes_open

from tests.test_sdes_no_pli import _run


def _lines(monkeypatch, **kw):
    monkeypatch.setattr(sdes_open, "_MEDIA_SILENT_AFTER_S", 0.8)
    _fn, _fb, statuses = _run(monkeypatch, {}, seconds=0.8, **kw)
    return [s for s in statuses if "no media for" in s or "media resumed" in s]


def test_the_threshold():
    assert sdes_open._MEDIA_SILENT_AFTER_S == 2.5


def test_a_stall_is_logged_once_and_so_is_its_end(monkeypatch):
    # Long enough for several ticks of the bridge while nothing arrives.
    stopped, resumed = _lines(monkeypatch, pause=(20, 2.2))
    camera = stopped.split(": SDES: ")[0]
    assert camera.startswith("camera ")
    assert stopped.startswith(f"{camera}: SDES: no media for ")
    assert resumed == f"{camera}: SDES: media resumed after stall"


def test_a_recording_that_pauses_is_not_a_stall(monkeypatch):
    assert _lines(monkeypatch, pause=(20, 2.2), session_mode=2) == []

"""A session whose camera has moved its media to a newer open is not nudged.

Measured in a live validation run (2026-12-03): the feature probe's snapshot
opened a second SDES session on a camera whose stream session was still open.
The camera sent its media to the new session, and the stream's bridge took the
silence for a stall and sent three LIVING nudges, pulling against the
snapshot, on all three SDES cameras. The nudge line also named no camera.
"""

import inspect

import pytest

from aidot_cameras.camera import sdes_open as so


@pytest.fixture(autouse=True)
def _clean_registry():
    with so._OPEN_SESSIONS_LOCK:
        so._OPEN_SESSIONS.clear()
    yield
    with so._OPEN_SESSIONS_LOCK:
        so._OPEN_SESSIONS.clear()


def test_a_newer_open_that_has_the_media_supersedes_the_older():
    stream, snapshot = [10.0], [0.0]
    old = so._register_open("cam", stream)
    new = so._register_open("cam", snapshot)
    assert not so._superseded_by_newer_open("cam", old, stream)
    snapshot[0] = 12.0  # the camera moved its media to the snapshot
    assert so._superseded_by_newer_open("cam", old, stream)
    assert not so._superseded_by_newer_open("cam", new, snapshot)


def test_a_newer_open_with_no_media_does_not_count():
    # Nothing has taken the stream: a stall is a stall, and is nudged.
    stream = [10.0]
    old = so._register_open("cam", stream)
    so._register_open("cam", [0.0])
    assert not so._superseded_by_newer_open("cam", old, stream)


def test_an_older_session_with_newer_media_is_not_superseded():
    stream = [20.0]
    old = so._register_open("cam", stream)
    so._register_open("cam", [12.0])
    assert not so._superseded_by_newer_open("cam", old, stream)


def test_another_cameras_open_does_not_count():
    stream = [10.0]
    old = so._register_open("cam-a", stream)
    so._register_open("cam-b", [99.0])
    assert not so._superseded_by_newer_open("cam-a", old, stream)


def test_an_ended_open_no_longer_supersedes():
    stream, snapshot = [10.0], [12.0]
    old = so._register_open("cam", stream)
    new = so._register_open("cam", snapshot)
    assert so._superseded_by_newer_open("cam", old, stream)
    so._unregister_open("cam", new)
    assert not so._superseded_by_newer_open("cam", old, stream)
    so._unregister_open("cam", old)
    assert "cam" not in so._OPEN_SESSIONS


def test_once_superseded_a_session_stays_superseded():
    # Live runs after 1.5.1: the stream session went back to nudging the
    # moment the snapshot that had taken its media ended.
    stream, snapshot = [10.0], [12.0]
    old = so._register_open("cam", stream)
    new = so._register_open("cam", snapshot)
    superseded = so._stays_superseded(False, "cam", old, stream)
    assert superseded
    so._unregister_open("cam", new)
    assert not so._superseded_by_newer_open("cam", old, stream)
    assert so._stays_superseded(superseded, "cam", old, stream)
    # Even with fresh media of its own: never again for this session.
    stream[0] = 50.0
    assert so._stays_superseded(superseded, "cam", old, stream)


def test_a_session_never_superseded_is_not_made_so():
    stream = [10.0]
    old = so._register_open("cam", stream)
    so._register_open("cam", [0.0])
    assert not so._stays_superseded(False, "cam", old, stream)


def test_the_bridge_keeps_the_superseded_flag_for_its_whole_life():
    src = inspect.getsource(so.make_sdes_bridge)
    assert "_stays_superseded(" in src
    # The flag is set once, logged once, and never cleared - not even when
    # media resumes.
    assert src.count("_superseded = True") == 1
    assert src.count("_superseded = False") == 1
    assert "_superseded_logged" not in src
    at = src.index("not nudging for the rest of")
    assert "if not _superseded:" in src[max(0, at - 400) : at]


def test_the_bridge_registers_and_names_the_camera_in_its_stall_lines():
    src = inspect.getsource(so.make_sdes_bridge)
    assert "_register_open(self.device_id, _media_progress)" in src
    assert "_unregister_open(self.device_id, _open_number)" in src
    assert "_stays_superseded(" in src
    for line in ("LIVING nudge", "media resumed", "not nudging"):
        at = src.index(line)
        assert 'f"camera {self.device_id}: SDES:' in src[max(0, at - 200) : at], line

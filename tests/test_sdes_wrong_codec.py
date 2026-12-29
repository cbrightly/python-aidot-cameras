"""A pinned SDES camera that sends the other codec is served as it came, and said.

The in-sync HLS TS is promised to Home Assistant before a session exists, on the
strength of the H.264 pin (``_hls_ts_eligible``), and carries nothing else. The
A001064 used to break that promise (15 of 107 pinned opens) and was opened again
for it; since every live view announces the client class that gets H.264
(camera/live_view.py) it has not (0 of 106), and the reopen is gone.
"""

import logging
import types

import pytest

from aidot_cameras.camera.sdes_open import _SdesOpenMixin


@pytest.mark.parametrize(
    ("observed", "pinned", "playback", "ts_expected", "said"),
    [
        (97, 96, None, True, True),  # the case: H.265 against an H.264 pin
        (96, 96, None, True, False),  # the camera kept its promise
        (97, None, None, True, False),  # no pin: either codec was offered
        (97, 96, None, False, False),  # nothing waits on the TS
        (97, 96, object(), True, False),  # a playback never feeds it
        (0, 96, None, True, False),  # not a video payload type
    ],
)
def test_a_wrong_codec_is_said_when_the_in_sync_ts_waits_for_the_other(
    observed, pinned, playback, ts_expected, said, caplog
):
    cam = types.SimpleNamespace(device_id="d1", _hls_ts_expected=lambda: ts_expected)
    ps = types.SimpleNamespace(pinned_video_pt=pinned, sd_playback=playback)
    with caplog.at_level(logging.WARNING):
        _SdesOpenMixin._warn_of_a_wrong_codec(cam, ps, observed)
    assert [r.levelname for r in caplog.records] == ["WARNING"] * said


def test_the_camera_knows_whether_a_ts_reader_is_expected(monkeypatch):
    from aidot_cameras.camera.client import CameraMixin

    class _Cam(CameraMixin):
        is_sdes_camera = True

    cam = _Cam.__new__(_Cam)
    cam.info = type("Info", (), {"model_id": "LK.IPC.A001064"})()
    for k in ("AIDOT_HLS_DIRECT_TS", "AIDOT_DIRECT_PUBLISH", "AIDOT_PUBLISH_AAC"):
        monkeypatch.setenv(k, "1")
    monkeypatch.setenv("AIDOT_SDES_VIDEO_PT", "96")
    assert cam._hls_ts_expected() is True
    monkeypatch.setenv("AIDOT_HLS_DIRECT_TS", "0")
    assert cam._hls_ts_expected() is False

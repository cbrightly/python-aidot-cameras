"""Whether an SDES open waits for the camera's livePlayResp.

It does not, as the official app does not, except on a model that must be
armed first (A001064) or where ``start_keepalive(sdes_fast_liveplay=False)``
asks for the wait. The process-wide AIDOT_SDES_FAST_LIVEPLAY was retired in
1.6.0.
"""

import os
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import aidot_cameras.camera.client as cc

_CAM = next(
    v
    for v in vars(cc).values()
    if isinstance(v, type) and "_resolve_sdes_fast_liveplay" in v.__dict__
)


def _cam():
    return _CAM.__new__(_CAM)


def test_no_wait_whatever_the_retired_setting_says(monkeypatch):
    monkeypatch.delenv("AIDOT_SDES_FAST_LIVEPLAY", raising=False)
    assert _cam()._resolve_sdes_fast_liveplay() is True
    monkeypatch.setenv("AIDOT_SDES_FAST_LIVEPLAY", "0")
    assert _cam()._resolve_sdes_fast_liveplay() is True


def test_role_reversal_model_always_excluded():
    # A001064 (role-reversal) must NOT use the flag even when the option asks for it -
    # the early webrtcReq degrades its media reliability.
    from types import SimpleNamespace

    cam = _cam()
    cam.info = SimpleNamespace(model_id="LK.IPC.A001064")
    cam._sdes_fast_liveplay_opt = True
    assert cam._resolve_sdes_fast_liveplay() is False
    # a non-excluded SDES model still honours the flag
    cam2 = _cam()
    cam2.info = SimpleNamespace(model_id="LK.IPC.A001513")
    cam2._sdes_fast_liveplay_opt = True
    assert cam2._resolve_sdes_fast_liveplay() is True


def test_the_per_camera_option_decides():
    for asked in (False, True):
        cam = _cam()
        cam._sdes_fast_liveplay_opt = asked  # start_keepalive(sdes_fast_liveplay=)
        assert cam._resolve_sdes_fast_liveplay() is asked


if __name__ == "__main__":
    import traceback

    class _MP:
        def setenv(self, k, v):
            os.environ[k] = v

        def delenv(self, k, raising=False):
            os.environ.pop(k, None)

    _fail = 0
    for _k, _v in sorted(globals().items()):
        if _k.startswith("test_"):
            try:
                _v(_MP()) if _v.__code__.co_argcount else _v()
                print(f"PASS {_k}")
            except Exception:
                _fail += 1
                print(f"FAIL {_k}")
                traceback.print_exc()
    raise SystemExit(1 if _fail else 0)

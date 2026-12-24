"""The keepalive arguments whose job is gone are still accepted, and ignored.

``sdes_skip_turn`` and ``sdes_adaptive`` went with the experiment knobs they
drove. Integration releases up to 2.34.4 still pass ``sdes_skip_turn`` (they
also pass ``sdes_connection_mode``, which is what decides now), and a library
upgrade must not make their ``start_keepalive`` raise a TypeError.
``serve_relay`` went in 1.6.0, with the relay it switched.
"""

import asyncio
import inspect
import os
import sys

import pytest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from aidot_cameras.camera.client import CameraMixin


def test_the_arguments_are_still_in_the_signature():
    params = inspect.signature(CameraMixin.start_keepalive).parameters
    for name in ("sdes_skip_turn", "sdes_adaptive", "serve_relay"):
        assert name in params, name


def test_they_change_nothing():
    class _Cam(CameraMixin):
        is_battery_camera = False

    cam = _Cam.__new__(_Cam)
    cam._resolve_sdes_connection_mode = lambda: "auto"
    cam._sdes_skip_turn_opt = True  # what the old argument used to set
    assert cam._resolve_sdes_skip_turn() is False


@pytest.mark.parametrize("asked", [True, False])
def test_serve_relay_leaves_the_serve_url_as_it_was(make_camera_device_client, asked):
    """Asked for or not, the loop runs on the URL the caller gave, port and
    all, and nothing is kept on the camera for a relay."""
    cam = make_camera_device_client("A001064")
    url = "http://127.0.0.1:18559/cam.ts"
    seen = []

    async def _inner():
        seen.append(cam._keepalive_rtsp_url)

    cam._sdes_keepalive_loop_inner = _inner

    async def _go():
        await cam.start_keepalive(rtsp_push_url=url, serve_relay=asked)
        await cam._stream_task

    asyncio.run(_go())
    assert seen == [url]
    assert not [k for k in vars(cam) if "relay" in k]

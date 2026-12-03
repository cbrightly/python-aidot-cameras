"""The live run's result line shows a real count, and it touches only cameras.

From a live validation run (2026-12-03): every SDES camera printed frames=0
beside decoded=180-390, because frames is the on_frame count and only the DTLS
path calls on_frame; and the run logged into every light on the LAN (36 login
errors, lan_retry give-ups, dead addresses), because it built a device client
for each device just to ask whether it was a camera.
"""

import importlib.util
import inspect
import os
import sys

import pytest

SCRIPT = os.path.join(
    os.path.dirname(os.path.dirname(os.path.abspath(__file__))),
    "scripts",
    "live_validate.py",
)


@pytest.fixture(scope="module")
def lv():
    spec = importlib.util.spec_from_file_location("live_validate", SCRIPT)
    mod = importlib.util.module_from_spec(spec)
    sys.modules["live_validate"] = mod
    spec.loader.exec_module(mod)
    return mod


def test_an_sdes_result_shows_the_bridges_packets_not_frames(lv):
    res = {"frames": 0, "media_stats": {"packets": 4210, "bytes": 1}}
    assert lv._frames_or_packets(res) == "  packets=4210"


def test_a_dtls_result_keeps_its_frame_count(lv):
    assert lv._frames_or_packets({"frames": 355}) == "  frames=355"


def test_nothing_is_shown_when_there_is_nothing_to_count(lv):
    assert lv._frames_or_packets({}) == ""
    assert lv._frames_or_packets({"media_stats": {"packets": None}}) == ""


def test_only_cameras_are_picked_from_the_cloud_records(lv):
    devices = [
        {"id": "a", "modelId": "LK.IPC.A001513"},
        {"id": "b", "modelId": "LK.light.A001497"},
        {"id": "c", "modelId": "lk.ipc.a000088"},
        {"id": "d"},
    ]
    picked = lv._camera_devices(
        [dict(d, **{lv.CONF_MODEL_ID: d.get("modelId")}) for d in devices]
    )
    assert [d["id"] for d in picked] == ["a", "c"]


def test_no_device_client_is_built_to_find_the_cameras(lv):
    # get_device_client on a light starts LAN discovery and logs into it.
    src = inspect.getsource(lv)
    assert "_is_camera(client.get_device_client(d))" not in src
    assert "cameras = _camera_devices(devices)" in src

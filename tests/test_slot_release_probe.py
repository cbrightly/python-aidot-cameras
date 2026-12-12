"""The viewer-slot release probe, against a fake camera client.

``scripts/slot_release_probe.py`` cancels an open the moment the camera holds
a session for it and reopens until the camera lets it in. These check its
schedule, its bookkeeping, and one whole trial each way against a fake whose
open reports status lines and refuses as busy on cue.
"""

import asyncio
import logging
import os
import sys

sys.path.insert(
    0,
    os.path.join(
        os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "scripts"
    ),
)

import slot_release_probe as srp  # noqa: E402

from aidot_cameras.exceptions import AidotCameraBusy  # noqa: E402


def test_cameras_and_arms_parse():
    assert srp.parse_cameras("a000088#1, A001064#2") == [("A000088", 1), ("A001064", 2)]
    assert srp.parse_arms("") == ["cancel", "silent", "stop"]
    try:
        srp.parse_arms("cancel,abort")
    except ValueError:
        pass
    else:
        raise AssertionError("unknown arm accepted")


def test_schedule_alternates_cameras_and_rotates_arms():
    plan = srp.schedule(["cancel", "silent", "stop"], 2, ["A", "B"])
    assert len(plan) == 12
    assert [p[1:] for p in plan[:2]] == [("cancel", "A"), ("cancel", "B")]
    assert plan[6][1] == "silent"  # the second repetition starts one arm later


def test_reopen_summary():
    s = srp.summarise_reopens(
        [
            {"at_s": 0.0, "outcome": "busy", "code": -50002},
            {"at_s": 5.1, "outcome": "error", "code": None},
            {"at_s": 9.0, "outcome": "ok"},
        ]
    )
    assert s == {
        "reopen_attempts": 3,
        "busy_refusals": 1,
        "busy_codes": [-50002],
        "other_failures": 1,
        "first_reopen_ok": False,
        "reopen_ok_after_s": 9.0,
    }
    assert srp.summarise_reopens([])["reopen_ok_after_s"] is None


def test_busy_code_only_for_a_busy_refusal():
    assert srp.busy_code(AidotCameraBusy(-50015)) == -50015
    assert srp.busy_code(RuntimeError("x")) is None


class _Session:
    def __init__(self):
        self.stopped = False

    async def stop(self):
        self.stopped = True


class _FakeCamera:
    """``async_open_webrtc_stream`` that reports the held line after a beat,
    takes a while more to return, and refuses the first ``busy`` reopens."""

    def __init__(self, held_line, busy=0, tell=True):
        self.held_line = held_line
        self.busy = busy
        self.tell = tell
        self.opens = 0
        self.sessions = []

    async def async_open_webrtc_stream(
        self, timeout, output_path, max_seconds, status_callback=None
    ):
        self.opens += 1
        if self.opens > 1 and self.busy:
            self.busy -= 1
            raise AidotCameraBusy(-50002)
        try:
            await asyncio.sleep(0.01)
            if status_callback:
                status_callback("webrtc: " + self.held_line)
            await asyncio.sleep(0.5)
        except asyncio.CancelledError:
            if self.tell:
                logging.getLogger("aidot_cameras.camera.client").info(
                    "camera x: open cancelled - %s", srp.TOLD_TEXT
                )
            raise
        s = _Session()
        self.sessions.append(s)
        return s


async def test_cancel_trial_cancels_on_the_held_line_and_reopens_through_refusals():
    cam = _FakeCamera(srp.SDES_HELD, busy=2)
    res = await srp.run_trial(
        cam, "cancel", sdes=True, retry_s=0.01, giveup_s=5, hold_s=0
    )
    assert res["verdict"] == "OK"
    assert res["first_open"] == "cancelled"
    assert res["told_camera"] is True
    assert res["busy_refusals"] == 2 and res["busy_codes"] == [-50002]
    assert res["reopen_ok_after_s"] is not None and res["first_reopen_ok"] is False
    assert len(cam.sessions) == 1 and cam.sessions[0].stopped


async def test_stop_arm_does_not_cancel():
    cam = _FakeCamera(srp.DTLS_HELD)
    res = await srp.run_trial(
        cam, "stop", sdes=False, retry_s=0.01, giveup_s=5, hold_s=0
    )
    assert res["first_open"] == "returned"
    assert res["held_status_s"] is None
    assert res["first_reopen_ok"] is True
    assert all(s.stopped for s in cam.sessions) and len(cam.sessions) == 2


async def test_the_dtls_line_does_not_trigger_an_sdes_trial():
    cam = _FakeCamera(srp.DTLS_HELD)
    res = await srp.run_trial(
        cam, "cancel", sdes=True, retry_s=0.01, giveup_s=5, hold_s=0
    )
    assert res["first_open"] == "returned"  # never cancelled


def test_silent_restores_what_it_patches():
    from aidot_cameras._vendor.aiortc import rtcdtlstransport, rtcsctptransport
    from aidot_cameras.camera import sdes_open

    before = (
        sdes_open._abort_failed_open,
        rtcsctptransport.RTCSctpTransport._abort,
        rtcdtlstransport.RTCDtlsTransport.stop,
    )
    with srp.silence_camera(True):
        assert sdes_open._abort_failed_open([lambda: True], "x", None) is False
    with srp.silence_camera(False):
        assert rtcsctptransport.RTCSctpTransport._abort is not before[1]
        assert rtcdtlstransport.RTCDtlsTransport.stop is not before[2]
    assert (
        sdes_open._abort_failed_open,
        rtcsctptransport.RTCSctpTransport._abort,
        rtcdtlstransport.RTCDtlsTransport.stop,
    ) == before


def test_the_library_still_looks_these_up_where_the_probe_patches_them():
    import inspect

    from aidot_cameras.camera import sdes_open

    src = inspect.getsource(sdes_open)
    assert "functools.partial(_abort_failed_open," in src
    assert srp.SDES_HELD in src
    from aidot_cameras.camera import webrtc_open

    assert 'f"WebRTC connectionState -> {_conn_state}"' in inspect.getsource(
        webrtc_open
    )

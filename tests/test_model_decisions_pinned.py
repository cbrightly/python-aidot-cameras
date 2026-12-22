"""What the camera client decides from a model id, pinned per model.

The answers below were read off the code as it stood before the per-model
table (``aidot_cameras.camera.model_profiles``) existed, when four class-level
sets on ``CameraMixin`` held it, and this file passed unchanged on that code.
It asks the client's own methods rather than the table, so it holds the
table to the behaviour it replaced; the table's own tests are in
``test_model_profiles.py``.

One thing has changed since, on purpose. Two of the four decisions matched
the whole id and two matched a substring, so a revision suffix of the A001064
(``LK.IPC.A001064-1``) kept the TUTK framing and lost the other two A001064
rules: it was offered a data channel and allowed fast-liveplay, the two
things the A001064 is known to break on. Every rule now matches the family,
and the four ids that names (marked below) get all three A001064 rules. No
such camera has been measured; a revision is taken to behave as its family.
"""

from __future__ import annotations

import asyncio
import queue
import types
from contextlib import ExitStack

import pytest

from aidot_cameras import AidotStreamOpenError
from aidot_cameras.camera.client import CameraMixin
from aidot_cameras.camera.sdes_open import _sdes_open_head

# model id -> (data channel offered, battery by model, TUTK-framed plain RTP,
#              SDES fast-liveplay allowed)
EXPECTED: dict[object, tuple[bool, bool, bool, bool]] = {
    # the known models, as the cloud names them
    "LK.IPC.A000088": (True, False, False, True),
    "LK.IPC.A001513": (True, True, True, True),
    "LK.IPC.A001064": (False, False, True, False),
    "LK.IPC.A001108": (True, True, False, True),
    "LK.IPC.A001360": (True, True, False, True),
    # a revision suffix
    "LK.IPC.A000088-1": (True, False, False, True),
    "LK.IPC.A001513-1": (True, True, True, True),
    "LK.IPC.A001064-1": (False, False, True, False),  # was (True, .., True)
    "LK.IPC.A001108-1": (True, True, False, True),
    "LK.IPC.A001360-2": (True, True, False, True),
    # an unknown camera, and no id at all
    "LK.IPC.A009999": (True, False, False, True),
    "": (True, False, False, True),
    None: (True, False, False, True),
    # the bare family token, without the LK.IPC. prefix
    "A001064": (False, False, True, False),  # was (True, .., True)
    "A001513": (True, True, True, True),
    # the match is case-sensitive
    "lk.ipc.a001513": (True, False, False, True),
    "lk.ipc.a001064": (True, False, False, True),
    # an id naming two families gets each one's rules
    "LK.IPC.A001064LK.IPC.A001108": (False, True, True, False),  # was as above
    "A001513A001064": (False, True, True, False),  # was as above
    "A001108A001360": (True, True, False, True),
}

_IDS = [repr(m) for m in EXPECTED]


def _cam(model_id, *, sdes=True):
    cam = CameraMixin.__new__(CameraMixin)
    cam.info = types.SimpleNamespace(model_id=model_id)
    cam.device_id = "dev1"
    cam.user_id = "u1"
    cam.status = None
    # No battery telemetry: the model is the only thing left to decide on.
    cam._raw_device = {"properties": {"enableSdes": "1" if sdes else "0"}}
    return cam


def _ps():
    return types.SimpleNamespace(
        _cleanup=ExitStack(), outgoing_q=queue.Queue(), user_id="u1", device_id="dev1"
    )


@pytest.mark.parametrize("model", EXPECTED, ids=_IDS)
def test_data_channel_in_the_offer(model):
    assert _cam(model)._offer_should_include_datachannel is EXPECTED[model][0]


@pytest.mark.parametrize("model", EXPECTED, ids=_IDS)
def test_battery_by_model_and_the_power_type_sent(model):
    cam = _cam(model)
    battery = EXPECTED[model][1]
    assert cam._battery_evidence() is None
    assert cam.is_battery_camera is battery
    assert cam.live_power_type == (2 if battery else 1)


@pytest.mark.parametrize("model", EXPECTED, ids=_IDS)
def test_cloud_evidence_still_leads_the_model(model):
    cam = _cam(model)
    cam._raw_device["properties"]["Battery_remaining"] = "80"
    assert cam.is_battery_camera is True
    assert cam.live_power_type == 2


@pytest.mark.parametrize("model", EXPECTED, ids=_IDS)
def test_sdes_fast_liveplay_exclusion(model, monkeypatch):
    allowed = EXPECTED[model][3]
    # Asked for both ways: only the model can still say no.
    monkeypatch.setenv("AIDOT_SDES_FAST_LIVEPLAY", "1")
    cam = _cam(model)
    cam._sdes_fast_liveplay_opt = True
    assert cam._resolve_sdes_fast_liveplay() is allowed
    # And a model that allows it does not turn it on against the caller.
    cam._sdes_fast_liveplay_opt = False
    assert cam._resolve_sdes_fast_liveplay() is False


@pytest.mark.parametrize("model", EXPECTED, ids=_IDS)
def test_the_sdes_open_refuses_what_the_bridge_cannot_decrypt(model):
    plain_rtp = EXPECTED[model][2]
    ps = _ps()
    if plain_rtp:
        asyncio.run(_sdes_open_head(_cam(model), ps))
        assert ps.webrtc_req_topic == "iot/v1/s/u1/IPC/webrtcReq"
        assert ps._live_power_type == (2 if EXPECTED[model][1] else 1)
        return
    with pytest.raises(AidotStreamOpenError) as exc:
        asyncio.run(_sdes_open_head(_cam(model), ps))
    message = str(exc.value)
    assert f"SDES model {model or '?'} is not one" in message
    # The models it does take, by family, in this order.
    assert "(supported: A001064, A001513)" in message


@pytest.mark.parametrize("model", EXPECTED, ids=_IDS)
def test_in_sync_ts_eligibility_of_an_sdes_camera(model, monkeypatch):
    _dc, battery, plain_rtp, _fast = EXPECTED[model]
    monkeypatch.delenv("AIDOT_SDES_VIDEO_PT", raising=False)  # the H.264 pin
    assert _cam(model)._hls_ts_eligible() is (plain_rtp and not battery)
    # Unpinned, no SDES model is eligible whatever its framing.
    monkeypatch.setenv("AIDOT_SDES_VIDEO_PT", "none")
    assert _cam(model)._hls_ts_eligible() is False


@pytest.mark.parametrize("model", EXPECTED, ids=_IDS)
def test_in_sync_ts_eligibility_of_a_dtls_camera(model, monkeypatch):
    # The transport is the cloud's enableSdes, not the model: on DTLS only the
    # battery rule is left.
    monkeypatch.delenv("AIDOT_SDES_VIDEO_PT", raising=False)
    assert _cam(model, sdes=False)._hls_ts_eligible() is (not EXPECTED[model][1])


def test_the_transport_is_not_a_model_decision():
    for model in EXPECTED:
        assert _cam(model, sdes=True).is_sdes_camera is True
        assert _cam(model, sdes=False).is_sdes_camera is False

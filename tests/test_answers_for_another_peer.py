"""An answer that names another peer id is not this open's.

Two clients can use one AiDot account at once, and the camera answers both on
the account's topic. The accept rules match on the camera's devId (and the
account id), which are the same in both answers, so what tells them apart is
the peer id the camera echoes. A peer id that can be read and is not this
open's refuses the message; one that is missing or in another form does not,
and those rules decide as before.

One handler serves the SDES and the DTLS open.
"""

from __future__ import annotations

import json

import pytest

from aidot_cameras.camera.client import CameraMixin
from aidot_cameras.camera.protocol import _names_another_peer
from tests.open_helpers import mqtt_handler

DEV = "a9b8c7d6e5f40312213243546576879a"
OTHER_DEV = "00112233445566778899aabbccddeeff"
UID = "9999aaaa8888bbbb7777cccc6666dddd"
#: Another client: its own install field and random field, our camera.
FOREIGN = "0123456789abcdef0123456789abcdef_0a1b2c_0_0_0"


def _ours(sdes: bool = True) -> str:
    return CameraMixin.generate_webrtc_peer_id(sdes=sdes, device_id=DEV)


class _Future:
    def __init__(self):
        self.results = []

    def done(self):
        return bool(self.results)

    def set_result(self, value):
        self.results.append(value)


class _Open:
    """One open's handler, with what it accepted and what it said."""

    def __init__(self, peer_id):
        self.said = []
        self.answers = _Future()
        self.refusals = _Future()
        self.live_play = _Future()
        self.handler, self.owner, self._loop, self.candidates = mqtt_handler(
            peer_id=peer_id,
            device_id=DEV,
            user_id=UID,
            _status=self.said.append,
            answer_fut=self.answers,
            terminal_error_fut=self.refusals,
            liveplay_resp_fut=self.live_play,
        )
        self.owner._note_live_play_resp = lambda inner: None

    def receive(self, method, payload, *, src=f"2.{DEV}", **top):
        body = {"method": method, "service": "IPC", "payload": payload, **top}
        if src is not None:
            body["srcAddr"] = src
        self.handler(f"iot/v1/c/{UID}/IPC/{method}", json.dumps(body))
        calls, self._loop.calls = self._loop.calls, []
        for fn, args in calls:
            fn(*args)

    def answer(self, dev=DEV, **peer):
        sdp = {"type": "answer", "sdp": "v=0\r\n"}
        self.receive(
            "webrtcResp",
            {"devId": dev, "dstAddr": UID, "offer": sdp, **peer},
            src=f"2.{dev}",
        )

    def candidate(self, dev=DEV, **peer):
        self.receive(
            "iceCandidateReq",
            {"devId": dev, "candidate": {"candidate": "candidate:1"}, **peer},
            src=f"2.{dev}",
        )

    def refusal(self, **peer):
        self.receive(
            "webrtcResp",
            {"devId": DEV, "dstAddr": UID, **peer},
            ack={"code": -50002, "desc": "max streams"},
        )

    def live_play_resp(self, **peer):
        self.receive("livePlayResp", {"devId": DEV, "code": -50019, **peer})

    def everything(self, **peer):
        self.live_play_resp(**peer)
        self.candidate(**peer)
        self.answer(**peer)
        self.refusal(**peer)

    def accepted(self):
        return [
            len(x)
            for x in (
                self.live_play.results,
                self.candidates,
                self.answers.results,
                self.refusals.results,
            )
        ]


@pytest.fixture(params=[True, False], ids=["sdes", "dtls"])
def ours(request):
    return _ours(sdes=request.param)


def test_an_answer_for_another_client_is_refused_and_said_once(ours):
    op = _Open(ours)
    op.everything(peerid=FOREIGN)
    op.everything(peerid=FOREIGN)
    assert op.accepted() == [0, 0, 0, 0]
    assert len(op.said) == 1, op.said
    assert "answered another peer id" in op.said[0]
    assert FOREIGN not in op.said[0]
    # The open's own answers are still taken after it.
    op.everything(peerid=ours)
    assert op.accepted() == [1, 1, 1, 1]


def test_an_answer_for_an_earlier_open_of_ours_is_refused(ours):
    earlier = _ours()
    assert earlier.split("_")[0] == ours.split("_")[0]
    op = _Open(ours)
    op.everything(peerid=earlier)
    assert op.accepted() == [0, 0, 0, 0]


@pytest.mark.parametrize(
    "peer",
    [
        {},
        {"peerid": None},
        {"peerid": ""},
        {"peerid": 7},
        {"peerid": "not-our-peer"},
        {"peerid": "userid"},
        {"peerid": FOREIGN.rsplit("_", 1)[0]},
        {"peerId": FOREIGN},  # not the field the cameras answer in
    ],
    ids=["absent", "null", "blank", "number", "word", "userid", "short", "peerId"],
)
def test_an_answer_without_a_readable_peer_id_is_taken_as_before(ours, peer):
    op = _Open(ours)
    op.everything(**peer)
    assert op.accepted() == [1, 1, 1, 1]
    assert not any("another peer id" in line for line in op.said)


def test_our_peer_id_in_another_form_is_ours(ours):
    install, rand, *digits = ours.split("_")
    for form in (
        ours.upper(),
        f" {ours}\n",
        "_".join([install, rand, *(d.zfill(2) for d in digits)]),
        f"{install}_{rand}_0_0_0",
    ):
        op = _Open(ours)
        op.everything(peerid=form)
        assert op.accepted() == [1, 1, 1, 1], form


def test_another_cameras_answers_are_refused_without_a_line(ours):
    """With several opens at once every open sees the others' answers."""
    op = _Open(ours)
    op.answer(dev=OTHER_DEV, peerid=FOREIGN)
    op.candidate(dev=OTHER_DEV, peerid=FOREIGN)
    assert op.accepted() == [0, 0, 0, 0]
    assert op.said == []


def test_the_camera_still_counts_as_awake(ours):
    """Whoever it answers, a camera that sends something is there."""
    op = _Open(ours)
    assert op.owner._camera_device_seen_ts is None
    op.live_play_resp(peerid=FOREIGN)
    assert op.owner._camera_device_seen_ts is not None


def test_a_peer_id_of_ours_that_cannot_be_read_refuses_nothing():
    assert not _names_another_peer(FOREIGN, "pid-1")
    assert not _names_another_peer(FOREIGN, None)

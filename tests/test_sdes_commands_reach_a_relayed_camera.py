"""A command to an SDES camera goes out by the route its handshake came in on,
and one that did not go out leaves no hole behind it.

The real bridge thread and the library's own SCTP helpers over loopback: the
camera's side of the handshake is played by the test, so the command channel
is the one the bridge publishes.

- When the camera reaches us through OUR TURN allocation the handshake's
  source address is the TURN server. The speaker command, the heartbeat and
  LIVING were written to it raw, which it drops while ``sendto`` reports
  success: a talk was reported as started at a speaker that never opened.
- A DATA chunk is numbered when it is built. The chunks are ordered and
  nothing here retransmits, so a number spent on a send that failed leaves
  the camera holding back every later command.

This session shape has not been observed on a camera; the tests are the
evidence.
"""

from __future__ import annotations

import asyncio
import functools
import itertools
import socket
import struct
import threading
import time
import types

import pytest
from Crypto.Cipher import AES
from Crypto.Util.Padding import pad, unpad

from aidot_cameras.camera import sdes_open
from aidot_cameras.camera.constants import (
    IOTYPE_USER_IPCAM_SPEAKERSTART,
    IOTYPE_USER_IPCAM_SPEAKERSTOP,
)

from tests.test_sdes_dedup import _bridge_kwargs, _rtp, _srtp_pair, _udp
from tests.test_sdes_talk_goes_out_the_relay_aware_sender import (
    _CAMERA_PEER,
    _data_indication,
    _send_indication,
)

_LIVING = 5376
_OUR_TAG, _CAMERA_TAG = 7, 9


class _MediaSocket:
    """The bridge's media socket; ``failing`` sends raise, as a host whose
    network is briefly away does."""

    def __init__(self, real):
        self._real = real
        self.failing = 0

    def sendto(self, data, addr):
        if self.failing > 0:
            self.failing -= 1
            raise OSError("Network is unreachable")
        return self._real.sendto(data, addr)

    def __getattr__(self, name):
        return getattr(self._real, name)


class _Camera:
    """A bridge with its command channel up, and the camera it talks to."""

    def __init__(self, *, relayed: bool) -> None:
        self.relayed = relayed
        self.tx, build_rx, key = _srtp_pair()
        self._aes = key[:16].encode()
        self._real, self._other = _udp(), _udp()
        self._lo = _udp(), _udp()
        self.media = _MediaSocket(self._real)
        # The far end: our TURN server when relayed, else the camera itself.
        self.far = _udp(timeout=0.2)
        turn = self.far if relayed else _udp()
        self._sockets = [self._real, self._other, *self._lo, self.far, turn]
        relay = {self.media: ("192.0.2.50", 50000, "r", "n", *turn.getsockname())}
        self.talk = {
            "provider": None,
            "src": None,
            "sock": None,
            "send": None,
            "ssrc": 1,
            "key": key,
            "want_speaker": False,
            "speaker_on": False,
            "spk_eligible_ts": None,
            "stop": False,
        }
        self.sctp = {
            "state": "COOKIE_WAIT",
            "local_tag": _OUR_TAG,
            "peer_tag": _CAMERA_TAG,
            "local_tsn": 100,
            "peer_tsn": 1,
            "stream_seq": 0,
        }
        ps = types.SimpleNamespace(_sctp=self.sctp, sd_playback=None)
        dseq = itertools.count(100)
        client = types.SimpleNamespace(
            device_id="command-test", _next_dseq=lambda: next(dseq)
        )
        asyncio.run(sdes_open._sdes_open_sctp_helpers(client, ps))
        self._ps = ps
        self.cmd, self.abort = [None], [None]
        fn = sdes_open.make_sdes_bridge(
            **_bridge_kwargs(
                self=client,
                _answer_pt_kinds={96: "video", 8: "audio"},
                _answer_video_pt=[96],
                _audio_sock=self.media,
                _video_sock=self._other,
                _avio_responses=None,
                _bridge_turn_ips={turn.getsockname()[0]},
                _bridge_uc_info={
                    "ufrag": None,
                    "pwd": None,
                    "cands": [],
                    "sent": True,
                    "prflx": [],
                },
                _cam_ice_cands=[],
                _cmd_chan=self.cmd,
                _abort_chan=self.abort,
                _first_audio_pt=[None],
                _first_video_pt=[None],
                _ice_progress=[0.0],
                _lo_audio_port=self._lo[0].getsockname()[1],
                _lo_video_port=self._lo[1].getsockname()[1],
                _media_counts=[0, 0],
                _media_path=[None],
                _media_progress=[0.0],
                _our_tx_srtp_key_audio=key,
                _proc_holder=[None],
                _relay_addrs=relay,
                _sctp=self.sctp,
                _socket_br=socket,
                _status=lambda *_a: None,
                _talk_state=self.talk,
                _teardown_holder=[False],
                _trace=lambda *_a, **_k: None,
                _turn_install_permissions=lambda *_a, **_k: None,
                _turn_refresh_allocation=lambda *_a, **_k: None,
                _turn_send_indication=functools.partial(
                    sdes_open.turn_send_indication, relay
                ),
                _build_srtp_rx=build_rx,
                _is_self_peer_ip=lambda *_a, **_k: False,
                _on_srtp_rx_built=lambda *_a: None,
                _on_srtp_rx_error=lambda *_a: None,
                get_srtp_key_audio=lambda: key,
                get_cam_key_audio=lambda: key,
                get_dc_answer_has_app=lambda: False,
                **{
                    name: getattr(ps, name)
                    for name in (
                        "_dcep_open_msg",
                        "_sctp_chunk",
                        "_sctp_cookie_echo",
                        "_sctp_data",
                        "_sctp_init_ack_pkt",
                        "_sctp_parse_init",
                        "_sctp_pkt",
                        "_session_mode_req_msg",
                    )
                },
            )
        )
        self._seq = itertools.count(1)
        self._thread = threading.Thread(target=fn, daemon=True)
        self._thread.start()
        # The camera's COOKIE-ECHO; the bridge answers, then sends LIVING and
        # publishes the command channel.
        self._send(self._enc(ps._sctp_pkt(_OUR_TAG, ps._sctp_chunk(0x0A, 0, b"c" * 8))))
        assert self.until(lambda: self.cmd[0] is not None)

    def _enc(self, raw: bytes) -> bytes:
        body = AES.new(self._aes, AES.MODE_CBC, self._aes).encrypt(pad(raw, 16))
        return struct.pack("!BBH", 0xC8, 0, len(body)) + body

    def _send(self, packet: bytes) -> None:
        if self.relayed:
            packet = _data_indication(_CAMERA_PEER, packet)
        self.far.sendto(packet, self._real.getsockname())

    def sack(self, tsn: int) -> None:
        """The camera acknowledges everything up to ``tsn``."""
        chunk = sdes_open._sctp_sack_chunk(tsn)
        self._send(self._enc(self._ps._sctp_pkt(_OUR_TAG, chunk)))

    def until(self, condition, timeout: float = 5.0) -> bool:
        """Media keeps arriving until ``condition`` holds."""
        end = time.monotonic() + timeout
        while time.monotonic() < end and not condition():
            n = next(self._seq)
            self._send(self.tx.protect(_rtp(n, ts=3000 * n)))
            time.sleep(0.01)
        return bool(condition())

    def received(self) -> list[tuple]:
        """What arrived at the far end since the last look, as (went out in a
        Send Indication for the camera, SCTP chunk type, stream sequence
        number, TSN, AVIO command)."""
        out = []
        while True:
            try:
                data, _ = self.far.recvfrom(4096)
            except TimeoutError:
                return out
            wrapped = _send_indication(data)
            if wrapped:
                assert wrapped[0] == _CAMERA_PEER
                data = wrapped[1]
            if data[:1] != b"\xc8":
                continue
            plain = unpad(
                AES.new(self._aes, AES.MODE_CBC, self._aes).decrypt(data[4:]), 16
            )
            kind = plain[12]
            tsn = ssn = cmd = None
            if kind == 0:
                tsn, _sid, ssn, ppid = struct.unpack("!IHHI", plain[16:28])
                if ppid == 53:
                    cmd = int.from_bytes(plain[32:36], "little")
            out.append((bool(wrapped), kind, ssn, tsn, cmd))

    def close(self) -> None:
        self.talk["stop"] = True
        for s in self._sockets:
            s.close()
        self._thread.join(timeout=5)


@pytest.fixture
def camera(monkeypatch):
    monkeypatch.setattr(sdes_open, "_video_nack_seqs", lambda *a, **k: [])
    made = []

    def make(**kw):
        made.append(_Camera(**kw))
        return made[-1]

    yield make
    for c in made:
        c.close()


@pytest.mark.parametrize("relayed", [True, False], ids=["relayed", "direct"])
def test_every_command_takes_the_route_of_the_handshake(camera, relayed):
    cam = camera(relayed=relayed)
    cam.talk["want_speaker"] = True
    assert cam.until(lambda: cam.talk["speaker_on"])
    cam.talk["want_speaker"] = False
    assert cam.until(lambda: not cam.talk["speaker_on"])
    assert cam.abort[0]() is True
    got = cam.received()
    # DCEP_OPEN, LIVING, the speaker opened and closed, and the ABORT.
    assert [cmd for _w, kind, _s, _t, cmd in got if kind == 0] == [
        None,
        _LIVING,
        IOTYPE_USER_IPCAM_SPEAKERSTART,
        IOTYPE_USER_IPCAM_SPEAKERSTOP,
    ]
    assert got[-1][1] == 6
    assert {wrapped for wrapped, *_ in got} == {relayed}


def test_a_command_that_did_not_go_out_gives_its_numbers_back(camera):
    cam = camera(relayed=False)
    cam.talk["want_speaker"] = True
    assert cam.until(lambda: cam.talk["spk_eligible_ts"] is not None)
    cam.media.failing = 5
    assert cam.until(lambda: cam.talk["speaker_on"])
    assert cam.media.failing == 0
    data = [(ssn, tsn, cmd) for _w, kind, ssn, tsn, cmd in cam.received() if kind == 0]
    assert data[-1][2] == IOTYPE_USER_IPCAM_SPEAKERSTART
    assert [ssn for ssn, _t, _c in data] == list(range(len(data)))
    assert [tsn for _s, tsn, _c in data] == list(range(100, 100 + len(data)))


@pytest.mark.parametrize("relayed", [True, False], ids=["relayed", "direct"])
def test_an_unanswered_command_is_sent_again_under_its_own_numbers(camera, relayed):
    cam = camera(relayed=relayed)
    cam.talk["want_speaker"] = True
    assert cam.until(lambda: cam.talk["speaker_on"])
    first = [r for r in cam.received() if r[1] == 0]
    assert first[-1][4] == IOTYPE_USER_IPCAM_SPEAKERSTART

    cam.talk["resend"] = True  # async_start_talk, a second without an answer
    assert cam.until(lambda: "resend" not in cam.talk)
    # LIVING too: the camera has acknowledged neither, and it takes them in
    # order. Neither has new numbers, and the next command follows on.
    assert [r for r in cam.received() if r[1] == 0] == first[-2:]
    numbers = cam.sctp["local_tsn"], cam.sctp["stream_seq"]
    assert numbers == (first[-1][3] + 1, first[-1][2] + 1)


def test_a_command_the_camera_acknowledged_is_not_sent_again(camera):
    cam = camera(relayed=False)
    cam.talk["want_speaker"] = True
    assert cam.until(lambda: cam.talk["speaker_on"])
    first = [r for r in cam.received() if r[1] == 0]
    living = first[-2][3]
    assert [tsn for tsn, _wire in cam.sctp["unacked"]] == [living, living + 1]

    cam.sack(living)
    assert cam.until(lambda: len(cam.sctp["unacked"]) == 1)
    cam.talk["resend"] = True
    assert cam.until(lambda: "resend" not in cam.talk)
    assert [r for r in cam.received() if r[1] == 0] == first[-1:]

    cam.sack(living + 1)
    assert cam.until(lambda: not cam.sctp["unacked"])
    cam.talk["resend"] = True
    assert cam.until(lambda: "resend" not in cam.talk)
    assert [r for r in cam.received() if r[1] == 0] == []


def test_what_is_kept_for_a_resend_is_bounded_and_survives_the_wrap():
    state: dict = {}
    top = 0xFFFFFFFF
    for n in range(40):
        sdes_open._sctp_keep_unacked(state, (top - 9 + n) & top, b"%d" % n)
    assert len(state["unacked"]) == sdes_open._SCTP_UNACKED_CAP
    assert state["unacked"][-1] == (29, b"39")

    def sack(tsn):
        sdes_open._sctp_drop_acked(
            state, b"\x00" * 12 + sdes_open._sctp_sack_chunk(tsn & top)
        )

    sack(top)
    assert [tsn for tsn, _w in state["unacked"]] == list(range(30))
    sack(top - 5)  # an old one, come late
    assert len(state["unacked"]) == 30
    sdes_open._sctp_drop_acked(state, b"\x00" * 15)  # cut short
    assert len(state["unacked"]) == 30
    sack(29)
    assert state["unacked"] == []
    sdes_open._sctp_drop_acked({}, b"\x00" * 12 + sdes_open._sctp_sack_chunk(1))

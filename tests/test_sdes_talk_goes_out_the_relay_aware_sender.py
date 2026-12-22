"""Talk audio and the PLI reach a camera that came to us through our relay.

When the camera's media reaches us through OUR TURN allocation it arrives as
Data Indications from the TURN server, and the address a packet arrived FROM
is that server, not the camera. Anything sent back has to be wrapped in a
Send Indication for the camera's real address: a raw write to the server is
parsed as a malformed STUN message and dropped, and ``sendto`` reports
success. The NACK, the receiver report and the REMB already go out through
the bridge's relay-aware sender for that reason
(``test_remb_goes_out_the_relay_aware_sender``).

Two senders had been left behind:

- the talk pump wrote its SRTP straight to the address the first media
  packet came from, so on such a session a talk was sent and never heard;
- the PLI did the same.

Both are tested here against the real bridge thread over loopback, with a
stand-in TURN server and the library's own ``turn_send_indication``. This
session shape (media through OUR allocation) has not been observed on a
camera, and no talk was played to check it: the tests are the evidence.
"""

from __future__ import annotations

import base64
import functools
import socket
import struct
import threading
import time
import types

import pylibsrtp
import pytest

from aidot_cameras.camera.sdes import _run_sdes_talk_pump
from aidot_cameras.camera.sdes_open import (
    _arm_talk_pump,
    make_sdes_bridge,
    turn_send_indication,
)

from tests.test_sdes_dedup import _bridge_kwargs, _rtp, _srtp_pair, _udp

_MAGIC = b"\x21\x12\xa4\x42"
_CAMERA_PEER = ("203.0.113.7", 40000)  # TEST-NET-3: the camera's own address


# --- what the pump is handed ------------------------------------------------ #


def test_an_open_that_cannot_talk_arms_nothing():
    assert _arm_talk_pump(None, object(), ("h", 1), lambda _d: None) is False


def test_the_first_media_packet_arms_the_pump_and_a_later_one_does_not_move_it():
    state = {"src": None, "sock": None, "send": None}
    sock, send = object(), lambda _d: None
    assert _arm_talk_pump(state, sock, ("198.51.100.1", 5000), send) is True
    assert state == {"src": ("198.51.100.1", 5000), "sock": sock, "send": send}
    assert _arm_talk_pump(state, object(), ("198.51.100.2", 6000), print) is False
    assert state == {"src": ("198.51.100.1", 5000), "sock": sock, "send": send}


def test_the_sender_is_stored_before_the_address_the_pump_waits_for():
    order = []

    class _Recording(dict):
        def __setitem__(self, key, value):
            order.append(key)
            super().__setitem__(key, value)

    _arm_talk_pump(_Recording(src=None), object(), ("h", 1), lambda _d: None)
    assert order.index("send") < order.index("src")
    assert order.index("sock") < order.index("src")


# --- the pump sends through it ---------------------------------------------- #

_KEY = bytes(range(30))
_SSRC = 0x0000ABCD


def _pump(state):
    thread = threading.Thread(target=_run_sdes_talk_pump, args=(state,), daemon=True)
    thread.start()
    return thread


def _talk_state(**over):
    state = {
        "provider": lambda: b"\x00\x10" * 160,
        "src": ("127.0.0.1", 9),
        "sock": None,
        "send": None,
        "ssrc": _SSRC,
        "key": base64.b64encode(_KEY).decode(),
        "want_speaker": True,
        "speaker_on": True,
        "spk_eligible_ts": None,
        "stop": False,
    }
    state.update(over)
    return state


class _RawSocket:
    def __init__(self):
        self.sent = []

    def sendto(self, data, addr):
        self.sent.append((data, addr))


def _wait(done, seconds=3.0):
    deadline = time.monotonic() + seconds
    while time.monotonic() < deadline:
        if done():
            return True
        time.sleep(0.01)
    return False


def test_the_pump_sends_through_the_sender_and_never_writes_to_the_address():
    sock, handed = _RawSocket(), []
    state = _talk_state(sock=sock, send=handed.append)
    thread = _pump(state)
    try:
        assert _wait(lambda: len(handed) >= 3)
    finally:
        state["stop"] = True
        thread.join(timeout=2.0)
    assert sock.sent == []
    # What it hands over is the SRTP packet itself: PCMA, our SSRC.
    rx = pylibsrtp.Session(
        policy=pylibsrtp.Policy(
            key=_KEY,
            ssrc_type=pylibsrtp.Policy.SSRC_ANY_INBOUND,
            srtp_profile=pylibsrtp.Policy.SRTP_PROFILE_AES128_CM_SHA1_80,
        )
    )
    plain = rx.unprotect(handed[0])
    assert struct.unpack("!xBHII", plain[:12])[0::3] == (8, _SSRC)
    assert len(plain) == 12 + 160


def test_a_state_without_a_sender_is_written_to_the_address_as_before():
    sock = _RawSocket()
    state = _talk_state(sock=sock)
    del state["send"]
    thread = _pump(state)
    try:
        assert _wait(lambda: len(sock.sent) >= 3)
    finally:
        state["stop"] = True
        thread.join(timeout=2.0)
    assert {addr for _data, addr in sock.sent} == {("127.0.0.1", 9)}


def test_a_sender_that_raises_does_not_end_the_pump():
    calls = []

    def broken(data):
        calls.append(data)
        raise OSError("no route")

    state = _talk_state(sock=_RawSocket(), send=broken)
    thread = _pump(state)
    try:
        assert _wait(lambda: len(calls) >= 3)
        assert thread.is_alive()
    finally:
        state["stop"] = True
        thread.join(timeout=2.0)


# --- the real bridge thread, a camera that is direct and one that is relayed - #


def _stun_attr(kind, value):
    return struct.pack("!HH", kind, len(value)) + value + b"\x00" * (-len(value) % 4)


def _xor_peer(addr):
    ip = bytes(int(o) for o in addr[0].split("."))
    return (
        b"\x00\x01"
        + struct.pack("!H", addr[1] ^ 0x2112)
        + bytes(a ^ b for a, b in zip(ip, _MAGIC, strict=True))
    )


def _data_indication(peer, payload):
    body = _stun_attr(0x0012, _xor_peer(peer)) + _stun_attr(0x0013, payload)
    return struct.pack("!HH", 0x0017, len(body)) + _MAGIC + b"\x00" * 12 + body


def _send_indication(datagram):
    """(peer address, payload) of a TURN Send Indication, or None."""
    if len(datagram) < 20 or datagram[:2] != b"\x00\x16" or datagram[4:8] != _MAGIC:
        return None
    peer = payload = None
    off = 20
    while off + 4 <= len(datagram):
        kind, length = struct.unpack_from("!HH", datagram, off)
        value = datagram[off + 4 : off + 4 + length]
        off += 4 + length + (-length % 4)
        if kind == 0x0012:
            port = struct.unpack_from("!H", value, 2)[0] ^ 0x2112
            ip = ".".join(str(a ^ b) for a, b in zip(value[4:8], _MAGIC, strict=True))
            peer = (ip, port)
        elif kind == 0x0013:
            payload = value
    return peer, payload


class _Session:
    """A real bridge thread with a talk-capable state, a stand-in TURN server
    the bridge holds an allocation on, and a camera socket of its own."""

    def __init__(self, monkeypatch, env=None):
        monkeypatch.setenv("AIDOT_SDES_NACK", "0")
        for name, value in (env or {}).items():
            monkeypatch.setenv(name, value)
        self.tx, build_rx, key_b64 = _srtp_pair()
        self.media, self.other = _udp(), _udp()
        self.lo_video, self.lo_audio = _udp(), _udp()
        self.turn = _udp(timeout=2.0)  # our allocation's TURN server
        self.camera = _udp(timeout=2.0)  # the camera, when it is direct
        turn_host, turn_port = self.turn.getsockname()
        # relay ip, relay port, realm, nonce, TURN host, TURN port
        relay_addrs = {
            self.media: ("192.0.2.50", 50000, "realm", "nonce", turn_host, turn_port)
        }
        self.statuses: list[str] = []
        self.talk = {
            "provider": None,
            "src": None,
            "sock": None,
            "send": None,
            "ssrc": _SSRC,
            "key": key_b64,
            "want_speaker": False,
            "speaker_on": False,
            "spk_eligible_ts": None,
            "stop": False,
        }
        self.fn = make_sdes_bridge(
            **_bridge_kwargs(
                self=types.SimpleNamespace(device_id="relay-test"),
                _answer_pt_kinds={96: "video", 8: "audio"},
                _answer_video_pt=[96],
                _audio_sock=self.media,
                _video_sock=self.other,
                _avio_responses={},
                _bridge_turn_ips={turn_host},
                _bridge_uc_info={
                    "ufrag": None,
                    "pwd": None,
                    "cands": [],
                    "sent": True,
                    "prflx": [],
                },
                _cam_ice_cands=[],
                _cmd_chan=[None],
                _first_audio_pt=[None],
                _first_video_pt=[None],
                _ice_progress=[0.0],
                _lo_audio_port=self.lo_audio.getsockname()[1],
                _lo_video_port=self.lo_video.getsockname()[1],
                _media_counts=[0, 0],
                _media_path=[None],
                _media_progress=[0.0],
                _our_tx_srtp_key_audio=key_b64,
                _proc_holder=[None],
                _relay_addrs=relay_addrs,
                _sctp={"state": "CLOSED"},
                _socket_br=socket,
                _status=self.statuses.append,
                _talk_state=self.talk,
                _teardown_holder=[False],
                _trace=lambda *_a, **_k: None,
                _turn_install_permissions=lambda *_a, **_k: None,
                _turn_refresh_allocation=lambda *_a, **_k: None,
                _turn_send_indication=functools.partial(
                    turn_send_indication, relay_addrs
                ),
                _build_srtp_rx=build_rx,
                _is_self_peer_ip=lambda *_a, **_k: False,
                _on_srtp_rx_built=lambda *_a: None,
                _on_srtp_rx_error=lambda *_a: None,
                get_srtp_key_audio=lambda: key_b64,
                get_cam_key_audio=lambda: key_b64,
                get_dc_answer_has_app=lambda: False,
            )
        )
        self.thread = threading.Thread(target=self.fn, daemon=True)
        self.thread.start()

    def first_video(self, *, relayed: bool) -> None:
        wire = self.tx.protect(_rtp(1, ts=3000))
        if relayed:
            self.turn.sendto(
                _data_indication(_CAMERA_PEER, wire), self.media.getsockname()
            )
        else:
            self.camera.sendto(wire, self.media.getsockname())
        assert _wait(lambda: self.talk["src"] is not None), self.statuses

    def close(self) -> None:
        for s in (self.media, self.other):
            s.close()
        self.thread.join(timeout=5)
        for s in (self.lo_video, self.lo_audio, self.turn, self.camera):
            s.close()


@pytest.fixture
def session(monkeypatch):
    made = []

    def make(env=None):
        made.append(_Session(monkeypatch, env))
        return made[-1]

    yield make
    for s in made:
        s.close()


def test_a_direct_camera_is_written_to_as_it_always_was(session):
    s = session()
    s.first_video(relayed=False)
    assert s.talk["src"] == s.camera.getsockname()
    assert s.talk["sock"] is s.media
    s.talk["send"](b"talk-audio")
    data, src = s.camera.recvfrom(4096)
    assert data == b"talk-audio"  # byte for byte, no wrapper
    assert src == s.media.getsockname()
    assert any(line.endswith("(talk pump armed)") for line in s.statuses), s.statuses


def test_a_relayed_camera_gets_its_talk_audio_in_a_send_indication(session):
    s = session()
    s.first_video(relayed=True)
    # The address the packet arrived from is the TURN server...
    assert s.talk["src"] == s.turn.getsockname()
    # ...so what the pump is handed wraps the audio for the camera itself.
    s.talk["send"](b"talk-audio")
    data, src = s.turn.recvfrom(4096)
    assert src == s.media.getsockname()
    assert _send_indication(data) == (_CAMERA_PEER, b"talk-audio")
    assert any(
        line.endswith("(talk pump armed) via our relay") for line in s.statuses
    ), s.statuses


def test_the_pump_reaches_a_relayed_camera_end_to_end(session):
    s = session()
    s.first_video(relayed=True)
    s.talk["speaker_on"] = True
    s.talk["provider"] = lambda: b"\x00\x10" * 160
    thread = _pump(s.talk)
    try:
        peer, payload = _send_indication(s.turn.recvfrom(4096)[0])
    finally:
        s.talk["stop"] = True
        thread.join(timeout=2.0)
    assert peer == _CAMERA_PEER
    # SRTP, PCMA (the RTP header stays in the clear), from our SSRC.
    assert struct.unpack("!xBHII", payload[:12])[0::3] == (8, _SSRC)


def _is_pli(payload):
    # SRTCP keeps the header in the clear: FMT 1, PT 206 (PSFB).
    return len(payload) >= 8 and payload[0] == 0x81 and payload[1] == 206


def test_a_relayed_camera_gets_its_pli_in_a_send_indication(session):
    # A start-up burst is off by default on a live session; one request at
    # first video is asked for here to have a PLI to follow.
    s = session({"AIDOT_SDES_PLI_GAPS": "0"})
    s.first_video(relayed=True)
    deadline = time.monotonic() + 3.0
    found = None
    while found is None and time.monotonic() < deadline:
        unwrapped = _send_indication(s.turn.recvfrom(4096)[0])
        if unwrapped and unwrapped[1] and _is_pli(unwrapped[1]):
            found = unwrapped
    assert found is not None
    assert found[0] == _CAMERA_PEER


def test_a_direct_camera_gets_its_pli_unwrapped(session):
    s = session({"AIDOT_SDES_PLI_GAPS": "0"})
    s.first_video(relayed=False)
    deadline = time.monotonic() + 3.0
    while time.monotonic() < deadline:
        data, _src = s.camera.recvfrom(4096)
        if _is_pli(data):
            return
    raise AssertionError("no PLI reached the camera")

"""A datagram the SDES bridge cannot parse costs that datagram, not the stream.

The bridge thread reads whatever arrives on the camera-facing media port, and
that port takes a datagram from any sender that can reach it. Only pockets of
the loop are guarded, so a parse that reads past the end of a short packet
ended the thread ("SDES bridge ended by an unexpected error") and with it the
stream. Two such reads were found by sending malformed packets at the real
thread over loopback:

- a TURN Data Indication whose XOR-PEER-ADDRESS attribute claims 8 bytes of
  value and carries fewer;
- a 12-byte datagram whose bytes 4-7 are zero, which was taken for a possible
  SCTP INIT and then asked for its thirteenth byte.

Each is pinned here by the exact packet, and a seeded batch of malformed
packets of every kind the loop tells apart is sent at the thread in each
plain-SCTP state it can be in.
"""

from __future__ import annotations

import itertools
import logging
import random
import socket
import struct
import threading
import time
import types

import pytest

from aidot_cameras.camera.sdes_open import make_sdes_bridge
from tests.test_sdes_dedup import _bridge_kwargs, _srtp_pair, _udp

_MAGIC = b"\x21\x12\xa4\x42"
_ENDED = "SDES bridge ended by an unexpected error"


class _Bridge:
    """A real bridge thread on loopback with stand-ins that do what the open's
    own helpers do, so a packet that gets past a parse is acted on."""

    def __init__(self, sctp_state: str = "CLOSED") -> None:
        _tx, build_rx, key_b64 = _srtp_pair()
        self.media, self.other = _udp(), _udp()
        self.lo_video, self.lo_audio = _udp(), _udp()
        self.camera = _udp()
        self.statuses: list[str] = []
        established = sctp_state not in ("CLOSED", "INIT_SENT")
        sctp = {
            "state": sctp_state,
            "local_tag": 0 if sctp_state == "CLOSED" else 0x11111111,
            "peer_tag": 0x22222222 if established else 0,
            "local_tsn": 5,
            "peer_tsn": 9,
            "stream_seq": 0,
        }
        self.sctp = sctp
        dseq = itertools.count(100)

        def _sctp_pkt(vtag, *chunks):
            return struct.pack("!HHII", 5000, 5000, vtag, 0) + b"".join(chunks)

        def _sctp_chunk(ctype, flags, data):
            raw = struct.pack("!BBH", ctype, flags, 4 + len(data)) + data
            return raw + b"\x00" * ((-len(raw)) % 4)

        def _sctp_parse_init(pkt):
            pos = 12
            while pos + 4 <= len(pkt):
                ctype, _, clen = struct.unpack_from("!BBH", pkt, pos)
                if clen < 4:
                    break
                cdata = pkt[pos + 4 : pos + clen]
                if ctype == 0x01 and len(cdata) >= 16:
                    sctp["peer_tag"] = struct.unpack_from("!I", cdata)[0]
                    sctp["peer_tsn"] = struct.unpack_from("!I", cdata, 12)[0]
                    return sctp["peer_tag"]
                pos += max(4, (clen + 3) & ~3)
            return None

        def _sctp_init_ack_pkt():
            if sctp["local_tag"] == 0:
                sctp["local_tag"] = sctp["local_tsn"] = 7
            cookie = struct.pack("!II", sctp["local_tag"], sctp["peer_tag"])
            body = (
                struct.pack(
                    "!IIHHI", sctp["local_tag"], 131072, 1024, 2048, sctp["local_tsn"]
                )
                + struct.pack("!HH", 7, 4 + len(cookie))
                + cookie
            )
            return _sctp_pkt(sctp["peer_tag"], _sctp_chunk(0x02, 0, body))

        def _sctp_data(ppid, payload):
            tsn = sctp["local_tsn"]
            sctp["local_tsn"] = (tsn + 1) & 0xFFFFFFFF
            seq = sctp["stream_seq"]
            sctp["stream_seq"] = (seq + 1) & 0xFFFF
            body = struct.pack("!IHHI", tsn, 0, seq, ppid) + payload
            return _sctp_chunk(0x00, 0x03, body)

        def _dcep_open_msg():
            return struct.pack("!BBHIHH", 0x03, 0x00, 256, 0, 4, 0) + b"data"

        def _sctp_send_living(sock, addr):
            sock.sendto(
                _sctp_pkt(sctp["peer_tag"], _sctp_data(50, _dcep_open_msg())), addr
            )
            sctp["state"] = "DONE"

        fn = make_sdes_bridge(
            **_bridge_kwargs(
                self=types.SimpleNamespace(
                    device_id="malformed-test", _next_dseq=lambda: next(dseq)
                ),
                _abort_chan=[None],
                _answer_pt_kinds={96: "video", 8: "audio"},
                _answer_video_pt=[96],
                _audio_sock=self.media,
                _video_sock=self.other,
                _avio_responses={},
                _bridge_turn_ips=set(),
                _bridge_uc_info={
                    "ufrag": "abcd",
                    "pwd": "p" * 22,
                    "cands": [],
                    "sent": True,
                    "prflx": [],
                },
                _cam_ice_cands=[],
                _cam_ice_pwd="c" * 22,
                _cam_ice_ufrag="cuf",
                _cmd_chan=[None],
                _dcep_open_msg=_dcep_open_msg,
                _first_audio_pt=[None],
                _first_video_pt=[None],
                _hp_host="127.0.0.9",
                _ice_progress=[0.0],
                _lo_audio_port=self.lo_audio.getsockname()[1],
                _lo_video_port=self.lo_video.getsockname()[1],
                _media_counts=[0, 0],
                _media_path=[None],
                _media_progress=[0.0],
                _our_tx_srtp_key_audio=key_b64,
                _proc_holder=[None],
                _pwd_a="p" * 22,
                _pwd_v="p" * 22,
                _relay_addrs=[],
                _sctp=sctp,
                _sctp_chunk=_sctp_chunk,
                _sctp_cookie_echo=lambda cookie: _sctp_pkt(
                    sctp["peer_tag"], _sctp_chunk(0x0A, 0, cookie)
                ),
                _sctp_data=_sctp_data,
                _sctp_init_ack_pkt=_sctp_init_ack_pkt,
                _sctp_parse_init=_sctp_parse_init,
                _sctp_pkt=_sctp_pkt,
                _sctp_send_living=_sctp_send_living,
                _send_use_candidate=lambda *_a, **_k: None,
                _session_mode_req_msg=lambda: b"\x00" * 36,
                _socket_br=socket,
                _status=self.statuses.append,
                _talk_state=None,
                _teardown_holder=[False],
                _trace=lambda *_a, **_k: None,
                _turn_install_permissions=lambda *_a, **_k: None,
                _turn_refresh_allocation=lambda *_a, **_k: None,
                _turn_send_indication=lambda *_a, **_k: False,
                _ufrag_a="abcd",
                _ufrag_v="abcd",
                _build_srtp_rx=build_rx,
                _is_self_peer_ip=lambda *_a, **_k: False,
                _on_srtp_rx_built=lambda *_a: None,
                _on_srtp_rx_error=lambda *_a: None,
                get_srtp_key_audio=lambda: key_b64,
                get_cam_key_audio=lambda: key_b64,
                get_dc_answer_has_app=lambda: False,
            )
        )
        self.thread = threading.Thread(target=fn, daemon=True)
        self.thread.start()

    def send(self, pkt: bytes) -> None:
        self.camera.sendto(pkt, self.media.getsockname())

    def settled(self, quiet_s: float = 0.3) -> bool:
        """Whether the thread is still running once it has had the time to
        read what was sent (a pass of its loop is at most 0.5 s when idle and
        immediate when a datagram is waiting)."""
        self.thread.join(timeout=quiet_s)
        return self.thread.is_alive()

    def close(self) -> None:
        for s in (self.media, self.other):
            s.close()
        self.thread.join(timeout=5)
        for s in (self.lo_video, self.lo_audio, self.camera):
            s.close()


@pytest.fixture
def bridges():
    made: list[_Bridge] = []

    def make(sctp_state: str = "CLOSED") -> _Bridge:
        made.append(_Bridge(sctp_state))
        return made[-1]

    yield make
    for b in made:
        b.close()


def _ended(caplog) -> list[str]:
    return [r.getMessage() for r in caplog.records if _ENDED in r.getMessage()]


def _data_indication(*attrs: bytes) -> bytes:
    body = b"".join(attrs)
    return struct.pack("!HH", 0x0017, len(body)) + _MAGIC + b"\x00" * 12 + body


@pytest.mark.parametrize("carried", [0, 1, 3, 4, 7])
def test_a_peer_address_shorter_than_it_claims_is_not_read(bridges, caplog, carried):
    # XOR-PEER-ADDRESS (0x0012) saying 8 bytes of value, with fewer there.
    caplog.set_level(logging.ERROR, logger="aidot_cameras")
    b = bridges()
    b.send(_data_indication(struct.pack("!HH", 0x0012, 8) + b"\x00" * carried))
    assert b.settled()
    assert _ended(caplog) == []


def test_a_whole_peer_address_is_still_read(bridges, caplog):
    # The fix must not stop a well-formed indication being unwrapped: the
    # inner packet here is an SCTP-looking one the loop reports by status.
    caplog.set_level(logging.ERROR, logger="aidot_cameras")
    b = bridges()
    inner = b"\x13\x88\x13\x88" + b"\x00" * 8 + b"\x0b\x00\x00\x04"
    peer = struct.pack("!HH", 0x0012, 8) + b"\x00\x01" + b"\x00" * 6
    data = struct.pack("!HH", 0x0013, len(inner)) + inner
    b.send(_data_indication(peer, data))
    assert b.settled()
    assert _ended(caplog) == []
    assert any("Data Indication" in s for s in b.statuses)
    assert any("plain SCTP" in s for s in b.statuses)


@pytest.mark.parametrize("state", ["CLOSED", "INIT_SENT", "DCEP_WAIT", "DONE"])
def test_twelve_bytes_with_a_zero_tag_are_not_asked_for_a_thirteenth(
    bridges, caplog, state
):
    caplog.set_level(logging.ERROR, logger="aidot_cameras")
    b = bridges(state)
    b.send(b"\x80\x60\x00\x01" + b"\x00" * 4 + b"\x11\x22\x33\x44")
    assert b.settled()
    assert _ended(caplog) == []


# --- a seeded batch of every kind of packet the loop tells apart ----------- #


def _malformed(rnd: random.Random) -> bytes:
    def rb(n):
        return bytes(rnd.getrandbits(8) for _ in range(n))

    def stun():
        # Half are Data Indications: the wrapper every relayed packet wears.
        mtype = rnd.choice(
            [0x0017] * 14
            + [0x0001, 0x0101, 0x0111, 0x0017, 0x0016, 0x0008, 0x0108, 0x0118]
            + [0x0004, 0x0104, 0x0114, 0x0003, 0x0103, 0x0113]
        )
        body = b""
        for _ in range(rnd.randint(0, 4)):
            at = rnd.choice(
                [0x0001, 0x0006, 0x0008, 0x0009, 0x0012, 0x0013, 0x0014, 0x0015]
                + [0x0016, 0x0020, 0x0024, 0x0025, 0x8028, 0x802A, 0x000D, 0x0019]
            )
            val = rb(rnd.randint(0, 24))
            claimed = rnd.choice([len(val), len(val), rnd.randint(0, 40), 8, 0xFFFF])
            if at == 0x0013 and rnd.random() < 0.6:
                val = inner()
                claimed = rnd.choice([len(val), len(val), len(val) + 4, 8])
            body += struct.pack("!HH", at, claimed) + val
        ln = rnd.choice([len(body), len(body), 0, 4, rnd.randint(0, 80)])
        return struct.pack("!HH", mtype, ln) + _MAGIC + rb(12) + body

    def sctp():
        out = (
            rnd.choice([b"\x13\x88\x13\x88", rb(4)])
            + rnd.choice([b"\x00" * 4, rb(4)])
            + rb(4)
        )
        for _ in range(rnd.randint(0, 3)):
            ctype = rnd.choice([0, 1, 2, 3, 4, 5, 6, 0x0A, 0x0B, 0x0E])
            data = rb(rnd.randint(0, 40))
            claimed = rnd.choice(
                [len(data) + 4, len(data) + 4, rnd.randint(0, 64), 0, 0xFFFF]
            )
            out += struct.pack("!BBH", ctype, rnd.getrandbits(8), claimed) + data
        return out

    def rtp():
        first = rnd.choice([0x80, 0x90, 0xA0, 0x81, 0xBF])
        pt = rnd.choice([96, 97, 8, 0, 104, 200, 201, 205, 206, 127])
        return bytes([first, pt | rnd.choice([0, 0x80])]) + rb(rnd.randint(0, 60))

    def tutk():
        return bytes([rnd.choice([0xC8, 0xC9, 0xC0, 0xCA])]) + rb(rnd.randint(0, 80))

    def dtls():
        return bytes([rnd.choice([20, 21, 22, 23]), 0xFE, 0xFD]) + rb(
            rnd.randint(0, 40)
        )

    def noise():
        return rb(rnd.randint(0, 40))

    def inner():
        return rnd.choice([stun, sctp, rtp, tutk, dtls, noise])()

    pkt = inner()
    cut = rnd.random()
    if cut < 0.35:
        return pkt[: rnd.randint(0, len(pkt))]
    if cut < 0.45:
        return pkt + rb(rnd.randint(1, 5))
    return pkt


@pytest.mark.parametrize(
    "state",
    ["CLOSED", "INIT_SENT", "COOKIE_ECHOED", "ESTABLISHED", "DCEP_WAIT", "DONE"],
)
def test_no_malformed_packet_ends_the_bridge(bridges, caplog, state):
    caplog.set_level(logging.ERROR, logger="aidot_cameras")
    rnd = random.Random(f"malformed-{state}")
    b = bridges(state)
    for i in range(400):
        pkt = _malformed(rnd)
        b.send(pkt)
        if i % 8 == 7:
            time.sleep(0.002)
            assert b.thread.is_alive(), (
                f"the bridge ended within the 8 packets up to #{i}"
                f" (last: {pkt.hex()}): {_ended(caplog)}"
            )
    assert b.settled()
    assert _ended(caplog) == []

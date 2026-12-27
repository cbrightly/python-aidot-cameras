"""What the SDES talk pump puts on the wire - no camera needed.

The vendor's app keeps one audio track for the whole view and switches it on
and off around a talk; a track that is off still sends silence.  The camera
therefore only ever met talk audio as an unbroken stream.  The pump gives it
one: from a session's first talk packet on, a packet every 20 ms - silence
when there is nothing to say - with sequence numbers and timestamps that never
skip.  A session nobody talks through sends nothing.
"""

import base64
import struct
import threading
import time

import pytest

pylibsrtp = pytest.importorskip("pylibsrtp")

from aidot_cameras.camera.constants import TALK_PCM_FRAME_BYTES
from aidot_cameras.camera.sdes import _run_sdes_talk_pump
from aidot_cameras.g711 import pcm_to_alaw

_TALK_FRAME = TALK_PCM_FRAME_BYTES // 2  # samples
_FRAME = b"\x10\x20" * _TALK_FRAME  # 20 ms of s16le PCM at 8 kHz
_VOICE = pcm_to_alaw(_FRAME)
_SILENCE = pcm_to_alaw(b"\x00" * (2 * _TALK_FRAME))
_SSRC = 0x0000ABCD
_KEY = bytes(range(30))


class _Wire:
    """The socket the pump writes to: decrypts and keeps each packet."""

    def __init__(self):
        policy = pylibsrtp.Policy(
            key=_KEY,
            ssrc_type=pylibsrtp.Policy.SSRC_ANY_INBOUND,
            srtp_profile=pylibsrtp.Policy.SRTP_PROFILE_AES128_CM_SHA1_80,
        )
        self._rx = pylibsrtp.Session(policy=policy)
        self.packets = []

    def sendto(self, data, _addr):
        plain = self._rx.unprotect(data)
        byte1, seq, ts, ssrc = struct.unpack("!xBHII", plain[:12])
        assert (byte1, ssrc) == (8, _SSRC)  # PCMA, no marker bit
        self.packets.append(
            {"seq": seq, "ts": ts, "audio": plain[12:], "at": time.monotonic()}
        )

    def kinds(self):
        return "".join(
            {_VOICE: "v", _SILENCE: "s"}.get(p["audio"], "?") for p in self.packets
        )


class _Script:
    """A provider that plays a list out: bytes, b"" for nothing to say, then None."""

    def __init__(self, frames):
        self._frames = list(frames)
        self.done = threading.Event()

    def __call__(self):
        if not self._frames:
            self.done.set()
            return None
        return self._frames.pop(0)


@pytest.fixture
def pump(monkeypatch):
    monkeypatch.delenv("AIDOT_SDES_TALK_FILL", raising=False)
    wire = _Wire()
    state = {
        "provider": None,
        "src": ("127.0.0.1", 9),
        "sock": wire,
        "ssrc": _SSRC,
        "key": base64.b64encode(_KEY).decode(),
        "want_speaker": False,
        "speaker_on": True,
        "speaker_open": True,
        "spk_eligible_ts": None,
        "stop": False,
    }
    thread = threading.Thread(target=_run_sdes_talk_pump, args=(state,), daemon=True)
    thread.start()

    def talk(frames):
        script = _Script(frames)
        state["provider"] = script
        assert script.done.wait(5.0), "the pump did not play the talk out"
        # The pump clears the provider when the script ends; wait for that, so
        # a talk that follows is not cleared in its place.
        deadline = time.monotonic() + 2.0
        while state["provider"] is not None and time.monotonic() < deadline:
            time.sleep(0.005)
        assert state["provider"] is None

    yield wire, talk
    state["stop"] = True
    thread.join(timeout=2.0)
    assert not thread.is_alive()


def _unbroken(packets):
    first = packets[0]
    return [(p["seq"] - first["seq"], p["ts"] - first["ts"]) for p in packets] == [
        (n, n * _TALK_FRAME) for n in range(len(packets))
    ]


def test_a_session_nobody_talks_through_sends_nothing(pump):
    wire, _talk = pump
    time.sleep(0.4)
    assert wire.packets == []


def test_a_talk_is_sent_frame_after_frame(pump):
    wire, talk = pump
    talk([_FRAME] * 6)
    assert wire.kinds().startswith("vvvvvv")
    assert _unbroken(wire.packets)


def test_nothing_to_say_inside_a_talk_is_sent_as_silence(pump):
    wire, talk = pump
    talk([_FRAME] * 3 + [b""] * 5 + [_FRAME] * 3)
    assert wire.kinds().startswith("vvv" + "sssss" + "vvv")
    assert _unbroken(wire.packets)


def test_silence_keeps_flowing_between_talks_and_after(pump):
    wire, talk = pump
    talk([_FRAME] * 3)
    time.sleep(0.5)
    talk([_FRAME] * 3)
    time.sleep(0.2)
    kinds = wire.kinds()
    first, second = kinds.index("vvv"), kinds.rindex("vvv")
    between = kinds[first + 3 : second]
    # Half a second at 50 packets a second, give or take the scheduler.
    assert between and set(between) == {"s"} and 15 <= len(between) <= 40
    after = kinds[second + 3 :]
    assert after and set(after) == {"s"}
    assert _unbroken(wire.packets)
    # On the clock too: no stretch without a packet once the first has gone.
    gaps = [b["at"] - a["at"] for a, b in zip(wire.packets, wire.packets[1:])]
    assert max(gaps) < 0.15


def test_switched_off_only_a_talks_audio_is_sent(monkeypatch):
    monkeypatch.setenv("AIDOT_SDES_TALK_FILL", "0")
    wire = _Wire()
    state = {
        "provider": None,
        "src": ("127.0.0.1", 9),
        "sock": wire,
        "ssrc": _SSRC,
        "key": base64.b64encode(_KEY).decode(),
        "want_speaker": False,
        "speaker_on": True,
        "speaker_open": True,
        "spk_eligible_ts": None,
        "stop": False,
    }
    thread = threading.Thread(target=_run_sdes_talk_pump, args=(state,), daemon=True)
    thread.start()
    try:
        for _ in range(2):
            script = _Script([_FRAME] * 2 + [b""] * 3 + [_FRAME] * 2)
            state["provider"] = script
            assert script.done.wait(5.0)
            time.sleep(0.3)
        assert wire.kinds() == "vvvv" * 2
        assert _unbroken(wire.packets)
    finally:
        state["stop"] = True
        thread.join(timeout=2.0)
    assert not thread.is_alive()


def test_audio_waits_for_the_speaker_but_the_stream_does_not_stop(monkeypatch):
    monkeypatch.delenv("AIDOT_SDES_TALK_FILL", raising=False)
    wire = _Wire()
    state = {
        "provider": None,
        "src": ("127.0.0.1", 9),
        "sock": wire,
        "ssrc": _SSRC,
        "key": base64.b64encode(_KEY).decode(),
        "want_speaker": False,
        "speaker_on": True,
        "speaker_open": True,
        "spk_eligible_ts": None,
        "stop": False,
    }
    thread = threading.Thread(target=_run_sdes_talk_pump, args=(state,), daemon=True)
    thread.start()
    try:
        first = _Script([_FRAME] * 3)
        state["provider"] = first
        assert first.done.wait(5.0)
        time.sleep(0.1)
        # A second talk whose SPEAKERSTART is not answered yet: its audio is
        # held, silence goes on.
        state["speaker_open"] = False
        second = _Script([_FRAME] * 3)
        state["provider"] = second
        time.sleep(0.3)
        assert not second.done.is_set()
        held = wire.kinds()
        assert held.count("v") == 3 and held.endswith("sssss")
        state["speaker_open"] = True
        assert second.done.wait(5.0)
        time.sleep(0.1)
        assert wire.kinds().count("v") == 6
        assert _unbroken(wire.packets)
    finally:
        state["stop"] = True
        thread.join(timeout=2.0)
    assert not thread.is_alive()

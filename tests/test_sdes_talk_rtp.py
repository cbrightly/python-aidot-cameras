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

from aidot_cameras.camera.constants import (
    IOTYPE_USER_IPCAM_SPEAKERSTOP,
    TALK_PCM_FRAME_BYTES,
)
from aidot_cameras.camera.sdes import _run_sdes_talk_pump
from aidot_cameras.camera.sdes_open import (
    _send_talk_speaker_command,
    _talk_speaker_command_due,
)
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


# --- a camera whose player wants a reserve (the A001064) --------------------- #

_LEAD = 13  # packets: 250 ms, rounded up


class _Talk:
    """A pump behind the real end-of-talk and the bridge's own decision when to
    close the speaker."""

    def __init__(self, lead_ms, address=("127.0.0.1", 9)):
        self.wire = _Wire()
        self.state = {
            "provider": None,
            "src": address,
            "sock": self.wire,
            "ssrc": _SSRC,
            "key": base64.b64encode(_KEY).decode(),
            "want_speaker": False,
            "speaker_on": False,
            "speaker_open": False,
            "spk_eligible_ts": None,
            "stop": False,
            "lead_ms": lead_ms,
        }
        self.stopped_at = None
        self._thread = threading.Thread(
            target=_run_sdes_talk_pump, args=(self.state,), daemon=True
        )
        self._thread.start()

    def opened(self, provider):
        self.state.update(provider=provider, want_speaker=True, speaker_on=True)
        self.state["speaker_open"] = True

    def bridge_until_closed(self):
        def send(cmd, _payload):
            self.stopped_at = time.monotonic()

        deadline = time.monotonic() + 3.0
        while self.state["speaker_on"]:
            assert time.monotonic() < deadline
            cmd = _talk_speaker_command_due(self.state, [send], time.time)
            if cmd is not None:
                assert cmd == IOTYPE_USER_IPCAM_SPEAKERSTOP
                _send_talk_speaker_command(self.state, send, cmd, lambda _s: None)
            time.sleep(0.002)

    def close(self):
        self.state["stop"] = True
        self._thread.join(timeout=2.0)
        assert not self._thread.is_alive()


@pytest.fixture
def make_talk():
    made = []

    def make(*a, **kw):
        made.append(_Talk(*a, **kw))
        return made[-1]

    yield make
    for t in made:
        t.close()


def test_silence_goes_ahead_of_the_first_word_all_at_once(make_talk):
    t = make_talk(250)
    clip = _Script([_FRAME] * 10)
    t.opened(clip)
    assert clip.done.wait(5.0)
    time.sleep(0.05)
    packets = t.wire.packets
    assert t.wire.kinds().startswith("s" * _LEAD + "v" * 10)
    assert _unbroken(packets)
    at = [p["at"] - packets[0]["at"] for p in packets]
    # The reserve and the first word together; then a word every 20 ms.
    assert at[_LEAD] < 0.06
    assert 0.15 < at[_LEAD + 9] - at[_LEAD] < 0.26


def test_the_same_silence_is_sent_before_the_speaker_is_closed(make_talk):
    t = make_talk(250)
    clip = _Script([_FRAME] * 5)
    t.opened(clip)
    assert clip.done.wait(5.0)
    t.bridge_until_closed()
    sent = [p for p in t.wire.packets if p["at"] <= t.stopped_at]
    last_word = max(i for i, p in enumerate(sent) if p["audio"] == _VOICE)
    tail = sent[last_word + 1 :]
    assert {p["audio"] for p in tail} == {_SILENCE}
    assert 10 <= len(tail) <= 16
    assert 0.22 < t.stopped_at - sent[last_word]["at"] < 0.4


def test_each_talk_gets_its_reserve(make_talk):
    t = make_talk(250)
    for _ in range(2):
        clip = _Script([_FRAME] * 3)
        t.opened(clip)
        assert clip.done.wait(5.0)
        t.bridge_until_closed()
        time.sleep(0.05)
    kinds = t.wire.kinds()
    assert kinds.count("s" * _LEAD + "vvv") == 2
    assert _unbroken(t.wire.packets)


def test_the_reserve_waits_for_an_address_to_send_to(make_talk):
    t = make_talk(250, address=None)
    clip = _Script([_FRAME] * 3)
    t.opened(clip)
    time.sleep(0.15)
    assert t.wire.packets == [] and not clip.done.is_set()
    t.state["src"] = ("127.0.0.1", 9)
    assert clip.done.wait(5.0)
    assert t.wire.kinds().startswith("s" * _LEAD + "vvv")


def test_a_late_word_is_made_up_for_where_there_is_a_reserve(make_talk):
    """Otherwise each one would take its lateness off the reserve for good."""

    class _Slow(_Script):
        def __call__(self):
            if len(self._frames) == 15:
                time.sleep(0.1)
            return super().__call__()

    spans = []
    for lead in (250, 0):
        t = make_talk(lead)
        clip = _Slow([_FRAME] * 20)
        t.opened(clip)
        assert clip.done.wait(5.0)
        words = [p["at"] for p in t.wire.packets if p["audio"] == _VOICE]
        spans.append(words[-1] - words[0])
    assert 0.36 < spans[0] < 0.44  # 19 x 20 ms: back on time
    assert spans[1] > 0.45  # the hold-up stays in it


def test_the_other_cameras_get_neither(make_talk):
    t = make_talk(0)
    clip = _Script([_FRAME] * 5)
    t.opened(clip)
    assert clip.done.wait(5.0)
    ended = time.monotonic()
    t.bridge_until_closed()
    assert t.wire.kinds().startswith("vvvvv")
    assert t.stopped_at - ended < 0.1


def test_the_speaker_is_not_held_open_by_a_clock_that_was_set_back():
    state = {"want_speaker": False, "speaker_on": True, "speaker_stop_ts": 5000.0}
    assert _talk_speaker_command_due(state, [print], lambda: 4999.9) is None
    for now in (5000.0, 5000.1, 4000.0):
        assert (
            _talk_speaker_command_due(state, [print], lambda: now)
            == IOTYPE_USER_IPCAM_SPEAKERSTOP
        )

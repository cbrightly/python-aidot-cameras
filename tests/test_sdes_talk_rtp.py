"""What the SDES talk pump puts on the wire - no camera needed.

While the camera's speaker is open it wants an unbroken stream, as from the
vendor's app with its microphone on: a packet every 20 ms, silence when there
is nothing to say. That goes on until half a second after SPEAKERSTOP, and
between talks nothing is sent. Sequence numbers and timestamps never skip. A
session nobody talks through sends nothing.
"""

import base64
import struct
import threading
import time

import pytest

pylibsrtp = pytest.importorskip("pylibsrtp")

from aidot_cameras import settings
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


def _unbroken(packets):
    first = packets[0]
    return [(p["seq"] - first["seq"], p["ts"] - first["ts"]) for p in packets] == [
        (n, n * _TALK_FRAME) for n in range(len(packets))
    ]


class _Talk:
    """A pump behind the real end-of-talk and the bridge's own decision when to
    close the speaker."""

    def __init__(self, lead_ms=0, address=("127.0.0.1", 9)):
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

    def play(self, frames):
        clip = _Script(frames)
        self.opened(clip)
        assert clip.done.wait(5.0), "the pump did not play the talk out"
        self.bridge_until_closed()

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


def test_a_session_nobody_talks_through_sends_nothing(make_talk):
    t = make_talk()
    time.sleep(0.4)
    assert t.wire.packets == []


def test_a_talk_is_sent_frame_after_frame(make_talk):
    t = make_talk()
    t.play([_FRAME] * 6)
    assert t.wire.kinds().startswith("vvvvvv")
    assert _unbroken(t.wire.packets)


def test_nothing_to_say_inside_a_talk_is_sent_as_silence(make_talk):
    t = make_talk()
    t.play([_FRAME] * 3 + [b""] * 5 + [_FRAME] * 3)
    assert t.wire.kinds().startswith("vvv" + "sssss" + "vvv")
    assert _unbroken(t.wire.packets)


def test_silence_goes_on_for_half_a_second_after_the_talk_and_then_nothing(make_talk):
    t = make_talk()
    for talks in (1, 2):
        t.play([_FRAME] * 3)
        time.sleep(1.0)
        packets = list(t.wire.packets)
        kinds = t.wire.kinds()
        after = kinds[kinds.rindex("vvv") + 3 :]
        # Half a second at 50 packets a second, give or take the scheduler.
        assert set(after) == {"s"} and 15 <= len(after) <= 28
        assert 0.4 < packets[-1]["at"] - t.stopped_at < 0.6
        # On the clock too: no hole from the first word to the last silence.
        at = [p["at"] for p in packets[kinds.rindex("vvv") :]]
        assert max(b - a for a, b in zip(at, at[1:])) < 0.15
        time.sleep(0.2)
        assert len(t.wire.packets) == len(packets)
        assert kinds.count("v") == 3 * talks
    # Over the pause between the two talks the numbers run on.
    assert _unbroken(t.wire.packets)


def test_a_speaker_that_stays_open_is_kept_fed(make_talk):
    """Between the last word and the close, however long the bridge takes."""
    t = make_talk()
    clip = _Script([_FRAME] * 3)
    t.opened(clip)
    assert clip.done.wait(5.0)
    time.sleep(0.8)
    kinds = t.wire.kinds()
    assert set(kinds[3:]) == {"s"} and 30 <= len(kinds[3:]) <= 45


def test_audio_waits_for_the_cameras_answer(make_talk):
    t = make_talk()
    t.play([_FRAME] * 3)
    # A second talk whose SPEAKERSTART is out and not answered yet: its audio
    # is held, and once the first one's silence is over nothing is sent.
    second = _Script([_FRAME] * 3)
    t.state.update(provider=second, want_speaker=True, speaker_on=True)
    time.sleep(0.8)
    assert not second.done.is_set()
    held = len(t.wire.packets)
    time.sleep(0.2)
    assert len(t.wire.packets) == held and t.wire.kinds().count("v") == 3
    t.state["speaker_open"] = True
    assert second.done.wait(5.0)
    assert t.wire.kinds()[held:].startswith("vvv")
    assert _unbroken(t.wire.packets)


def test_the_retired_switch_changes_nothing(make_talk, monkeypatch):
    monkeypatch.setenv("AIDOT_SDES_TALK_FILL", "0")
    t = make_talk()
    t.play([_FRAME] * 2 + [b""] * 3 + [_FRAME] * 2)
    assert t.wire.kinds().startswith("vvsssvv" + "s")


# --- a camera whose player wants a reserve (the A001064) --------------------- #

_LEAD = 13  # packets: 250 ms, rounded up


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


# --- each packet twice (AIDOT_SDES_TALK_TWICE), on by default ------------------ #


class _LossyWire(_Wire):
    """Loses the first copy of the packets named, and refuses a packet it has
    had, as the camera's SRTP does."""

    def __init__(self, lose=()):
        super().__init__()
        self.lose = set(lose)
        self.raw = []  # (when, bytes), what was lost included

    def sendto(self, data, addr):
        first = data not in [d for _, d in self.raw]
        self.raw.append((time.monotonic(), data))
        if first and len({d for _, d in self.raw}) - 1 in self.lose:
            return
        try:
            super().sendto(data, addr)
        except pylibsrtp.Error:
            pass


def _said_twice(make_talk, frames, *, twice=True, lose=()):
    t = make_talk()
    t.state["twice"] = twice
    t.wire = t.state["sock"] = _LossyWire(lose)
    t.play(frames)
    time.sleep(0.7)  # the silence after it, and then nothing
    return t


def test_each_packet_goes_out_once_more_two_packets_later(make_talk):
    t = _said_twice(make_talk, [_FRAME] * 6)
    sent = [data for _, data in t.wire.raw]
    # The same protected bytes, so that the camera drops the second.
    originals = list(dict.fromkeys(sent))
    for n, data in enumerate(originals[:-2]):
        first, second = (i for i, d in enumerate(sent) if d == data)
        assert sent.index(originals[n + 2]) == second - 1
        assert t.wire.raw[second][0] - t.wire.raw[first][0] > 0.02
    # Nobody hears a difference.
    assert t.wire.kinds().startswith("v" * 6 + "s")
    assert _unbroken(t.wire.packets)


def test_two_packets_lost_in_a_row_are_made_up_for(make_talk):
    t = _said_twice(make_talk, [_FRAME] * 6, lose={2, 3})
    got = sorted(t.wire.packets, key=lambda p: p["seq"])
    assert _unbroken(got)
    assert sum(p["audio"] == _VOICE for p in got) == 6


def test_sends_that_fail_do_not_hold_up_the_copies_after_them(make_talk):
    t = make_talk()
    t.state["twice"] = True

    class _Down(_LossyWire):
        asked = 0

        def sendto(self, data, addr):
            self.asked += 1
            if 3 <= self.asked <= 8:
                raise OSError("network is unreachable")
            super().sendto(data, addr)

    t.wire = t.state["sock"] = _Down()
    t.play([_FRAME] * 14)
    time.sleep(0.7)
    sent = [data for _, data in t.wire.raw]
    originals = list(dict.fromkeys(sent))
    for n in range(len(originals) - 6, len(originals) - 2):
        first, second = (i for i, d in enumerate(sent) if d == originals[n])
        assert second == sent.index(originals[n + 2]) + 1


def test_the_next_talk_does_not_begin_with_the_last_one(make_talk):
    t = _said_twice(make_talk, [_FRAME] * 3)
    before = {data for _, data in t.wire.raw}
    count = len(t.wire.raw)
    t.play([_FRAME] * 3)
    assert not before & {data for _, data in t.wire.raw[count:]}


def test_it_is_on_unless_switched_off(make_talk):
    assert settings.read("AIDOT_SDES_TALK_TWICE", {}) is True
    assert not settings.read("AIDOT_SDES_TALK_TWICE", {"AIDOT_SDES_TALK_TWICE": "0"})
    t = _said_twice(make_talk, [_FRAME] * 6, twice=False)
    sent = [data for _, data in t.wire.raw]
    assert len(sent) == len(set(sent))

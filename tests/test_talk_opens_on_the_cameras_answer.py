"""A talk is on when the camera says that its speaker is open, and not before.

SPEAKERSTART (848) is answered by 851, and byte 1 of it is the result in the
firmware of all three models: 0xc8 opened, 0x64 another session has the
speaker, 0x00 its player did not start. The camera drops talk audio until it
has answered 0xc8, so anything else, or nothing, was a talk nobody heard and
"announcement played" for the caller.

The camera here is played by the test. On SDES the bridge's own two functions
decide and send the commands, on a thread of their own.
"""

import asyncio
import logging
import struct
import threading
import time
from unittest.mock import MagicMock

import pytest

from aidot_cameras.camera import protocol, sdes, sdes_open, webrtc
from aidot_cameras.camera.protocol import (
    SPEAKER_IN_USE,
    SPEAKER_NO_ANSWER,
    SPEAKER_NOT_STARTED,
    SPEAKER_OPENED,
    speaker_verdict,
)

_START, _STOP, _ANSWER = 848, 849, 851
_HDR = "<IIqII4x"
OPEN, IN_USE, FAILED, SILENT = b"\x00\xc8", b"\x00\x64", b"\x00\x00", None


@pytest.mark.parametrize(
    "payload, held, verdict",
    [
        (OPEN, False, SPEAKER_OPENED),
        (OPEN, True, SPEAKER_OPENED),
        (b"\x01\xc8\x00\x00", False, SPEAKER_OPENED),  # byte 0 is an echo
        (IN_USE, False, SPEAKER_IN_USE),
        (IN_USE, True, SPEAKER_OPENED),
        (FAILED, False, SPEAKER_NOT_STARTED),
        (FAILED, True, SPEAKER_NOT_STARTED),
        (b"\x00\xff", False, SPEAKER_NOT_STARTED),
        (b"\xc8", False, SPEAKER_NOT_STARTED),
        (b"", False, SPEAKER_NOT_STARTED),
        (None, False, SPEAKER_NO_ANSWER),
        (None, True, SPEAKER_NO_ANSWER),
    ],
)
def test_the_verdict(payload, held, verdict):
    assert speaker_verdict(payload, held) == verdict


class _Camera:
    """Answers each SPEAKERSTART with the next of ``answers``."""

    def __init__(self, answers):
        self.answers = list(answers)
        self.commands = []
        self.session = None

    def on_command(self, cmd):
        self.commands.append(cmd)
        if cmd == _START and self.answers:
            payload = self.answers.pop(0)
            if payload is not None:
                self.answer(payload)

    def answer(self, payload):
        self.session.dispatch_avio_frame(
            struct.pack(_HDR, 1, _ANSWER, 0, len(payload), 0) + payload
        )


class _Dtls:
    def __init__(self, monkeypatch, answers, timeout=0.3):
        monkeypatch.setattr(webrtc, "SPEAKER_ACK_TIMEOUT_S", timeout)
        monkeypatch.setattr(protocol, "SPEAKER_SEND_TIMEOUT_S", 0.3)
        self.camera = _Camera(answers)
        self.up = True
        self.tracks = []
        sender = MagicMock()
        sender.replaceTrack = self.tracks.append
        self.session = self.camera.session = webrtc.WebRTCSession(
            pc=MagicMock(),
            outgoing_q=MagicMock(),
            mqtt_fut=None,
            recorder=None,
            track_tasks=[],
            dc=self,
            audio_sender=sender,
            talk_track="TRACK",
            talk_holder={"provider": None},
            device_id="talk-test",
        )

    def send(self, frame):
        if not self.up:
            raise ConnectionError("not open")
        self.camera.on_command(struct.unpack(_HDR, frame[:28])[1])

    def provider(self):
        return self.session._talk_holder["provider"]

    def sending(self):
        """Whether the caller's audio goes out."""
        return bool(self.tracks) and self.tracks[-1] == "TRACK"

    async def settled(self):
        pass

    def close(self):
        pass


class _Sdes:
    def __init__(self, monkeypatch, answers, timeout=0.3):
        monkeypatch.setattr(sdes_open, "SDES_SPEAKERSTART_DELAY", 0.02)
        monkeypatch.setattr(sdes, "SDES_SPEAKER_ACK_TIMEOUT_S", timeout)
        monkeypatch.setattr(sdes, "_run_sdes_talk_pump", lambda _state: None)
        self.camera = _Camera(answers)
        self.up = True
        self.state = {
            "provider": None,
            "want_speaker": False,
            "speaker_on": False,
            "speaker_open": False,
            "spk_eligible_ts": None,
            "stop": False,
        }
        self.proc = MagicMock()
        self.proc.poll.return_value = None
        self.session = self.camera.session = sdes.SdesSession(
            proc=self.proc,
            sdp_path="/tmp/aidot_test_does_not_exist.sdp",
            outgoing_q=MagicMock(),
            mqtt_fut=None,
            cmd_chan=[None],
            talk_state=self.state,
            device_id="talk-test",
        )
        self._stop = threading.Event()
        self._bridge = threading.Thread(target=self._run, daemon=True)
        self._bridge.start()

    def _run(self):
        def send(cmd, _payload):
            # Marked as sent before the camera can answer, as on the wire.
            if not self.up:
                return False
            sent.append(cmd)
            return True

        while not self._stop.wait(0.002):
            sent = []
            cmd = sdes_open._talk_speaker_command_due(self.state, [send], time.time)
            if cmd is not None:
                sdes_open._send_talk_speaker_command(
                    self.state, send, cmd, lambda _s: None
                )
            for cmd in sent:
                self.camera.on_command(cmd)

    def provider(self):
        return self.state["provider"]

    def sending(self):
        return bool(self.state["provider"]) and bool(self.state.get("speaker_open"))

    async def settled(self):
        """The bridge has done what the state asks for."""
        for _ in range(200):
            if bool(self.state["want_speaker"]) == bool(self.state["speaker_on"]):
                return
            await asyncio.sleep(0.005)
        raise AssertionError(self.state)

    def close(self):
        self._stop.set()
        self._bridge.join(2)


@pytest.fixture(params=[_Dtls, _Sdes], ids=["dtls", "sdes"])
def talk(request, monkeypatch):
    made = []

    def make(*answers, **kw):
        made.append(request.param(monkeypatch, answers, **kw))
        return made[-1]

    yield make
    for t in made:
        t.close()


def _provider():
    return b""


async def _until(condition):
    for _ in range(400):
        if condition():
            return
        await asyncio.sleep(0.005)
    raise AssertionError("never came")


# --- each answer ------------------------------------------------------------ #


async def test_an_opened_speaker_starts_the_talk(talk):
    t = talk(OPEN)
    assert await t.session.async_start_talk(_provider) is True
    assert t.camera.commands == [_START]
    assert t.sending() and t.provider() is _provider


async def test_a_speaker_in_use_is_asked_for_once_more_and_then_refused(talk):
    t = talk(IN_USE, IN_USE, OPEN)
    assert await t.session.async_start_talk(_provider) is False
    await t.settled()
    # The last STOP ends our asking; the camera ignores it from the other one.
    assert t.camera.commands == [_START, _STOP, _START, _STOP]
    assert not t.sending() and t.provider() is None


async def test_a_speaker_that_was_our_own_after_all_opens_on_the_second_asking(talk):
    t = talk(IN_USE, OPEN)
    assert await t.session.async_start_talk(_provider) is True
    assert t.camera.commands == [_START, _STOP, _START]
    assert t.sending() and t.provider() is _provider


@pytest.mark.parametrize("answer", [FAILED, b"", b"\x00\xff"])
async def test_a_speaker_that_did_not_start_is_not_a_talk(talk, answer):
    t = talk(answer, OPEN)
    assert await t.session.async_start_talk(_provider) is False
    await t.settled()
    assert t.camera.commands == [_START, _STOP]
    assert not t.sending() and t.provider() is None


async def test_no_answer_is_not_a_talk_and_the_speaker_is_let_go(talk):
    t = talk(SILENT)
    assert await t.session.async_start_talk(_provider) is False
    await t.settled()
    # Should it have opened after all, it is closed again.
    assert t.camera.commands == [_START, _STOP]
    assert not t.sending() and t.provider() is None


async def test_a_command_that_cannot_go_out_is_not_a_talk(talk, caplog):
    t = talk(OPEN)
    t.up = False
    assert await t.session.async_start_talk(_provider) is False
    assert t.camera.commands == []
    assert not t.sending() and t.provider() is None
    assert "camera talk-test: talk not started" in caplog.text


async def test_a_channel_that_is_still_coming_up_is_waited_for(talk):
    t = talk(OPEN)
    t.up = False
    task = asyncio.create_task(t.session.async_start_talk(_provider))
    await asyncio.sleep(0.1)
    t.up = True
    assert await task is True
    assert t.camera.commands == [_START]


async def test_an_answer_that_takes_long_is_waited_for(talk):
    # An A001513 first waits for a sound file it is playing to end.
    t = talk(SILENT, timeout=2.0)
    task = asyncio.create_task(t.session.async_start_talk(_provider))
    await _until(lambda: t.camera.commands == [_START])
    await asyncio.sleep(0.4)
    assert not task.done() and not t.sending()
    t.camera.answer(OPEN)
    assert await task is True
    assert t.sending()


def test_the_wait_is_longer_than_a_sound_file_takes_to_stop():
    assert protocol.SPEAKER_ACK_TIMEOUT_S >= 4.0


@pytest.mark.parametrize(
    "answers, said, why",
    [
        ([OPEN], "00c8", None),
        ([IN_USE, OPEN], "0064, then 00c8", None),
        ([IN_USE, IN_USE], "0064, then 0064", SPEAKER_IN_USE),
        ([FAILED], "0000", SPEAKER_NOT_STARTED),
        ([SILENT], "nothing", SPEAKER_NO_ANSWER),
    ],
)
async def test_the_answer_is_logged_once_a_talk(talk, caplog, answers, said, why):
    t = talk(*answers)
    with caplog.at_level(logging.INFO, logger="aidot_cameras.camera"):
        await t.session.async_start_talk(_provider)
    lines = [r for r in caplog.records if "SPEAKERSTART answered" in r.getMessage()]
    assert [(r.levelno, r.getMessage()) for r in lines] == [
        (logging.INFO, f"camera talk-test: talk: SPEAKERSTART answered {said}")
    ]
    refused = [r.getMessage() for r in caplog.records if r.levelno == logging.WARNING]
    assert refused == ([f"camera talk-test: talk not started: {why}"] if why else [])


# --- a talk that is already on ---------------------------------------------- #


async def test_a_second_start_goes_on_with_the_speaker_this_session_has(talk):
    # An A000088 answers 0x64 to its own viewer's second START.
    t = talk(OPEN, IN_USE)
    assert await t.session.async_start_talk(_provider) is True

    def second():
        return b""

    assert await t.session.async_start_talk(second) is True
    assert _STOP not in t.camera.commands
    assert t.sending() and t.provider() is second


async def test_after_a_stop_the_speaker_is_not_this_sessions_any_more(talk):
    t = talk(OPEN, IN_USE, IN_USE)
    assert await t.session.async_start_talk(_provider) is True
    await t.session.async_stop_talk()
    assert await t.session.async_start_talk(_provider) is False
    await t.settled()
    assert t.camera.commands == [_START, _STOP, _START, _STOP, _START, _STOP]


async def test_a_talk_right_after_a_stop_opens_the_speaker_again(talk):
    t = talk(OPEN, OPEN)
    for _ in range(2):
        assert await t.session.async_start_talk(_provider) is True
        assert t.sending()
        await t.session.async_stop_talk()
    await t.settled()
    assert t.camera.commands == [_START, _STOP] * 2


# --- stopped or cancelled while it opens ------------------------------------- #


async def _opening(t):
    task = asyncio.create_task(t.session.async_start_talk(_provider))
    await _until(lambda: _START in t.camera.commands)
    await asyncio.sleep(0.02)
    return task


async def test_a_stop_ends_a_start_that_still_waits(talk):
    t = talk(SILENT, timeout=5.0)
    task = await _opening(t)
    begun = time.monotonic()
    assert await t.session.async_stop_talk() is True
    assert await task is False
    assert time.monotonic() - begun < 1.0
    await t.settled()
    assert t.camera.commands == [_START, _STOP]
    t.camera.answer(OPEN)  # too late
    await asyncio.sleep(0.05)
    assert not t.sending() and t.provider() is None


async def test_an_answer_and_a_stop_at_once_is_a_stopped_talk(talk):
    t = talk(SILENT, timeout=5.0)
    task = await _opening(t)
    t.camera.answer(OPEN)
    await t.session.async_stop_talk()
    assert await task is False
    await t.settled()
    assert t.camera.commands == [_START, _STOP]
    assert not t.sending() and t.provider() is None


async def test_a_cancelled_start_lets_the_speaker_go(talk):
    t = talk(SILENT, timeout=5.0)
    task = await _opening(t)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    await t.settled()
    assert t.camera.commands == [_START, _STOP]
    assert not t.sending() and t.provider() is None
    # And the next talk is none the worse for it.
    t.camera.answers = [OPEN]
    assert await t.session.async_start_talk(_provider) is True


async def test_a_second_start_waits_for_the_first_ones_answer(talk):
    t = talk(SILENT, OPEN, timeout=5.0)
    first = await _opening(t)

    def second():
        return b""

    then = asyncio.create_task(t.session.async_start_talk(second))
    await asyncio.sleep(0.1)
    assert t.camera.commands == [_START]
    t.camera.answer(OPEN)
    assert await first is True
    assert await then is True
    assert t.provider() is second and _STOP not in t.camera.commands


async def test_a_stop_ends_the_starts_that_wait_their_turn(talk):
    t = talk(SILENT, OPEN, timeout=5.0)
    first = await _opening(t)
    then = asyncio.create_task(t.session.async_start_talk(_provider))
    await asyncio.sleep(0.02)
    await t.session.async_stop_talk()
    assert await asyncio.gather(first, then) == [False, False]
    await t.settled()
    assert t.camera.commands == [_START, _STOP]


async def test_closing_the_session_ends_a_start_that_still_waits(talk):
    t = talk(SILENT, timeout=5.0)
    task = await _opening(t)
    stopping = asyncio.create_task(t.session.stop())
    assert await asyncio.wait_for(task, 1.0) is False
    await _until(lambda: _STOP in t.camera.commands)
    stopping.cancel()
    await asyncio.gather(stopping, return_exceptions=True)


# --- SDES only --------------------------------------------------------------- #


@pytest.fixture
def sdes_talk(monkeypatch):
    made = []

    def make(*answers, **kw):
        made.append(_Sdes(monkeypatch, answers, **kw))
        return made[-1]

    yield make
    for t in made:
        t.close()


async def test_an_unanswered_start_is_sent_again_every_second(sdes_talk):
    t = sdes_talk(SILENT, timeout=2.5)
    task = await _opening(t)
    asked = []
    for _ in range(2):
        begun = time.monotonic()
        await _until(lambda: t.state.pop("resend", False))  # the bridge's part
        asked.append(time.monotonic() - begun)
    assert all(0.8 < s < 1.3 for s in asked), asked
    t.camera.answer(OPEN)
    assert await task is True
    assert t.camera.commands == [_START]


async def test_an_answer_from_before_the_command_is_not_taken_for_its_answer(sdes_talk):
    # Left over from a talk that was cancelled while the camera was busy.
    t = sdes_talk(FAILED)
    t.up = False
    task = asyncio.create_task(t.session.async_start_talk(_provider))
    await _until(lambda: t.state["want_speaker"])
    t.camera.answer(OPEN)
    t.up = True
    assert await task is False


async def test_a_start_ends_with_the_session_under_it(sdes_talk):
    t = sdes_talk(SILENT, timeout=5.0)
    task = await _opening(t)
    t.proc.poll.return_value = 0
    assert await asyncio.wait_for(task, 1.0) is False
    assert t.state["want_speaker"] is False


def test_a_clip_that_ends_leaves_the_talk_after_it_alone():
    def old():
        return None

    def new():
        return b""

    state = {"provider": new, "want_speaker": True, "spk_eligible_ts": 1.0}
    sdes._end_talk(state, old)
    assert state == {"provider": new, "want_speaker": True, "spk_eligible_ts": 1.0}
    sdes._end_talk(state, new)
    assert state == {"provider": None, "want_speaker": False, "spk_eligible_ts": None}

"""When the SDES bridge opens and closes the camera's speaker - no camera needed.

Talk on an SDES camera has two halves. The pump sends the audio
(``_run_sdes_talk_pump``, tested in ``test_sdes_talk_rtp``); the bridge thread
sends the two commands around it, SPEAKERSTART (848) and SPEAKERSTOP (849),
because they are SCTP DATA and only that thread may advance the association's
TSN. The session and the pump only flip ``want_speaker``.

The decision (``_talk_speaker_command_due``) and the send
(``_send_talk_speaker_command``) are tested on their own, with the clock and
the command channel handed in; the last tests drive the real bridge thread
over loopback UDP with a command channel that records what it is handed.
"""

from __future__ import annotations

import ast
import logging
import socket
import threading
import time
import types

import pytest

from aidot_cameras.camera import sdes_open
from aidot_cameras.camera.constants import (
    IOTYPE_USER_IPCAM_SPEAKERSTART,
    IOTYPE_USER_IPCAM_SPEAKERSTOP,
    SDES_SPEAKERSTART_DELAY,
)
from aidot_cameras.camera.sdes_open import (
    _send_talk_speaker_command,
    _talk_speaker_command_due,
    make_sdes_bridge,
)

from tests.ast_guards import calls_to, package_modules, sdes_bridge
from tests.test_sdes_dedup import _bridge_kwargs, _udp

_START, _STOP = 848, 849
_CHANNEL_0 = b"\x00" * 8
_STARTED = "SDES talk: sent SPEAKERSTART(848) (bridge thread)"
_STOPPED = "SDES talk: sent SPEAKERSTOP(849) (bridge thread)"


def _talk_state(**over):
    """The speaker's part of the talk state a talk-capable open builds."""
    state = {"want_speaker": False, "speaker_on": False, "spk_eligible_ts": None}
    state.update(over)
    return state


class _Clock:
    """The time handed to the decision; counts how often it was asked."""

    def __init__(self, now=1000.0):
        self.now = now
        self.reads = 0

    def __call__(self):
        self.reads += 1
        return self.now


def _up(*_a):
    raise AssertionError("the decision does not send")


# --- which command is owed, and when ---------------------------------------- #


def test_the_commands_are_848_and_849():
    assert (IOTYPE_USER_IPCAM_SPEAKERSTART, IOTYPE_USER_IPCAM_SPEAKERSTOP) == (
        _START,
        _STOP,
    )


def test_an_open_that_cannot_talk_owes_nothing():
    clock = _Clock()
    assert _talk_speaker_command_due(None, [_up], clock) is None
    # None for the channel list too: an open without talk never reads it.
    assert _talk_speaker_command_due(None, None, clock) is None
    assert clock.reads == 0


def test_nothing_is_owed_and_no_delay_runs_before_the_command_channel_is_up():
    state, clock = _talk_state(want_speaker=True), _Clock()
    assert _talk_speaker_command_due(state, [None], clock) is None
    assert state["spk_eligible_ts"] is None
    assert clock.reads == 0


def test_a_start_waits_the_delay_from_the_first_pass_that_wanted_it():
    state, clock = _talk_state(want_speaker=True), _Clock(1000.0)
    assert _talk_speaker_command_due(state, [_up], clock) is None
    assert state["spk_eligible_ts"] == 1000.0

    clock.now = 1000.0 + SDES_SPEAKERSTART_DELAY - 0.01
    assert _talk_speaker_command_due(state, [_up], clock) is None
    assert state["spk_eligible_ts"] == 1000.0  # the wait is not restarted

    clock.now = 1000.0 + SDES_SPEAKERSTART_DELAY + 0.01
    assert _talk_speaker_command_due(state, [_up], clock) == _START
    # Deciding changes nothing but the eligibility time.
    assert state == _talk_state(want_speaker=True, spk_eligible_ts=1000.0)


def test_a_start_is_due_at_the_delay_exactly():
    state = _talk_state(want_speaker=True, spk_eligible_ts=0.0)
    early = _Clock(SDES_SPEAKERSTART_DELAY / 2)
    assert _talk_speaker_command_due(state, [_up], early) is None
    on_time = _Clock(SDES_SPEAKERSTART_DELAY)
    assert _talk_speaker_command_due(state, [_up], on_time) == _START


def test_a_start_stays_due_until_the_speaker_is_marked_open():
    # A send that failed leaves speaker_on unset: the next pass asks again,
    # without waiting again.
    state = _talk_state(want_speaker=True, spk_eligible_ts=1000.0)
    clock = _Clock(1001.0)
    assert [_talk_speaker_command_due(state, [_up], clock) for _ in range(3)] == [
        _START
    ] * 3
    state["speaker_on"] = True
    assert _talk_speaker_command_due(state, [_up], clock) is None


def test_a_stop_is_due_at_once_and_reads_no_clock():
    state, clock = _talk_state(speaker_on=True, spk_eligible_ts=1000.0), _Clock()
    assert _talk_speaker_command_due(state, [_up], clock) == _STOP
    assert clock.reads == 0
    # Not before the command channel is up, though.
    assert _talk_speaker_command_due(state, [None], clock) is None


@pytest.mark.parametrize("both", [True, False])
def test_nothing_is_owed_while_the_speaker_is_as_wanted(both):
    state, clock = _talk_state(want_speaker=both, speaker_on=both), _Clock()
    assert _talk_speaker_command_due(state, [_up], clock) is None
    assert state["spk_eligible_ts"] is None and clock.reads == 0


def test_a_second_talk_waits_the_delay_again_once_the_first_was_cleared():
    # async_stop_talk, the pump at the end of a clip and stop() all clear
    # spk_eligible_ts; this is what that buys.
    state = _talk_state(want_speaker=True, spk_eligible_ts=None)
    clock = _Clock(2000.0)
    assert _talk_speaker_command_due(state, [_up], clock) is None
    assert state["spk_eligible_ts"] == 2000.0
    clock.now = 2000.0 + SDES_SPEAKERSTART_DELAY + 0.01
    assert _talk_speaker_command_due(state, [_up], clock) == _START


def test_a_time_left_from_an_earlier_talk_makes_the_start_due_at_once():
    # ... and this is what not clearing it costs: no wait at all.
    state = _talk_state(want_speaker=True, spk_eligible_ts=1000.0)
    assert _talk_speaker_command_due(state, [_up], _Clock(2000.0)) == _START


# --- the send --------------------------------------------------------------- #


class _Sender:
    """A command channel: keeps what it was handed, and what the talk state
    and the status lines said when it was."""

    def __init__(self, state, statuses, error=None):
        self._state, self._statuses, self._error = state, statuses, error
        self.calls = []

    def __call__(self, cmd, payload):
        self.calls.append(
            (cmd, payload, self._state["speaker_on"], list(self._statuses))
        )
        if self._error is not None:
            raise self._error


def test_a_start_is_sent_then_the_speaker_marked_open_then_reported():
    state, statuses = _talk_state(want_speaker=True, spk_eligible_ts=1.0), []
    send = _Sender(state, statuses)
    _send_talk_speaker_command(state, send, _START, statuses.append)
    # Channel 0, eight zero bytes; the state and the log follow the send.
    assert send.calls == [(_START, _CHANNEL_0, False, [])]
    assert state == _talk_state(want_speaker=True, speaker_on=True, spk_eligible_ts=1.0)
    assert statuses == [_STARTED]


def test_a_stop_is_sent_then_the_speaker_marked_closed_then_reported():
    state, statuses = _talk_state(speaker_on=True), []
    send = _Sender(state, statuses)
    _send_talk_speaker_command(state, send, _STOP, statuses.append)
    assert send.calls == [(_STOP, _CHANNEL_0, True, [])]
    assert state == _talk_state(speaker_on=False)
    assert statuses == [_STOPPED]


@pytest.mark.parametrize("cmd, on", [(_START, False), (_STOP, True)])
def test_a_send_that_raises_changes_nothing_and_says_nothing(cmd, on):
    state = _talk_state(want_speaker=not on, speaker_on=on, spk_eligible_ts=1.0)
    before, statuses = dict(state), []
    send = _Sender(state, statuses, error=OSError("no route"))
    with pytest.raises(OSError, match="no route"):
        _send_talk_speaker_command(state, send, cmd, statuses.append)
    assert state == before and statuses == []
    # So the command is still owed on the next pass.
    assert _talk_speaker_command_due(state, [send], _Clock(1000.0)) == cmd


@pytest.mark.parametrize("cmd, on", [(_START, False), (_STOP, True)])
def test_a_send_that_answers_false_did_not_go(cmd, on):
    # The sender the bridge publishes catches its own socket errors and
    # answers False. That used to be read as sent: the speaker was marked
    # open, the pump streamed the talk at a speaker that never opened, and
    # the talk was reported as started.
    state = _talk_state(want_speaker=not on, speaker_on=on, spk_eligible_ts=1.0)
    before, statuses, calls = dict(state), [], []

    def refused(got, payload):
        calls.append((got, payload))
        return False

    assert _send_talk_speaker_command(state, refused, cmd, statuses.append) is False
    assert calls == [(cmd, _CHANNEL_0)]
    assert state == before and statuses == []
    # So the command is still owed on the next pass.
    assert _talk_speaker_command_due(state, [refused], _Clock(1000.0)) == cmd


@pytest.mark.parametrize("answer", [True, None])
def test_a_send_that_does_not_answer_false_went(answer):
    state, statuses = _talk_state(want_speaker=True, spk_eligible_ts=1.0), []
    sent = _send_talk_speaker_command(
        state, lambda *_a: answer, _START, statuses.append
    )
    assert sent is True
    assert state["speaker_on"] is True and statuses == [_STARTED]


def test_the_delay_cleared_between_its_two_reads_does_not_raise():
    # async_stop_talk, the pump and stop() clear spk_eligible_ts from other
    # threads. The decision read it twice, and None on the second read raised
    # outside any guard, which ended the bridge thread.
    class _ClearedOnceRead(dict):
        def get(self, key, default=None):
            value = super().get(key, default)
            if key == "spk_eligible_ts" and value is not None:
                self[key] = None
            return value

    state = _ClearedOnceRead(_talk_state(want_speaker=True, spk_eligible_ts=1000.0))
    assert _talk_speaker_command_due(state, [_up], _Clock(1001.0)) == _START


def test_deciding_and_sending_take_a_talk_from_start_to_stop():
    """The two together, the way the bridge loop joins them."""
    state, statuses, clock = _talk_state(), [], _Clock(50.0)
    send = _Sender(state, statuses)
    chan = [send]

    def a_pass():
        cmd = _talk_speaker_command_due(state, chan, clock)
        if cmd is not None:
            _send_talk_speaker_command(state, chan[0], cmd, statuses.append)

    a_pass()
    assert send.calls == []  # nobody has asked to talk
    state["want_speaker"] = True  # async_start_talk
    for clock.now in (50.0, 50.3, 50.5):
        a_pass()
    assert send.calls == []
    clock.now = 50.7
    a_pass()
    a_pass()
    assert [c[0] for c in send.calls] == [_START]
    state["want_speaker"] = False  # async_stop_talk
    state["spk_eligible_ts"] = None
    a_pass()
    a_pass()
    assert [c[0] for c in send.calls] == [_START, _STOP]
    assert statuses == [_STARTED, _STOPPED]
    assert state == _talk_state()


# --- only the bridge thread sends them -------------------------------------- #


def test_only_the_bridge_loop_decides_and_sends():
    """The commands are SCTP DATA: sent from a second thread they race the
    heartbeat's TSN and the camera drops them. Both helpers are plain
    functions now, callable from anywhere, so this holds them to the one
    caller that runs on the bridge thread."""
    for name in ("_talk_speaker_command_due", "_send_talk_speaker_command"):
        everywhere = [
            call
            for path in package_modules()
            for call in calls_to(ast.parse(path.read_text(encoding="utf-8")), name)
        ]
        # One call in the package, and the bridge's body holds one.
        assert len(everywhere) == 1, f"{name}: {len(everywhere)} callers"
        assert len(calls_to(sdes_bridge(), name)) == 1, name


# --- the real bridge thread ------------------------------------------------- #

# Wakes the bridge's select() and is dropped at once: RTCP by its packet type.
_WAKE = b"\x80\xc8\x00\x01" + b"\x00" * 4
_DELAY = 0.05


class _Serve:
    """Stands in for the serve process: alive, and counts the bridge's passes
    (the loop polls it once at the top of each)."""

    def __init__(self):
        self.polls = 0

    def poll(self):
        self.polls += 1  # and None: still running


class _Channel:
    """The command channel the bridge publishes after LIVING: keeps each call
    with the thread it came from and what the talk state said at that moment."""

    def __init__(self, state, fail_first=0, answer_false=False):
        self._state = state
        self._fail = fail_first
        self._answer_false = answer_false
        self.calls = []

    def __call__(self, cmd, payload=b""):
        self.calls.append(
            {
                "cmd": cmd,
                "payload": payload,
                "thread": threading.current_thread(),
                "speaker_on": self._state["speaker_on"],
                "at": time.time(),
            }
        )
        if len(self.calls) <= self._fail:
            if self._answer_false:
                return False
            raise OSError("the socket would not take it")
        return True

    def sent(self):
        return [(c["cmd"], c["payload"]) for c in self.calls]


class _Bridge:
    def __init__(self, monkeypatch):
        monkeypatch.setattr(sdes_open, "SDES_SPEAKERSTART_DELAY", _DELAY)
        self.state = _talk_state()
        self.chan = [None]
        self.serve = _Serve()
        self.statuses = []
        self._media, self._other, self._camera = _udp(), _udp(), _udp()
        self._dest = self._media.getsockname()
        fn = make_sdes_bridge(
            **_bridge_kwargs(
                self=types.SimpleNamespace(device_id="speaker-test"),
                _answer_pt_kinds={},
                _audio_sock=self._media,
                _video_sock=self._other,
                _bridge_uc_info={
                    "ufrag": None,
                    "pwd": None,
                    "cands": [],
                    "sent": True,
                    "prflx": [],
                },
                _cam_ice_cands=[],
                _cmd_chan=self.chan,
                _media_progress=[0.0],
                _proc_holder=[self.serve],
                _relay_addrs=[],
                _sctp={"state": "CLOSED"},
                _socket_br=socket,
                _status=self.statuses.append,
                _talk_state=self.state,
                _teardown_holder=[False],
                _trace=lambda *_a, **_k: None,
            )
        )
        self.thread = threading.Thread(target=fn, daemon=True)
        self.thread.start()

    def until(self, done):
        """Keep the loop turning until ``done()``; the bridge must outlive it."""
        deadline = time.monotonic() + 5
        while not done():
            assert self.thread.is_alive(), "the bridge thread ended"
            assert time.monotonic() < deadline, "the bridge never got there"
            self._camera.sendto(_WAKE, self._dest)
            time.sleep(0.002)

    def passes(self, n=3):
        """Let the loop finish at least ``n`` whole passes from here."""
        target = self.serve.polls + n + 1
        self.until(lambda: self.serve.polls >= target)

    def close(self):
        for s in (self._media, self._other):
            s.close()
        self.thread.join(timeout=5)
        self._camera.close()
        assert not self.thread.is_alive()


@pytest.fixture
def bridge(monkeypatch):
    b = _Bridge(monkeypatch)
    try:
        yield b
    finally:
        b.close()


def test_the_bridge_thread_opens_the_speaker_after_the_delay_and_closes_it(bridge):
    state = bridge.state
    chan = _Channel(state)

    # A talk asked for before the command channel exists: nothing goes out,
    # and the delay has not begun to run.
    state["want_speaker"] = True
    bridge.passes()
    assert state["spk_eligible_ts"] is None and not state["speaker_on"]

    bridge.chan[0] = chan
    bridge.until(lambda: state["speaker_on"])
    assert chan.sent() == [(_START, _CHANNEL_0)]
    start = chan.calls[0]
    assert start["thread"] is bridge.thread
    assert start["speaker_on"] is False  # marked open only once it was handed over
    assert start["at"] - state["spk_eligible_ts"] >= _DELAY
    assert bridge.statuses.count(_STARTED) == 1

    # An open speaker is not opened again.
    bridge.passes()
    assert chan.sent() == [(_START, _CHANNEL_0)]

    # What async_stop_talk does.
    state["want_speaker"] = False
    state["spk_eligible_ts"] = None
    bridge.until(lambda: not state["speaker_on"])
    assert chan.sent() == [(_START, _CHANNEL_0), (_STOP, _CHANNEL_0)]
    assert chan.calls[1]["thread"] is bridge.thread
    assert chan.calls[1]["speaker_on"] is True
    assert bridge.statuses.count(_STOPPED) == 1

    bridge.passes()
    assert len(chan.calls) == 2
    assert state["spk_eligible_ts"] is None  # nothing wanted: the delay is not armed


def test_a_command_the_channel_refuses_is_sent_again_and_the_bridge_lives(
    bridge, caplog
):
    # The loop's own guard around the send. The sender the bridge publishes
    # catches its socket errors itself and answers False (the next test);
    # this is the channel raising all the same.
    caplog.set_level(logging.DEBUG, logger=sdes_open.__name__)
    state = bridge.state
    chan = _Channel(state, fail_first=2)
    bridge.chan[0] = chan
    state["want_speaker"] = True
    bridge.until(lambda: state["speaker_on"])

    # One try a pass: two refused, the third taken. Only that one is reported.
    assert chan.sent() == [(_START, _CHANNEL_0)] * 3
    assert bridge.statuses.count(_STARTED) == 1
    swallowed = [
        r
        for r in caplog.records
        if r.getMessage() == "camera speaker-test: swallowed exception in _bridge_fn"
    ]
    assert len(swallowed) == 2
    assert all(r.levelno == logging.DEBUG and r.exc_info for r in swallowed)
    assert all(isinstance(r.exc_info[1], OSError) for r in swallowed)

    # The same for the close.
    stop = _Channel(state, fail_first=1)
    bridge.chan[0] = stop
    state["want_speaker"] = False
    bridge.until(lambda: not state["speaker_on"])
    assert stop.sent() == [(_STOP, _CHANNEL_0)] * 2
    assert bridge.statuses.count(_STOPPED) == 1


def test_a_command_the_channel_answers_false_for_is_sent_again(bridge):
    # What the published sender does when its socket refuses the command:
    # no exception, False. The speaker is not marked open until one goes.
    state = bridge.state
    chan = _Channel(state, fail_first=2, answer_false=True)
    bridge.chan[0] = chan
    state["want_speaker"] = True
    bridge.until(lambda: state["speaker_on"])
    assert chan.sent() == [(_START, _CHANNEL_0)] * 3
    assert [c["speaker_on"] for c in chan.calls] == [False, False, False]
    assert bridge.statuses.count(_STARTED) == 1

    stop = _Channel(state, fail_first=1, answer_false=True)
    bridge.chan[0] = stop
    state["want_speaker"] = False
    bridge.until(lambda: not state["speaker_on"])
    assert stop.sent() == [(_STOP, _CHANNEL_0)] * 2
    assert bridge.statuses.count(_STOPPED) == 1

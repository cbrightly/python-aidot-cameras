"""When the SDES bridge opens and closes the camera's speaker - no camera needed.

Talk on an SDES camera has two halves. The pump sends the audio
(``_run_sdes_talk_pump``, tested in ``test_sdes_talk_rtp``); the bridge thread
sends the two commands around it, SPEAKERSTART (848) and SPEAKERSTOP (849),
because they are SCTP DATA and only that thread may advance the association's
TSN. The session and the pump only flip ``want_speaker``.

These tests drive the real bridge thread over loopback UDP with a command
channel that records what it is handed.
"""

from __future__ import annotations

import logging
import socket
import threading
import time
import types

import pytest

from aidot_cameras.camera import sdes_open
from aidot_cameras.camera.sdes_open import make_sdes_bridge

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

    def __init__(self, state, fail_first=0):
        self._state = state
        self._fail = fail_first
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

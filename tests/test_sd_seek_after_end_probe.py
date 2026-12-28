"""The live check whether a camera goes back once a recording has ended
(scripts/sd_playback_validate.py --seek-after-end), against cameras that do and
do not. No network."""

import asyncio
import os
import sys

import pytest

sys.path.insert(0, os.path.join(os.path.dirname(os.path.dirname(__file__)), "scripts"))

import sd_playback_validate as probe

from aidot_cameras.camera.sd_playback import (
    EXT_FRAME_TIME_ID,
    FRAME_TIME_END,
    PLAY_START,
)
from aidot_cameras.camera.sdes_open import _MediaHold

T0 = 1_792_988_619_000
END = T0 + 60_000


def _rtp(seq, ms):
    ext = bytes([(EXT_FRAME_TIME_ID << 4) | 10, 0, 1, 0xF0]) + ms.to_bytes(8, "big")
    head = bytes([0x90, 97]) + seq.to_bytes(2, "big") + bytes(4) + b"\0\0\0\1"
    return head + b"\xbe\xde" + (3).to_bytes(2, "big") + ext + b"payload"


class _Sock:
    def __init__(self):
        self.sent = 0

    def sendto(self, _pkt, _addr):
        self.sent += 1


class _Session:
    """A session at the end of its recording, its packets through the bridge's
    own hold. ``goes_back`` names the try the camera answers with pictures."""

    playback_ended = True

    def __init__(self, goes_back):
        self._goes_back, self._tries, self._seq = goes_back, 0, 0
        self.sock, self.hold = _Sock(), _MediaHold()
        self.hold.release()
        self._playback_clock = self.hold.clock
        self._came(END)
        self._came(FRAME_TIME_END)
        self.asked = []

    def _came(self, ms):
        self._seq += 1
        self.hold.send(self.sock, _rtp(self._seq, ms), 5000)

    async def _asked(self, what):
        self._tries += 1
        self.asked.append(what)
        await asyncio.sleep(0.02)
        # The camera goes on marking the end: not a picture.
        self._came(FRAME_TIME_END)
        if self._tries == self._goes_back:
            self._came(T0 + 8_000)
        return "reply"

    async def async_sd_seek(self, offset_s):
        return await self._asked(offset_s)

    async def _sd_control(self, command):
        return await self._asked(command)


def _probe(session):
    return asyncio.run(
        probe._seek_after_end(
            session, 10, end_s=0.1, watch_s=0.1, settle_s=0.01, start_watch_s=0.1
        )
    )


@pytest.mark.parametrize(
    "goes_back,asked",
    [(1, [10]), (2, [10, 10]), (3, [10, 10, PLAY_START]), (0, [10, 10, PLAY_START])],
)
def test_it_says_which_try_brought_the_camera_back(goes_back, asked):
    session = _Session(goes_back)
    tries = _probe(session)["tries"]
    assert session.asked == asked
    assert [t["went_back"] for t in tries] == [
        n == goes_back for n in range(1, len(asked) + 1)
    ]
    # The bridge passes on what comes after an end mark, so a camera that went
    # back is not taken for one that did not.
    assert session.sock.sent == (2 if goes_back else 1)
    if goes_back:
        assert tries[-1]["from_the_end_ms"] == -52_000


def test_a_slow_answer_is_credited_to_the_seek_it_answers():
    class _Slow(_Session):
        async def _asked(self, what):
            await asyncio.sleep(0.2)  # longer than the pictures are waited for
            return await super()._asked(what)

    (only,) = _probe(_Slow(1))["tries"]
    assert only["went_back"] and only["from_the_end_ms"] == -52_000


def test_a_recording_that_does_not_end_and_a_session_without_a_clock_are_named():
    session = _Session(1)
    session.playback_ended = False
    assert "not ended" in _probe(session)["skipped"]
    session._playback_clock = None
    assert "DTLS" in _probe(session)["skipped"]
    assert session.asked == []

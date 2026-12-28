"""The next card recording on a playback session that is already open.

An SDES camera takes PLAY_START for another record on the session it already
plays into: it closes what it had open and goes on with the new one, whether the
old one had ended or not. Measured 2026-12-27: the first packet 0.35 s (A001064)
and 0.38 s (A001513) after the command, where a new session took 3.3 and 5.6 s.

What changes from one recording to the next is here: whose packet is whose
(``StrayFilter``), the file (one ffmpeg per recording, fed by one bridge through
``MediaRelay``) and the session's state (``_PlayNext``). The bridge, its sockets
and keys, the data channel and the heartbeats go on untouched.
"""

import asyncio
import dataclasses
import logging
import os
import time
from typing import Any, Callable, Optional

from .constants import (
    IOTYPE_USER_IPCAM_RECORD_PLAYCONTROL,
    IOTYPE_USER_IPCAM_RECORD_PLAYCONTROL_RESP,
)
from .sd_playback import (
    _AUDIO_CLOCKS,
    _MAX_SD_CHANNEL,
    EXT_FRAME_TIME_ID,
    FRAME_TIME_END,
    PLAY_END,
    PLAY_START,
    SdPlaybackStart,
    _opens_a_picture,
    _record_ymdhms,
    _signed16,
    answers,
    decode_playcontrol_reply,
    frame_time_ms,
    playcontrol_payload,
    record_start_ms,
    rtp_extension,
    rtp_payload,
)

_LOGGER = logging.getLogger(__name__)

#: How long the first picture of the next recording may take.
NEXT_MEDIA_WAIT_S = 8.0
#: Without it for this long, commands the camera has not acknowledged go out
#: again: a PLAY_START lost on the way is never made up for otherwise.
_RESEND_AFTER_S = 1.0
#: How long the next recording's ffmpeg may take to listen; its packets are held.
_WRITER_START_S = 13.0
#: What the bridge thread may still be forwarding of the old recording when the
#: next one takes over goes to the old file before that is ended.
_SETTLE_S = 0.02

#: A recording begins up to 5 s before its listed time (A001513).
_BEFORE_MS = 30_000
_LONGEST_MS = 24 * 3600 * 1000
#: The length taken for a recording whose length the camera has not said.
_UNKNOWN_LENGTH_S = 3600
_SLACK_MS = 5000
#: A recording's first picture is no later than this after its listed time.
_BEGINS_BY_MS = 3000
#: Its sound is no further ahead of its picture than this.
_SOUND_WITHIN_MS = 10_000
#: Two packets of one stream further apart than this are not neighbours.
_FRAME_GAP_MS = 600
#: So many packets into a recording nothing of the one before can still come.
_SETTLED_PACKETS = 5000


def next_sd_channel(channel: int) -> int:
    """The playback channel after ``channel``: 1..26, and round again, as the
    app counts them."""
    return channel % _MAX_SD_CHANNEL + 1


class StrayFilter:
    """Tells the packets of the recording now asked for from those of the ones
    before it on the same session.

    Before a stream (payload type) has begun, a packet belongs to the new
    recording if its frame time does; what is after that goes by the sequence
    numbers, which run on over the change. Where the two recordings cover the
    same time - one that starts in the last seconds of the other, or the same
    one again - only a picture a decoder can start at, at the beginning of the
    new recording, begins it, and its sound follows that. End marks carry no time: one that comes before
    its stream has begun is the old recording's.

    ``newest`` is what ``PlaybackClock.newest`` said of the old recording, by
    payload type: (sequence number, frame time).
    """

    def __init__(
        self,
        record: Any,
        old_record: Any,
        newest: "dict[int, tuple[int, int]]",
        *,
        old_length_s: int = 0,
        old_ended: bool = False,
        before: "Optional[StrayFilter]" = None,
    ) -> None:
        self._start_ms = record_start_ms(record)
        self._newest = {**(before._newest if before else {}), **newest}
        self._old_ended = old_ended
        old_start = record_start_ms(old_record)
        end = old_start + (old_length_s or _UNKNOWN_LENGTH_S) * 1000
        end = max([end, *(ms for _seq, ms in newest.values())])
        self._old = old_start - _BEFORE_MS, end + _SLACK_MS
        self._record = _record_ymdhms(record)
        self._earlier = {
            *(before._earlier if before else ()),
            _record_ymdhms(old_record),
        } - {self._record}
        #: By payload type: the sequence number and frame time it began with.
        self._first: "dict[int, tuple[int, int]]" = {}
        self._came: "dict[int, int]" = {}
        #: True once the new recording's picture has begun.
        self.begun = False
        self._picture_ms = 0  # of its last picture
        # What was forwarded of the new recording, for media_stats().
        self.packets = self.bytes = 0
        self.last_came = 0.0
        self.pts: "dict[str, int]" = {}

    def admit(self, pkt: bytes) -> bool:
        """Whether ``pkt`` (RTP) is the new recording's."""
        if len(pkt) < 12:
            return False
        pt, seq = pkt[1] & 0x7F, int.from_bytes(pkt[2:4], "big")
        ms = frame_time_ms(rtp_extension(pkt, EXT_FRAME_TIME_ID))
        first = self._first.get(pt)
        if first is not None:
            ahead = _signed16(seq - first[0])
            if ahead < 0 and self._came[pt] < _SETTLED_PACKETS:
                # Only what was sent just before the packet that came first.
                if ms != first[1] or ahead < -64 or not self._after_old(pt, seq):
                    return False
                self._first[pt] = seq, first[1]
            self._came[pt] += 1
            if ms is not None and ms != FRAME_TIME_END and pt not in _AUDIO_CLOCKS:
                self._picture_ms = ms
            return True
        if ms is None or ms == FRAME_TIME_END or not self._after_old(pt, seq):
            return False
        if not self._begins(pt, pkt, ms):
            if self._goes_on(pt, ms):
                self._newest[pt] = seq, ms
            return False
        self._first[pt], self._came[pt] = (seq, ms), 1
        if pt not in _AUDIO_CLOCKS:
            self.begun, self._picture_ms = True, ms
        return True

    def _after_old(self, pt: int, seq: int) -> bool:
        old = self._newest.get(pt)
        return old is None or not 0 <= _signed16(old[0] - seq) < 2048

    def _goes_on(self, pt: int, ms: int) -> bool:
        """Whether ``ms`` is what comes next in the old recording."""
        old = self._newest.get(pt)
        if old is None or self._old_ended:
            return False
        return 0 <= ms - old[1] <= _FRAME_GAP_MS

    def _begins(self, pt: int, pkt: bytes, ms: int) -> bool:
        if not self._start_ms - _BEFORE_MS <= ms <= self._start_ms + _LONGEST_MS:
            return False
        if not self._old[0] <= ms <= self._old[1]:
            return True
        # It could be either's by its time.
        if self._goes_on(pt, ms):
            return False
        if pt in _AUDIO_CLOCKS:
            return self.begun and ms <= self._picture_ms + _SOUND_WITHIN_MS
        return ms <= self._start_ms + _BEGINS_BY_MS and _opens_a_picture(
            rtp_payload(pkt)
        )

    def count(self, pkt: bytes) -> None:
        """Note a packet of the new recording that is no repeat."""
        self.packets += 1
        self.bytes += len(pkt)
        self.last_came = time.monotonic()
        pt = pkt[1] & 0x7F
        self.pts.setdefault("audio" if pt in _AUDIO_CLOCKS else "video", pt)

    def answers(self, command: int) -> "Callable[[Any], bool]":
        """A match for the reply to ``command`` about the new recording. The
        camera names a recording in it by its time: one that names an earlier
        one is late. PLAY_END counts only once there is something to end."""
        echoes = answers(command)

        def _match(resp: Any) -> bool:
            if not echoes(resp) or (command == PLAY_END and not self.begun):
                return False
            said = decode_playcontrol_reply(bytes(resp.payload))
            return said is None or tuple(said[3:]) not in self._earlier

        return _match


class MediaRelay:
    """What the bridge of a playback session hands its packets to: the media
    hold of the recording that is playing.

    ``hold`` is replaced by the event loop while the bridge thread sends; each
    call takes it once, so a packet goes to one recording or the other.
    """

    def __init__(self, hold: Any) -> None:
        self.hold = hold

    def send(self, sock, pkt: bytes, port: int, *, pace=None, log=None) -> None:
        self.hold.send(sock, pkt, port, pace=pace, log=log)

    def pending_flush(self) -> bool:
        return self.hold.pending_flush()

    def flush(self, *, pace=None, log=None) -> int:
        return self.hold.flush(pace=pace, log=log)


@dataclasses.dataclass
class PlaybackServe:
    """How a playback open writes a recording into a file, kept for the next."""

    relay: MediaRelay
    #: The ffmpeg the bridge ends with; None while there is none.
    proc_holder: list
    bridge: Any  # its thread
    #: (output path, max_seconds, growing) -> ffmpeg's command.
    command: "Callable[[str, Optional[float], bool], list]"
    spawn: "Callable[[list], Any]"
    #: (SdPlaybackStart, after=hold, strays=filter) -> its media hold.
    new_hold: "Callable[..., Any]"
    is_bound: "Callable[[int], bool]"
    ports: "tuple[int, int]"  # audio, video
    #: ffmpeg's SDP before it was narrowed to the types below.
    sdp: str
    video_pt: Optional[int]
    audio_pt: Optional[int]
    #: Have the bridge send again what the camera has not acknowledged.
    resend: "Callable[[], None]"


class _PlayNext:
    """Playing another recording on an open session, mixed into SdesSession."""

    _serve: "Optional[PlaybackServe]" = None
    _switch: "Optional[asyncio.Task]" = None
    #: PLAY_START for the next recording is out: the old one is gone.
    _switch_sent = False
    _strays: "Optional[StrayFilter]" = None
    #: The bridge's repeats before the recording that is playing.
    _repeats_before: "Optional[dict[str, int]]" = None

    @property
    def _switching(self) -> bool:
        return self._switch is not None and not self._switch.done()

    @property
    def can_play_next(self) -> bool:
        """Whether ``async_sd_play_next`` can be called now: a recording that is
        written to a file, on a session that is up. False for a live view and
        for a DTLS camera, while a change is under way, once the session has
        been stopped, and once ffmpeg has ended - after ``max_seconds``, or
        when nothing has come for its input timeout (30 s; 10 s for a battery
        camera; ``AIDOT_SERVE_INPUT_TIMEOUT_S``)."""
        serve = self._serve
        return bool(
            serve is not None
            and not self._switching
            and getattr(self, "_stop_task", None) is None
            and self._proc.poll() is None
            and serve.bridge.is_alive()
            and self._cmd_chan[0] is not None
            # Nothing else tells one recording's packets from the next one's.
            and self._playback_clock.newest()
        )

    async def async_sd_play_next(
        self,
        record: Any,
        *,
        output_path: str,
        max_seconds: Optional[float] = None,
        whole_sound: bool = False,
        growing: bool = False,
    ) -> None:
        """Play ``record`` on this session, into its own file.

        What is playing is ended where it is, and its file finished as
        ``stop()`` would. Returns once the camera is sending ``record`` and its
        file is being written; from then on the session speaks of it alone. The
        arguments are those of ``async_open_sd_playback``.

        Raises ``AidotSdPlaybackUnavailable``. If that is because the session
        cannot take a recording now (``can_play_next``), nothing has changed.
        If the camera did not start the recording or it could not be written,
        the session has been stopped - the file of the recording before is
        complete - and a new one can be opened. Cancelled, it stops the
        session too.
        """
        from ..exceptions import AidotSdPlaybackUnavailable

        if not self.can_play_next:
            raise AidotSdPlaybackUnavailable(
                "this session cannot take another recording now (can_play_next)"
            )
        output_path = os.fspath(output_path)
        if os.path.abspath(output_path) == os.path.abspath(self._output_path):
            raise ValueError("the next recording needs a file of its own")
        channel = next_sd_channel(self._sd_playback.sd_channel)
        to_ts = output_path.endswith(".ts")
        start = SdPlaybackStart(
            request=playcontrol_payload(PLAY_START, record, sd_channel=channel),
            record=record,
            sd_channel=channel,
            whole_sound=whole_sound and to_ts,
            growing=growing and to_ts,
        )
        self._switch_sent = False
        # A task of its own: stop() waits for it, whoever cancels this call.
        self._switch = asyncio.ensure_future(
            self._switch_to(start, output_path, max_seconds)
        )
        try:
            await asyncio.shield(self._switch)
        except asyncio.CancelledError:
            stopping = asyncio.ensure_future(self.stop())
            stopping.add_done_callback(lambda t: t.cancelled() or t.exception())
            raise
        except Exception as exc:
            if self._switch_sent:
                await self.stop()
            if isinstance(exc, AidotSdPlaybackUnavailable):
                raise
            raise AidotSdPlaybackUnavailable(
                f"the next recording could not be played: {exc!r}"
            ) from exc

    async def _switch_to(
        self, start: SdPlaybackStart, output_path: str, max_seconds: Optional[float]
    ) -> None:
        from ..exceptions import AidotSdPlaybackUnavailable
        from .sdes_open import _sdes_recording_target

        serve, old_proc = self._serve, self._proc
        folder = os.path.dirname(output_path)
        if folder:
            await asyncio.to_thread(os.makedirs, folder, exist_ok=True)
        record_to, capture = await _sdes_recording_target(
            self._device_id, output_path, None
        )
        proc = finishing = None
        try:
            strays = await self._next_filter(start.record)
            hold = serve.new_hold(start, after=serve.relay.hold, strays=strays)
            if hold.feed is not None:
                hold.feed.silence = serve.ports[0], serve.audio_pt or 0
            self._going_on()
            expect = self._avio_responses.expect
            reply = IOTYPE_USER_IPCAM_RECORD_PLAYCONTROL_RESP
            waiters = (
                expect(reply, strays.answers(PLAY_START)),
                expect(reply, strays.answers(PLAY_END)),
            )
            before = serve.relay.hold
            # Not the bridge's to end with any more; from the next packet on
            # the old recording's are dropped.
            serve.proc_holder[0], serve.relay.hold = None, hold
            if old_proc.poll() is not None or not self._avio_cmd(
                IOTYPE_USER_IPCAM_RECORD_PLAYCONTROL, start.request
            ):
                serve.proc_holder[0], serve.relay.hold = old_proc, before
                for waiter in waiters:
                    waiter.cancel()
                raise AidotSdPlaybackUnavailable(
                    "the command for the next recording could not be sent"
                )
            self._switch_sent = True
            _LOGGER.debug(
                "camera %s: SD playback: PLAY_START for the next recording"
                " (channel %d)",
                self._device_id,
                start.sd_channel,
            )
            ended = asyncio.Event()
            finishing = asyncio.ensure_future(
                self._finish_old(self._recording_state(), ended)
            )
            self._begin_recording(start, hold, strays, waiters)
            await self._first_picture(strays)
            await ended.wait()
            if old_proc.poll() is None:
                raise AidotSdPlaybackUnavailable("the ffmpeg before has not ended")
            self._going_on()
            await self._write_sdp(strays)
            self._going_on()
            proc = await serve.spawn(
                serve.command(record_to, max_seconds, start.growing)
            )
            await self._writer_listens(proc)
        except BaseException:
            await self._drop_writer(proc, record_to, capture)
            raise
        else:
            self._proc = serve.proc_holder[0] = proc
            self._output_path = output_path
            self._playback_output = None if start.growing else record_to
            self._recording_capture = capture
            self._recording_output = output_path if capture is not None else None
            hold.release()
        finally:
            if finishing is not None:
                await finishing

    def _going_on(self) -> None:
        """Raise if ``stop()`` has been called or the bridge has ended."""
        from ..exceptions import AidotSdPlaybackUnavailable

        if getattr(self, "_stop_task", None) is not None:
            raise AidotSdPlaybackUnavailable("the session was stopped")
        if not self._serve.bridge.is_alive():
            raise AidotSdPlaybackUnavailable("the session has ended")

    async def _next_filter(self, record: Any) -> StrayFilter:
        hold = self._serve.relay.hold
        # Right after an open its first packets may still be on their way.
        for _ in range(50):
            if not hold.pending_flush():
                break
            await asyncio.sleep(0.02)
        length_s, waiter = 0, self._playback_waiter
        if waiter is not None and waiter.answered:
            resp = await waiter.result(0.1, keep=True)
            said = decode_playcontrol_reply(bytes(resp.payload)) if resp else None
            length_s = said.clip_seconds if said else 0
        return StrayFilter(
            record,
            self._sd_playback.record,
            self._playback_clock.newest(),
            old_length_s=length_s,
            old_ended=self._playback_clock.ended,
            before=self._strays,
        )

    def _recording_state(self) -> dict:
        """What finishing the file of the recording that is playing takes."""
        return {
            "proc": self._proc,
            "feed": self._playback_feed,
            "clock": self._playback_clock,
            "path": self._playback_output,
            "capture": self._recording_capture,
            "target": self._recording_output,
        }

    def _begin_recording(self, start, hold, strays, waiters) -> None:
        """The session speaks of the next recording from here on."""
        for waiter in (self._playback_waiter, self._playback_end_waiter):
            if waiter is not None:
                waiter.cancel()
        self._playback_waiter, self._playback_end_waiter = waiters
        self._sd_playback, self._strays = start, strays
        self._playback_clock, self._playback_feed = hold.clock, hold.feed
        self._repeats_before = self._repeats()
        if self._sound_task is not None:
            self._sound_task.cancel()  # it has sent its last seek
        # No file of its own yet for stop() to finish.
        self._playback_output = None
        self._recording_capture = self._recording_output = None
        self._sound_gathering = asyncio.Event()
        self._sound_task = None
        if start.whole_sound:
            self._sound_task = asyncio.ensure_future(self._gather_sound())

    async def _finish_old(self, old: dict, ended: asyncio.Event) -> None:
        """Finish the file of the recording before, as ``stop()`` does."""
        try:
            try:
                await asyncio.sleep(_SETTLE_S)
                await self._end_playback_writer(old)
                await self._end_ffmpeg()
                # Said once; a stop() that follows would say it again.
                old["proc"]._aidot_stderr_tail = None
            finally:
                ended.set()
            await self._retime_playback(old)
            await self._convert_recording(old)
        except Exception:
            _LOGGER.warning(
                "camera %s: the file of the recording before was not finished",
                self._device_id,
                exc_info=True,
            )

    async def _first_picture(self, strays: StrayFilter) -> None:
        from ..exceptions import AidotSdPlaybackUnavailable

        asked = time.monotonic()
        again = asked + _RESEND_AFTER_S
        while not strays.begun:
            self._going_on()
            now = time.monotonic()
            if now - asked > NEXT_MEDIA_WAIT_S:
                raise AidotSdPlaybackUnavailable(
                    "the camera sent nothing of the next recording in"
                    f" {NEXT_MEDIA_WAIT_S:.0f} s"
                )
            if now > again:
                again = now + _RESEND_AFTER_S
                self._serve.resend()
            await asyncio.sleep(0.02)

    async def _write_sdp(self, strays: StrayFilter) -> None:
        """Name the next recording's codecs to ffmpeg, if they are others."""
        from .sdes_open import (
            _SDP_VIDEO_PTS,
            _write_text_file,
            narrow_sdp_payload_types,
        )

        serve = self._serve
        video, audio = strays.pts.get("video"), strays.pts.get("audio")
        if video not in _SDP_VIDEO_PTS:
            video = serve.video_pt
        if audio is None:
            audio = serve.audio_pt
        if (video, audio) == (serve.video_pt, serve.audio_pt):
            return
        serve.video_pt, serve.audio_pt = video, audio
        text = narrow_sdp_payload_types(serve.sdp, video, audio)
        await asyncio.to_thread(_write_text_file, self._sdp_path, text)

    async def _writer_listens(self, proc: Any) -> None:
        from ..exceptions import AidotSdPlaybackUnavailable

        begun = time.monotonic()
        while not all(map(self._serve.is_bound, self._serve.ports)):
            self._going_on()
            if proc.poll() is not None or time.monotonic() - begun > _WRITER_START_S:
                said = list(getattr(proc, "_aidot_stderr_tail", None) or ())[-3:]
                raise AidotSdPlaybackUnavailable(
                    "ffmpeg did not start on the next recording: " + " / ".join(said)
                )
            await asyncio.sleep(0.05)

    async def _drop_writer(self, proc, path, capture) -> None:
        """A recording that did not begin leaves no process and no file."""

        def _run() -> None:
            if proc is not None:
                try:
                    proc.kill()
                    proc.wait(5)
                except Exception:
                    _LOGGER.debug("ffmpeg did not end", exc_info=True)
            if proc is None and capture is None:
                return  # nothing was created: a file there is not ours
            try:
                if os.path.getsize(path) == 0:
                    os.unlink(path)
            except OSError:
                pass

        await asyncio.to_thread(_run)

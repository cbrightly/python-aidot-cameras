"""SDES-SRTP media session, split out of client.py.

SdesSession drives the SDES-SRTP camera path (battery/non-A000088 models): the
AVIO control channel, speaker/talk pump, and media bridge handoff. Behavior-
preserving extraction; re-exported from client.py.
"""

import asyncio
import logging
import threading
import time
from typing import Callable, Optional

from .constants import (
    IOTYPE_USER_IPCAM_SPEAKERSTART_WEB_RTC_RESP,
    SDES_SPEAKERSTART_DELAY,
    SDES_TALK_COPY_AFTER,
    SDES_TALK_FILL_AFTER_S,
    SDES_TALK_PUMP_IDLE_TICK,
    TALK_PCM_FRAME_BYTES,
)
from .protocol import (
    SPEAKER_ACK_TIMEOUT_S,
    SPEAKER_IN_USE,
    SPEAKER_NO_ANSWER,
    SPEAKER_OPENED,
    SPEAKER_SEND_TIMEOUT_S,
    AvioRequestMixin,
    AvioResponseRouter,
    _StopOnceMixin,
    _log_speaker_answers,
    _speaker_answer,
    speaker_verdict,
)
from .sd_next import PlaybackServe, _PlayNext
from .sd_playback import _PlaybackControls

_LOGGER = logging.getLogger(__name__)

#: How long stop() waits for the MQTT signaling session to finish.
_STOP_MQTT_WAIT_S = 5.0

#: The bridge does not send SPEAKERSTART the moment talk starts - it waits
#: SDES_SPEAKERSTART_DELAY after the command channel is up, because a
#: SPEAKERSTART sent too early is ignored and never acked.  One asking has
#: this long in all: that delay, and the wait for the answer.
SDES_SPEAKER_ACK_TIMEOUT_S = SDES_SPEAKERSTART_DELAY + SPEAKER_ACK_TIMEOUT_S

#: How long the bridge may take to send the command of a talk, or of the one
#: before it that is still closing: it passes at least every 0.5 s.
SDES_SPEAKER_SEND_TIMEOUT_S = SDES_SPEAKERSTART_DELAY + SPEAKER_SEND_TIMEOUT_S

#: The talk state is changed by the event loop and by the pump. Held for a few
#: dict operations, never over a wait.
_TALK_STATE_LOCK = threading.Lock()


def _end_talk(state: dict, provider=None) -> None:
    """Stop a talk's audio and ask the bridge to close the speaker.

    With ``provider``, only while the talk is still that one's: a clip that
    ends as the next talk begins leaves the next one alone.

    The SPEAKERSTART delay is re-armed: left set, the next talk's command
    would be due at once, and the camera ignores one sent before its audio
    path is ready.

    A camera that was sent silence ahead (``lead_ms``) has as much sound still
    to play, and closing the speaker switches its echo canceller off at once.
    So it is closed that much later, with silence until then.
    """
    with _TALK_STATE_LOCK:
        if provider is not None and state.get("provider") is not provider:
            return
        if state.get("want_speaker") and state.get("speaker_open"):
            state["speaker_stop_ts"] = time.time() + state.get("lead_ms", 0) / 1000
        state["provider"] = None
        state["want_speaker"] = False
        state["spk_eligible_ts"] = None


#: RFC 3550 6.6, for one source; with a reason, since ffmpeg takes nothing
#: under 12 bytes.
_RTCP_BYE = b"\x81\xcb\x00\x02\x00\x00\x00\x00\x03end"


class SdesSession(_PlayNext, _PlaybackControls, AvioRequestMixin, _StopOnceMixin):
    """Active SDES-SRTP stream session managed by an ffmpeg subprocess.

    Obtain via ``await DeviceClient.async_open_webrtc_stream(...)`` when the
    camera uses SDES-SRTP (``isDTLS == '0'``).
    Call ``await session.stop()`` when done.
    """

    def __init__(
        self,
        *,
        proc,
        sdp_path: str,
        outgoing_q,
        mqtt_fut,
        audio_sock=None,
        video_sock=None,
        cmd_chan=None,
        talk_state=None,
        media_progress=None,
        ice_progress=None,
        media_counts=None,
        teardown_requested=None,
        first_video_pt=None,
        first_audio_pt=None,
        media_path=None,
        device_id=None,
        responses=None,
        abort_chan=None,
        playback_waiter=None,
        playback_end_waiter=None,
        playback=None,
        playback_clock=None,
        playback_output=None,
        playback_feed=None,
        playback_serve: "Optional[PlaybackServe]" = None,
        recording_capture=None,
        recording_output=None,
        output_path=None,
        client_class=2,
    ) -> None:
        # The client class the open's peer id announced, which decides the
        # stream the camera sends (camera/live_view.py).
        self.client_class = client_class
        # Which camera this session belongs to, for logging only.  Optional so
        # an existing caller that does not pass it still works; the logs then
        # read "?" exactly as they did before.
        self._device_id = device_id or "?"
        self._proc = proc
        self._sdp_path = sdp_path
        self._outgoing_q = outgoing_q
        self._mqtt_fut = mqtt_fut
        self._audio_sock = audio_sock
        self._video_sock = video_sock
        # Mutable one-element list shared with the bridge thread: [0] holds the
        # monotonic timestamp of the last media packet the bridge forwarded (0.0
        # until first media).  The keepalive watchdog reads it to detect a camera
        # that stopped sending (battery teardown ~49-72s) and reconnect - ffmpeg
        # itself never exits on a dead UDP input, so wait_done() alone would hang.
        self._media_progress = media_progress if media_progress is not None else [0.0]
        # Mutable one-element list shared with the bridge thread: [0] holds the
        # monotonic timestamp of the last STUN binding success or keepalive
        # indication the camera sent us (0.0 until the first one).  While the
        # ICE transport is alive the camera answers about every 2.5 s; at the
        # 80.2 s cliff the answers stop in the same instant media does, which is
        # how a transport teardown is told apart from a media pause.
        self._ice_progress = ice_progress if ice_progress is not None else [0.0]
        # Shared with the bridge thread: [packets, bytes] forwarded to ffmpeg.
        # See media_stats() - the SDES path never calls on_frame, so this is the
        # in-process signal that media is actually flowing.
        self._media_counts = media_counts if media_counts is not None else [0, 0]
        # Shared with the bridge thread: the payload types the camera actually
        # sent (video 96/97/98, audio 0/8), or None before first media.
        self._first_video_pt = first_video_pt if first_video_pt is not None else [None]
        self._first_audio_pt = first_audio_pt if first_audio_pt is not None else [None]
        # Shared with the bridge thread: [0] becomes "direct" or "relay" when
        # the first media packet arrives, classified by its source address
        # against the session's TURN servers.  The connection mode is only a
        # preference - the camera decides where to send from - and this is the
        # receipt that says what actually happened.
        self._media_path = media_path if media_path is not None else [None]
        # Mutable one-element list shared with the bridge thread: [0] flips True
        # the moment ANY locally-initiated ffmpeg-kill path fires (this stop(),
        # the cold-open _reap(), the key-restart proc replace, or the DTLS-
        # fallback abort - all in sdes_open.py).  The bridge observe loop reads
        # it to tell an expected signal death (SIGTERM/SIGKILL from our own
        # teardown - a battery cam's ffmpeg cannot exit on a dead UDP input) from
        # an unexpected ffmpeg crash, so only the latter logs at WARNING.  A
        # plain list (not threading.Event) matches the _proc_holder /
        # _media_progress sharing pattern already used with the bridge thread;
        # list item assignment is atomic under the GIL.
        self._teardown_requested = (
            teardown_requested if teardown_requested is not None else [False]
        )
        # Mutable one-element list shared with the bridge thread.  Bridge sets
        # [0] to a callable(cmd, payload) once the SCTP channel is up.
        self._cmd_chan = cmd_chan if cmd_chan is not None else [None]
        # Matches inbound AVIO replies to the commands that asked for them.
        # Created here, not lazily: the bridge thread dispatches into it.
        self._avio_responses = (
            responses if responses is not None else AvioResponseRouter()
        )
        # Mutable one-element list the bridge fills with a callable that sends
        # an SCTP ABORT.  Unlike SPEAKERSTART this is safe to call from here:
        # ABORT carries no TSN, so there is nothing for it to race, and it is
        # the last thing the association ever sees.  None when the caller
        # supplied no holder - teardown then behaves exactly as it did before.
        self._abort_chan = abort_chan if abort_chan is not None else [None]
        # The pending RECORD_PLAYCONTROL reply when this session was opened to
        # play an SD recording; None for live.  Read with playback_reply().
        self._playback_waiter = playback_waiter
        self._playback_end_waiter = playback_end_waiter
        # The SdPlaybackStart this session was opened with (its record and
        # channel), for pause, resume and seek; None for live.
        self._sd_playback = playback
        self._sd_seek_count = 0
        # SD playback: the recording's own clock as the bridge saw it
        # (sd_playback.PlaybackClock) and the .ts it was written to, which
        # stop() moves onto that clock.
        self._playback_clock = playback_clock
        self._playback_output = playback_output
        #: What puts a growing file's packets on that clock (RecordingFeed).
        self._playback_feed = playback_feed
        #: Goes back for the rest of a recording's sound (gather_sound).
        self._sound_task: "Optional[asyncio.Task]" = None
        self._sound_gathering = asyncio.Event()
        if playback_clock is not None and getattr(playback, "whole_sound", False):
            self._sound_task = asyncio.ensure_future(self._gather_sound())
        # An MP4/QuickTime recording: the MPEG-TS ffmpeg writes beside the
        # target, and the target. stop() copies the one into the other last,
        # once the camera is let go (recording.convert_capture).
        self._recording_capture = recording_capture
        self._recording_output = recording_output
        #: How the open writes a recording into a file, for the next one
        #: (sd_next); None where there can be none.
        self._serve = playback_serve
        self._output_path = output_path
        # Shared talk state (dict) for outbound two-way audio, or None when the
        # session was not opened talk-capable (offer stayed recvonly).  Populated
        # by the bridge (camera audio addr) and by async_start_talk (provider).
        self._talk_state = talk_state
        self._talk_thread = None
        # Counts the stops, so that a start still waiting for the camera's
        # answer sees that one came; and one start at a time.
        self._talk_stops = 0
        self._talk_opening = asyncio.Lock()

    def _avio_cmd(self, cmd: int, payload: bytes = b"") -> bool:
        """Send an AVIO IOCtrl command via the encrypted SDES SCTP channel.

        Returns True if the command was dispatched, False if the channel is not
        yet established.
        """
        fn = self._cmd_chan[0]
        if fn is None:
            return False
        try:
            # The SDES sender says False when its socket is not up yet.
            return fn(cmd, payload) is not False
        except Exception:
            return False

    @property
    def talk_supported(self) -> bool:
        """True if two-way audio can be used on this SDES session.

        Requires a talk-capable open (offer advertised sendrecv + a=ssrc) AND a
        session that is still running.  The camera audio address is filled in by
        the bridge on first inbound audio; async_start_talk tolerates being
        called before that - the pump waits for the address before emitting.

        Liveness is part of the answer because the talk state is a plain dict
        that outlives ffmpeg, while everything that acts on it - the bridge
        thread that sends SPEAKERSTART, the socket the pump writes to - dies
        with ffmpeg.  ``async_speak`` reuses the warm session whenever this is
        true, so answering from the dict alone routed talk into a session that
        could no longer carry it instead of opening a fresh one.
        """
        return bool(self._talk_state) and self.is_alive

    async def async_start_talk(
        self, pcm_provider: "Callable[[], Optional[bytes]]"
    ) -> bool:
        """Begin two-way audio: open the camera speaker and stream viewer->camera.

        ``pcm_provider()`` is polled once per 20 ms and returns 320 bytes of
        s16le PCM @ 8 kHz mono (short/empty -> silence) or ``None`` once the clip
        is finished.  Mirrors the DTLS WebRTCSession API.  Sends AVIO
        SPEAKERSTART (848) over the SCTP command channel (camera ACKs 851) and
        starts the SRTP PCMA pump, which asks the provider for its first frame
        once the camera has said that its speaker is open.  False if talk isn't
        available on this session, if the camera did not open its speaker, or if
        the talk was stopped meanwhile.
        """
        if not self.talk_supported:
            return False
        stops = self._talk_stops

        def given_up() -> bool:
            return self._talk_stops != stops or not self.is_alive

        async with self._talk_opening:
            if given_up():
                return False
            opened = False
            try:
                opened = await self._open_speaker(pcm_provider, given_up)
                return opened
            finally:
                # Refused, unanswered or cancelled: a camera that opens its
                # speaker after all is told to close it.  A stop has seen to
                # that itself, and a new talk may already be waiting.
                if not opened and self._talk_stops == stops:
                    _end_talk(self._talk_state)

    async def _open_speaker(self, pcm_provider, given_up) -> bool:
        """Have the bridge open the camera's speaker for ``pcm_provider``."""
        state = self._talk_state
        with _TALK_STATE_LOCK:
            if state.get("speaker_open") and state.get("want_speaker"):
                # This session's talk is on: it goes on with the new audio.
                state["provider"] = pcm_provider
                return True
        answers: list = []
        verdict = SPEAKER_NO_ANSWER
        for again in (False, True):
            if again:
                # STOP frees the speaker if it was this session's after all,
                # and is ignored if it is another's.
                _end_talk(state)
            asked, answer = await self._ask_for_speaker(pcm_provider, given_up, again)
            if given_up():
                return False
            if not asked:
                # The bridge thread sends it, and ends with ffmpeg.
                _LOGGER.warning(
                    "camera %s: talk not started: the speaker command did not go out",
                    self._device_id,
                )
                return False
            answers.append(answer)
            verdict = speaker_verdict(answer, held=False)
            if verdict != SPEAKER_IN_USE:
                break
        _log_speaker_answers(self._device_id, answers, verdict)
        if verdict != SPEAKER_OPENED:
            return False
        state["speaker_open"] = True
        return True

    async def _ask_for_speaker(
        self, pcm_provider, given_up, at_once: bool
    ) -> "tuple[bool, Optional[bytes]]":
        """Have the bridge send one SPEAKERSTART: whether it went out, and the
        payload of the camera's answer (None: it gave none).

        SPEAKERSTART(848) is sent by the BRIDGE thread, not here: all SCTP DATA
        must stay on one thread or the command races the heartbeat's TSN and
        the camera drops it.  ``at_once`` skips the delay before the first one.
        """
        state = self._talk_state
        loop = asyncio.get_running_loop()
        begun = loop.time()
        send_by = begun + min(SDES_SPEAKER_SEND_TIMEOUT_S, SDES_SPEAKER_ACK_TIMEOUT_S)

        async def sent(on: bool) -> bool:
            while bool(state.get("speaker_on")) is not on:
                if given_up() or loop.time() >= send_by:
                    return False
                await asyncio.sleep(0.02)
            return True

        # The talk before this one may still be closing.
        if not await sent(False) or given_up():
            return False, None
        # Registered before the command can go out.  An answer that comes
        # before it is a late one, to a talk that was given up.
        waiter = self._avio_responses.expect(
            IOTYPE_USER_IPCAM_SPEAKERSTART_WEB_RTC_RESP,
            lambda _reply: state.get("speaker_on"),
        )
        try:
            with _TALK_STATE_LOCK:
                state["provider"] = pcm_provider
                state["stop"] = False
                state["spk_eligible_ts"] = 0.0 if at_once else None
                state.pop("resend", None)
                state.pop("speaker_stop_ts", None)
                state["want_speaker"] = True
            if self._talk_thread is None or not self._talk_thread.is_alive():
                self._talk_thread = threading.Thread(
                    target=_run_sdes_talk_pump, args=(state,), daemon=True
                )
                self._talk_thread.start()
            if not await sent(True):
                return False, None

            def remind() -> None:
                state["resend"] = True

            left = begun + SDES_SPEAKER_ACK_TIMEOUT_S - loop.time()
            return True, await _speaker_answer(waiter, left, given_up, remind)
        finally:
            waiter.cancel()

    async def async_stop_talk(self) -> bool:
        """End two-way audio: close the camera speaker and stop sending audio.

        A start that still waits for the camera's answer returns False."""
        self._talk_stops += 1
        if self._talk_state is not None:
            _end_talk(self._talk_state)
        return True

    @property
    def is_alive(self) -> bool:
        """True while ffmpeg is still running, while the next recording's takes
        the place of the last one's, and while the session waits for one after
        ``async_sd_finish``."""
        return self._switching or self._waiting or self._proc.poll() is None

    @property
    def last_media_monotonic(self) -> float:
        """time.monotonic() of the last media packet forwarded, 0.0 if none yet."""
        return self._media_progress[0]

    @property
    def last_ice_answer_monotonic(self) -> float:
        """time.monotonic() of the camera's last STUN answer, 0.0 if none yet."""
        return self._ice_progress[0]

    @property
    def playback_ended(self) -> bool:
        """True once the camera has marked the end of the recording this
        session plays (False for live, and before the end)."""
        # Either signal: the all-ones frame time on the media, or PLAY_END.
        # Each pass for more sound ends with both: only the last one counts.
        if self._between:
            return True
        if self._sound_task is not None and not self._sound_task.done():
            return False
        clock = self._playback_clock
        return bool(clock is not None and clock.ended) or super().playback_ended

    @property
    def gathering_sound(self) -> bool:
        """True while ``whole_sound`` is going back over a recording for the
        sound the first pass left out: the picture is had, the end not yet."""
        return self._sound_gathering.is_set() and not self.playback_ended

    def media_stats(self) -> dict:
        """Snapshot of media actually forwarded to ffmpeg by the bridge.

        The SDES path decodes nothing in-process (ffmpeg owns the media), so
        ``on_frame`` is never invoked and callers cannot count frames the way
        the DTLS path allows.  These counters are the supported substitute:
        non-zero ``packets``/``bytes`` means real media reached the consumer.

        Returns ``{packets, bytes, last_media_monotonic, video_pt, audio_pt,
        media_path}``;
        the payload types are ``None`` until the camera's first packet of that
        kind arrives.

        When the media goes out by direct publish (no ffmpeg), the snapshot
        also carries the publisher's reorder counters: ``lost``, the sequence
        numbers it gave up waiting for (gaps in what viewers were sent, after
        NACK recovery had its chance), and ``late``, packets that arrived after
        their gap was given up on (duplicates are counted apart). The ffmpeg
        path has no such count and carries neither key, rather than a
        misleading zero.

        While a bridge is running the snapshot also carries ``duplicate``, with
        ``duplicate_video`` and ``duplicate_audio``: RTP packets the bridge
        dropped because it had already forwarded them, which happens when the
        camera's media reaches this host by two routes. Whatever reads the
        loopback ports (ffmpeg, the direct publisher, a playback serve) never
        sees them.

        After ``async_sd_play_next`` it counts from the start of the recording
        that is playing.
        """
        out = {
            "packets": self._media_counts[0],
            "bytes": self._media_counts[1],
            "last_media_monotonic": self._media_progress[0],
            "video_pt": self._first_video_pt[0],
            "audio_pt": self._first_audio_pt[0],
            "media_path": self._media_path[0],
        }
        if self._strays is not None:
            out["packets"] = self._strays.packets
            out["bytes"] = self._strays.bytes
            out["last_media_monotonic"] = self._strays.last_came
            out["video_pt"] = self._strays.pts.get("video")
            out["audio_pt"] = self._strays.pts.get("audio")
        publish_stats = getattr(getattr(self, "_proc", None), "publish_stats", None)
        if callable(publish_stats):
            try:
                pub = publish_stats()
                out["lost"] = int(pub.get("reorder_skipped") or 0)
                out["late"] = int(pub.get("reorder_late") or 0)
                # Audio is never re-requested, video is: the split is what
                # says whether viewers lost picture or sound.
                by_kind = pub.get("reorder_by_kind") or {}
                for kind in ("video", "audio"):
                    if kind in by_kind:
                        out[f"lost_{kind}"] = int(by_kind[kind].get("skipped") or 0)
            except Exception:  # a diagnostic must never break a caller
                pass
        dropped = self._repeats()
        if dropped is not None:
            before = self._repeats_before or {}
            video = dropped["video"] - before.get("video", 0)
            audio = dropped["audio"] - before.get("audio", 0)
            out["duplicate"] = video + audio
            out["duplicate_video"] = video
            out["duplicate_audio"] = audio
        return out

    def _repeats(self) -> "Optional[dict[str, int]]":
        """How many packets that came twice the bridge has dropped, by kind;
        None without a bridge."""
        dedup = getattr(getattr(self, "_bridge_diag", None), "_rtp_dedup", None)
        dropped = getattr(dedup, "dropped", None)
        if not isinstance(dropped, dict):
            return None
        return {kind: int(dropped.get(kind) or 0) for kind in ("video", "audio")}

    def nack_stats(self) -> dict:
        """What the bridge's retransmission requests achieved (diagnostics).

        From the NACK tracker the SDES bridge keeps for the camera's video
        (NackTracker.stats()), with the bridge's own counts: requests sent,
        sequence numbers asked for, and repeats dropped as too late to help.
        {} before the bridge has a tracker, or when there is no bridge.
        """
        bridge = getattr(self, "_bridge_diag", None)
        tracker = getattr(bridge, "_nack_tracker", None)
        if tracker is None or not hasattr(tracker, "stats"):
            return {}
        out = dict(tracker.stats())
        out["nack_sent"] = getattr(bridge, "_nack_sent", 0)
        out["nack_seqs"] = getattr(bridge, "_nack_seqs", 0)
        out["late_repeats_dropped"] = getattr(bridge, "_nack_late_drops", 0)
        # No session asks for a keyframe any more (1.8.0); the key stays.
        out["pli_timer_sent"] = 0
        return out

    def _drained_stderr_tail(self) -> bytes:
        """The stderr the drain thread already consumed, for the teardown log.

        The serve's stderr is drained continuously on a daemon thread (see
        ``_start_serve_stderr_drain`` in sdes_open) so an un-drained pipe cannot
        fill and stall ffmpeg.  A consequence is that by teardown the pipe is at
        EOF and stop()'s ``stderr.read()`` returns nothing, which would leave
        ``_log_ffmpeg_stderr`` with an empty buffer and silently drop the
        teardown diagnostic - the mid-stream ffmpeg error it exists to surface
        included.  Fall back to the bounded tail the drainer kept.  Returns
        ``b""`` when there is no drainer or it captured nothing, which
        ``_log_ffmpeg_stderr`` already treats as "nothing to say".
        """
        tail = getattr(self._proc, "_aidot_stderr_tail", None)
        if not tail:
            return b""
        return "\n".join(tail).encode("utf-8", "replace")

    def _log_ffmpeg_stderr(self, stderr_bytes: bytes) -> None:
        """Log ffmpeg's captured stderr at a level that matches what happened.

        The common NO_MEDIA case - the camera's SRTP never arrives, so ffmpeg
        finds no keyframe and writes an empty file - would otherwise spam a
        WARNING on every serve retry for a camera that never delivers media.
        Demote to debug ONLY when no media ever arrived AND the stderr is that
        expected shape.  Anything else - media WAS flowing (a genuine mid-stream
        error), or an unexpected ffmpeg failure with no media (malformed SDP, bad
        SRTP key, protocol reject) - still logs at WARNING, so real problems are
        not hidden.  Unknown ffmpeg wording degrades safely to WARNING.
        """
        if not stderr_bytes:
            return
        text = stderr_bytes.decode(errors="replace")
        proc = getattr(self, "_proc", None)
        if getattr(proc, "is_direct_publisher", False) is True:
            # Not ffmpeg: the direct publisher's own end-of-session report
            # ("publishing ... / publish ended: N packets ..."), which arrives
            # through the same stderr seam. After a requested stop (a signal
            # exit, or 0) it is information; only its failure exit is a warning.
            rc = getattr(proc, "returncode", None)
            level = logging.WARNING if isinstance(rc, int) and rc > 0 else logging.INFO
            _LOGGER.log(
                level,
                "camera %s: direct publish report:\n%s",
                getattr(self, "_device_id", "?"),
                text,
            )
            return
        expected_no_media = self.last_media_monotonic == 0.0 and (
            "Output file is empty" in text or "Could not find codec parameters" in text
        )
        (_LOGGER.debug if expected_no_media else _LOGGER.warning)(
            "camera %s: ffmpeg SDES stderr:\n%s", getattr(self, "_device_id", "?"), text
        )

    @staticmethod
    def is_stalled(
        last_media: float,
        started_at: float,
        now: float,
        watchdog: float = 30.0,
        grace: float = 60.0,
    ) -> bool:
        """Decide if an SDES session should be torn down and reconnected.

        Once media has started (``last_media > 0``) a gap longer than ``watchdog``
        means the camera stopped sending (battery teardown); if media never
        started within ``grace`` of the open the session is dead too.  Pure
        function so the watchdog policy is unit-testable without a live session.
        """
        if last_media > 0.0:
            return (now - last_media) > watchdog
        return (now - started_at) > grace

    async def wait_done(self) -> int:
        """Wait (non-blocking poll) until ffmpeg exits; return its exit code."""
        while self.is_alive:
            await asyncio.sleep(0.5)
        return self._proc.returncode

    async def _gather_sound(self) -> None:
        """Go back for the sound the first pass over a recording left out."""
        from .sd_playback import (
            WHOLE_SOUND_LIMIT_S,
            decode_playcontrol_reply,
            gather_sound,
            record_start_ms,
        )

        clock = self._playback_clock

        async def seek(offset_s: int) -> None:
            self._sound_gathering.set()
            await self.async_sd_seek(offset_s)

        async def ask_length() -> None:
            resp = await self.playback_reply(WHOLE_SOUND_LIMIT_S)
            said = decode_playcontrol_reply(bytes(resp.payload)) if resp else None
            length[0] = said.clip_seconds if said else 0

        length = [0]
        asking = asyncio.ensure_future(ask_length())
        try:
            await gather_sound(
                seek,
                clock,
                record_start_ms(self._sd_playback.record),
                lambda: length[0],
                device_id=self._device_id,
            )
        except Exception:
            _LOGGER.warning(
                "camera %s: the rest of a recording's sound could not be had",
                self._device_id,
                exc_info=True,
            )
        finally:
            asking.cancel()

    async def _retime_playback(self, of: "Optional[dict]" = None) -> None:
        """Move a played recording's .ts onto the recording's own clock.

        The camera's RTP clock runs at the live frame rate even for a
        recording made slower (sd_playback.PlaybackClock), so the file ffmpeg
        wrote plays fast; the frame-time extension says by how much. Left as
        written when there is nothing to correct (no frame times, a live
        session, an output that is not a .ts) or when the copy fails.
        """
        clock, path = self._playback_clock, self._playback_output
        if of is not None:
            clock, path = of["clock"], of["path"]
        if clock is None or not path or not str(path).endswith(".ts"):
            return
        timing = clock.timing()
        if not timing or all(
            abs(s - 1.0) < 0.02 and o < 0.05 for s, o in timing.values()
        ):
            return
        import os
        import subprocess

        from .sd_playback import retime_argv

        tmp = f"{path}.retime.ts"
        argv = retime_argv("ffmpeg", path, tmp, timing)

        def _run() -> bool:
            try:
                done = subprocess.run(argv, capture_output=True, timeout=120)
            except Exception:
                return False
            if done.returncode != 0 or not os.path.exists(tmp):
                return False
            os.replace(tmp, path)
            return True

        try:
            ok = await asyncio.get_running_loop().run_in_executor(None, _run)
        except Exception:
            ok = False
        if not ok:
            try:
                os.unlink(tmp)
            except OSError:
                pass
            _LOGGER.warning(
                "camera %s: the played recording could not be put on its own"
                " clock and plays at the camera's send rate",
                self._device_id,
            )
            return
        _LOGGER.info(
            "camera %s: played recording put on its own clock (%s)",
            self._device_id,
            ", ".join(f"{k} x{s:.2f} from +{o:.1f}s" for k, (s, o) in timing.items()),
        )

    async def _end_playback_writer(self, of: "Optional[dict]" = None) -> None:
        """Let ffmpeg finish the file of a played recording: an RTCP BYE on
        each of its streams is the end of its input.

        It answers a SIGTERM only at the next packet, and after a recording's
        end there is none: it was killed 5 s later, and lost what its muxer
        still held, up to 10 s of sound with no picture to sort it by."""
        feed = self._playback_feed if of is None else of["feed"]
        if not await self._end_input(feed.finish if feed is not None else None):
            return  # stopped as any other session is
        for _ in range(40):
            if self._proc.poll() is not None:
                return
            await asyncio.sleep(0.05)

    async def _end_input(self, last_packets=None) -> bool:
        """Tell ffmpeg that its input is over: an RTCP BYE on each of its
        streams, after what ``last_packets()`` gives. False when there is no
        ffmpeg, or no way to tell it."""
        import socket

        if getattr(self._proc, "is_direct_publisher", False):
            return False

        def read_ports() -> "list[int]":
            with open(self._sdp_path) as f:
                return [int(ln.split()[1]) for ln in f if ln.startswith("m=")]

        try:
            ports = await asyncio.get_running_loop().run_in_executor(None, read_ports)
            with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as sock:
                for pkt, port in last_packets() if last_packets else ():
                    sock.sendto(pkt, ("127.0.0.1", port))
                for port in ports:
                    sock.sendto(_RTCP_BYE, ("127.0.0.1", port))
        except (OSError, ValueError, IndexError):
            return False
        return True

    async def _stop_once(self) -> None:
        if self._switching:
            # The recording before is finished there; one that was to begin
            # sees the stop, and is dropped.
            await asyncio.wait({self._switch})
        if self._sound_task is not None:
            self._sound_task.cancel()
        self._talk_stops += 1
        if self._talk_state is not None:
            # Ask the bridge to close the camera speaker, then give it a brief
            # window to emit SPEAKERSTOP(849) on the still-live SCTP channel BEFORE
            # we terminate ffmpeg/tear down - otherwise (e.g. stopping mid-clip) the
            # camera mic can stay occupied and the next talk session gets 851
            # "mic occupied".  No wait if the speaker was never opened, or if the
            # clip already ended (the pump clears want_speaker -> bridge sends 849).
            self._talk_state["want_speaker"] = False
            self._talk_state["spk_eligible_ts"] = None
            if self._talk_state.get("speaker_on"):
                # Up to ~0.8s (> bridge select tick), and the silence a talk
                # that has just ended still sends.
                for _ in range(40 + self._talk_state.get("lead_ms", 0) // 20):
                    if not self._talk_state.get("speaker_on"):
                        break
                    await asyncio.sleep(0.02)
                # speaker_on flips once the bridge SENDS SPEAKERSTOP(849); give the
                # camera a brief window to PROCESS it over the still-live SCTP before
                # we tear down, so its talk channel is actually freed (avoids the
                # next session getting 851 "mic occupied").
                await asyncio.sleep(0.3)
            self._talk_state["stop"] = True
            self._talk_state["provider"] = None
        # Close the SCTP association BEFORE anything else, while the bridge
        # loop that sends it is still running - it dies with ffmpeg.  Measured
        # 2026-08-07: reopening 2s after a close is refused with -50002 while 8s
        # is fine, because the camera holds the session until it works out we
        # have gone.  We were the only one of the three implementations that
        # never said so; the official app disposes its data channel and our own
        # DTLS path sends this same chunk.
        _abort = self._abort_chan[0]
        if _abort is not None:
            try:
                if _abort():
                    _LOGGER.debug(
                        "camera %s: sent SCTP ABORT at teardown", self._device_id
                    )
            except Exception:
                # Never let closing politely stop us closing at all.
                _LOGGER.debug(
                    "camera %s: swallowed exception in %s",
                    self._device_id,
                    "_stop_once",
                    exc_info=True,
                )
        # Flag this as a locally-initiated teardown BEFORE signalling ffmpeg, so
        # the bridge thread's observe loop never races a look at a stale False
        # if it polls the exit code immediately after terminate()/kill().
        self._teardown_requested[0] = True
        if self._unwritten:
            # Ended already. Its ports are let go, not written to: they may be
            # another session's by now.
            self._free_ports()
        else:
            if self._sd_playback is not None:
                await self._end_playback_writer()
            await self._end_ffmpeg()
        await self._retime_playback()
        import os

        try:
            os.unlink(self._sdp_path)
        except Exception:
            _LOGGER.debug("swallowed exception in %s", "_stop_once", exc_info=True)
        for _sock in (self._audio_sock, self._video_sock):
            if _sock is not None:
                try:
                    _sock.close()
                except Exception:
                    _LOGGER.debug(
                        "swallowed exception in %s", "_stop_once", exc_info=True
                    )
        self._outgoing_q.put_nowait(None)
        try:
            await asyncio.wait_for(self._mqtt_fut, timeout=_STOP_MQTT_WAIT_S)
        except Exception:
            _LOGGER.debug("swallowed exception in %s", "_stop_once", exc_info=True)
        # Last, as on DTLS: an MP4 recording is copied from its MPEG-TS
        # capture, which ffmpeg has closed by now. The camera is released, so
        # the copy holds nothing open; stop() still returns with the file there.
        await self._convert_recording()

    async def _end_ffmpeg(self) -> None:
        """End ffmpeg, however it takes it, and log what it had to say."""
        self._proc.terminate()
        # ffmpeg looks at the signal at its next packet, and since our BYE the
        # camera sends none: every close took the 5 s below and ended in a kill.
        # A second signal would do, but breaks off the writing of the file too.
        await self._end_input()
        _stop_loop = asyncio.get_running_loop()
        try:
            await _stop_loop.run_in_executor(None, lambda: self._proc.wait(5))
        except Exception:
            self._proc.kill()
            # Reap the SIGKILL'd child: this is a raw subprocess.Popen with no
            # asyncio child-watcher to auto-reap it, so without a follow-up wait()
            # it lingers as a zombie under rapid keepalive reconnect churn.
            try:
                await _stop_loop.run_in_executor(None, lambda: self._proc.wait(5))
            except Exception:
                _LOGGER.debug("swallowed exception in %s", "_end_ffmpeg", exc_info=True)
        # Read drained stderr in the executor with a hard timeout: proc.stderr.read()
        # blocks until EOF, which never arrives if the killed process is still a
        # zombie / stuck in uninterruptible I/O - doing it inline would hang the
        # whole event loop (and thus all of teardown).  Bound it so a wedged ffmpeg
        # can't stall the close; we lose only the diagnostic stderr in that case.
        stderr_bytes = b""
        try:
            stderr_bytes = await asyncio.wait_for(
                _stop_loop.run_in_executor(None, self._proc.stderr.read),
                timeout=2.0,
            )
        except Exception:  # incl. asyncio.TimeoutError - never let teardown hang here
            _LOGGER.debug("swallowed exception in %s", "_end_ffmpeg", exc_info=True)
            # On timeout the executor thread is still blocked in stderr.read() on
            # a wedged ffmpeg; close the pipe so that read returns instead of
            # pinning a default-pool thread for the life of the process.
            try:
                self._proc.stderr.close()
            except Exception:
                _LOGGER.debug("swallowed exception in %s", "_end_ffmpeg", exc_info=True)
        self._log_ffmpeg_stderr(stderr_bytes or self._drained_stderr_tail())

    async def _convert_recording(self, of: "Optional[dict]" = None) -> None:
        """Copy the MPEG-TS capture into the MP4/QuickTime target, off the
        event loop (recording.convert_capture: the capture is kept, and named
        in a WARNING, if that fails). Nothing for any other recording.

        When ffmpeg outlived its SIGKILL - still holding the capture - the
        copy waits for it to exit, and stop() does not wait for that: it says
        so, as a DTLS recording whose writes run late does.
        """
        capture, target = self._recording_capture, self._recording_output
        proc = self._proc
        if of is not None:
            capture, target, proc = of["capture"], of["target"], of["proc"]
        if capture is None or not target:
            return
        from .recording import convert_capture

        loop = asyncio.get_running_loop()
        if proc.poll() is None:
            _LOGGER.warning(
                "camera %s: ffmpeg has not exited, so the recording to %s"
                " will be copied from %s when it does",
                self._device_id,
                target,
                capture,
            )
            loop.run_in_executor(None, self._convert_late, capture, target, proc)
            return
        try:
            await loop.run_in_executor(
                None, convert_capture, capture, target, self._device_id
            )
        except Exception:
            _LOGGER.debug("recording conversion failed", exc_info=True)

    def _convert_late(self, capture: str, target: str, proc) -> None:
        from .recording import convert_capture

        try:
            proc.wait()
        except Exception:
            _LOGGER.debug("swallowed exception in %s", "_convert_late", exc_info=True)
        convert_capture(capture, target, self._device_id)


def _run_sdes_talk_pump(state: dict) -> None:
    """Outbound talk pump for SDES sessions (runs in a daemon thread).

    Reads the shared ``state`` dict (filled by the bridge + SdesSession): emits
    one SRTP PCMA (PT=8) packet per 20 ms from ``state['provider']`` to the
    camera, encrypted with our offer key at our offer SSRC.  It goes out
    through ``state['send']``, the bridge's relay-aware sender (a Send
    Indication when the camera reached us through our relay, a plain write
    when it is direct); a state without one is written to ``state['src']``
    via ``state['sock']``.  Waits until the camera audio address
    is known before emitting, idles cheaply while no talk is on,
    and exits when ``state['stop']`` is set.  This is the validated spike pump
    with a live provider in place of the test tone.

    While the camera's speaker is open the pump sends a packet every 20 ms:
    the talk's audio while there is some, A-law silence otherwise, as the
    vendor's app does with an open microphone - a hole empties the camera's
    player.  The silence goes on for SDES_TALK_FILL_AFTER_S after SPEAKERSTOP,
    since an A001513 fed only a talk's own audio played it with a hole before
    its last half second.  Then nothing is sent, as by the app: the camera
    drops all that comes between talks.  Sequence numbers and timestamps run
    on over the pause.
    A camera whose profile has a ``talk_lead_ms`` (``state['lead_ms']``) gets
    that much silence at once when its speaker has opened, so that its player
    has it in reserve; a tick that comes late is then made up for, or the
    reserve would shrink by each.
    With ``state['twice']`` (AIDOT_SDES_TALK_TWICE) each packet goes out once
    more, as it was, SDES_TALK_COPY_AFTER packets later.  A camera waits up to a
    second for a packet that is missing and asks for none.  It drops the copy of
    one it has: its SRTP refuses a sequence number a second time, before its
    jitter buffer sees it (A001513 V3.01.03; the A001064 has the same source).
    """
    import collections as _c
    import time as _t
    import struct as _st
    import base64 as _b64

    try:
        import pylibsrtp as _pls
    except Exception:
        return
    from ..g711 import pcm_to_alaw

    _tx = None
    _seq = 1
    _ts = 0
    _silence = pcm_to_alaw(b"\x00" * TALK_PCM_FRAME_BYTES)
    _fill_until = float("-inf")
    _lead = state.get("lead_ms", 0)
    _ahead = 0  # silent packets still to be sent ahead of this talk
    _was_open = False
    _copies = _c.deque()  # sent once, still to go out again

    def _put(_wire):
        try:
            if _send is not None:
                _send(_wire)
            else:
                _sock.sendto(_wire, _src)
        except Exception:
            _LOGGER.debug("swallowed exception in %s", "_put", exc_info=True)

    def _emit(_alaw):
        nonlocal _seq, _ts
        _hdr = _st.pack("!BBHII", 0x80, 8, _seq, _ts, int(state["ssrc"]))
        try:
            _wire = _tx.protect(_hdr + _alaw)
        except Exception:
            _LOGGER.debug("swallowed exception in %s", "_emit", exc_info=True)
        else:
            _put(_wire)
            if state.get("twice"):
                _copies.append(_wire)
                if len(_copies) > SDES_TALK_COPY_AFTER:
                    _put(_copies.popleft())
        _seq = (_seq + 1) & 0xFFFF
        _ts = (_ts + len(_alaw)) & 0xFFFFFFFF

    _next = _t.monotonic()
    while not state.get("stop"):
        _provider = state.get("provider")
        _src = state.get("src")
        _sock = state.get("sock")
        # Read after src: the bridge stores the sender first.
        _send = state.get("send")
        # A talk's audio goes out only once the camera has answered that its
        # speaker is open: it drops what comes before.  SPEAKERSTART/STOP are
        # sent on the bridge thread to keep all SCTP DATA on one thread; audio
        # is plain SRTP on the media socket (no shared SCTP state) so it is
        # safe to send from here.
        _open = bool(state.get("speaker_open"))
        if _open and not _was_open:
            _ahead = -(-_lead // 20)
        _was_open = _open
        if _open:
            _fill_until = _t.monotonic() + SDES_TALK_FILL_AFTER_S
        _filling = _t.monotonic() < _fill_until
        if _src is not None and _sock is not None and _filling:
            if _tx is None:
                try:
                    _pol = _pls.Policy(
                        key=_b64.b64decode(state["key"]),
                        ssrc_type=_pls.Policy.SSRC_SPECIFIC,
                        ssrc_value=int(state["ssrc"]),
                        srtp_profile=_pls.Policy.SRTP_PROFILE_AES128_CM_SHA1_80,
                    )
                    _pol.allow_repeat_tx = True
                    _tx = _pls.Session(policy=_pol)
                except Exception:
                    return
            if _ahead:
                for _ in range(_ahead):
                    _emit(_silence)
                _ahead = 0
                _next = _t.monotonic()
            _alaw = _silence
            if _open and _provider is not None:
                try:
                    _pcm = _provider()
                except Exception:
                    _pcm = None
                if _pcm is None:
                    _end_talk(state, _provider)
                else:
                    _alaw = pcm_to_alaw(_pcm) or _alaw
            _emit(_alaw)
            # Hold 20 ms pacing for the audio cadence.
            _next += 0.02
            _d = _next - _t.monotonic()
            if _d > 0:
                _t.sleep(_d)
            elif -_d * 1000 >= _lead:
                _next = _t.monotonic()
        else:
            # Idle (no talk on, or no address to send to):
            # tick slowly so the thread does not busy-spin for the whole
            # session lifetime.  A talk that is opening is about to be heard.
            # What is left to repeat is silence, and not the next talk's.
            _copies.clear()
            _t.sleep(0.02 if state.get("want_speaker") else SDES_TALK_PUMP_IDLE_TICK)
            _next = _t.monotonic()

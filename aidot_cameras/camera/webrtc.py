"""WebRTC (DTLS-SRTP) media session, split out of client.py.

Thin wrapper around the aiortc PeerConnection for the A000088/DTLS camera path
(frame delivery, recording, runtime talk-transceiver toggling). Behavior-
preserving; re-exported from client.py.
"""

import asyncio
import logging
import random
from typing import Any, Callable, Optional

from .constants import (
    IOTYPE_USER_IPCAM_SPEAKERSTART,
    IOTYPE_USER_IPCAM_SPEAKERSTART_WEB_RTC_RESP,
    IOTYPE_USER_IPCAM_SPEAKERSTOP,
)
from .protocol import (
    avio_frame,
    SPEAKER_ACK_TIMEOUT_S,
    AvioRequestMixin,
    AvioResponseRouter,
    _StopOnceMixin,
    _speaker_opened,
)
from .sd_playback import _PlaybackControls

_LOGGER = logging.getLogger(__name__)

#: How long stop() waits for the MQTT signaling session to finish.
_STOP_MQTT_WAIT_S = 5.0


def dtls_send_avio(dc: Any, seq: int, cmd: int, payload: bytes = b"") -> None:
    """The one AVIO sender on DTLS: frame ``cmd`` and send it on the data channel.

    Every control command on this transport goes out here - the session's
    commands, and the open's LIVING follow-ups, AUDIOSTART, speaker and
    heartbeat - so the framing cannot drift between them. Raises when the send
    fails; each caller decides what a failure means to it.
    """
    dc.send(avio_frame(seq, cmd, payload))


class WebRTCSession(_PlaybackControls, AvioRequestMixin, _StopOnceMixin):
    """Active WebRTC live-stream session for a liveType=2 AiDot camera.

    Obtain via ``await DeviceClient.async_open_webrtc_stream(...)``.
    Call ``await session.stop()`` when done.
    """

    def __init__(
        self,
        *,
        pc: Any,
        outgoing_q: Any,
        mqtt_fut: Any,
        recorder: Any,
        track_tasks: list,
        dc: Any = None,
        audio_sender: Any = None,
        talk_track: Any = None,
        talk_holder: Any = None,
        responses: Any = None,
        playback_waiter: Any = None,
        playback_end_waiter: Any = None,
        playback: Any = None,
        next_seq: "Optional[Callable[[], int]]" = None,
        device_id: "Optional[str]" = None,
    ) -> None:
        # Which camera this session belongs to, for logging only.
        self._device_id = device_id or "?"
        self._pc = pc
        self._outgoing_q = outgoing_q
        self._mqtt_fut = mqtt_fut
        self._recorder = recorder
        self._track_tasks = track_tasks
        self._dc = dc  # RTCDataChannel for AVIO IOCtrl commands
        # Matches inbound AVIO replies to the commands that asked for them.
        # Created here, not lazily: the DataChannel message handler can
        # dispatch from outside this constructor's thread.
        self._avio_responses = (
            responses if responses is not None else AvioResponseRouter()
        )
        # Two-way audio (talk): the sendrecv audio RTCRtpSender, an idle PCMA talk
        # track, and a mutable {"provider": callable|None} holder the track reads from.
        self._audio_sender = audio_sender
        self._talk_track = talk_track
        self._talk_holder = (
            talk_holder if talk_holder is not None else {"provider": None}
        )
        # Counts the stops, so that a start still waiting for the camera's
        # answer sees that one came; and one start at a time.
        self._talk_stops = 0
        self._talk_opening = asyncio.Lock()
        # SD playback (see sd_playback._PlaybackControls); None for live.
        self._playback_waiter = playback_waiter
        self._playback_end_waiter = playback_end_waiter
        self._sd_playback = playback
        self._sd_seek_count = 0
        # The client's dseq counter (``_next_dseq``), as the app's sendCtrl
        # numbers every control command; a random seq when not given.
        self._next_seq = next_seq or (lambda: random.randint(0, 0x7FFFFFFF))

    def _avio_cmd(self, cmd: int, payload: bytes = b"") -> bool:
        """Send an AVIO IOCtrl command via the DTLS SCTP DataChannel.

        Returns True if the command was dispatched, False if DC not open.
        """
        if self._dc is None:
            return False
        try:
            dtls_send_avio(self._dc, self._next_seq(), cmd, payload)
            return True
        except Exception:
            return False

    @property
    def talk_supported(self) -> bool:
        """True if two-way audio can be used on this session (sender + track present)."""
        return self._talk_track is not None and self._audio_sender is not None

    async def async_start_talk(
        self, pcm_provider: "Callable[[], Optional[bytes]]"
    ) -> bool:
        """Begin two-way audio (push-to-talk): stream viewer->camera audio + open speaker.

        ``pcm_provider()`` is polled once per 20 ms and must return 320 bytes of
        signed-16-bit little-endian PCM @ 8 kHz mono (or ``None``/short for silence);
        aiortc encodes it to PCMA (PT=8) on the wire.

        Mirrors the official app: ``replaceTrack`` enables the otherwise-idle audio
        sender (the app's ``setEnabled(true)``) and we send AVIO SPEAKERSTART (848) to
        open the camera speaker. Returns False if talk isn't available on this session,
        if the camera did not say that its speaker is open, or if the talk was stopped
        meanwhile.
        """
        if not self.talk_supported:
            return False
        # Ask the camera to open its speaker FIRST, and only enable the
        # microphone once it has.  The other order left the mic live and
        # encoding for the whole round trip, so a refused speaker had already
        # been sent viewer audio by the time we detached it.  The verdict is
        # cheap here - 0.01-0.38s measured on an A000088.
        #
        # 8-byte channel=0 payload; the camera answers 851.
        stops = self._talk_stops
        async with self._talk_opening:
            if self._talk_stops != stops:
                return False
            self._talk_holder["provider"] = pcm_provider
            # From the START on, not from its answer: a stop() that comes in
            # between has a speaker to release too.
            self._talk_holder["was_active"] = True
            opened = False
            try:
                opened = await _speaker_opened(
                    self,
                    IOTYPE_USER_IPCAM_SPEAKERSTART,
                    IOTYPE_USER_IPCAM_SPEAKERSTART_WEB_RTC_RESP,
                    SPEAKER_ACK_TIMEOUT_S,
                )
                if opened:
                    try:
                        self._audio_sender.replaceTrack(self._talk_track)
                    except Exception:
                        opened = False
                if opened:
                    self._talk_holder["speaker_open"] = True
                return opened
            finally:
                # Refused, unanswered or cancelled. The STOP is for a START
                # whose answer never came; after a refusal it does nothing.
                if not opened and self._talk_stops == stops:
                    self._end_talk()

    async def async_stop_talk(self) -> bool:
        """End two-way audio: close the camera speaker and stop sending audio.

        Sends AVIO SPEAKERSTOP (849) and detaches the talk track (``replaceTrack(None)``
        - the app's ``setEnabled(false)``: present-but-idle, no RTP, no renegotiation).
        A start that still waits for the camera's answer returns False.
        """
        self._talk_stops += 1
        self._end_talk()
        return True

    def _end_talk(self) -> None:
        self._talk_holder.pop("speaker_open", None)
        self._avio_cmd(IOTYPE_USER_IPCAM_SPEAKERSTOP, b"\x00" * 8)
        try:
            if self._audio_sender is not None:
                self._audio_sender.replaceTrack(None)
        except Exception:
            _LOGGER.debug("swallowed exception in %s", "_end_talk", exc_info=True)
        self._talk_holder["provider"] = None

    def _ice_path(self) -> "Optional[list]":
        """The nominated ICE candidate pair(s), read from aiortc/aioice internals.

        Returns None if nothing is nominated yet.  No public aiortc API exposes
        the selected pair, so this reaches into private attributes; it is fully
        guarded so a library upgrade that renames them degrades to None instead
        of raising.  Each entry gives the local/remote candidate *type*
        (host/srflx/relay/prflx) - the key signal for relay-vs-direct routing.
        """
        pc = self._pc
        transports = (
            getattr(pc, "_RTCPeerConnection__iceTransports", None)
            or getattr(pc, "_iceTransports", None)
            or []
        )
        pairs = []
        for it in transports:
            conn = getattr(it, "_connection", None) or getattr(it, "connection", None)
            nominated = getattr(conn, "_nominated", None) or {}
            for comp, pair in sorted(nominated.items()):
                lc, rc = pair.local_candidate, pair.remote_candidate
                pairs.append(
                    {
                        "component": comp,
                        "local_type": lc.type,
                        "local": f"{lc.host}:{lc.port}",
                        "remote_type": rc.type,
                        "remote": f"{rc.host}:{rc.port}",
                        "transport": lc.transport,
                    }
                )
        return pairs or None

    async def get_stats(self) -> "dict[str, Any]":
        """Best-effort connection-health snapshot for diagnostics.

        Returns the nominated ICE path plus per-direction inbound RTP counters
        (packets received/lost, loss %, jitter).  Never raises: on any failure
        it returns whatever it gathered alongside an ``error`` key, so callers
        (HA diagnostics, the camera_diag CLI) can log it without guarding.
        """
        out: "dict[str, Any]" = {"ice": None, "inbound": []}
        try:
            out["ice"] = self._ice_path()
        except Exception as exc:  # pragma: no cover - private-attr drift
            out["ice_error"] = str(exc)
        try:
            report = await self._pc.getStats()
            for stat in report.values():
                if getattr(stat, "type", None) != "inbound-rtp":
                    continue
                recv = getattr(stat, "packetsReceived", 0) or 0
                lost = getattr(stat, "packetsLost", 0) or 0
                total = recv + max(lost, 0)
                out["inbound"].append(
                    {
                        "kind": getattr(stat, "kind", "?"),
                        "packets_received": recv,
                        "packets_lost": lost,
                        "loss_pct": round(100.0 * lost / total, 2) if total else 0.0,
                        "jitter": getattr(stat, "jitter", None),
                    }
                )
        except Exception as exc:
            out["error"] = str(exc)
        return out

    async def _stop_once(self) -> None:
        # If two-way talk was active this session, RELEASE the camera speaker
        # before closing the PeerConnection: send SPEAKERSTOP(849), idle the track,
        # and give the SCTP DataChannel a brief flush window so the camera actually
        # processes the release.  Otherwise the camera keeps its talk channel bound
        # to this (now-dead) connection and the next app/HA push-to-talk gets 851
        # "mic occupied".  Idempotent (harmless if the speaker was already closed).
        self._talk_stops += 1
        if self.talk_supported and self._talk_holder.get("was_active"):
            try:
                self._end_talk()
                self._talk_holder["was_active"] = False
                await asyncio.sleep(0.4)  # let the DataChannel deliver SPEAKERSTOP
            except Exception:
                _LOGGER.debug("swallowed exception in %s", "_stop_once", exc_info=True)
        for task in self._track_tasks:
            task.cancel()
        if self._recorder is not None:
            try:
                await self._recorder.stop()
            except Exception:
                _LOGGER.debug("swallowed exception in %s", "_stop_once", exc_info=True)
        # Send None sentinel to stop the MQTT session in its thread
        self._outgoing_q.put_nowait(None)
        try:
            await self._pc.close()
        except Exception:
            # aiortc's close can raise part-way (an SSL write the peer refuses);
            # the MQTT session still has to be shut down below.
            _LOGGER.debug("swallowed exception in %s", "_stop_once", exc_info=True)
        try:
            await asyncio.wait_for(self._mqtt_fut, timeout=_STOP_MQTT_WAIT_S)
        except Exception:
            _LOGGER.debug("swallowed exception in %s", "_stop_once", exc_info=True)
        # Last: an MP4 recording is converted from its MPEG-TS capture, which
        # recorder.stop() above closed. The camera is released by now, so the
        # copy holds nothing open; stop() still returns with the file there.
        from .recording import TsCopyRecorder

        if isinstance(self._recorder, TsCopyRecorder):
            await self._recorder.wait_converted()

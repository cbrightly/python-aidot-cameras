"""Ask a camera to play a recording off its own SD card.

The control surface only - the request bytes and the reply decode. Opening a
session the camera will play into is ``async_open_sd_playback`` on the camera
client; this half is pure so it can be tested with no camera in the way.

The request is the vendor app's own encoder,
``AVIOCTRLDEFs$SMsgAVIoctrlPlayRecord.parseContent(IIIIJII)``, as called from
``KVSWebRTCChannel.sdRecordPlay``: 0x18 bytes, little-endian.

    off 0   u32   0 (always 0 in the app's call)
    off 4   u32   command (PLAY_START, PLAY_STOP, ...)
    off 8   u32   param: 0, except PLAY_SEEKTIME, where the app sends a seek
                  counter (1..255, one more per seek)
    off 12  8B    STimeDay, UTC: u16 year, month, day, wday, hour, minute,
                  second; wday is Calendar.DAY_OF_WEEK, Sunday = 1. The record's
                  start, except PLAY_SEEKTIME, where it is the seek target
                  (the record's start plus the offset; KVSWebRTCChannel W2)
    off 20  u8    playback channel, allocated 1..26 by the app
    off 21  u8    the record's event type, as LISTEVENT reported it
    off 22  2B    0

The reply (0x31b) is read the way the app's handler reads it:

    off 0   u32   the command, echoed
    off 4   u32   result channel (the app logs it beside the channel it asked
                  for and acts on neither)
    off 8   u32   the clip length in seconds (the app's GetSDTotalTime)
    off 12  8B    the record's STimeDay, echoed
"""

import asyncio
import dataclasses
import datetime
import logging
import struct
import time
from typing import Any, Callable, NamedTuple, Optional

from .constants import (
    IOTYPE_USER_IPCAM_RECORD_PLAYCONTROL,
    IOTYPE_USER_IPCAM_RECORD_PLAYCONTROL_RESP,
)

_LOGGER = logging.getLogger(__name__)

#: Short names for the playback command ids, for the sdes_open and
#: webrtc_open callers; this module uses the IOTYPE_* names.
RECORD_PLAYCONTROL_REQ_CMD = IOTYPE_USER_IPCAM_RECORD_PLAYCONTROL
RECORD_PLAYCONTROL_RESP_CMD = IOTYPE_USER_IPCAM_RECORD_PLAYCONTROL_RESP

# Values from the vendor enum. START and STOP are the ones exercised on
# hardware (A001064, 2026-10-27); the others are listed so a caller does not
# invent them, not because they are proven.
PLAY_PAUSE = 0x00
PLAY_STOP = 0x01
PLAY_STEPFORWARD = 0x02
PLAY_STEPBACKWARD = 0x03
PLAY_FORWARD = 0x04
PLAY_BACKWARD = 0x05
PLAY_SEEKTIME = 0x06
PLAY_END = 0x07
PLAY_START = 0x10
PLAY_RESUME = 0x11

_PAYLOAD_LEN = 0x18
_REPLY_LEN = 20

_MIN_SD_CHANNEL = 1
_MAX_SD_CHANNEL = 26

#: ``E_CMD_AVIO_CTRL_SESSION_MODE_REQ`` modes (KVSWebRTCChannel's q enum).
SESSION_MODE_LIVING = 1
SESSION_MODE_SD = 2


@dataclasses.dataclass(frozen=True)
class SdPlaybackStart:
    """What an open needs to play a recording instead of streaming live.

    ``request`` is the PLAYCONTROL payload the open sends itself once the camera
    has acknowledged ``session_mode`` on the data channel, before it waits for
    media - because in SD mode the camera sends nothing until it is asked to
    play.
    """

    request: bytes
    session_mode: int = SESSION_MODE_SD
    #: The record being played and its playback channel, for the session's
    #: pause, resume and seek (they name the same record and channel).
    record: Any = None
    sd_channel: int = 1
    #: Go back for the sound a recording sent too fast leaves out.
    whole_sound: bool = False
    #: Write a file that can be played while it grows (RecordingFeed).
    growing: bool = False


class PlaycontrolReply(NamedTuple):
    """What the camera said back to one playback command."""

    command: int
    result_channel: int
    clip_seconds: int
    year: int
    month: int
    day: int
    hour: int
    minute: int
    second: int


def _java_day_of_week(year: int, month: int, day: int) -> int:
    """``Calendar.DAY_OF_WEEK`` for a date: Sunday is 1, Saturday is 7."""
    try:
        return datetime.date(year, month, day).isoweekday() % 7 + 1
    except ValueError:
        return 0


def _record_ymdhms(record: Any) -> "tuple[int, int, int, int, int, int]":
    """A recording's start as (year, month, day, hour, minute, second), in
    the camera's own clock as the listing gave it."""
    return (
        record.year,
        record.month,
        record.day,
        record.hour,
        record.minute,
        record.second,
    )


def _pack_stimeday(
    year: int, month: int, day: int, hour: int, minute: int, second: int
) -> bytes:
    """The 8-byte TUTK STimeDay of a moment, weekday as Java counts it."""
    return struct.pack(
        "<HBBBBBB",
        year,
        month,
        day,
        _java_day_of_week(year, month, day),
        hour,
        minute,
        second,
    )


def playcontrol_payload(
    command: int,
    record: Any,
    *,
    sd_channel: int = 1,
    param: int = 0,
    offset_s: float = 0,
) -> bytes:
    """The 24 bytes for one playback command against one record.

    ``record`` is an ``SdEvent`` (anything with the date fields and ``event``).
    ``offset_s`` moves the time field that many seconds past the record's
    start - the seek target, for PLAY_SEEKTIME. The field holds whole seconds.
    ``sd_channel`` must be 1..26, the range the app allocates; a value outside it
    is a caller bug and raises rather than being clamped, because a silently
    changed channel is a request the camera answers while sending nothing.
    """
    if not _MIN_SD_CHANNEL <= sd_channel <= _MAX_SD_CHANNEL:
        raise ValueError(
            f"sd_channel must be {_MIN_SD_CHANNEL}..{_MAX_SD_CHANNEL}, got {sd_channel}"
        )
    if offset_s < 0:
        raise ValueError(f"offset_s must not be negative, got {offset_s}")
    head = struct.pack("<III", 0, command, param)
    y, mo, d, h, mi, s = _record_ymdhms(record)
    if offset_s:
        t = datetime.datetime(y, mo, d, h, mi, s) + datetime.timedelta(
            seconds=int(offset_s)
        )
        y, mo, d, h, mi, s = t.year, t.month, t.day, t.hour, t.minute, t.second
    when = _pack_stimeday(y, mo, d, h, mi, s)
    tail = struct.pack("<BB", sd_channel, int(getattr(record, "event", 0)) & 0xFF)
    return (
        head
        + when
        + tail
        + b"\x00" * (_PAYLOAD_LEN - len(head) - len(when) - len(tail))
    )


def answers(command: int):
    """A reply match for one playback command: the 0x31b reply echoes it in its
    first word, and every playback command shares that one reply id."""

    def _match(resp: Any) -> bool:
        data = bytes(getattr(resp, "payload", b"") or b"")
        return len(data) >= 4 and struct.unpack_from("<I", data)[0] == command

    return _match


def play_end_waiter(router: Any) -> Any:
    """Listen for the camera's PLAY_END for a session's life: a 0x31b reply
    nobody asked for, sent when the recording has run out. Register it before
    PLAY_START goes out."""
    return router.expect(IOTYPE_USER_IPCAM_RECORD_PLAYCONTROL_RESP, answers(PLAY_END))


def session_mode_of(payload: Optional[bytes]) -> Optional[int]:
    """The mode a SESSION_MODE_RESP (5377) payload reports, or None.

    The 12-byte reply carries it in the third word: 1 after LIVING, 2 after
    SD, on every A001064 run of 2026-10-26/27 and the A000088 of 2026-10-27.
    """
    data = bytes(payload or b"")
    if len(data) < 12:
        return None
    return struct.unpack_from("<I", data, 8)[0]


def session_mode_is(mode: int):
    """A reply match for SESSION_MODE_RESP (5377) reporting ``mode``."""

    def _match(resp: Any) -> bool:
        return session_mode_of(getattr(resp, "payload", None)) == mode

    return _match


def decode_playcontrol_reply(data: Optional[bytes]) -> Optional[PlaycontrolReply]:
    """Read a 0x31b reply, or None if it cannot be read.

    None rather than an exception, for the same reason the listing decode does
    it: a reply with an unexpected shape is ordinary and must not surface as a
    traceback in a media browser.
    """
    if not data or len(data) < _REPLY_LEN:
        return None
    command, result_channel, clip_seconds = struct.unpack("<III", data[:12])
    year, month, day, _wday, hour, minute, second = struct.unpack(
        "<HBBBBBB", data[12:20]
    )
    return PlaycontrolReply(
        command, result_channel, clip_seconds, year, month, day, hour, minute, second
    )


# Peer id fields a playback open announces (generate_webrtc_peer_id).
#: Field 2's first character: the Android app. The firmware of every owned
#: model gives H265, and the second video transceiver recorded H265 is sent
#: to, only to client class 0 or 1; the library's live class (2) gets audio
#: alone from an H265-recording camera (camera/live_view.py).
PLAYBACK_CLIENT_CLASS = 0
#: Field 3, the app's playCmd: LIVE=0, SDCARD=1, PRE_LINK=2.
PLAY_CMD_SDCARD = 1
#: Field 5, the StreamID the firmware logs: the quality, 0 is HD.
PLAYBACK_STREAM = 0

#: The DTLS open's refusal: there, a recording is taken raw into the MPEG-TS
#: recorder, so playback needs a .ts output_path and takes no on_frame or
#: rtsp_push_url (nothing decodes or serves the H265).
DTLS_PLAYBACK_UNSUPPORTED = (
    "SD playback on a DTLS camera records to a .ts output_path only"
    " (no on_frame, no rtsp_push_url)"
)


class _CameraSdPlaybackMixin:
    """Playing a card recording, mixed into CameraMixin."""

    async def async_open_sd_playback(
        self,
        record: Any,
        *,
        on_frame: Any = None,
        output_path: Optional[str] = None,
        max_seconds: Optional[float] = None,
        rtsp_push_url: Optional[str] = None,
        status_callback: Any = None,
        timeout: float = 45.0,
        sd_channel: int = 1,
        whole_sound: bool = False,
        growing: bool = False,
    ) -> Any:
        """Open a session that plays ``record`` instead of the live view.

        ``record`` is an ``SdEvent`` from ``async_get_sd_recordings``. Returns
        the session carrying the recording - an ``SdesSession`` served the way
        a live one is (``output_path``, ``rtsp_push_url``, ``on_frame``), or on
        a DTLS camera a ``WebRTCSession`` recording to ``output_path`` - with the
        camera's answer to PLAY_START from ``await session.playback_reply()``.
        ``async_sd_pause()``, ``async_sd_resume()`` and ``async_sd_seek(s)`` on
        the session control it; ``session.stop()`` ends it.

        Raises ``AidotSdPlaybackUnavailable`` rather than returning the live
        view where it cannot play: an answer with no data channel, or a DTLS
        camera without a ``.ts`` ``output_path`` (over DTLS the recording is
        taken raw into the MPEG-TS recorder; there is no ``on_frame`` decode or
        serve). Played live on all three models (2026-10-27): the A001064 and
        the A001513 over SDES, the A000088 over DTLS.

        ``whole_sound`` is for a recording the camera sends faster than it was
        made (an A001064's from the night: its 60 s in 15 s, with a quarter of
        its sound). With a ``.ts`` ``output_path`` on an SDES camera the
        session then goes back for the rest of the sound, and
        ``playback_ended`` is True only once it is done, after about a minute.
        A recording sent in real time takes no longer than without it.

        ``growing`` makes the ``.ts`` at ``output_path`` one to play while it
        is written: sound (AAC, silence where there is none) and picture side by
        side on the recording's clock from the first second, only ever added
        to. On a DTLS camera it always is.

        The session is not kept alive or reopened: a recording that drops is
        reopened by calling this again. On an SDES camera a session that writes
        a file can go on with another recording
        (``session.async_sd_play_next``). It needs the camera's one
        media slot, so it raises the same error while this client is streaming
        live; ``async_stop_streaming()`` frees it.
        """
        from ..exceptions import AidotSdPlaybackUnavailable

        stream_task = getattr(self, "_stream_task", None)
        if (stream_task is not None and not stream_task.done()) or getattr(
            self, "has_live_session", False
        ):
            # Two sessions on one camera fight for its single media slot: the
            # live view drops, its keepalive reopens it and pushes the
            # playback out, or the playback comes up empty.
            raise AidotSdPlaybackUnavailable(
                "a live stream holds this camera's media slot;"
                " stop it with async_stop_streaming() first"
            )
        start = SdPlaybackStart(
            request=playcontrol_payload(PLAY_START, record, sd_channel=sd_channel),
            record=record,
            sd_channel=sd_channel,
            whole_sound=whole_sound and str(output_path or "").endswith(".ts"),
            growing=growing and str(output_path or "").endswith(".ts"),
        )
        return await self.async_open_webrtc_stream(
            on_frame,
            timeout=timeout,
            output_path=output_path,
            max_seconds=max_seconds,
            status_callback=status_callback,
            rtsp_push_url=rtsp_push_url,
            reuse_peer_id=playback_peer_id(self, sdes=bool(self.is_sdes_camera)),
            _sd_playback=start,
        )


def playback_peer_id(camera: Any, *, sdes: bool) -> str:
    """The peer id a playback open announces, for the SDES or DTLS transport.

    The same for both. A live id (class 2, PRE_LINK) would get audio alone from
    an H265-recording camera.
    """
    return camera.generate_webrtc_peer_id(
        live_type=PLAY_CMD_SDCARD,
        # Field 4, a literal 0 in the app - not the StreamID, which is
        # field 5 (``stream``).
        stream_id=0,
        sdes=sdes,
        device_id=camera.device_id,
        client_class=PLAYBACK_CLIENT_CLASS,
        stream=PLAYBACK_STREAM,
    )


# --- The recording's own clock (SDES) ---------------------------------------
#
# The camera stamps a recording's RTP as if it had been recorded at its live
# frame rate and sends it at that pace: an A001064 night recording made at
# 5 fps (200 ms a frame) went out at 20 fps (50 ms a frame), its 60 s in 15 s,
# and its sound - sent in real time - stopped when the video ran out
# (2026-10-29). The vendor app plays it at the right speed because every
# packet also carries the frame's time in the recording, in an RTP header
# extension the camera adds once the offer names transport-cc and
# rtp-stream-id (OfferUtils.processRtp keeps exactly those two extmap lines;
# the answer then says ``supportRtpExt: 1``). The 11-byte value is a 2-byte
# playback channel, a flag byte (0xf0) and the time in Unix milliseconds, all
# big-endian; all ones marks the end of the recording, on the packets the
# camera sends after its last frame.

#: The two header extensions the vendor app's offer keeps, with the ids this
#: library offers them under.
EXT_TRANSPORT_CC = (
    "http://www.ietf.org/id/draft-holmer-rmcat-transport-wide-cc-extensions-01"
)
EXT_FRAME_TIME = "urn:ietf:params:rtp-hdrext:sdes:rtp-stream-id"
EXT_TRANSPORT_CC_ID = 3
EXT_FRAME_TIME_ID = 4
#: The frame-time value the camera sends once the recording has run out.
FRAME_TIME_END = 0xFFFFFFFFFFFFFFFF

_AUDIO_CLOCKS = {0: 8000, 8: 8000}


def offer_with_frame_times(sdp: str) -> str:
    """``sdp`` asking for the per-frame recording time: both extmap lines in
    every audio and video section, after its mid, and transport-cc feedback
    on each video payload type."""
    extmaps = [
        f"a=extmap:{EXT_TRANSPORT_CC_ID} {EXT_TRANSPORT_CC}",
        f"a=extmap:{EXT_FRAME_TIME_ID} {EXT_FRAME_TIME}",
    ]
    out = []
    kind, pts = "", []
    for line in sdp.split("\r\n"):
        if line.startswith("m="):
            kind = line[2:].split(" ", 1)[0]
            pts = line.split()[3:]
        out.append(line)
        if line.startswith("a=mid:") and kind in ("audio", "video"):
            out.extend(extmaps)
            if kind == "video":
                out.extend(f"a=rtcp-fb:{pt} transport-cc" for pt in pts)
    return "\r\n".join(out)


def rtp_extension(pkt: bytes, ext_id: int) -> "Optional[bytes]":
    """The value of header extension ``ext_id`` in RTP packet ``pkt`` (RFC
    8285, one- or two-byte form), or None. The header is in the clear under
    SRTP, so this reads a packet still encrypted."""
    if len(pkt) < 12 or not pkt[0] & 0x10:
        return None
    off = 12 + 4 * (pkt[0] & 0x0F)
    if len(pkt) < off + 4:
        return None
    profile = int.from_bytes(pkt[off : off + 2], "big")
    end = off + 4 + 4 * int.from_bytes(pkt[off + 2 : off + 4], "big")
    if end > len(pkt):
        return None
    i = off + 4
    while i < end:
        if profile == 0xBEDE:
            b = pkt[i]
            if b == 0:
                i += 1
                continue
            eid, n, i = b >> 4, (b & 0x0F) + 1, i + 1
        elif profile >> 4 == 0x100 and i + 1 < end:
            if pkt[i] == 0:
                i += 1
                continue
            eid, n, i = pkt[i], pkt[i + 1], i + 2
        else:
            return None
        if eid == ext_id:
            return bytes(pkt[i : i + n])
        i += n
    return None


def frame_time_ms(value: "Optional[bytes]") -> "Optional[int]":
    """The recording time (Unix ms) in a frame-time extension value;
    ``FRAME_TIME_END`` at the end of the recording; None if absent."""
    if value is None or len(value) != 11:
        return None
    return int.from_bytes(value[3:11], "big")


class _Pass:
    """One uninterrupted stretch of a stream: from the start, or from a seek."""

    def __init__(self, first_seq: int, floor_ms: int) -> None:
        self.first_seq = first_seq
        self.floor_ms = floor_ms  # what earlier passes have brought already
        self.newest_seq = first_seq
        self.newest_ts = 0
        self.newest_ms = 0
        #: What is added to this pass's sequence numbers and timestamps; None
        #: until something of it is new.
        self.shift: "Optional[tuple[int, int]]" = None


def _signed16(d: int) -> int:
    d &= 0xFFFF
    return d - 0x10000 if d >= 0x8000 else d


class PlaybackClock:
    """The recording's own time on each stream, and one stream out of several
    passes over the recording.

    Fed every packet the playback forwards; keeps one (rtp timestamp, ms)
    pair per change of recording time, per payload type. ``ended`` turns
    True on the first end-of-recording mark. ``timing()`` is what
    ``retime_playback_ts`` needs.

    After a seek the camera goes back in the recording while its sequence
    numbers and timestamps run on. With ``whole_sound``, ``stitch`` passes on
    only what no earlier pass brought, numbered and stamped to follow it;
    without it a caller's own seek is served as the camera sends it.
    """

    def __init__(
        self,
        now: "Callable[[], float]" = time.monotonic,
        *,
        whole_sound: bool = False,
    ) -> None:
        self._whole_sound = whole_sound
        self._pairs: "dict[int, list[tuple[int, int]]]" = {}
        self._passes: "dict[int, list[_Pass]]" = {}
        self._last_out: "dict[int, tuple[int, int, int]]" = {}  # seq, ts, ms
        self._now = now
        self.ended = False
        #: Per kind: the latest recording time passed on.
        self.heads: "dict[str, int]" = {}
        #: Recording times at which a decoder can start, from the first pass.
        self.keyframes: "list[int]" = []
        #: Where the video of the latest pass is, and when its last packet came.
        self.video_at: "Optional[int]" = None
        self.video_came = 0.0
        #: How many seeks the video has landed from.
        self.landings = 0
        #: (recording time, arrival) of the first and last video of pass one.
        self._video_span: "Optional[list[tuple[int, float]]]" = None

    def observe(self, pkt: bytes) -> bool:
        """Note ``pkt``; True if it is an end-of-recording packet (forward
        nothing of those: the recording is over)."""
        if self.end_mark(pkt):
            return True
        self.stitch(pkt)
        return False

    def end_mark(self, pkt: bytes) -> bool:
        """Whether ``pkt`` marks the end of the recording; noted if so."""
        ms = frame_time_ms(rtp_extension(pkt, EXT_FRAME_TIME_ID))
        if ms != FRAME_TIME_END:
            return False
        self.ended = True
        return True

    def stitch(self, pkt: bytes) -> "Optional[bytes]":
        """``pkt`` as it is to be forwarded, or None: an earlier pass over the
        recording brought it already."""
        ms = frame_time_ms(rtp_extension(pkt, EXT_FRAME_TIME_ID))
        if ms is None:
            return pkt
        pt = pkt[1] & 0x7F
        seq, ts = struct.unpack_from("!HI", pkt, 2)
        passes = self._passes.setdefault(pt, [])
        newest = passes[-1] if passes else None
        if newest is None or (self._whole_sound and self._landed(newest, pt, pkt, ms)):
            newest = _Pass(seq, self._last_out[pt][2] if newest else -1)
            passes.append(newest)
        if _signed16(seq - newest.newest_seq) >= 0:
            newest.newest_seq, newest.newest_ts, newest.newest_ms = seq, ts, ms
        # A packet sent again late belongs to the pass it was first sent in.
        of = next(
            (p for p in reversed(passes) if _signed16(seq - p.first_seq) >= 0),
            passes[0],
        )
        kind = "audio" if pt in _AUDIO_CLOCKS else "video"
        if kind == "video":
            self.landings = len(passes) - 1
            # A late packet of an earlier pass says nothing of where this one is.
            if of is newest:
                self._saw_video(ms, first_pass=len(passes) == 1, pkt=pkt)
        if ms <= of.floor_ms:
            return None
        if of is not passes[0]:
            if of.shift is None:
                last_seq, last_ts, last_ms = self._last_out[pt]
                step = round((ms - last_ms) * self._ticks_per_ms(pt))
                of.shift = last_seq + 1 - seq, last_ts + step - ts
            seq = (seq + of.shift[0]) & 0xFFFF
            ts = (ts + of.shift[1]) & 0xFFFFFFFF
            pkt = pkt[:2] + struct.pack("!HI", seq, ts) + pkt[8:]
        last = self._last_out.get(pt)
        if last is None or _signed16(seq - last[0]) > 0:
            self._last_out[pt] = seq, ts, max(ms, last[2] if last else ms)
        self.heads[kind] = max(ms, self.heads.get(kind, ms))
        pairs = self._pairs.setdefault(pt, [])
        if not pairs or pairs[-1][1] != ms:
            pairs.append((ts, ms))
        return pkt

    def newest(self) -> "dict[int, tuple[int, int]]":
        """Per payload type: the camera's sequence number and the recording
        time of the newest packet. Empty when no recording times came."""
        return {
            pt: (passes[-1].newest_seq, passes[-1].newest_ms)
            for pt, passes in list(self._passes.items())
        }

    @staticmethod
    def _landed(newest: _Pass, pt: int, pkt: bytes, ms: int) -> bool:
        """Whether a seek landed between ``newest``'s last packet and this one:
        a later packet that is back in the recording (one out of order is
        earlier in both), or whose sound is further on than its timestamp."""
        seq, ts = struct.unpack_from("!HI", pkt, 2)
        if _signed16(seq - newest.newest_seq) <= 0:
            return False
        if ms < newest.newest_ms:
            return True
        clock = _AUDIO_CLOCKS.get(pt)
        if clock is None:
            return False
        stamped = ((ts - newest.newest_ts) & 0xFFFFFFFF) * 1000 / clock
        return ms - newest.newest_ms - stamped > 20

    def _saw_video(self, ms: int, *, first_pass: bool, pkt: bytes) -> None:
        now = self._now()
        self.video_at, self.video_came = ms, now
        if not first_pass:
            return
        if self._video_span is None:
            self._video_span = [(ms, now), (ms, now)]
        elif ms > self._video_span[1][0]:
            self._video_span[1] = ms, now
        if (not self.keyframes or ms > self.keyframes[-1]) and _opens_a_picture(
            rtp_payload(pkt)
        ):
            self.keyframes.append(ms)

    def _ticks_per_ms(self, pt: int) -> float:
        """RTP ticks per ms of recording, as the first pass had them."""
        pairs = self._pairs[pt]
        (r0, m0), (r1, m1) = pairs[0], pairs[-1]
        if m1 > m0:
            return ((r1 - r0) & 0xFFFFFFFF) / (m1 - m0)
        return _AUDIO_CLOCKS.get(pt, 90000) / 1000

    @property
    def video_speed(self) -> float:
        """How many times faster than it was recorded the first pass's video
        came; 0.0 while that cannot be told."""
        if self._video_span is None:
            return 0.0
        (m0, t0), (m1, t1) = self._video_span
        return (m1 - m0) / 1000 / (t1 - t0) if t1 - t0 > 1.0 else 0.0

    def timing(self) -> "dict[str, tuple[float, float]]":
        """Per stream kind (``"video"``, ``"audio"``): (scale, start_s) - each
        second of RTP time is ``scale`` seconds of recording, and the stream
        starts ``start_s`` after the earliest stream does. Empty when no
        frame times arrived."""
        # One stream per kind: the payload type with the most frame times
        # (a stray second video type would otherwise decide by dict order).
        best: "dict[str, int]" = {}
        for pt, pairs in self._pairs.items():
            kind = "audio" if pt in _AUDIO_CLOCKS else "video"
            if len(pairs) > len(self._pairs.get(best.get(kind, -1), ())):
                best[kind] = pt
        firsts = [self._pairs[pt][0][1] for pt in best.values()]
        if not firsts:
            return {}
        origin = min(firsts)
        out = {}
        for kind, pt in best.items():
            pairs = self._pairs[pt]
            clock = _AUDIO_CLOCKS.get(pt, 90000)
            (r0, m0), (r1, m1) = pairs[0], pairs[-1]
            rtp_s = ((r1 - r0) & 0xFFFFFFFF) / clock
            scale = (m1 - m0) / 1000 / rtp_s if rtp_s > 0 else 1.0
            out[kind] = (scale, (m0 - origin) / 1000)
        return out


# --- The sound of a recording sent faster than real time ---------------------
#
# The camera sends such a recording's sound in real time and stops it when the
# video, four times as fast, has run out: a quarter of it arrives. A seek starts
# both again. Measured on an A001064 over 38 seeks (2026-12-24, 60 s clips made
# at 5 fps): the video lands on the last keyframe at or before the time asked
# for, and the sound starts 2.05-2.09 s after that keyframe, always. So the rest
# of the sound is had by seeking, each time the video is about to run out, to the
# last keyframe whose sound joins what is there.

#: How long after the keyframe a seek lands on the camera's sound starts.
SEEK_SOUND_LAG_MS = 2100
#: A pass that would bring less new sound than this is not made.
_MIN_GAIN_MS = 400
#: What is left without sound when no more passes are made.
_SOUND_SHORT_MS = 1500


def next_sound_seek(
    keyframes: "list[int]", sound_ms: int, end_ms: int, speed: float
) -> "Optional[int]":
    """The keyframe to seek to for the sound after ``sound_ms``, or None when
    what is left is not worth a pass. ``speed`` is how many times faster than
    real time the video comes."""
    if speed <= 1.5 or end_ms - sound_ms < _SOUND_SHORT_MS:
        return None

    def reach(key: int) -> float:
        return key + SEEK_SOUND_LAG_MS + (end_ms - key) / speed

    joins = [k for k in keyframes if k + SEEK_SOUND_LAG_MS <= sound_ms]
    if joins and reach(joins[-1]) >= sound_ms + _MIN_GAIN_MS:
        return joins[-1]
    # Near the end a pass that joins ends before it brings anything new: the
    # next keyframe leaves a gap and still has some.
    for key in keyframes:
        starts = key + SEEK_SOUND_LAG_MS
        if starts > sound_ms:
            gain = min(reach(key), end_ms) - starts
            return key if gain >= _MIN_GAIN_MS else None
    return None


#: How long before a recording's end to go back. The camera ignores a seek once
#: it has reached the end (measured 2026-12-24: two of two), and the picture can
#: run out up to 1.5 s before the length the camera gives.
_TURN_MS = 3500
#: Video this long gone quiet near the end has run out, for a camera that marks
#: no end. Anywhere else it is a stall, or a caller's pause.
_VIDEO_QUIET_S = 1.5
#: How long a seek's first video may take, and all the passes together.
_LANDING_S = 6.0
WHOLE_SOUND_LIMIT_S = 100.0


async def gather_sound(
    seek: "Callable[[int], Any]",
    clock: "PlaybackClock",
    start_ms: int,
    length_s: "Callable[[], int]",
    *,
    device_id: Any = "?",
    limit_s: float = WHOLE_SOUND_LIMIT_S,
    poll_s: float = 0.05,
) -> int:
    """Seek until ``clock`` has the recording's sound as far as it can be had;
    how many seeks it took.

    ``seek`` sends one seek (seconds from the record's start, ``start_ms``) and
    returns the camera's reply; ``length_s`` gives the recording's length, 0
    while the camera has not said. Returns at the end of a recording sent in
    real time without a seek: all of its sound came with it. ``limit_s`` counts
    from the first seek. Whether the recording is over is not said here: that
    is ``clock.ended``, the camera's mark.
    """
    began: "Optional[float]" = None
    seeks, landings, last_key = 0, 0, -1
    sought_at: "Optional[float]" = None
    while began is None or time.monotonic() - began < limit_s:
        await asyncio.sleep(poll_s)
        now = time.monotonic()
        if sought_at is not None:
            if clock.landings > landings:
                sought_at = None  # this pass is under way
                _LOGGER.debug(
                    "camera %s: SD playback: landed at %d ms",
                    device_id,
                    clock.video_at - clock.keyframes[0],
                )
            elif now - sought_at > _LANDING_S:
                break  # the camera did not go back
            continue
        if clock.ended:
            break  # there is no going back from the end
        if clock.video_at is None or not clock.keyframes:
            continue
        sound_ms, length_ms = clock.heads.get("audio"), length_s() * 1000
        turn_ms = clock.keyframes[0] + length_ms - _TURN_MS
        if not length_ms or clock.video_at < turn_ms:
            continue
        if now - clock.video_came > _VIDEO_QUIET_S:
            break
        if sound_ms is None:
            continue
        # A keyframe gone back to once has nothing more to give.
        keys = [k for k in clock.keyframes if k > last_key]
        key = next_sound_seek(keys, sound_ms, turn_ms, clock.video_speed)
        if key is None:
            continue  # nothing more to go back for: this pass runs to the end
        _LOGGER.debug(
            "camera %s: SD playback: sound to %d ms, video at %d: back to the"
            " keyframe at %d (after the first)",
            device_id,
            *(t - clock.keyframes[0] for t in (sound_ms, clock.video_at, key)),
        )
        landings, sought_at, last_key = clock.landings, time.monotonic(), key
        began = began or sought_at
        seeks += 1
        # Whole seconds, rounded up: the camera lands at or before them.
        await seek(max(0, -((start_ms - key) // 1000)))
    if seeks:
        first = clock.keyframes[0]
        _LOGGER.info(
            "camera %s: SD playback: sound up to %.0f of %d s, in %d more passes",
            device_id,
            (clock.heads["audio"] - first) / 1000,
            length_s(),
            seeks,
        )
    return seeks


def record_start_ms(record: Any) -> int:
    """The Unix time in ms a recording's list entry gives (UTC)."""
    start = datetime.datetime(*_record_ymdhms(record), tzinfo=datetime.UTC)
    return int(start.timestamp() * 1000)


# --- A file to play while it is written -------------------------------------
#
# Copied as the camera sends it, a recording's file is put on its own clock only
# when the session stops. To be played before that, every packet is stamped with
# its recording time on the way to ffmpeg, and the sound is encoded, so that the
# muxer can put it beside its picture as it comes. ffmpeg starts each stream at
# its first packet, so the sound is led by 40 ms of silence at the first picture.
# (Telling it by RTCP sender reports moved every picture but the first by one.)

#: Where the timestamps begin, ms: ffmpeg takes an RTP timestamp of 0 for none,
#: and starts the stream at the next one.
_CLOCK_BASE_MS = 1000
#: No sound from the camera for this long, and there is none to wait for.
_SOUNDLESS_S = 4.0
#: 40 ms, as the cameras' own packets.
_SILENCE_MS = 40
_G711_SILENCE = {0: b"\xff", 8: b"\xd5"}


class RecordingFeed:
    """A playback's packets as a growing file wants them: on the recording's
    clock, both streams from the first picture on.

    Takes what ``PlaybackClock`` passes on. ``silence`` (loopback port, payload
    type) is where to send silence when the camera sends no sound: the muxer
    waits for both streams, and would hold the picture back for it. A recording
    sent too fast has its sound behind its picture, and more of it to come from
    the next seek: once it has had any, it is waited for.

    A camera that sends no recording times is taken at its RTP timestamps.
    """

    def __init__(self, now: "Callable[[], float]" = time.monotonic) -> None:
        self._now = now
        self.silence: "Optional[tuple[int, int]]" = None
        self._origin: "Optional[int]" = None  # ms of the first picture
        self._early: "list[tuple[bytes, int, int]]" = []  # sound from before it
        self._linear: "Optional[tuple[int, int]]" = None  # sound: ts in, ts out
        self._sound_ms: "Optional[int]" = None  # sent up to, silence included
        self._picture_ms = 0  # of the newest picture
        self._picture_step = 0  # how long after the one before it came
        self._sound_came = 0.0
        self._sound_seq = 0  # the last number sent
        self._shift: "Optional[int]" = None  # from the camera's numbers to ours
        self._heard = False  # the camera has sent sound
        self._first_video: "Optional[tuple[int, int]]" = None  # ts in, ms
        self._fast = False  # the picture comes faster than it was recorded
        self._untimed: "Optional[dict[int, tuple[int, int]]]" = None

    def _time_of(self, pkt: bytes) -> "Optional[int]":
        """Where in the recording ``pkt`` belongs, ms."""
        ms = frame_time_ms(rtp_extension(pkt, EXT_FRAME_TIME_ID))
        if ms is not None:
            return ms
        pt, ts = pkt[1] & 0x7F, int.from_bytes(pkt[4:8], "big")
        if self._untimed is None:
            if self._origin is not None or pt in _AUDIO_CLOCKS:
                return None  # one without, among others that have it
            _LOGGER.info("SD playback: no recording times; taking the RTP timestamps")
            self._untimed = {}
        # Unwrapped by steps; both streams begin with the first picture.
        last_ts, ticks = self._untimed.get(pt, (ts, 0))
        step = (ts - last_ts) & 0xFFFFFFFF
        ticks += step - 0x100000000 if step >= 0x80000000 else step
        self._untimed[pt] = ts, ticks
        return 1 + max(0, ticks * 1000 // _AUDIO_CLOCKS.get(pt, 90000))

    def take(self, pkt: bytes, port: int) -> "list[tuple[bytes, int]]":
        """What to send for ``pkt``: (packet, loopback port) in order."""
        ms = self._time_of(pkt)
        if ms is None:
            return []  # nothing says where in the recording it belongs
        if pkt[1] & 0x7F in _AUDIO_CLOCKS:
            if self._origin is None:
                self._early = [*self._early[-200:], (pkt, port, ms)]
                return []
            return self._sound(pkt, port, ms)
        first = self._origin is None
        ts_in = int.from_bytes(pkt[4:8], "big")
        if first:
            self._origin, self._sound_came = ms, self._now()
            self._first_video = ts_in, ms
        if ms > self._picture_ms:
            self._picture_step = 0 if first else ms - self._picture_ms
            self._picture_ms = ms
        assert self._first_video is not None
        sent_ms = ((ts_in - self._first_video[0]) & 0xFFFFFFFF) / 90
        if 0 < sent_ms < 0x7FFFFFFF / 90:
            self._fast = ms - self._first_video[1] > 1.5 * sent_ms
        out = [(self._stamp(pkt, self._ts(ms, 90)), port)]
        if first:
            for early in self._early:
                out += self._sound(*early)
            if self._sound_ms is None and self.silence is not None:
                out.append(self._silent(*self.silence, 0))
        return out + self._silence_up_to(ms - 1000)

    def finish(self) -> "list[tuple[bytes, int]]":
        """What makes the sound last as long as the picture, to be sent when no
        more of either comes: silence at its end (the encoder fills what is
        between). A recording sent too fast has 3 to 4 s less sound, and
        a player that takes the two in pieces cannot go on into one without."""
        if self._origin is None or self.silence is None:
            return []
        at = self._picture_ms + self._picture_step - _SILENCE_MS
        if at - (self._sound_ms or self._origin) <= _SILENCE_MS:
            return []
        return [self._silent(*self.silence, at - self._origin)]

    def _ts(self, ms: int, per_ms: int) -> int:
        assert self._origin is not None
        return (ms - self._origin + _CLOCK_BASE_MS) * per_ms

    @staticmethod
    def _stamp(pkt: bytes, ts: int) -> bytes:
        return pkt[:4] + struct.pack("!I", ts & 0xFFFFFFFF) + pkt[8:]

    def _sound(self, pkt: bytes, port: int, ms: int) -> "list[tuple[bytes, int]]":
        assert self._origin is not None
        self._sound_came, self._heard = self._now(), True
        if ms < self._origin or (self._shift is None and ms <= (self._sound_ms or 0)):
            return []  # from before the picture, or silence went out for it
        out = [] if self._sound_ms else [self._silent(port, pkt[1] & 0x7F, 0)]
        seq, was = struct.unpack_from("!HI", pkt, 2)
        if self._shift is None:
            self._shift = self._sound_seq + 1 - seq
        # The camera's times are to 1 ms, its timestamps to the sample.
        ts = self._ts(ms, 8)
        first_in, first_out = self._linear or (was, ts)
        exact = first_out + ((was - first_in) & 0xFFFFFFFF)
        if abs(exact - ts) >= 160:
            first_in, first_out, exact = was, ts, ts
        self._linear = first_in, first_out
        self._sound_ms = max(self._sound_ms or 0, ms)
        seq = (seq + self._shift) & 0xFFFF
        if _signed16(seq - self._sound_seq) > 0:
            self._sound_seq = seq
        pkt = pkt[:2] + struct.pack("!H", seq) + pkt[4:]
        return [*out, (self._stamp(pkt, exact), port)]

    def _silent(self, port: int, pt: int, after_ms: int) -> "tuple[bytes, int]":
        """40 ms of silence, ``after_ms`` after the first picture."""
        assert self._origin is not None
        self._sound_seq = (self._sound_seq + 1) & 0xFFFF
        self._sound_ms = self._origin + after_ms
        ts = self._ts(self._sound_ms, 8)
        head = struct.pack("!BBHII", 0x80, pt, self._sound_seq, ts, 1)
        return head + _G711_SILENCE[pt] * (_SILENCE_MS * 8), port

    def _silence_up_to(self, ms: int) -> "list[tuple[bytes, int]]":
        if self.silence is None or self._now() - self._sound_came < _SOUNDLESS_S:
            return []
        if self._heard and self._fast:
            return []
        assert self._origin is not None
        out: "list[tuple[bytes, int]]" = []
        self._shift = self._linear = None  # sound that comes after it is new
        while (at := (self._sound_ms or self._origin - _SILENCE_MS)) + 80 <= ms:
            out.append(self._silent(*self.silence, at + _SILENCE_MS - self._origin))
        return out


def retime_argv(
    binary: str, src: str, dst: str, timing: "dict[str, tuple[float, float]]"
) -> "list[str]":
    """ffmpeg command that copies ``src`` to ``dst`` with each stream moved
    onto the recording's clock (``PlaybackClock.timing``). An SDES capture's
    G.711 rides a data stream, which takes the audio timing."""

    def setts(scale: float, start_s: float) -> str:
        def at(ts: str) -> str:
            return f"({ts}-START{ts})*{scale:.6f}+{start_s:.6f}/TB"

        return f"setts=pts={at('PTS')}:dts={at('DTS')}"

    argv = [binary, "-hide_banner", "-loglevel", "error", "-nostdin", "-y"]
    # Sound had by seeking comes after all of the video: sort it back in,
    # however far apart they are.
    argv += ["-i", src, "-map", "0", "-c", "copy", "-max_interleave_delta", "0"]
    if "video" in timing:
        argv += ["-bsf:v", setts(*timing["video"])]
    if "audio" in timing:
        argv += ["-bsf:a", setts(*timing["audio"]), "-bsf:d", setts(*timing["audio"])]
    return [*argv, "-f", "mpegts", dst]


# --- DTLS (A000088): the recording's H265 is taken raw ----------------------
#
# aiortc has no H265, and the camera sends a recording it holds as H265 on a
# second video section that only a class 0/1 viewer whose offer names two
# codecs gets (the iOS app's capture against an A000088, 2026-05-02: audio,
# H264 PT 127, H265 PT 98, data channel). The offer names H265 next to H264,
# aiortc keeps its three sections, and the H265 packets - which it would
# discard as unrouted - are taken at its RTP router, assembled into access
# units here and recorded as HEVC. Played on an A000088 on 2026-10-27:
# 2560x1440 HEVC, 0 decode errors, audio continuous.

_NAL_SC = b"\x00\x00\x00\x01"


def offer_with_h265(sdp: str) -> "tuple[str, Optional[int]]":
    """``sdp`` with an H265 payload type added to its video section.

    The firmware's codec decision counts the codecs the offer names
    (u8VideoCodecCnt); only with two does a class 0/1 viewer get the H265
    transceiver. Returns the new SDP and the payload type used (None when
    the offer has no video section or no free dynamic payload type).
    """
    lines = sdp.split("\r\n")
    vi = next((i for i, ln in enumerate(lines) if ln.startswith("m=video ")), None)
    if vi is None:
        return sdp, None
    # Free in EVERY section: the sections share one BUNDLE transport, and the
    # audio section's opus takes 96 in aiortc's offer.
    used = {
        int(t)
        for ln in lines
        if ln.startswith("m=")
        for t in ln.split()[3:]
        if t.isdigit()
    }
    pt = next((p for p in range(96, 128) if p not in used), None)
    if pt is None:
        return sdp, None
    lines[vi] = f"{lines[vi]} {pt}"
    end = next(
        (i for i in range(vi + 1, len(lines)) if lines[i].startswith("m=")),
        len(lines),
    )
    # After the section's last rtpmap/fmtp, or at its end.
    at = max(
        (
            i + 1
            for i in range(vi, end)
            if lines[i].startswith(("a=rtpmap:", "a=fmtp:"))
        ),
        default=end,
    )
    while at > vi + 1 and lines[at - 1] == "":
        at -= 1
    lines.insert(at, f"a=rtpmap:{pt} H265/90000")
    return "\r\n".join(lines), pt


def answer_h265_pt(sdp: str) -> "Optional[int]":
    """The payload type the camera's answer gives H265, or None."""
    for ln in sdp.replace("\r\n", "\n").split("\n"):
        if ln.startswith("a=rtpmap:") and " H265/" in ln.upper().replace(
            "HEVC", "H265"
        ):
            head = ln[len("a=rtpmap:") :].split(" ", 1)[0]
            if head.isdigit():
                return int(head)
    return None


def rtp_payload(pkt: bytes) -> bytes:
    """The payload of RTP packet ``pkt``: b"" if it has none."""
    off = 12 + 4 * (pkt[0] & 0x0F)
    if pkt[0] & 0x10:
        if len(pkt) < off + 4:
            return b""
        off += 4 + 4 * int.from_bytes(pkt[off + 2 : off + 4], "big")
    return pkt[off:]


def _opens_a_picture(payload: bytes) -> bool:
    """Whether an H264 or H265 RTP payload is where a decoder can start."""
    if starts_h265_stream(payload):
        return True
    if len(payload) < 4:
        return False
    t = payload[0] & 0x1F  # an H265 header's low bits never read as 5 or 7
    if t == 24:
        t = payload[3] & 0x1F
    elif t == 28:
        t = payload[1] & 0x1F if payload[1] & 0x80 else 0
    return t in (5, 7)


def _h265_header_ok(b0: int, b1: int) -> bool:
    return b0 & 0x81 == 0 and b1 & 0x07 >= 1


def starts_h265_stream(payload: bytes) -> bool:
    """Whether an RTP payload (RFC 7798) opens an H265 stream: a VPS, SPS or
    PPS, or an IRAP slice - alone, first in an aggregation packet, or as the
    start of a fragmentation unit.

    Strict on purpose: it is what the DTLS tap learns an unnamed payload type
    from, and a two-byte header check alone also passes H264 FU-A packets.
    """
    if len(payload) < 3 or not _h265_header_ok(payload[0], payload[1]):
        return False
    t = (payload[0] >> 1) & 0x3F
    if 32 <= t <= 34 or 16 <= t <= 21:
        return True
    if t == 48 and len(payload) >= 6:
        return (
            _h265_header_ok(payload[4], payload[5])
            and 32 <= (payload[4] >> 1) & 0x3F <= 34
        )
    if t == 49:
        return bool(payload[2] & 0x80) and 16 <= payload[2] & 0x3F <= 21
    return False


def answer_h265_parameter_sets(sdp: str, pt: Optional[int]) -> "list[bytes]":
    """VPS, SPS and PPS the answer carries out of band for ``pt``
    (``a=fmtp:<pt> sprop-vps=...;sprop-sps=...;sprop-pps=...``), in that
    order; empty when it carries none."""
    import base64

    if pt is None:
        return []
    out = []
    for ln in sdp.replace("\r\n", "\n").split("\n"):
        if not ln.startswith(f"a=fmtp:{pt} "):
            continue
        params = dict(
            kv.strip().split("=", 1)
            for kv in ln.split(" ", 1)[1].split(";")
            if "=" in kv
        )
        for key in ("sprop-vps", "sprop-sps", "sprop-pps"):
            for b64 in filter(None, params.get(key, "").split(",")):
                try:
                    out.append(base64.b64decode(b64))
                except Exception:
                    continue
    return out


class SeqReorder:
    """Puts one RTP stream back in sequence order, waiting a little for gaps.

    A packet the camera resends after a NACK arrives after the ones that
    followed it; the access-unit assembler takes packets in order, so they
    are held here until the gap fills or ``max_wait_s`` passes, then handed
    on in order (a gap given up on reaches the assembler as a gap, and its
    unit is handed on damaged). ``push`` returns what is ready; ``flush``
    returns the rest at the end.
    """

    #: Most packets held; past this the oldest gap is given up at once.
    MAX_HELD = 1500

    def __init__(self, max_wait_s: float = 0.3) -> None:
        self.max_wait_s = max_wait_s
        self._next: "Optional[int]" = None
        self._held: "dict[int, tuple[float, Any]]" = {}
        self.late = 0  # arrived after its gap was given up

    def push(self, seq: int, item: Any, now: float) -> "list":
        if self._next is None:
            self._next = seq
        if (seq - self._next) & 0x8000:  # before the next expected one
            self.late += 1
            return []
        self._held.setdefault(seq, (now, item))
        return self._release(now)

    def _release(self, now: float) -> "list":
        out = []
        while True:
            while self._next in self._held:
                out.append(self._held.pop(self._next)[1])
                self._next = (self._next + 1) & 0xFFFF
            if not self._held:
                return out
            oldest = min(t for t, _ in self._held.values())
            if now - oldest < self.max_wait_s and len(self._held) < self.MAX_HELD:
                return out
            # Give up on the gap: carry on from the earliest packet held.
            self._next = min(self._held, key=lambda s: (s - self._next) & 0xFFFF)

    def flush(self) -> "list":
        out = []
        while self._held:
            if self._next not in self._held:
                self._next = min(self._held, key=lambda s: (s - self._next) & 0xFFFF)
            out.append(self._held.pop(self._next)[1])
            self._next = (self._next + 1) & 0xFFFF
        return out


class H265AccessUnits:
    """RTP payloads (RFC 7798) in, Annex B access units out.

    ``feed`` takes one packet's sequence number, RTP timestamp, marker bit and
    payload, and returns the access units it completed as
    ``(bytes, rtp_timestamp, is_keyframe)`` - the shape the DTLS recorder's
    video queue takes. A unit with a sequence gap in it is handed on with
    what arrived (``damaged`` counts them): every later frame up to the next
    keyframe refers to it, so dropping it made all of those undecodable - an
    A000088 playback lost 122 frames to one lost packet (2026-10-29), where
    the decoder conceals a damaged frame and carries on. ``keep_damaged=False``
    drops them instead (``dropped``). ``parameter_sets`` (from the answer's
    fmtp) go in front of a keyframe that does not carry its own VPS.
    """

    def __init__(
        self,
        parameter_sets: "Optional[list[bytes]]" = None,
        *,
        keep_damaged: bool = True,
    ) -> None:
        self.parameter_sets = list(parameter_sets or [])
        self.keep_damaged = keep_damaged
        self._ts: "Optional[int]" = None
        self._nals: "list[bytes]" = []
        self._fu: "Optional[bytearray]" = None
        self._last_seq: "Optional[int]" = None
        self._broken = False
        self.dropped = 0
        self.damaged = 0
        # The camera sends a recording's last frame twice, under a new
        # timestamp (A000088, 2026-10-30): a decoder then sees the same picture
        # order count twice. A unit identical to the one before is not handed
        # on (``repeats`` counts them).
        self.repeats = 0
        self._last_unit: "Optional[bytes]" = None

    def _emit(self) -> "list[tuple[bytes, int, bool]]":
        out = []
        if self._fu is not None:
            self._broken = True  # a fragment never finished
            if self.keep_damaged and len(self._fu) > 2:
                self._nals.append(bytes(self._fu))  # what arrived of it
        keep = not self._broken or self.keep_damaged
        if self._nals and keep and self._ts is not None:
            types = [(n[0] >> 1) & 0x3F for n in self._nals if n]
            kf = any(16 <= t <= 21 for t in types)
            nals = self._nals
            if kf and 32 not in types and self.parameter_sets:
                nals = self.parameter_sets + nals
            unit = b"".join(_NAL_SC + n for n in nals)
            if unit == self._last_unit:
                self.repeats += 1
            else:
                out.append((unit, self._ts, kf))
                self._last_unit = unit
                if self._broken:
                    self.damaged += 1
        elif self._nals or self._broken:
            self.dropped += 1
        self._nals, self._fu, self._broken = [], None, False
        return out

    def feed(
        self, seq: int, ts: int, marker: bool, payload: bytes
    ) -> "list[tuple[bytes, int, bool]]":
        out = []
        missing = 0
        if self._last_seq is not None:
            missing = (seq - self._last_seq - 1) & 0xFFFF
        gap = missing != 0
        if self._ts is not None and ts != self._ts:
            # A unit in hand that never saw its marker lost at least its last
            # packet; one already emitted at its marker lost nothing. Whatever
            # else went missing is the head of this new unit (its VPS/SPS, or
            # the first slice of a keyframe), so it is not handed on either.
            pending = bool(self._nals) or self._fu is not None
            if gap and pending:
                self._broken = True
            out += self._emit()
            if missing > (1 if pending else 0):
                self._broken = True
        elif gap:
            self._broken = True
            self._fu = None
        self._last_seq, self._ts = seq, ts
        if len(payload) >= 2:
            t = (payload[0] >> 1) & 0x3F
            if t < 48:
                self._nals.append(bytes(payload))
            elif t == 48:  # aggregation packet
                i = 2
                while i + 2 <= len(payload):
                    n = struct.unpack_from("!H", payload, i)[0]
                    if n == 0 or i + 2 + n > len(payload):
                        self._broken = True  # truncated or corrupt: the rest is lost
                        break
                    self._nals.append(bytes(payload[i + 2 : i + 2 + n]))
                    i += 2 + n
            elif t == 49 and len(payload) >= 3:  # fragmentation unit
                fu = payload[2]
                if fu & 0x80:
                    hdr = bytes([(payload[0] & 0x81) | ((fu & 0x3F) << 1), payload[1]])
                    self._fu = bytearray(hdr + payload[3:])
                elif self._fu is not None:
                    self._fu += payload[3:]
                else:
                    self._broken = True
                if fu & 0x40 and self._fu is not None:
                    self._nals.append(bytes(self._fu))
                    self._fu = None
        if marker:
            out += self._emit()
        return out


class _PlaybackControls:
    """Pause, resume, seek, the PLAY_START reply and the end of play, on
    either session type.

    The session sets ``_sd_playback`` (the SdPlaybackStart it was opened with,
    or None for live), ``_playback_waiter``, ``_playback_end_waiter`` and
    ``_sd_seek_count``, and has ``async_avio_request``.
    """

    _sd_playback: Any = None
    _playback_waiter: Any = None
    #: The camera's 0x31b reply carrying PLAY_END, unasked: the app's
    #: KVSWebRTCChannel (sswitch_e) takes it as the end of the recording and
    #: calls reciveStreamEnd. None for live.
    _playback_end_waiter: Any = None
    _sd_seek_count = 0
    #: True while an SDES session goes back for a recording's sound
    #: (``whole_sound``).
    gathering_sound = False

    #: Whether ``async_sd_play_next`` can be called now. An SdesSession says
    #: when (sd_next._PlayNext); a DTLS camera's session never can.
    can_play_next = False

    async def async_sd_play_next(self, record: Any, **_file: Any) -> None:
        """Play another recording on this session, on an SDES camera
        (``sd_next._PlayNext``). Not on a DTLS camera: there each recording
        takes a session of its own."""
        from ..exceptions import AidotSdPlaybackUnavailable

        raise AidotSdPlaybackUnavailable("this session plays one recording only")

    async def async_sd_finish(self, *, hold_s: float = 10.0) -> None:
        """Finish the recording's file and keep the session, on an SDES camera
        (``sd_next._PlayNext``)."""
        from ..exceptions import AidotSdPlaybackUnavailable

        raise AidotSdPlaybackUnavailable("this session plays one recording only")

    #: ``async_sd_finish`` has ended the recording; there is none to control.
    _between = False

    @property
    def playback_ended(self) -> bool:
        """True once the camera has marked the end of the recording this
        session plays (False for live, and before the end)."""
        waiter = self._playback_end_waiter
        return bool(waiter is not None and waiter.answered)

    async def playback_reply(self, timeout: float = 10.0):
        """The camera's RECORD_PLAYCONTROL reply to the open's PLAY_START.

        An ``AvioResponse`` (its payload reads with
        ``decode_playcontrol_reply``), or None for a live session or a camera
        that did not answer in time.

        It arrives after the recording has started: 6.1-6.2 s after PLAY_START
        on an A001064, in four of four runs on 2026-10-27, when the session
        opens in SD mode. A wait that times out keeps listening, so asking
        again later still gets a reply that came late.
        """
        if self._playback_waiter is None:
            return None
        return await self._playback_waiter.result(timeout, keep=True)

    async def _sd_control(self, command: int, *, param=0, offset_s=0, timeout=8.0):
        """Send one RECORD_PLAYCONTROL for this session's record; its reply.

        A ``PlaycontrolReply``, or None: a live session, or no answer in time.
        Replies are matched on the playback command they echo, so a late reply
        to PLAY_START or to another control is never taken for this one.
        """
        start = self._sd_playback
        if start is None or start.record is None or self._between:
            return None
        resp = await self.async_avio_request(  # type: ignore[attr-defined]
            IOTYPE_USER_IPCAM_RECORD_PLAYCONTROL,
            playcontrol_payload(
                command,
                start.record,
                sd_channel=start.sd_channel,
                param=param,
                offset_s=offset_s,
            ),
            response_cmd=IOTYPE_USER_IPCAM_RECORD_PLAYCONTROL_RESP,
            timeout=timeout,
            # Every playback command's reply has the one AVIO id; take only
            # the one that echoes this command.
            match=answers(command),
        )
        return decode_playcontrol_reply(bytes(resp.payload)) if resp else None

    async def async_sd_pause(self):
        """Pause the recording this session plays (PLAY_PAUSE)."""
        return await self._sd_control(PLAY_PAUSE)

    async def async_sd_resume(self):
        """Resume a paused recording (PLAY_RESUME).

        The camera makes up for the pause: it sends as many seconds of the
        recording as the pause lasted without pacing them, then goes on at
        normal speed. Whoever shows the media live gets that rush. A seek to
        the second it paused at resumes without it, but starts at the keyframe
        before that second. Read in the A001513's firmware (V3.01.03); the
        other two models have the same code or text.
        """
        return await self._sd_control(PLAY_RESUME)

    async def async_sd_seek(self, offset_s: float):
        """Play from ``offset_s`` seconds into the recording (PLAY_SEEKTIME).

        As the app sends it: the time field is the record's start plus the
        offset, and ``param`` a counter that goes up by one per seek, 1..255.
        """
        if self._sd_playback is None:
            return None
        self._sd_seek_count = self._sd_seek_count % 255 + 1
        return await self._sd_control(
            PLAY_SEEKTIME, param=self._sd_seek_count, offset_s=offset_s
        )

"""Publish RTP straight into go2rtc over RTSP - no ffmpeg in the media path.

See ``docs/DESIGN-direct-publish.md``.  Everything here is stdlib-only and
thread-based: the SDES bridge and the DTLS tap both live on threads already,
and the publish is a byte pump.

Pieces:

* :class:`RtspPublisher` - a blocking RTSP *publish* client (OPTIONS ->
  ANNOUNCE -> SETUP... -> RECORD, TCP-interleaved RTP, OPTIONS keepalive).
  Written against go2rtc 1.9.14's server: it accepts TCP-interleaved publish
  only, binds the i-th ``m=`` line to interleaved channel ``2*i``, uses the
  FIRST codec of each line, and drops a publisher idle for 15 s.
* :class:`RtpTimeline` - owns a track's outgoing sequence numbers and
  timestamps, repairing the camera's timestamp jumps.
* :func:`publish_sdp_from_serve_sdp` - turns the narrowed loopback SDP that the
  SDES serve ffmpeg reads today into an ANNOUNCE body.
* :class:`LoopbackRtpPublisher` - a drop-in for the SDES serve ffmpeg
  ``subprocess.Popen``: it reads the same loopback ports and exposes
  ``poll/wait/terminate/kill/returncode/pid/stderr``, so the SDES open's
  lifecycle code works unchanged.
* :func:`dtls_rtp_publish_run` - the DTLS serve's publish when the
  destination is ``rtsp://``.
* :class:`PublishSink` - what both publishers share: the AAC track, the video
  media clock it follows, the in-sync HLS TS and the AAC stats.
"""

from __future__ import annotations

import base64
import collections
import logging
import os
import queue as _queue
import random
import re
import select
import socket
import struct
import subprocess
import threading
import time
from typing import Callable, Deque, List, Optional, Tuple
from urllib.parse import unquote, urlsplit, urlunsplit

from .aac_track import (
    AAC_CLOCK_RATE,
    PCMA_RATE,
    AacTrack,
    _signed32,
    aac_fmtp,
    make_aac_track,
)
from .protocol import _repeat_log_level, is_resent_video_frame, loss_patience
from .agc import (  # re-exported: the publishers' callers and tests use these names here
    AlawAgc as AlawAgc,
    _alaw_encode as _alaw_encode,
    _alaw_to_linear as _alaw_to_linear,
    _db2amp as _db2amp,
    alaw_gain_table as alaw_gain_table,
)
from .rtp_h264 import H264Depacketizer

from .. import settings
from ..exceptions import RtspPublishError
from ..g711 import ALAW_TO_ULAW, ULAW_TO_ALAW

_LOGGER = logging.getLogger(__name__)

#: Env switch for the whole feature. On by default since 1.0.0rc44; set it to
#: 0 to turn the feature off (see direct_publish_enabled below).
ENV_DIRECT_PUBLISH = "AIDOT_DIRECT_PUBLISH"
#: go2rtc drops an idle publisher after 15 s; any OPTIONS resets that.
KEEPALIVE_S = 5.0
#: Per-request handshake timeout (go2rtc uses 5 s on its side too).
REQUEST_TIMEOUT_S = 5.0
#: Packets held while the RTSP handshake is still running, so the first
#: keyframe of a cold open is not lost. ~4 s of a 1 Mbit/s camera.
PREROLL_MAX_PACKETS = 1500
#: Packets a gap in a camera's opening burst may hold back, in place of the
#: usual 500: the burst alone is an estimated 700 on an A001513.
START_MAX_PACKETS = 2000
#: RTP payload budget for the DTLS H.264 packetizer.
H264_MTU = 1200
#: The largest backward step of a video track's unwrapped position treated as
#: a genuine re-send; a bigger one is a new timestamp base, not a re-send.
RESENT_MAX_BACK_S = 5.0

#: Wall-time window of (arrival, camera time) samples the steered clock keeps.
STEER_RATE_WINDOW_S = 20.0
#: Window span (wall seconds) needed before the steered clock learns a rate.
STEER_RATE_MIN_S = 6.0
#: Camera-time separation needed between the two least-late envelope points.
STEER_RATE_MIN_CAM_S = 1.0
#: Clamp for the learned rate (wall seconds per camera second). A camera clock
#: outside these bounds is not tracked; real cameras measure 0.9998-1.0002
#: once re-sent frames are dropped.
STEER_RATE_BOUNDS = (0.8, 1.25)
#: Wall-time window over which the steered clock takes its latency floor.
STEER_FLOOR_WINDOW_S = 10.0
#: Time constant (wall seconds) for easing the steered output onto its target.
STEER_PHASE_TAU_S = 3.0
#: Latency above the floor that counts as an uncovered gap (a steered snap).
STEER_SNAP_S = 2.5
#: How long latency must stay above the floor by more than STEER_SNAP_S before
#: it counts as an uncovered gap (a covered stall's backlog drains sooner, or
#: keeps falling and restarts the hold).
STEER_SNAP_HOLD_S = 1.0
#: A fall in latency this large while a snap is pending means a covered backlog
#: is draining; it restarts the snap hold.
STEER_DRAIN_S = 0.1

#: Exit codes this module reports through the Popen-compatible surface.
#: A requested stop reports like a signal death (negative), which is what
#: ``_classify_ffmpeg_exit`` already treats as the expected teardown exit.
EXIT_TERMINATED = -15
EXIT_KILLED = -9
EXIT_FAILED = 1


_OFF = ("0", "false", "no", "off")


def direct_publish_enabled(stream_settings=None) -> bool:
    """On unless the camera's ``stream_settings`` or ``AIDOT_DIRECT_PUBLISH``
    turns it off (``settings.read`` decides which wins).

    The default since 1.0.0rc44: validated on every model since rc28, the soak
    since 2026-10-04 ran it, and the AAC track and the in-sync HLS stream are
    built on it. An ``rtsp://`` push still needs a server that accepts an
    ANNOUNCE (go2rtc); anything else keeps the ffmpeg serve regardless.
    """
    return settings.read(ENV_DIRECT_PUBLISH, overrides=stream_settings)


def is_publishable_url(url: Optional[str]) -> bool:
    """Only ``rtsp://`` / ``rtsps://``-less plain RTSP destinations are published."""
    return bool(url) and str(url).lower().startswith("rtsp://")


def _publish_gap_warn_s() -> float:
    """Seconds without a frame to publish before saying so; 0 disables."""
    return settings.read("AIDOT_PUBLISH_GAP_WARN_S")


#: A gap the camera caused (it sent nothing, or only frames already served) is
#: a WARNING only from this long. Below it, it is INFO: measured through Home
#: Assistant (docs/DESIGN-direct-publish.md, open question 5) every such gap
#: was the camera - 1.00 to 2.51 s, the publish itself 0.00-0.01 s of it -
#: and nothing here can shorten it. Longer than any measured one, a freeze a
#: viewer certainly saw, it is worth a WARNING whoever caused it.
_CAMERA_GAP_WARN_S = 3.0


# --------------------------------------------------------------------------- #
# SDP                                                                          #
# --------------------------------------------------------------------------- #


class PublishTrack:
    """One ``m=`` line of the publish: kind, payload type, clock rate."""

    __slots__ = ("clock_rate", "codec", "index", "kind", "pt")

    def __init__(self, kind: str, pt: int, clock_rate: int, codec: str, index: int):
        self.kind = kind
        self.pt = pt
        self.clock_rate = clock_rate
        self.codec = codec
        self.index = index

    @property
    def channel(self) -> int:
        """The interleaved RTP channel go2rtc binds this track to."""
        return 2 * self.index

    def __repr__(self) -> str:  # pragma: no cover - debugging aid
        return (
            f"PublishTrack({self.kind}, pt={self.pt}, {self.codec}/{self.clock_rate},"
            f" ch={self.channel})"
        )


_STATIC_PTS = {0: ("PCMU", 8000), 8: ("PCMA", 8000)}

#: (wire pt, announced pt) -> the table that converts the payload between the
#: two static G.711 types.
_G711_CONVERT = {(0, 8): ULAW_TO_ALAW, (8, 0): ALAW_TO_ULAW}


def publish_sdp_from_serve_sdp(
    serve_sdp: str,
    kinds: Tuple[str, ...] = ("video", "audio"),
) -> Tuple[str, List[PublishTrack], List[int]]:
    """ANNOUNCE body + tracks from the loopback SDP the serve ffmpeg would read.

    Returns ``(sdp, tracks, loopback_ports)`` where ``loopback_ports[i]`` is the
    UDP port the bridge sends track ``i`` to.

    Per ``m=`` line only the first payload type is kept (go2rtc uses only the
    first codec anyway; the SDES open narrows to one before launch). Ports,
    ``c=``, ``a=crypto``, ``a=rtcp-mux`` and direction attributes are dropped -
    a ``sendonly`` media would be read by go2rtc as a backchannel - and an
    ``a=control:trackID=N`` is added for SETUP. Media whose kind is not in
    ``kinds`` are left out entirely (an audio line that was never narrowed to
    the payload type the camera sends must not be announced).
    """
    sessions: List[str] = []
    medias: List[dict] = []
    cur: Optional[dict] = None
    for raw in serve_sdp.replace("\r\n", "\n").split("\n"):
        line = raw.strip()
        if not line:
            continue
        if line.startswith("m="):
            parts = line[2:].split()
            if len(parts) < 4:
                raise ValueError(f"malformed m= line: {line!r}")
            cur = {
                "kind": parts[0],
                "port": int(parts[1]),
                "pt": int(parts[3]),
                "attrs": [],
            }
            if parts[0] in kinds:
                medias.append(cur)
            continue
        if cur is None:
            if line[:2] in ("v=", "o=", "s=", "t="):
                sessions.append(line)
            continue
        if line.startswith("a="):
            cur["attrs"].append(line)
    if not medias:
        raise ValueError("serve SDP has no media")

    out = ["v=0"]
    have = {s[:2] for s in sessions}
    out.append(
        next((s for s in sessions if s.startswith("o=")), "o=- 0 0 IN IP4 127.0.0.1")
    )
    out.append(next((s for s in sessions if s.startswith("s=")), "s=aidot"))
    out.append("c=IN IP4 127.0.0.1")
    if "t=" in have:
        out.append(next(s for s in sessions if s.startswith("t=")))
    else:
        out.append("t=0 0")

    tracks: List[PublishTrack] = []
    ports: List[int] = []
    for i, m in enumerate(medias):
        pt = m["pt"]
        rtpmap = None
        fmtp = None
        for a in m["attrs"]:
            mm = re.match(r"a=rtpmap:(\d+)\s+([^/\s]+)/(\d+)", a)
            if mm and int(mm.group(1)) == pt:
                rtpmap = (mm.group(2), int(mm.group(3)), a)
            mf = re.match(r"a=fmtp:(\d+)\s", a)
            if mf and int(mf.group(1)) == pt:
                fmtp = a
        if rtpmap is None:
            if pt not in _STATIC_PTS:
                raise ValueError(f"no rtpmap for dynamic payload type {pt}")
            codec, rate = _STATIC_PTS[pt]
            rtpmap_line = f"a=rtpmap:{pt} {codec}/{rate}"
        else:
            codec, rate, rtpmap_line = rtpmap
        out.append(f"m={m['kind']} 0 RTP/AVP {pt}")
        out.append(rtpmap_line)
        if fmtp:
            out.append(fmtp)
        out.append(f"a=control:trackID={i}")
        tracks.append(PublishTrack(m["kind"], pt, rate, codec.upper(), i))
        ports.append(m["port"])
    return "\r\n".join(out) + "\r\n", tracks, ports


def _free_dynamic_pt(tracks: List[PublishTrack]) -> int:
    """The first dynamic payload type from 97 that no track uses."""
    used = {t.pt for t in tracks}
    return next(pt for pt in range(97, 128) if pt not in used)


def append_aac_media(sdp: str, track: PublishTrack) -> str:
    """Append the AAC track's media section to an ANNOUNCE body."""
    return sdp + (
        f"m=audio 0 RTP/AVP {track.pt}\r\n"
        f"a=rtpmap:{track.pt} MPEG4-GENERIC/{AAC_CLOCK_RATE}\r\n"
        f"a=fmtp:{track.pt} {aac_fmtp()}\r\n"
        f"a=control:trackID={track.index}\r\n"
    )


def build_publish_sdp(tracks: List[PublishTrack], fmtp: Optional[dict] = None) -> str:
    """ANNOUNCE body for tracks built in-process (the DTLS path)."""
    fmtp = fmtp or {}
    now = int(time.time())
    out = [
        "v=0",
        f"o=- {now} {now} IN IP4 127.0.0.1",
        "s=aidot",
        "c=IN IP4 127.0.0.1",
        "t=0 0",
    ]
    for t in tracks:
        out.append(f"m={t.kind} 0 RTP/AVP {t.pt}")
        out.append(f"a=rtpmap:{t.pt} {t.codec}/{t.clock_rate}")
        if t.pt in fmtp:
            out.append(f"a=fmtp:{t.pt} {fmtp[t.pt]}")
        out.append(f"a=control:trackID={t.index}")
    return "\r\n".join(out) + "\r\n"


# --------------------------------------------------------------------------- #
# RTP                                                                          #
# --------------------------------------------------------------------------- #


def parse_rtp(pkt: bytes) -> Optional[Tuple[int, bool, int, int, bytes]]:
    """``(pt, marker, seq, ts, payload)`` or None for a non-RTP datagram.

    CSRCs, header extensions and padding are stripped: the publisher rebuilds
    a plain 12-byte header.
    """
    if len(pkt) < 12 or (pkt[0] >> 6) != 2:
        return None
    b0, b1, seq, ts = struct.unpack_from("!BBHI", pkt, 0)
    pt = b1 & 0x7F
    if 72 <= pt <= 79:
        return None  # RTCP (SR/RR/SDES/BYE/APP collide with PT 72-76)
    off = 12 + 4 * (b0 & 0x0F)
    if b0 & 0x10:
        if len(pkt) < off + 4:
            return None
        ext_words = struct.unpack_from("!H", pkt, off + 2)[0]
        off += 4 + 4 * ext_words
    end = len(pkt)
    if b0 & 0x20 and end > off:
        end -= pkt[-1]
    if end < off:
        return None
    return pt, bool(b1 & 0x80), seq, ts, pkt[off:end]


#: Fixed RTP header (V=2, no padding/extension/CSRC) and the RTSP interleaved
#: prefix (``$``, channel, length), compiled once for the per-packet path.
_RTP_HEADER = struct.Struct("!BBHII")
_INTERLEAVED_PREFIX = struct.Struct("!BBH")


def build_rtp(pt: int, marker: bool, seq: int, ts: int, ssrc: int, payload) -> bytes:
    return _RTP_HEADER.pack(
        0x80,
        (0x80 if marker else 0) | (pt & 0x7F),
        seq & 0xFFFF,
        ts & 0xFFFFFFFF,
        ssrc & 0xFFFFFFFF,
    ) + bytes(payload)


class RtpTimeline:
    """Outgoing sequence/timestamp owner for one track.

    Packets that share an input timestamp share an output timestamp (one
    video frame = one timestamp). A new input timestamp advances the output:

    * ``camera``  - by the camera's delta, always (wrap-aware);
    * ``arrival`` - by the arrival-clock delta since the previous frame;
    * ``hybrid``  - by the camera's delta when ``0 < delta <= max_step_s``,
      else by the arrival-clock delta.  This keeps the camera's even frame
      spacing and still absorbs the A001513's ~1.7 s backward step every
      ~30 s (the reason the ffmpeg serve stamps by arrival today).
    * ``steered`` - camera time (the camera step as hybrid picks it) times a
      rate learned from the least-late frames: over ``STEER_RATE_WINDOW_S``
      the frame with the smallest latency in each half of the window gives
      one envelope point, and the rate is the wall/camera slope between the
      two.  A frame that arrives late (a delivery stall, a cold-start
      backlog) was captured earlier than it arrived, so it keeps its camera
      spacing and never moves the rate.  The output eases onto that target
      with time constant ``STEER_PHASE_TAU_S``.  Latency more than
      ``STEER_SNAP_S`` above the recent floor that persists for
      ``STEER_SNAP_HOLD_S`` is an uncovered gap and snaps; a backlog that
      drains sooner, or keeps draining (latency falling by more than
      ``STEER_DRAIN_S`` restarts the hold), was a covered stall and keeps its
      camera spacing.
      This keeps the camera's even spacing while the output runs at real
      time, for a camera whose clock does not.

    The output never steps backward and always advances by at least one tick
    on a new input timestamp. ``repairs`` counts arrival substitutions (and
    steered snaps).
    """

    def __init__(
        self,
        clock_rate: int,
        *,
        policy: str = "hybrid",
        max_step_s: float = 3.0,
        clock: Callable[[], float] = time.monotonic,
    ):
        self.clock_rate = clock_rate
        self.policy = policy
        self.max_step = int(max_step_s * clock_rate)
        self._clock = clock
        self.ssrc = random.getrandbits(32)
        self._seq = random.getrandbits(16)
        self._out_ts = random.getrandbits(31)
        self._last_in: Optional[int] = None
        self._last_arrival = 0.0
        #: Ticks from the zero of the clock ``start_at`` shares between tracks
        #: to the last output timestamp.
        self._since_zero = 0
        #: (place on that clock in s, wall time it is the place at) the next
        #: input goes on from; None while the camera's own clock is followed.
        self._start: Optional[Tuple[float, float]] = None
        # steered state: arrival anchor, output and camera position (s since
        # the anchor), learned rate, the target the output eases onto, the
        # base the first learned rate rebases from, (arrival, camera s,
        # latency) samples, the previous frame's latency, and a pending snap
        # (when its hold began, the floor latency went over, by how much it
        # went over, and the latency the hold last restarted from).
        self._anchor = 0.0
        self._out_s = 0.0
        self._cam_s = 0.0
        self._rate = 1.0
        self._learned = False
        self._target_s = 0.0
        self._base_target = 0.0
        self._window: Deque[Tuple[float, float, float]] = collections.deque()
        self._last_lat = 0.0
        self._pend_since: Optional[float] = None
        self._pend_floor: Optional[float] = None
        self._pend_jump = 0.0
        self._pend_min = 0.0
        self.repairs = 0
        self.packets = 0

    def start_at(self, place_s: float, now: float) -> None:
        """The next input comes from another clock (a new camera session): it
        says nothing about how far the output should move. It goes to
        ``place_s`` on a clock shared with the publish's other tracks, moved on
        by the time since ``now``. Sequence numbers, SSRC and the output
        timestamps carry on. Not for ``steered``, whose output is a position
        eased towards a target of its own."""
        assert self.policy != "steered"
        self._start = (place_s, now)

    def place(self, now: float) -> float:
        """Where on the shared clock this track is at ``now``."""
        if self._last_in is None:
            return 0.0
        return self._since_zero / self.clock_rate + now - self._last_arrival

    def stamp(self, in_ts: int, arrival: Optional[float] = None) -> Tuple[int, int]:
        """``(seq, ts)`` for the next packet carrying camera timestamp ``in_ts``."""
        now = self._clock() if arrival is None else arrival
        in_ts &= 0xFFFFFFFF
        start, self._start = self._start, None
        if start is not None:
            to = round((start[0] + now - start[1]) * self.clock_rate)
        if self._last_in is None:
            self._last_in, self._last_arrival = in_ts, now
            self._anchor = now
            self._window.append((now, 0.0, 0.0))
            if start is not None:
                self._since_zero = to
        elif in_ts != self._last_in or start is not None:
            d = _signed32(in_ts - self._last_in)
            by_arrival = max(1, round((now - self._last_arrival) * self.clock_rate))
            if start is not None:
                step = max(1, to - self._since_zero)
            elif self.policy == "steered":
                step = self._steer(d, now)
            elif 0 < d <= self.max_step:
                step = d
            else:
                step = by_arrival
                self.repairs += 1
            self._out_ts = (self._out_ts + step) & 0xFFFFFFFF
            self._since_zero += step
            self._last_in, self._last_arrival = in_ts, now
        self._seq = (self._seq + 1) & 0xFFFF
        self.packets += 1
        return self._seq, self._out_ts

    def _steer(self, d: int, now: float) -> int:
        """The steered output step, in ticks, for a new input timestamp that
        moved by ``d`` ticks and arrived at ``now``."""
        if 0 < d <= self.max_step:
            cam_step = d / self.clock_rate
        else:
            # A repair advances the target by exactly the wall gap.
            cam_step = (now - self._last_arrival) / self._rate
            self.repairs += 1
        dt = now - self._last_arrival
        self._cam_s += cam_step
        window = self._window
        while window and now - window[0][0] > STEER_RATE_WINDOW_S:
            window.popleft()
        if (
            self._pend_since is None
            and window
            and now - window[0][0] >= STEER_RATE_MIN_S
        ):
            self._learn_rate(now, cam_step)
        self._target_s += cam_step * self._rate
        lat_now = (now - self._anchor) - self._target_s
        floor = min(
            (lat for a, _, lat in window if now - a <= STEER_FLOOR_WINDOW_S),
            default=self._last_lat,
        )
        floor_used = self._pend_floor if self._pend_since is not None else floor
        over = lat_now - floor_used > STEER_SNAP_S
        if over and self._pend_since is None:
            self._pend_since, self._pend_floor = now, floor
            self._pend_jump = lat_now - floor
            self._pend_min = lat_now
        elif over and lat_now - self._last_lat > STEER_SNAP_S:
            # Another gap while the snap is pending: add its own excess.
            self._pend_jump += lat_now - self._last_lat
        elif over and lat_now < self._pend_min - STEER_DRAIN_S:
            # Latency is still falling: a covered backlog is draining, so
            # restart the hold. After an uncovered gap latency stays flat.
            self._pend_since, self._pend_min = now, lat_now
        if over and now - self._pend_since >= STEER_SNAP_HOLD_S:
            # An uncovered gap: capture stopped, so move onto the floor by the
            # excess measured at the gap itself. Latency measured later has
            # been advanced at the provisional rate across the gap and hold.
            jump = self._pend_jump
            self._target_s += jump
            self._base_target += jump
            self.repairs += 1
            step_s = self._target_s - self._out_s
            window.clear()
            self._pend_since = None
            self._pend_floor = None
        else:
            if not over and self._pend_since is not None:
                # The backlog drained: it was a covered stall.
                self._pend_since = None
                self._pend_floor = None
                window.clear()
            paced = cam_step * self._rate
            ease = min(1.0, dt / STEER_PHASE_TAU_S)
            step_s = paced + (self._target_s - paced - self._out_s) * ease
        step = max(1, round(step_s * self.clock_rate))
        self._out_s += step / self.clock_rate
        self._last_lat = (now - self._anchor) - self._target_s
        window.append((now, self._cam_s, self._last_lat))
        return step

    def _learn_rate(self, now: float, cam_step: float) -> None:
        """Re-derive the steered rate from the least-late sample in each half
        of the window; the first rate learned rebases the target."""
        window = self._window
        mid = window[0][0] + (now - window[0][0]) / 2
        rate = self._rate
        a = b = None
        for s in window:
            key = s[0] - s[1] * rate
            if s[0] < mid:
                if a is None or key < a[0] - a[1] * rate:
                    a = s
            elif b is None or key < b[0] - b[1] * rate:
                b = s
        if a is None or b is None or b[1] - a[1] <= STEER_RATE_MIN_CAM_S:
            return
        lo, hi = STEER_RATE_BOUNDS
        self._rate = min(max((b[0] - a[0]) / (b[1] - a[1]), lo), hi)
        if not self._learned:
            self._learned = True
            self._target_s = self._base_target + (self._cam_s - cam_step) * self._rate


# --------------------------------------------------------------------------- #
# RTSP publish client                                                          #
# --------------------------------------------------------------------------- #


def redact_url(url: str) -> str:
    """The URL with any password replaced, for logs."""
    try:
        parts = urlsplit(url)
        if parts.password is None:
            return url
        netloc = f"{parts.username}:***@{parts.hostname}"
        if parts.port:
            netloc += f":{parts.port}"
        return urlunsplit((parts.scheme, netloc, parts.path, parts.query, ""))
    except Exception:
        return "<url>"


class RtspPublisher:
    """Blocking RTSP publish client. Not reconnecting: the owner decides.

    ``connect()`` runs the handshake; ``send_rtp()`` is thread-safe; any socket
    error marks the publisher dead (``error`` says why) and every later send
    raises :class:`RtspPublishError`.
    """

    def __init__(
        self,
        url: str,
        sdp: str,
        tracks: List[PublishTrack],
        *,
        timeout: float = REQUEST_TIMEOUT_S,
        keepalive_s: float = KEEPALIVE_S,
        user_agent: str = "python-aidot-cameras",
    ):
        parts = urlsplit(url)
        if parts.scheme.lower() != "rtsp" or not parts.hostname:
            raise ValueError(f"not an rtsp:// URL: {redact_url(url)}")
        self._host = parts.hostname
        self._port = parts.port or 554
        netloc = parts.hostname + (f":{parts.port}" if parts.port else "")
        # The request URI never carries credentials.
        self.url = urlunsplit(("rtsp", netloc, parts.path, parts.query, ""))
        self._auth = None
        if parts.username is not None:
            cred = f"{unquote(parts.username)}:{unquote(parts.password or '')}"
            self._auth = "Basic " + base64.b64encode(cred.encode()).decode()
        self.sdp = sdp
        self.tracks = tracks
        self._timeout = timeout
        self._keepalive_s = keepalive_s
        self._ua = user_agent
        self._sock: Optional[socket.socket] = None
        #: Set by close(), and checked by connect() at each step, so a close
        #: that lands while the handshake is still running wins: the handshake
        #: tears itself down instead of leaving an orphaned publish in go2rtc.
        self._closed = False
        self._cseq = 0
        self._session: Optional[str] = None
        self._lock = threading.Lock()
        self._rbuf = b""
        self._dead = threading.Event()
        self.error: Optional[str] = None
        self._last_tx = 0.0
        self._reader: Optional[threading.Thread] = None
        self.bytes_sent = 0
        self.packets_sent = 0

    # -- handshake ----------------------------------------------------------- #

    def connect(self) -> None:
        sock = socket.create_connection((self._host, self._port), timeout=self._timeout)
        sock.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
        with self._lock:
            if self._closed:
                sock.close()
                raise RtspPublishError("publisher closed before it connected")
            self._sock = sock
        try:
            self._request("OPTIONS", self.url)
            self._request(
                "ANNOUNCE",
                self.url,
                {"Content-Type": "application/sdp"},
                self.sdp.encode(),
            )
            for t in self.tracks:
                hdrs = {
                    "Transport": "RTP/AVP/TCP;unicast;interleaved="
                    f"{t.channel}-{t.channel + 1};mode=record"
                }
                _st, rh, _b = self._request(
                    "SETUP", f"{self.url.rstrip('/')}/trackID={t.index}", hdrs
                )
                if self._session is None and "session" in rh:
                    self._session = rh["session"].split(";")[0].strip()
            self._request("RECORD", self.url, {"Range": "npt=0.000-"})
            if self._closed:
                raise RtspPublishError("publisher closed during the handshake")
        except Exception:
            self._close_sock()
            raise
        self._last_tx = time.monotonic()
        self._reader = threading.Thread(
            target=self._read_loop, name="aidot-rtsp-publish-rx", daemon=True
        )
        self._reader.start()

    def _request(self, method, uri, headers=None, body=b""):
        self._cseq += 1
        lines = [
            f"{method} {uri} RTSP/1.0",
            f"CSeq: {self._cseq}",
            f"User-Agent: {self._ua}",
        ]
        if self._auth:
            lines.append(f"Authorization: {self._auth}")
        if self._session:
            lines.append(f"Session: {self._session}")
        for k, v in (headers or {}).items():
            lines.append(f"{k}: {v}")
        if body:
            lines.append(f"Content-Length: {len(body)}")
        msg = ("\r\n".join(lines) + "\r\n\r\n").encode() + body
        assert self._sock is not None
        self._sock.sendall(msg)
        status, rh, rbody = self._read_response()
        if status != 200:
            raise RtspPublishError(f"{method} answered {status}")
        return status, rh, rbody

    def _read_response(self):
        """Read one RTSP response, skipping any interleaved frames before it."""
        assert self._sock is not None
        deadline = time.monotonic() + self._timeout
        while True:
            while self._rbuf[:1] == b"$":
                if len(self._rbuf) < 4:
                    break
                n = struct.unpack_from("!H", self._rbuf, 2)[0]
                if len(self._rbuf) < 4 + n:
                    break
                self._rbuf = self._rbuf[4 + n :]
            head, sep, rest = self._rbuf.partition(b"\r\n\r\n")
            if sep and not self._rbuf.startswith(b"$"):
                text = head.decode("latin-1").split("\r\n")
                m = re.match(r"RTSP/\d\.\d\s+(\d{3})", text[0])
                if not m:
                    raise RtspPublishError(f"bad RTSP status line {text[0]!r}")
                hdrs = {}
                for ln in text[1:]:
                    k, _, v = ln.partition(":")
                    hdrs[k.strip().lower()] = v.strip()
                clen = int(hdrs.get("content-length", "0") or 0)
                if len(rest) >= clen:
                    self._rbuf = rest[clen:]
                    return int(m.group(1)), hdrs, rest[:clen]
            left = deadline - time.monotonic()
            if left <= 0:
                raise RtspPublishError("timed out waiting for the RTSP server")
            self._sock.settimeout(left)
            chunk = self._sock.recv(65536)
            if not chunk:
                raise RtspPublishError("the RTSP server closed the connection")
            self._rbuf += chunk

    # -- media --------------------------------------------------------------- #

    @property
    def alive(self) -> bool:
        return self._sock is not None and not self._dead.is_set()

    def send_rtp(self, track: PublishTrack, pkt: bytes) -> None:
        self._send_raw(_INTERLEAVED_PREFIX.pack(0x24, track.channel, len(pkt)) + pkt)
        self.packets_sent += 1
        self.bytes_sent += len(pkt)

    def keepalive_due(self, now: Optional[float] = None) -> bool:
        return ((now or time.monotonic()) - self._last_tx) >= self._keepalive_s

    def send_keepalive(self) -> None:
        """OPTIONS - go2rtc answers it and it resets the 15 s idle deadline.

        The reply is consumed by the reader thread; never block on it here.
        """
        self._cseq += 1
        lines = [f"OPTIONS {self.url} RTSP/1.0", f"CSeq: {self._cseq}"]
        if self._auth:
            lines.append(f"Authorization: {self._auth}")
        if self._session:
            lines.append(f"Session: {self._session}")
        self._send_raw(("\r\n".join(lines) + "\r\n\r\n").encode())

    def _send_raw(self, data: bytes) -> None:
        if self._dead.is_set() or self._sock is None:
            raise RtspPublishError(self.error or "publisher is closed")
        with self._lock:
            try:
                self._sock.settimeout(self._timeout)
                self._sock.sendall(data)
            except OSError as exc:
                self._mark_dead(f"send failed: {exc}")
                raise RtspPublishError(self.error) from exc
            self._last_tx = time.monotonic()

    def _read_loop(self) -> None:
        """Drain whatever the server sends; EOF or error marks us dead.

        go2rtc sends nothing but keepalive replies on a publish connection, and
        closes it when the target stream does not exist (after answering
        RECORD) or when go2rtc stops - both show up here as EOF.
        """
        sock = self._sock
        while sock is not None and not self._dead.is_set():
            try:
                r, _, _ = select.select([sock], [], [], 0.5)
                if not r:
                    continue
                data = sock.recv(65536)
            except (OSError, ValueError) as exc:
                self._mark_dead(f"receive failed: {exc}")
                return
            if not data:
                self._mark_dead(
                    "the RTSP server closed the publish (does the stream exist"
                    " in go2rtc?)"
                )
                return

    def _mark_dead(self, why: str) -> None:
        if not self._dead.is_set():
            self.error = why
            self._dead.set()

    def close(self, teardown: bool = True) -> None:
        """Idempotent and never raises: it runs in every owner's cleanup, and
        can race a handshake that is aborting on another thread (which clears
        ``_sock``) - so it works on ONE reference taken under the lock."""
        with self._lock:
            self._closed = True
            sock = self._sock
        if sock is None:
            self._mark_dead(self.error or "closed")
            return
        if teardown and not self._dead.is_set():
            try:
                self._cseq += 1
                msg = (
                    f"TEARDOWN {self.url} RTSP/1.0\r\nCSeq: {self._cseq}\r\n"
                    + (f"Session: {self._session}\r\n" if self._session else "")
                    + "\r\n"
                )
                with self._lock:
                    sock.settimeout(1.0)
                    sock.sendall(msg.encode())
            except (OSError, ValueError):
                pass
        self._mark_dead(self.error or "closed")
        self._close_sock()

    def _close_sock(self) -> None:
        with self._lock:
            sock, self._sock = self._sock, None
        if sock is not None:
            try:
                sock.shutdown(socket.SHUT_RDWR)
            except OSError:
                pass
            try:
                sock.close()
            except OSError:
                pass


# --------------------------------------------------------------------------- #
# Reordering                                                                   #
# --------------------------------------------------------------------------- #


#: How long the answers to a gap given up on may still come in.
_GAP_ANSWERS_S = 3.0


class RtpReorderBuffer:
    """Put one track's RTP back into sequence order before it is published.

    The SDES bridge forwards packets in arrival order, and NACK retransmits
    arrive late by design. go2rtc does not reorder a publisher's packets (its
    H.264 depacketizer is marker-driven), so a late packet would corrupt the
    frame it belongs to. The serve ffmpeg reordered for us
    (``-reorder_queue_size 500 -max_delay 500000``); this is its replacement,
    with the same defaults.

    In-order packets pass straight through with no added latency. A gap holds
    later packets until it fills or the oldest held packet has waited
    ``max_delay_s``; then the gap is skipped. Packets older than what has
    already been released are dropped and counted: ``duplicate`` when that
    sequence number was already released (or is held), ``late`` when it was
    not - it arrived after its gap was given up on (``skipped``). A jump of
    more than ``reset_span`` resynchronises (a new sender, not a gap).

    ``patient_start`` (video, whose losses the bridge asks for again) holds a
    gap in a sender's opening burst for longer and behind more packets: see
    ``protocol.loss_patience``.

    The two used to be one count, ``late``: a session whose network delivered
    about 94% of its packets twice reported 12969 late, which reads as loss
    but was harmless. Only ``late`` and ``skipped`` are media the viewer
    missed.
    """

    def __init__(
        self,
        max_delay_s: float = 0.5,
        max_packets: int = 500,
        reset_span: int = 3000,
        late_run_resync: int = 50,
        patient_start: bool = False,
    ):
        self.patient_start = patient_start
        self._began: Optional[float] = None  # the sender's first packet
        self.max_delay_s = max_delay_s
        self.max_packets = max_packets
        self.reset_span = reset_span
        self.late_run_resync = late_run_resync
        self._next: Optional[int] = None
        self._ssrc: Optional[int] = None
        self._late_run = 0
        self._held: dict = {}  # seq -> (item, arrival)
        # The last reset_span sequence numbers released, so a packet behind
        # the release point can be told apart: a copy of one of them is a
        # duplicate, anything else is late. Older ones are beyond reset_span
        # and resync anyway.
        self._released: set = set()
        self._released_order: Deque[int] = collections.deque()
        # The gap given up on last (its first number, the one after it, when).
        self._gave_up: Optional[Tuple[int, int, float]] = None
        self.late = 0
        self.duplicate = 0
        self.skipped = 0
        self.resyncs = 0

    @staticmethod
    def _delta(a: int, b: int) -> int:
        d = (a - b) & 0xFFFF
        return d - 0x10000 if d >= 0x8000 else d

    def push(self, seq: int, item, arrival: float, ssrc: Optional[int] = None) -> list:
        """Queue one packet; return the items now releasable, in order.

        A new ``ssrc`` is a new sender with its own numbering: resync. (The
        SDES bridge does exactly this on one port - TUTK SFrames numbered from
        its own counter, then the camera's SRTP with random sequence numbers.)
        A long run of consecutive packets behind the release point (late or
        duplicate) can only be the same thing without an SSRC change, so it
        resyncs too.
        """
        if ssrc is not None and ssrc != self._ssrc:
            first = self._ssrc is None
            self._ssrc = ssrc
            if not first:
                self._began = arrival
                return self._resync(seq, item)
        if self._next is None:
            self._next = seq
            self._began = arrival
        d = self._delta(seq, self._next)
        if d < 0:
            if -d > self.reset_span:
                self._began = arrival
                return self._resync(seq, item)
            if seq in self._released:
                self.duplicate += 1
            else:
                self.late += 1
                if self._answers_a_gap(seq, arrival):
                    return []
            self._late_run += 1
            if self._late_run >= self.late_run_resync:
                return self._resync(seq, item)
            return []
        self._late_run = 0
        if d > self.reset_span:
            self._began = arrival
            return self._resync(seq, item)
        if seq in self._held:
            self.duplicate += 1
            return []
        self._held[seq] = (item, arrival)
        out = self._drain()
        if len(self._held) > self.max_packets and not (
            len(self._held) <= START_MAX_PACKETS and self._starting()
        ):
            out += self._skip_gap(arrival)
        return out

    def _answers_a_gap(self, seq: int, now: float) -> bool:
        """Is late ``seq`` of the gap just given up on? It was asked for, and
        the camera sends such a gap again as one run: no new numbering."""
        if self._gave_up is None or now - self._gave_up[2] > _GAP_ANSWERS_S:
            return False
        first, after, _ = self._gave_up
        return self._delta(seq, first) >= 0 > self._delta(seq, after)

    def _starting(self) -> bool:
        """Did the gap being waited for open in the sender's first seconds?"""
        return self._patience() > self.max_delay_s

    def _patience(self) -> float:
        if not self.patient_start or self._began is None:
            return self.max_delay_s
        since = min(a for _, a in self._held.values())
        return max(self.max_delay_s, loss_patience(self._began, since))

    def expire(self, now: float) -> list:
        """Release past a gap whose oldest held packet waited too long."""
        out: list = []
        while (
            self._held
            and now - min(a for _, a in self._held.values()) >= self._patience()
        ):
            out += self._skip_gap(now)
        return out

    def _drain(self) -> list:
        out = []
        while self._next in self._held:
            out.append(self._held.pop(self._next)[0])
            self._note_released(self._next)
            self._next = (self._next + 1) & 0xFFFF
        return out

    def _note_released(self, seq: int) -> None:
        self._released.add(seq)
        self._released_order.append(seq)
        if len(self._released_order) > self.reset_span:
            self._released.discard(self._released_order.popleft())

    def _skip_gap(self, now: float) -> list:
        nxt = self._next
        first = min(self._held, key=lambda sq: self._delta(sq, nxt))
        self.skipped += self._delta(first, nxt)
        self._gave_up = nxt, first, now
        self._next = first
        return self._drain()

    def _resync(self, seq, item) -> list:
        self.resyncs += 1
        self._late_run = 0
        held = sorted(self._held.items(), key=lambda kv: self._delta(kv[0], self._next))
        self._held.clear()
        # A new numbering: what the old one released says nothing about it.
        self._released.clear()
        self._released_order.clear()
        for sq, _ in held:
            self._note_released(sq)
        self._note_released(seq)
        self._next = (seq + 1) & 0xFFFF
        self._gave_up = None
        return [*(it for _, (it, _a) in held), item]


# --------------------------------------------------------------------------- #
# Popen-compatible SDES publisher                                              #
# --------------------------------------------------------------------------- #


class _PublisherLog:
    """Stands in for ``Popen.stderr``: bounded, non-blocking, EOF-at-once.

    ``_start_serve_stderr_drain`` reads lines until EOF - it gets EOF
    immediately and exits. ``SdesSession.stop`` reads the whole thing for its
    exit log, which gets the publisher's own diagnostic lines.
    """

    def __init__(self, maxlines: int = 40):
        self._lines: Deque[str] = collections.deque(maxlen=maxlines)
        self._closed = False

    def add(self, line: str) -> None:
        self._lines.append(line)

    def tail(self) -> List[str]:
        return list(self._lines)

    def readline(self, *_a) -> bytes:
        return b""

    def __iter__(self):
        return iter(())

    def read(self, *_a) -> bytes:
        if self._closed:
            return b""
        return ("\n".join(self._lines) + ("\n" if self._lines else "")).encode()

    def close(self) -> None:
        self._closed = True


class FrameGaps:
    """Gaps between published video frames, and what each one was made of.

    A viewer sees a stall as a gap between frames. One 1.63 s gap was measured
    in a 30 min soak and never explained; so the worst gap per session is kept,
    and a notable one is named when it happens, so a repeat can be attributed
    rather than guessed at.

    A gap has three quite different causes and a bare warning could not tell
    them apart: nothing arrived from the camera, what arrived was dropped (the
    wait for a decodable keyframe, or a presentation time already served), or
    the publish itself blocked. So all three are measured, FOR THIS GAP:

    * ``idle``    - last publish -> the FIRST frame to arrive after it. Not the
      last frame before this one: this camera family re-sends runs of
      already-served timestamps (40.75% of frames, bursts of up to 41, about
      twice a second - see ``is_resent_video_frame``), so a silence normally
      ENDS in a resend burst. Timing to the last arrival would read that as
      "frames were arriving", which is the misattribution this exists to stop.
    * ``blocked`` - time spent sending since the last publish. Dequeue time is
      not arrival time: while a send blocks, frames pile up unread and their
      wait is charged to nobody.
    * the two drop counts, as DELTAS over the gap. As session totals they carry
      no information about the gap in front of you - the keyframe wait can only
      happen before the first publish, so it would print a constant from
      startup forever, and the resend count reaches the thousands.
    """

    def __init__(self, device_id: str = "?", label: str = "direct publish") -> None:
        self._device_id = device_id
        self._label = label
        self._warn_s = _publish_gap_warn_s()
        self._last_frame: Optional[float] = None
        self._first_arrival: Optional[float] = None
        self.max_gap = 0.0
        self.count = 0
        self.skipped_pre_keyframe = 0
        self.dropped_resent = 0
        self._blocked = 0.0
        self._gap_skipped = 0
        self._gap_dropped = 0
        # First-loud counters, one per severity, so a camera gap that came
        # first cannot use up the line a later gap of our own deserves.
        self._warned = 0
        self._informed = 0

    def arrived(self) -> None:
        """A frame came off the queue (published or not)."""
        if self._first_arrival is None:
            self._first_arrival = time.monotonic()

    def skipped(self) -> None:
        """A frame was dropped while waiting for the first keyframe."""
        self.skipped_pre_keyframe += 1
        self._gap_skipped += 1

    def dropped(self) -> None:
        """A frame was dropped as a presentation time already served."""
        self.dropped_resent += 1
        self._gap_dropped += 1

    def blocked(self, seconds: float) -> None:
        """Time spent inside a send that belongs to the current gap."""
        self._blocked += seconds

    def published(self, now: float, send_s: float, queue=None) -> None:
        """A frame was published at ``now``; its own send took ``send_s``.
        ``queue`` is the frame queue, sized only for a gap warning."""
        last = self._last_frame
        if last is not None:
            gap = now - last
            if gap > self.max_gap:
                self.max_gap = gap
            if self._warn_s and gap >= self._warn_s:
                idle = max(0.0, (self._first_arrival or now) - last)
                self.count += 1
                # Ours when the publish itself held most of the gap; else the
                # camera's (silence, or a run of frames already served). A
                # camera gap is INFO below _CAMERA_GAP_WARN_S - the A000088
                # family sends gappy video fleet-wide, and a WARNING nobody
                # can act on teaches people to ignore the log. Each severity
                # is said once per session and DEBUG after that.
                ours = self._blocked >= 0.5 * gap
                if ours or gap >= _CAMERA_GAP_WARN_S:
                    level = _repeat_log_level(self._warned, loud=logging.WARNING)
                    self._warned += 1
                else:
                    level = _repeat_log_level(self._informed, loud=logging.INFO)
                    self._informed += 1
                _LOGGER.log(
                    level,
                    "camera %s: %s: %.2f s without a"
                    " frame to publish (queue %d; %.2f s idle waiting"
                    " for one to arrive, %.2f s inside the publish,"
                    " %d skipped waiting for a keyframe, %d dropped"
                    " as already served; largest gap so far %.2f s)",
                    self._device_id,
                    self._label,
                    gap,
                    queue.qsize() if queue is not None else 0,
                    idle,
                    self._blocked,
                    self._gap_skipped,
                    self._gap_dropped,
                    self.max_gap,
                )
        self._last_frame = now
        # This frame's own send belongs to the NEXT gap: the gap above is
        # measured to `now`, which precedes it.
        self._first_arrival = None
        self._blocked = send_s
        self._gap_skipped = 0
        self._gap_dropped = 0


#: The AAC keys of a publish's stats, each 0 when the publish has no AAC track.
AAC_STAT_KEYS = (
    "aac_frames",
    "aac_seconds",
    "aac_silence_samples",
    "aac_trimmed_samples",
    "aac_reanchors",
    "aac_align_ms",
)


class PublishSink:
    """What both direct publishers do beside forwarding the camera's media.

    ``dtls_rtp_publish_run`` packetizes access units and
    ``LoopbackRtpPublisher`` forwards the SDES bridge's packets as they come
    (it never rebuilds frames to dedupe them: on a lossy link that would turn
    each lost packet into a frozen frame). Both then tell this object what
    they published, and it owns:

    * the video media clock - the published video timestamps' unwrapped steps
      since the first, which the AAC pacer's cold-start alignment follows and
      the in-sync HLS TS stamps video with;
    * the AAC track - fed the conditioned A-law with the timestamp the PCMA
      track got, and ticked for idle fill beside video, each packet sent
      after the A-law track;
    * the in-sync HLS TS (``ts_session``) - its video access units and its
      AAC frames, the latter on their own clock (samples since the track's
      first frame);
    * the AAC stats and the end-of-publish summary.

    A failed AAC send is not raised: the publisher has marked itself dead, and
    both publishers' loops end the publish on ``pub.alive`` (or on the next
    send of their own, which fails the same way). The rest of that batch is
    not sent, and the TS is not fed the frame that did not go out.
    """

    def __init__(
        self,
        device_id: str = "?",
        *,
        ts_session=None,
        video_clock_rate: int = 90000,
    ) -> None:
        self.device_id = device_id
        self.ts_session = ts_session
        self.video_clock_rate = video_clock_rate
        self.aac: Optional[AacTrack] = None
        self.aac_track: Optional[PublishTrack] = None
        self.aac_seconds = 0.0
        #: Unwrapped sum of the published video timestamp steps since the first.
        self.video_media_ticks = 0
        #: What ``video_media_ticks`` read at this camera session's first
        #: picture (None until then): where the session's TS starts from 0.
        self._session_from: Optional[int] = 0
        #: ``aac.frames`` and ``aac_seconds`` when this camera session began.
        self._aac_from: Tuple[int, float] = (0, 0.0)
        #: The AAC track has yet to be brought up to the session's first picture.
        self._aac_behind = False
        self._video_out_prev: Optional[int] = None
        #: Video was published since the last AAC tick.
        self.video_moved = False
        self._tee_aac_prev: Optional[int] = None
        self._tee_aac_media = 0

    def attach_aac(
        self, aac: Optional[AacTrack], track: Optional[PublishTrack]
    ) -> None:
        self.aac = aac if track is not None else None
        self.aac_track = track if aac is not None else None

    def next_session(self, ts_session) -> None:
        """Another camera session goes on in the same publish. The tracks'
        media clocks run on, the AAC pacer starts anew at the session's first
        picture, as its TS does from 0, and the stats count from here."""
        self.ts_session = ts_session
        self._session_from = None
        self.video_moved = False
        if self.aac is not None:
            self.aac.next_session()
            self._aac_behind = True
            self._aac_from = (self.aac.frames, self.aac_seconds)

    # -- video --------------------------------------------------------------- #

    def video_published(self, out_ts: int) -> int:
        """Video went out stamped ``out_ts``; returns the video media time
        (ticks since the camera session's first published video timestamp)."""
        self.video_moved = True
        if self._video_out_prev is not None:
            self.video_media_ticks += _signed32(out_ts - self._video_out_prev)
        self._video_out_prev = out_ts
        if self._session_from is None:
            self._session_from = self.video_media_ticks
        return self.video_media_ticks - self._session_from

    def tee_video(self, au: bytes, media: int, keyframe: bool) -> None:
        """One access unit for the in-sync HLS TS; never fails the publish."""
        if self.ts_session is None:
            return
        try:
            self.ts_session.video(au, media, keyframe)
        except Exception:  # the TS must never cost the publish
            _LOGGER.debug("camera %s: HLS TS tee", self.device_id, exc_info=True)

    # -- AAC ----------------------------------------------------------------- #

    def feed_aac(
        self, pub: RtspPublisher, alaw: bytes, pcma_ts: int, now: float
    ) -> None:
        """The conditioned A-law the PCMA track just published as ``pcma_ts``."""
        if self.aac is None:
            return
        started = time.monotonic()
        try:
            self._catch_up_aac(pub)
            self._send_aac(pub, self.aac.feed(alaw, pcma_ts, now))
        finally:
            self.aac_seconds += time.monotonic() - started

    def tick_aac(self, pub: RtspPublisher) -> None:
        """One AAC pacer tick, if AAC is on and video moved since the last one.

        Idle fill runs beside video: a camera that has gone quiet gets no
        silent AAC either. The caller ticks after it has fed the audio it
        holds - after a stall, audio queued behind the video is real and must
        be fed first, not trimmed as covered by silence. Timed with
        time.monotonic(), as the feed is.
        """
        if self.aac is None or not self.video_moved:
            return
        self.video_moved = False
        started = time.monotonic()
        video_media_s = (
            self.video_media_ticks - (self._session_from or 0)
        ) / self.video_clock_rate
        try:
            self._catch_up_aac(pub)
            self._send_aac(pub, self.aac.tick(started, video_media_s))
        finally:
            self.aac_seconds += time.monotonic() - started

    def _catch_up_aac(self, pub: RtspPublisher) -> None:
        """Silence for the time between two camera sessions, up to the new
        one's first picture. No audio is published ahead of that picture, so
        this runs before the session's first sound."""
        if self._aac_behind and self._session_from is not None:
            assert self.aac is not None
            self._aac_behind = False
            place_s = self._session_from / self.video_clock_rate
            self._send_aac(pub, self.aac.catch_up(place_s))

    def _send_aac(self, pub: RtspPublisher, packets) -> None:
        track, aac = self.aac_track, self.aac
        assert track is not None and aac is not None
        for seq, ts, payload in packets:
            try:
                pub.send_rtp(
                    track, build_rtp(track.pt, True, seq, ts, aac.ssrc, payload)
                )
            except RtspPublishError:
                return  # the publisher is dead; its loop ends the publish
            # Samples since the track's first frame, unwrapped (its first
            # timestamp is random).
            if self._tee_aac_prev is not None:
                self._tee_aac_media += _signed32(ts - self._tee_aac_prev)
            self._tee_aac_prev = ts
            if self.ts_session is None or self._session_from is None:
                continue
            # Both tracks' clocks began together, so the camera session's first
            # picture is the zero of both; what is before it covers the gap.
            media = self._tee_aac_media - (
                self._session_from * AAC_CLOCK_RATE // self.video_clock_rate
            )
            if media >= 0:
                try:
                    # Minus the 4-byte RFC 3640 AU header.
                    self.ts_session.aac(payload[4:], media)
                except Exception:
                    _LOGGER.debug(
                        "camera %s: HLS TS tee", self.device_id, exc_info=True
                    )

    # -- stats --------------------------------------------------------------- #

    def aac_stats(self) -> dict:
        """The ``AAC_STAT_KEYS`` of this publish, or of the camera session it
        is on since ``next_session``."""
        aac = self.aac
        if aac is None:
            return dict.fromkeys(AAC_STAT_KEYS, 0) | {"aac_seconds": 0.0}
        frames_from, seconds_from = self._aac_from
        return {
            "aac_frames": aac.frames - frames_from,
            "aac_seconds": round(self.aac_seconds - seconds_from, 3),
            "aac_silence_samples": aac.pacer.silence_samples,
            "aac_trimmed_samples": aac.pacer.trimmed_samples,
            "aac_reanchors": aac.pacer.reanchors,
            "aac_align_ms": round(aac.pacer.align_samples * 1000 / PCMA_RATE),
        }

    def aac_summary(self) -> str:
        """The AAC part of the end-of-publish line ("" without AAC)."""
        if self.aac is None:
            return ""
        s = self.aac_stats()
        return (
            "AAC %d frames / %.3f s / %d silence-filled / %d trimmed"
            " / %d re-anchors, AAC start aligned %+d ms"
            % (
                s["aac_frames"],
                s["aac_seconds"],
                s["aac_silence_samples"],
                s["aac_trimmed_samples"],
                s["aac_reanchors"],
                s["aac_align_ms"],
            )
        )


class LoopbackRtpPublisher:
    """Replaces the SDES serve ffmpeg: loopback RTP in, RTSP publish out.

    Binds the loopback ports named in the serve SDP (the ports the bridge
    already sends to) **in the constructor**, so the open's "has the serve
    bound its ports" wait passes at once. The RTSP handshake runs on the worker
    thread; packets arriving meanwhile are held (bounded) so a cold open's
    first keyframe is not lost.

    Exit semantics mirror the ffmpeg it replaces: ``poll()`` is None while
    running; a publish failure or ``input_timeout_s`` without any media exits
    ``1``; ``terminate()``/``kill()`` exit negative like a signal death.

    ``on_keyframe``, when given, is handed each whole H.264 keyframe access
    unit rebuilt from what this forwards, so a snapshot can take its still from
    the live session instead of opening another (see live_still).
    """

    #: Lets the SDES teardown log tell this process's own report from ffmpeg's
    #: stderr (see ``SdesSession._log_ffmpeg_stderr``).
    is_direct_publisher = True

    def __init__(
        self,
        serve_sdp: str,
        url: str,
        *,
        input_timeout_s: Optional[float] = None,
        audio_gain_db: float = 0.0,
        device_id: str = "?",
        policy: Optional[str] = None,
        include_audio: bool = True,
        publisher_factory=RtspPublisher,
        ts_session=None,
        stream_settings=None,
        on_keyframe: Optional[Callable[[bytes], None]] = None,
    ):
        self.args = ["<direct-publish>", redact_url(url)]
        self._on_keyframe = on_keyframe
        # The camera's StreamSettings, for the AAC switch (see make_aac_track).
        self._stream_settings = stream_settings
        self.pid = os.getpid()
        self.stdout = None
        self.stdin = None
        self.stderr = _PublisherLog()
        self.returncode: Optional[int] = None
        self.device_id = device_id
        self._url = url
        self._sdp, self._tracks, announced_ports = publish_sdp_from_serve_sdp(
            serve_sdp, ("video", "audio") if include_audio else ("video",)
        )
        # Bind EVERY port the serve SDP names, announced or not, exactly as the
        # ffmpeg it replaces did: the SDES open waits for both loopback ports to
        # be bound before it signals, and the bridge sends audio regardless.
        # Media on a port that is not announced is read and discarded.
        _, _, ports = publish_sdp_from_serve_sdp(serve_sdp)
        self._port_track: List[Optional[int]] = [
            announced_ports.index(p) if p in announced_ports else None for p in ports
        ]
        self._reorder = [
            RtpReorderBuffer(patient_start=t.kind == "video") for t in self._tracks
        ]
        self._input_timeout = input_timeout_s
        # Same conditioning as the DTLS publisher, then the caller's trim as
        # an offset on top of the normalized level. The AAC track is fed the
        # conditioned payload too, so both audio tracks carry the same sound.
        self._agc: Optional[AlawAgc] = AlawAgc() if include_audio else None
        self._gain = alaw_gain_table(audio_gain_db)
        # An explicit policy applies to every track. Otherwise video is
        # steered (the SDES camera's video clock runs ~7% fast) and audio,
        # whose clock is exact, is hybrid.
        video_pol = policy or "steered"
        audio_pol = policy or "hybrid"
        self._timelines = [
            RtpTimeline(
                t.clock_rate, policy=video_pol if t.kind == "video" else audio_pol
            )
            for t in self._tracks
        ]
        # AAC after A-law for Home Assistant's HLS (see aac_track). Only for an
        # A-law track: the encoder decodes A-law, and a PCMU camera is published
        # exactly as before. self._tracks stays the media tracks - the reorder
        # buffers and timelines index it - and the publisher gets the full list.
        # The track itself is built on the worker (_setup_aac): this runs on
        # the caller's event loop, and the first one imports av and numpy and
        # opens a codec.
        # Per audio track: the table converting each other G.711 law on the
        # wire to the one announced, by the wire's payload type.
        self._law_by_idx: dict = {
            i: {
                wire: table
                for (wire, announced), table in _G711_CONVERT.items()
                if announced == t.pt
            }
            for i, t in enumerate(self._tracks)
            if t.kind == "audio"
        }
        self._pcma_idx = next(
            (i for i, t in enumerate(self._tracks) if t.codec == "PCMA"), None
        )
        # The AAC track, the video media clock it follows and the in-sync
        # HLS TS, shared with the DTLS publisher (see PublishSink). The video
        # clock rate comes from the video timeline itself rather than a
        # literal 90000, in case a future SDP ever names a different one.
        self._sink = PublishSink(
            device_id,
            ts_session=ts_session,
            video_clock_rate=next(
                (
                    tl.clock_rate
                    for t, tl in zip(self._tracks, self._timelines, strict=True)
                    if t.kind == "video"
                ),
                90000,
            ),
        )
        self._publish_tracks = list(self._tracks)
        self._publisher_factory = publisher_factory
        self._publisher: Optional[RtspPublisher] = None
        self._stop = threading.Event()
        self._stop_code = EXIT_TERMINATED
        self._done = threading.Event()
        self._connect_done = threading.Event()
        self.dropped_pt = 0
        self.law_converted = 0
        self.preroll_dropped = 0
        self.dropped_resent = 0
        self.resent_filter_resets = 0
        # Per video track: the camera's own presentation time, unwrapped past
        # its 32-bit rollover, and the high-water state `is_resent_video_frame`
        # keeps over it - the same filter the DTLS path already applies. Never
        # built for an audio track: this loopback path forwards audio as-is.
        # `last_ssrc` is the SSRC last seen on this track: the bridge re-syncs
        # its reorder buffer on a new SSRC (TUTK SFrames switching to the
        # camera's real SRTP on this port), and the old unwrapped position
        # means nothing in the new domain. `last_accepted_ts` is the raw
        # timestamp of the last frame actually forwarded - a stray packet
        # that gets dropped (`last_raw`) must never replace it, or a later
        # packet of the still-current accepted frame gets re-judged and can
        # flip to dropped, splitting the frame. `accepted_closed` is True
        # once that same frame's marker packet has been forwarded - a
        # re-send run that later replays this exact timestamp (it ends there
        # by construction: the high-water mark IS that timestamp) must not
        # reuse the continuation path, or the replay leaks; it belongs only
        # to `last_accepted_ts`'s own frame, never to an unrelated one a
        # dropped stray packet in between happened to be judged against.
        self._video_dedup: dict = {
            i: {
                "last_raw": None,
                "unwrapped": 0,
                "drop": False,
                "state": {},
                "last_ssrc": None,
                "last_accepted_ts": None,
                "accepted_closed": False,
            }
            for i, t in enumerate(self._tracks)
            if t.kind == "video"
        }
        # The in-sync HLS TS (``ts_tee``) and the live still take whole H.264
        # access units, rebuilt from the RTP this forwards; what goes to go2rtc
        # stays the packets as they came. Loss is judged on the reorder
        # buffer's output, by sequence number, BEFORE the re-sent-frame
        # filter: the filter drops whole frames on purpose (tens per session),
        # which is not loss.
        self._depack: dict = (
            {
                i: H264Depacketizer()
                for i, t in enumerate(self._tracks)
                if t.kind == "video" and t.codec == "H264"
            }
            if ts_session is not None or on_keyframe is not None
            else {}
        )
        self._tee_seq: dict = {}
        self.last_media = 0.0
        self._aidot_stderr_tail: List[str] = []
        self._aidot_stderr_notable: List[str] = []
        self._socks: List[socket.socket] = []
        try:
            for p in ports:
                s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
                s.setsockopt(socket.SOL_SOCKET, socket.SO_RCVBUF, 1 << 20)
                s.bind(("127.0.0.1", p))
                s.setblocking(False)
                self._socks.append(s)
        except OSError:
            self._close_socks()
            raise
        self._thread = threading.Thread(
            target=self._run, name=f"aidot-direct-publish-{device_id}", daemon=True
        )
        self._thread.start()

    # -- Popen surface ------------------------------------------------------- #

    def poll(self) -> Optional[int]:
        return self.returncode

    def wait(self, timeout: Optional[float] = None) -> int:
        if not self._done.wait(timeout):
            raise subprocess.TimeoutExpired(self.args, timeout)
        assert self.returncode is not None
        return self.returncode

    def terminate(self) -> None:
        self._request_stop(EXIT_TERMINATED)

    def kill(self) -> None:
        self._request_stop(EXIT_KILLED)
        # Give the worker a moment to release the loopback sockets, so a
        # caller that rebinds the same ports right after the kill can.
        self._done.wait(1.0)

    def send_signal(self, _sig) -> None:
        self.terminate()

    def _request_stop(self, code: int) -> None:
        if not self._stop.is_set():
            self._stop_code = code
            self._stop.set()

    # -- diagnostics --------------------------------------------------------- #

    def _reorder_by_kind(self) -> dict:
        out: dict = {}
        for track, buf in zip(self._tracks, self._reorder, strict=True):
            k = out.setdefault(
                getattr(track, "kind", "?"),
                {"skipped": 0, "late": 0, "duplicate": 0},
            )
            k["skipped"] += buf.skipped
            k["late"] += buf.late
            k["duplicate"] += buf.duplicate
        return out

    def publish_stats(self) -> dict:
        pub = self._publisher
        return {
            "packets": pub.packets_sent if pub else 0,
            "bytes": pub.bytes_sent if pub else 0,
            "timestamp_repairs": sum(t.repairs for t in self._timelines),
            "dropped_pt": self.dropped_pt,
            "law_converted": self.law_converted,
            "preroll_dropped": self.preroll_dropped,
            "dropped_resent": self.dropped_resent,
            "resent_filter_resets": self.resent_filter_resets,
            # Behind the release point: a copy of a packet already released
            # (harmless), or one whose gap was already given up on (missed).
            "reorder_duplicate": sum(b.duplicate for b in self._reorder),
            "reorder_late": sum(b.late for b in self._reorder),
            "reorder_skipped": sum(b.skipped for b in self._reorder),
            # The same, per input track kind: audio is not NACKed, so a loss
            # total that mixes the two cannot be compared with the bridge's
            # video retransmission counts.
            "reorder_by_kind": self._reorder_by_kind(),
            "tracks": [f"{t.kind}:{t.codec}/{t.pt}" for t in self._publish_tracks],
            **self._sink.aac_stats(),
        }

    def _log(self, level: int, msg: str, *args) -> None:
        text = msg % args if args else msg
        self.stderr.add(text)
        self._aidot_stderr_tail = self.stderr.tail()
        if level >= logging.WARNING:
            self._aidot_stderr_notable = [*self._aidot_stderr_notable, text][-20:]
        _LOGGER.log(level, "camera %s: direct publish: %s", self.device_id, text)

    # -- worker -------------------------------------------------------------- #

    def _setup_aac(self) -> None:
        """Build the AAC track and announce it (worker thread, before connect)."""
        if self._pcma_idx is None:
            return
        aac = make_aac_track(self.device_id, self._stream_settings)
        if aac is None:
            return
        track = PublishTrack(
            "audio",
            _free_dynamic_pt(self._tracks),
            AAC_CLOCK_RATE,
            "MPEG4-GENERIC",
            len(self._tracks),
        )
        self._sdp = append_aac_media(self._sdp, track)
        self._publish_tracks.append(track)
        self._sink.attach_aac(aac, track)

    def _run(self) -> None:
        code = EXIT_FAILED
        preroll: Deque[Tuple[int, bytes, float]] = collections.deque()
        started = time.monotonic()
        try:
            self._setup_aac()
            pub = self._publisher_factory(self._url, self._sdp, self._publish_tracks)
            self._publisher = pub
            connector = threading.Thread(
                target=self._connect,
                args=(pub,),
                name="aidot-rtsp-connect",
                daemon=True,
            )
            connector.start()
            connected = False
            while not self._stop.is_set():
                if not connected:
                    if self._connect_error is not None:
                        self._log(
                            logging.WARNING,
                            "publish to %s failed: %s",
                            redact_url(self._url),
                            self._connect_error,
                        )
                        return
                    if self._connect_done.is_set():
                        # Handshake finished. Test completion, not `alive`: a
                        # publish dropped straight after RECORD is never alive
                        # here, and must still end through the check below.
                        connected = True
                        self._log(
                            logging.INFO,
                            "publishing %s to %s",
                            ", ".join(
                                f"{t.kind} {t.codec}" for t in self._publish_tracks
                            ),
                            redact_url(self._url),
                        )
                        while preroll:
                            idx, pkt, arr = preroll.popleft()
                            self._forward(pub, idx, pkt, arr)
                        # The preroll IS a cold start's video backlog: tick now,
                        # so the AAC track starts with the flush instead of one
                        # select() later. (Alignment does not depend on when
                        # the first tick lands - every lead is measured on the
                        # same tick clock.)
                        self._sink.tick_aac(pub)
                if connected and not pub.alive:
                    self._log(logging.WARNING, "%s", pub.error or "publish ended")
                    return
                r, _, _ = select.select(self._socks, [], [], 0.25)
                now = time.monotonic()
                for s in r:
                    idx = self._socks.index(s)
                    while True:  # drain: the sockets are non-blocking
                        try:
                            pkt = s.recv(65536)
                        except OSError:  # incl. BlockingIOError - drained
                            break
                        if connected:
                            self._forward(pub, idx, pkt, now)
                        else:
                            if len(preroll) >= PREROLL_MAX_PACKETS:
                                preroll.popleft()
                                self.preroll_dropped += 1
                            preroll.append((idx, pkt, now))
                if connected:
                    self._expire(pub, now)
                self._sink.tick_aac(pub)
                if connected and pub.keepalive_due(now):
                    try:
                        pub.send_keepalive()
                    except RtspPublishError:
                        continue  # the alive check above reports it
                ref = self.last_media or started
                if self._input_timeout and now - ref > self._input_timeout:
                    self._log(
                        logging.WARNING,
                        "no media from the camera for %.0f s - ending the publish",
                        now - ref,
                    )
                    return
            code = self._stop_code
        except Exception as exc:  # never let the worker die silently
            self._log(logging.WARNING, "publisher failed: %r", exc)
        finally:
            if self._stop.is_set():
                code = self._stop_code
            pub = self._publisher
            if pub is not None:
                pub.close(teardown=True)
            self._close_socks()
            stats = self.publish_stats()
            aac_part = self._sink.aac_summary()
            if aac_part:
                aac_part = ", " + aac_part
            self._log(
                logging.INFO,
                "publish ended: %d packets, %d timestamp repair(s), %d dropped"
                " (payload type), %d dropped (pre-roll), %d duplicate, %d late,"
                " %d lost, %d re-sent frames dropped, %d filter resets%s",
                stats["packets"],
                stats["timestamp_repairs"],
                stats["dropped_pt"],
                stats["preroll_dropped"],
                stats["reorder_duplicate"],
                stats["reorder_late"],
                stats["reorder_skipped"],
                stats["dropped_resent"],
                stats["resent_filter_resets"],
                aac_part,
            )
            self.returncode = code
            self._done.set()

    _connect_error: Optional[str] = None

    def _connect(self, pub: RtspPublisher) -> None:
        try:
            pub.connect()
        except Exception as exc:
            self._connect_error = str(exc) or repr(exc)
            return
        self._connect_done.set()

    def _forward(
        self, pub: RtspPublisher, sock_idx: int, pkt: bytes, arrival: float
    ) -> None:
        """One datagram from loopback socket ``sock_idx``: reorder, then send."""
        idx = self._port_track[sock_idx]
        if idx is None:
            self.last_media = arrival  # media is flowing, just not announced
            return
        parsed = parse_rtp(pkt)
        if parsed is None:
            return
        pt, marker, in_seq, ts, payload = parsed
        ssrc = struct.unpack_from("!I", pkt, 8)[0]
        if pt != self._tracks[idx].pt:
            # The SDES open announces the audio type the camera's answer named
            # when no packet has been seen yet, and the bridge stamps TUTK-framed
            # audio as PCMA whatever the answer said. The type on the wire wins:
            # a packet of the other G.711 law is converted, not dropped.
            law = self._law_by_idx.get(idx, {}).get(pt)
            if law is None:
                self.dropped_pt += 1
                return
            if not self.law_converted:
                self._log(
                    logging.INFO,
                    "audio arrives as pt=%d against the announced pt=%d;"
                    " converting the G.711 law",
                    pt,
                    self._tracks[idx].pt,
                )
            self.law_converted += 1
            payload = payload.translate(law)
        self.last_media = arrival
        for item in self._reorder[idx].push(
            in_seq, (marker, ts, payload, arrival, ssrc, in_seq), arrival, ssrc
        ):
            self._send(pub, idx, item)

    def _expire(self, pub: RtspPublisher, now: float) -> None:
        """Release packets held behind a gap that has waited long enough."""
        for idx, buf in enumerate(self._reorder):
            for item in buf.expire(now):
                self._send(pub, idx, item)

    def _reset_resent_filter(self, dedup: dict) -> None:
        """Start a video track's re-sent-frame filter fresh from the next
        frame: the unwrapped position, high-water mark, last-accepted
        timestamp and its closed flag all belong to a domain that no longer
        applies."""
        dedup["state"] = {}
        dedup["unwrapped"] = 0
        dedup["last_raw"] = None
        dedup["last_accepted_ts"] = None
        dedup["accepted_closed"] = False
        self.resent_filter_resets += 1

    def _send(self, pub: RtspPublisher, idx: int, item) -> None:
        marker, ts, payload, arrival, ssrc = item[:5]
        track = self._tracks[idx]
        depack = self._depack.get(idx)
        if depack is not None and len(item) > 5:
            prev = self._tee_seq.get(idx)
            if prev is not None and (
                ssrc != prev[1] or item[5] != (prev[0] + 1) & 0xFFFF
            ):
                depack.loss()
            self._tee_seq[idx] = (item[5], ssrc)
        dedup = self._video_dedup.get(idx)
        if dedup is not None:
            if dedup["last_ssrc"] is not None and ssrc != dedup["last_ssrc"]:
                # The bridge re-syncs its reorder buffer on a new SSRC too
                # (TUTK SFrames switching to the camera's real SRTP on this
                # port) - the old unwrapped position means nothing here.
                self._reset_resent_filter(dedup)
            dedup["last_ssrc"] = ssrc
            if (
                dedup["last_accepted_ts"] is not None
                and ts == dedup["last_accepted_ts"]
                and not dedup["accepted_closed"]
            ):
                # A continuation of the still-open accepted frame - judge it
                # only against that anchor, never against merely the last
                # packet seen: a stray packet carrying an already-served
                # timestamp, landing between two packets of the current
                # accepted frame, must not itself become the anchor and
                # flip the next packet's verdict (that split the frame and
                # inflated dropped_resent per stray packet instead of once).
                # Its marker closes the window: a re-send run that later
                # replays this exact timestamp (it ends there by
                # construction - the high-water mark IS that timestamp)
                # must not take this path again, or the replay leaks.
                if marker:
                    dedup["accepted_closed"] = True
            else:
                if (
                    dedup["last_raw"] is None
                    or ts != dedup["last_raw"]
                    or not dedup["drop"]
                ):
                    # A distinct timestamp not yet judged, or an exact
                    # repeat of one that was ACCEPTED (`drop` is False):
                    # only an accepted frame's window can have been closed
                    # above, so a repeat reaching here with `ts == last_raw`
                    # can only be that closed frame replayed - re-judging it
                    # computes a zero delta, landing back on the high-water
                    # mark its own acceptance set, correctly caught as
                    # already served. A repeat of a still-open DROPPED
                    # group's timestamp (`drop` is True) instead reuses the
                    # cached verdict, so a multi-packet re-send run is
                    # counted once, not per packet.
                    if dedup["last_raw"] is not None and ts != dedup["last_raw"]:
                        new_pos = dedup["unwrapped"] + _signed32(ts - dedup["last_raw"])
                    else:
                        new_pos = dedup["unwrapped"]
                    hw = dedup["state"].get("hw")
                    back_limit = RESENT_MAX_BACK_S * track.clock_rate
                    if hw is not None and new_pos < hw - back_limit:
                        # Bigger than any genuine re-send: a new timestamp
                        # base, not a re-send run. Start fresh from this
                        # frame instead of blacking out video until the old
                        # high-water mark is caught back up to - which could
                        # take hours.
                        self._reset_resent_filter(dedup)
                        new_pos = 0
                    dedup["unwrapped"] = new_pos
                    dedup["last_raw"] = ts
                    dedup["drop"] = is_resent_video_frame(
                        dedup["state"], dedup["unwrapped"]
                    )
                    if dedup["drop"]:
                        self.dropped_resent += 1
                if dedup["drop"]:
                    return  # already served: not forwarded, not timelined
                dedup["last_accepted_ts"] = ts
                dedup["accepted_closed"] = marker
        if track.codec == "PCMA":
            if self._agc is not None:
                payload = self._agc.process(payload)
            if self._gain is not None:
                payload = payload.translate(self._gain)
        seq, out_ts = self._timelines[idx].stamp(ts, arrival)
        try:
            pub.send_rtp(
                track,
                build_rtp(
                    track.pt, marker, seq, out_ts, self._timelines[idx].ssrc, payload
                ),
            )
        except RtspPublishError:
            pass  # the loop's alive check ends the publish with the reason
        if track.kind == "video":
            media = self._sink.video_published(out_ts)
            if depack is not None:
                try:
                    aus = depack.push(payload, ts, marker, media)
                except Exception:  # the TS must never cost the publish
                    _LOGGER.debug(
                        "camera %s: HLS TS tee", self.device_id, exc_info=True
                    )
                    aus = []
                for au, au_media, kf in aus:
                    self._sink.tee_video(au, au_media, kf)
                    if kf and self._on_keyframe is not None:
                        try:
                            self._on_keyframe(au)
                        except Exception:  # the still must never cost the publish
                            _LOGGER.debug(
                                "camera %s: live still", self.device_id, exc_info=True
                            )
        if idx == self._pcma_idx:
            self._sink.feed_aac(pub, payload, out_ts, arrival)

    def _close_socks(self) -> None:
        for s in self._socks:
            try:
                s.close()
            except OSError:
                pass


# --------------------------------------------------------------------------- #
# DTLS: encoded access units -> RTP                                            #
# --------------------------------------------------------------------------- #


def split_annexb(data: bytes) -> List[bytes]:
    """NAL units of an Annex-B byte stream (start codes removed)."""
    nals: List[bytes] = []
    find = data.find
    p = find(b"\x00\x00\x01")
    if p < 0:
        return [data] if data else []
    n = len(data)
    while True:
        body = p + 3
        nxt = find(b"\x00\x00\x01", body)
        if nxt < 0:
            end = n
        elif nxt > body and data[nxt - 1] == 0:
            # A zero right before the code makes it the 4-byte form.
            end = nxt - 1
        else:
            end = nxt
        nal = data[body:end]
        if nal:
            # Trailing zero bytes belong to the next start code, not this NAL;
            # a NAL that is nothing but zeros keeps one byte.
            nals.append(nal.rstrip(b"\x00") or nal[:1])
        if nxt < 0:
            return nals
        p = nxt


def packetize_h264(access_unit: bytes, mtu: int = H264_MTU) -> List[Tuple[bytes, bool]]:
    """``(payload, marker)`` RTP payloads for one access unit (RFC 6184 mode 1).

    Single NAL unit packets where they fit, FU-A otherwise; the marker is set
    on the last packet of the access unit.
    """
    out: List[Tuple[bytes, bool]] = []
    for nal in split_annexb(access_unit):
        if len(nal) <= mtu:
            out.append((nal, False))
            continue
        hdr = nal[0]
        fu_ind = (hdr & 0xE0) | 28
        typ = hdr & 0x1F
        body = nal[1:]
        step = mtu - 2
        for off in range(0, len(body), step):
            chunk = body[off : off + step]
            start = off == 0
            end = off + step >= len(body)
            fu_hdr = (0x80 if start else 0) | (0x40 if end else 0) | typ
            out.append((bytes((fu_ind, fu_hdr)) + chunk, False))
    if out:
        out[-1] = (out[-1][0], True)
    return out


#: How long a publish is kept connected for the camera's next session. A
#: reader on another go2rtc gives up 5 s after its last packet and dials again;
#: one on this go2rtc never does, so past those 5 s this is still worth having.
#: Under go2rtc's own 15 s limit on a publisher that says nothing.
PUBLISH_HOLD_S = 10.0


class DtlsPublish:
    """One RTSP publish of a DTLS camera, and all that its RTP runs on from:
    sequence numbers, timestamps, SSRCs, the AAC encoder and its clock. It
    outlives a camera session when a ``PublishHold`` keeps it."""

    def __init__(
        self,
        url: str,
        *,
        device_id: str = "?",
        publisher_factory=RtspPublisher,
        ts_session=None,
        stream_settings=None,
    ) -> None:
        self.url = url
        self.video = PublishTrack("video", 96, 90000, "H264", 0)
        self.audio = PublishTrack("audio", 8, 8000, "PCMA", 1)
        # AAC after A-law: Home Assistant's HLS keeps only AAC/MP3 and asks for
        # it by name; everything reading the first audio track keeps A-law. See
        # aac_track.
        self.aac = make_aac_track(device_id, stream_settings)
        aac_t = (
            PublishTrack("audio", 97, AAC_CLOCK_RATE, "MPEG4-GENERIC", 2)
            if self.aac
            else None
        )
        tracks = [self.video, self.audio] + ([aac_t] if aac_t else [])
        fmtp = {96: "packetization-mode=1"}
        if aac_t:
            fmtp[97] = aac_fmtp()
        self.vtl = RtpTimeline(90000, policy="hybrid")
        self.atl = RtpTimeline(8000, policy="hybrid")
        self.sink = PublishSink(
            device_id, ts_session=ts_session, video_clock_rate=self.vtl.clock_rate
        )
        self.sink.attach_aac(self.aac, aac_t)
        # The mux this replaces conditioned the camera's audio; keep that.
        self.agc = AlawAgc()
        self.pub = publisher_factory(url, build_publish_sdp(tracks, fmtp), tracks)
        self._start_tracks()

    def _start_tracks(self) -> None:
        """Both tracks go on from one place, that of the one further on. Each
        session begins with a backlog of its own size, mostly of video, which
        puts video ahead of audio for as long as the session lasts; carried
        into the next session it would add to that one's."""
        now = time.monotonic()
        place_s = max(self.vtl.place(now), self.atl.place(now))
        self.vtl.start_at(place_s, now)
        self.atl.start_at(place_s, now)

    def next_session(self, ts_session) -> None:
        """The camera is back on a new session, with its own clocks."""
        self._start_tracks()
        self.sink.next_session(ts_session)

    def counts(self) -> dict:
        return {
            "timestamp_repairs": self.vtl.repairs + self.atl.repairs,
            "packets": self.pub.packets_sent,
        }


class PublishHold:
    """Keeps a DTLS camera's publish connected between two of its sessions.

    go2rtc does not move a stream's readers to a new publisher, nor close them
    when the old one ends (1.9.14 and 1.9.15): a reader that is another go2rtc
    notices by its 5 s read timeout and dials again, and any other reader stays
    on a stream that never moves. A publish that carries on has no such readers.

    ``park`` when a session ends, ``take`` when the next one
    publishes. A publish nobody takes is ended after ``seconds``, and ``drop``
    ends it at once - for a camera that is not coming straight back, which must
    not go on looking published. Each ``take`` gives a ticket, and only the
    latest one's holder may park, and not after a ``drop``: a publish thread
    that finishes late can leave nothing behind. Thread-safe; closing is done
    on a thread of its own, since a publisher's TEARDOWN can block for a second.
    """

    def __init__(self, device_id: str = "?", seconds: float = PUBLISH_HOLD_S) -> None:
        self._device_id = device_id
        self._seconds = seconds
        self._lock = threading.Lock()
        self._kept: Optional[DtlsPublish] = None
        self._timer: Optional[threading.Timer] = None
        self._ticket: Optional[object] = None

    def take(self, url: str) -> Tuple[Optional[DtlsPublish], object]:
        """The kept publish, if it is to ``url`` and still connected, and the
        ticket to ``park`` with."""
        ticket = object()
        kept = self._empty(ticket)
        if kept is not None and not (kept.url == url and kept.pub.alive):
            self._end(kept)
            kept = None
        return kept, ticket

    def park(self, publish: DtlsPublish, ticket: object) -> bool:
        """Keep ``publish`` for the next session; False if it is not wanted."""
        if not publish.pub.alive:
            return False
        timer = threading.Timer(self._seconds, self._expired, (publish,))
        timer.daemon = True
        with self._lock:
            if ticket is None or self._ticket is not ticket:
                return False
            try:
                timer.start()
            except RuntimeError:  # no thread to be had: do not keep it for ever
                return False
            self._ticket = None
            self._kept, self._timer = publish, timer
        return True

    def drop(self) -> None:
        """End what is kept, and keep nothing more until the next ``take``."""
        kept = self._empty(None)
        if kept is not None:
            self._end(kept)

    def _empty(self, ticket: Optional[object]) -> Optional[DtlsPublish]:
        with self._lock:
            kept, self._kept = self._kept, None
            timer, self._timer = self._timer, None
            self._ticket = ticket
        if timer is not None:
            timer.cancel()
        return kept

    def _expired(self, publish: DtlsPublish) -> None:
        with self._lock:
            if self._kept is not publish:
                return  # taken as the timer fired
            self._kept = self._timer = None
        _LOGGER.info(
            "camera %s: DTLS direct publish: no new session in %.0fs - ended",
            self._device_id,
            self._seconds,
        )
        publish.pub.close(teardown=True)

    @staticmethod
    def _end(publish: DtlsPublish) -> None:
        end = threading.Thread(
            target=publish.pub.close, name="aidot-publish-end", daemon=True
        )
        try:
            end.start()
        except RuntimeError:  # no thread to be had: callers have more to undo
            publish.pub.close()


def dtls_rtp_publish_run(
    vq,
    aq,
    url: str,
    progress: list,
    stop_flag: threading.Event,
    *,
    device_id: str = "?",
    publisher_factory=RtspPublisher,
    result: Optional[dict] = None,
    ts_session=None,
    stream_settings=None,
    hold: Optional[PublishHold] = None,
) -> None:
    """Publish the DTLS tap's queues to ``url``. Thread target.

    ``ts_session`` (a ``ts_tee.TsSession``), when given, also receives every
    published video frame and AAC frame with its media time, for the MPEG-TS
    that Home Assistant's HLS reads in step whenever it joins.
    ``stream_settings`` is the camera's, for the AAC switch.

    Same contract as ``_dtls_av_mux_run``: consumes ``vq`` items
    ``(annexb_bytes, ts90k, is_keyframe)`` and ``aq`` items
    ``(pcma_bytes, ts8k)``; starts on a keyframe; drops frames whose
    presentation time was already served (``is_resent_video_frame``); updates
    ``progress[0]`` on every frame written; exits on ``stop_flag`` or on a
    publish failure (recorded in ``result['error']``).

    ``hold``, when given, may have the publish the camera's previous session
    left: this one then carries on in it, and leaves it there again when
    stopped after it has published a picture.
    """
    res = result if result is not None else {}
    line, ticket = hold.take(url) if hold is not None else (None, None)
    carried = line is not None
    if line is None:
        line = DtlsPublish(
            url,
            device_id=device_id,
            publisher_factory=publisher_factory,
            ts_session=ts_session,
            stream_settings=stream_settings,
        )
    else:
        line.next_session(ts_session)
    pub, sink, agc, aac = line.pub, line.sink, line.agc, line.aac
    video, audio, vtl, atl = line.video, line.audio, line.vtl, line.atl
    before = line.counts()
    gaps = FrameGaps(device_id, "DTLS direct publish")
    # Set before anything can return: a failed connect leaves through an early
    # return, above the try/finally that fills these in, and a caller reading
    # res["dropped_resent"] should not get a KeyError because the publish never
    # started.
    res.setdefault("skipped_pre_keyframe", 0)
    res.setdefault("dropped_resent", 0)
    res.setdefault("max_frame_gap_s", 0.0)
    res.setdefault("packets", 0)
    for key, value in sink.aac_stats().items():
        res.setdefault(key, value)
    if not carried:
        try:
            pub.connect()
        except Exception as exc:
            res["error"] = f"publish to {redact_url(url)} failed: {exc}"
            _LOGGER.warning(
                "camera %s: DTLS direct publish: %s", device_id, res["error"]
            )
            return
    _LOGGER.info(
        "camera %s: DTLS direct publish: %s %s %s",
        device_id,
        "H264+PCMA+AAC" if aac else "H264+PCMA",
        "carried on to" if carried else "to",
        redact_url(url),
    )
    vstarted = False
    v0 = None
    ts_state: dict = {}
    try:
        while not stop_flag.is_set():
            if not pub.alive:
                res["error"] = pub.error or "publish ended"
                _LOGGER.warning(
                    "camera %s: DTLS direct publish: %s", device_id, res["error"]
                )
                return
            moved = False
            while True:
                try:
                    data, ts, kf = vq.get_nowait()
                except _queue.Empty:
                    break
                moved = True
                gaps.arrived()
                if not vstarted:
                    if not kf:
                        gaps.skipped()
                        continue
                    vstarted, v0 = True, ts
                if is_resent_video_frame(ts_state, ts - v0):
                    gaps.dropped()
                    continue
                now = time.monotonic()
                seq_ts = None
                for payload, marker in packetize_h264(data):
                    seq, out_ts = vtl.stamp(ts, now)
                    seq_ts = out_ts
                    pub.send_rtp(
                        video, build_rtp(96, marker, seq, out_ts, vtl.ssrc, payload)
                    )
                sent_in = time.monotonic() - now
                if seq_ts is not None:
                    sink.tee_video(data, sink.video_published(seq_ts), kf)
                    gaps.published(now, sent_in, vq)
                    progress[0] = now
            while True:
                try:
                    adata, ats = aq.get_nowait()
                except _queue.Empty:
                    break
                moved = True
                if not vstarted:
                    continue  # no audio ahead of the first picture
                seq, out_ts = atl.stamp(ats)
                _a_started = time.monotonic()
                conditioned = agc.process(adata)
                pub.send_rtp(
                    audio, build_rtp(8, False, seq, out_ts, atl.ssrc, conditioned)
                )
                # Audio shares the publisher's lock, so a blocked audio send
                # holds up the next picture just as a video one does. Charge
                # only the PCMA send here - the AAC encode/send is timed
                # separately, into aac_seconds, so it does not skew this
                # diagnostic between the audio and video paths.
                gaps.blocked(time.monotonic() - _a_started)
                sink.feed_aac(pub, conditioned, out_ts, _a_started)
            # Idle fill beside video, once per pass and AFTER the audio drain.
            sink.tick_aac(pub)
            if pub.keepalive_due():
                pub.send_keepalive()
            if not moved:
                time.sleep(0.01)
    except RtspPublishError as exc:
        res["error"] = str(exc)
        _LOGGER.warning("camera %s: DTLS direct publish: %s", device_id, exc)
    except Exception as exc:  # the loopback worker has the same guard
        res["error"] = f"{type(exc).__name__}: {exc}"
        _LOGGER.error(
            "camera %s: DTLS direct publish failed: %s", device_id, exc, exc_info=True
        )
    finally:
        for key, value in line.counts().items():
            res[key] = value - before[key]
        res["max_frame_gap_s"] = round(gaps.max_gap, 2)
        res["skipped_pre_keyframe"] = gaps.skipped_pre_keyframe
        res["dropped_resent"] = gaps.dropped_resent
        res.update(sink.aac_stats())
        if aac:
            _LOGGER.info(
                "camera %s: DTLS direct publish: %s", device_id, sink.aac_summary()
            )
        # Only a publish that was stopped, not one that failed, and only once
        # it has carried a picture: a session without one is not to be waited
        # for with its readers left looking at the last one's. Nor one whose AAC
        # encoder gave up: the next session's publish gets a new one.
        keep = vstarted and "error" not in res and not (aac and aac.failed)
        if hold is None or not keep or not hold.park(line, ticket):
            pub.close(teardown=True)

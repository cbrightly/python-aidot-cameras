"""A still from the live session a camera already has running.

A snapshot used to open a session of its own every time. With a live view
already up that is a second session on the camera: an SDES camera (A001064,
A001513) moves its media to the newer session and the live view freezes, and a
DTLS camera (A000088) spends one of its few viewer slots on it. So each live
session's video path notes the last complete keyframe it passed on
(``LiveStill``), and the snapshot decodes that instead (``jpeg_from_keyframe``).

A keyframe is kept only when it can be decoded on its own: an H.264 IDR slice
with the SPS and PPS in the same access unit, as these cameras send it, or an
H.265 one with the VPS, SPS and PPS (a full-resolution view of an SDES camera).
"""

from __future__ import annotations

import fractions
import logging
import time
from typing import Any, Optional, Tuple

_LOGGER = logging.getLogger(__name__)

#: H.264 NAL unit types a stand-alone keyframe carries: IDR slice, SPS, PPS.
_KEYFRAME_NALS = frozenset((5, 7, 8))
#: H.265: the VPS, SPS and PPS, and the slice types a decoder can start at.
_H265_PARAMETER_NALS = frozenset((32, 33, 34))
_H265_KEYFRAME_SLICES = frozenset(range(16, 22))


def _nal_headers(au: bytes) -> set:
    """The first byte of each NAL unit of an Annex B access unit."""
    headers = set()
    find = au.find
    i = 0
    while True:
        p = find(b"\x00\x00\x01", i)
        if p < 0 or p + 3 >= len(au):
            return headers
        headers.add(au[p + 3])
        i = p + 4


def keyframe_codec(au: bytes) -> Optional[str]:
    """``"h264"`` or ``"hevc"`` for a keyframe that decodes on its own, else
    None. The two cannot be taken for each other: H.265's SPS and PPS read as
    H.264 types these cameras do not send, and none of its types as an SPS."""
    headers = _nal_headers(au)
    if {h & 0x1F for h in headers} >= _KEYFRAME_NALS:
        return "h264"
    h265 = {(h >> 1) & 0x3F for h in headers}
    if h265 >= _H265_PARAMETER_NALS and h265 & _H265_KEYFRAME_SLICES:
        return "hevc"
    return None


class LiveStill:
    """The last decodable keyframe a camera's live session passed on.

    Written from whichever thread carries the session's video (the aiortc
    receiver, the SDES publisher's worker) and read on the event loop; the
    pair is replaced in one assignment, so a reader never sees half of it.
    """

    def __init__(self) -> None:
        self._latest: Optional[Tuple[bytes, float]] = None
        # When a keyframe was last kept, even if it was discarded since: tells
        # a waiting snapshot whether this video path produces stills at all.
        self._kept_at: float = 0.0

    def note(self, au: bytes) -> None:
        """A keyframe access unit went out on the live session."""
        if keyframe_codec(au) is not None:
            now = time.monotonic()
            self._latest = (bytes(au), now)
            self._kept_at = now

    def kept_within(self, seconds: float) -> bool:
        """Whether a keyframe was kept in the last ``seconds``."""
        return self._kept_at > 0 and time.monotonic() - self._kept_at <= seconds

    def fresh(self, max_age_s: float) -> Optional[bytes]:
        """The kept keyframe if it is at most ``max_age_s`` old, else None."""
        latest = self._latest
        if latest is None or time.monotonic() - latest[1] > max_age_s:
            return None
        return latest[0]

    def discard(self, au: bytes) -> None:
        """Forget ``au`` (it would not decode), unless a newer one replaced it."""
        latest = self._latest
        if latest is not None and latest[0] is au:
            self._latest = None


def live_still_of(dev: Any) -> LiveStill:
    """``dev``'s keyframe holder, made on first use: some callers build a
    camera client without running its initialiser."""
    holder = getattr(dev, "_live_still", None)
    if holder is None:
        holder = LiveStill()
        try:
            dev._live_still = holder
        except Exception:  # a client that cannot hold one still streams
            _LOGGER.debug("no live still holder on %r", dev, exc_info=True)
    return holder


def jpeg_from_keyframe(au: bytes) -> Optional[bytes]:
    """Decode one keyframe access unit and encode it as a JPEG.

    PyAV only (the library's own decoder and its MJPEG encoder), so neither
    Pillow nor an ffmpeg binary is needed. Blocking: run it off the event
    loop. None when the frame does not decode.
    """
    try:
        import av

        dec = av.CodecContext.create(keyframe_codec(au) or "h264", "r")
        frames = list(dec.decode(av.Packet(au)))
        frames += list(dec.decode(None))
        if not frames:
            return None
        frame = frames[0]
        enc = av.CodecContext.create("mjpeg", "w")
        enc.width, enc.height = frame.width, frame.height
        enc.pix_fmt = "yuvj420p"
        enc.time_base = fractions.Fraction(1, 25)
        packets = list(enc.encode(frame.reformat(format="yuvj420p")))
        packets += list(enc.encode(None))
        data = b"".join(bytes(p) for p in packets)
        return data or None
    except Exception:
        _LOGGER.debug("live still: keyframe did not decode", exc_info=True)
        return None

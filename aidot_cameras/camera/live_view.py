"""Which stream a live view asks the camera for, and when it starts.

A camera reads both from the peer id we send, not from the offer or from a
command (firmware of the A000088, A001064 and A001513, read 2026-12-26):

- **the client class**, the first character of field 2. A class of 2 or more
  gets the sub stream (H.264: 1280x720 on an A001064, 1280x960 on an A001513)
  whatever else is asked for. Class 0 or 1 gets the main stream, the one that
  is recorded on the card, and for it the H.265 video section.
- **the quality**, field 5 (0 HD, 1 SD, 2 automatic). It counts for class 0
  and 1 only.
- **the play command**, field 3. With 2 (PRE_LINK) the camera connects and
  sends no picture until SESSION_MODE says LIVING on the data channel. With 0
  (LIVE) it plays as soon as it is connected.

Every live view opens as class 2 with PRE_LINK. The two choices here are both
off by default: ``CameraMixin.sdes_main_stream`` and
``CameraMixin.live_play_at_connect``.

Until 2026-09-07 the client class was a random hex digit, as all of field 2 was,
so about 2 opens in 16 announced class 0 or 1 and got the main stream. It was
taken for the camera's own choice: for what looked like the same request an
A001064 sent H.264 at 1280x720 in nine sessions and H.265 at 2560x1440 in two,
and H.265 in 15 of 107 opens whose offer was pinned to H.264 (2026-08-26). The
pin (``AIDOT_SDES_VIDEO_PT``) dates from then, and stays as a safety net: with
class 2 there is no H.265 to get. A retry of sessions in the other codec went in
1.13.0, after 106 pinned opens without one (2026-12-28). Codecs, sizes and bitrates measured
before that date are of whichever stream the digit happened to pick.
"""

from __future__ import annotations

import logging
from typing import Any, Optional

from .. import settings
from .model_profiles import model_profile_of

_LOGGER = logging.getLogger(__name__)

#: Peer id field 3 (the app's playCmd). 1 is a card playback's.
PLAY_CMD_LIVE = 0
PLAY_CMD_PRE_LINK = 2
#: The client class of an ordinary live view: the vendor's web app.
SUB_STREAM_CLIENT_CLASS = 2
#: The client class of a full-resolution one: the vendor's Android app.
MAIN_STREAM_CLIENT_CLASS = 0
#: Peer id field 5 of a full-resolution view: HD.
QUALITY_HD = 0

#: Full-resolution opens in a row that a camera answered without sending any
#: video, after which its live view goes back to the normal stream. Three, as
#: a battery camera can lose one or two opens on any stream while it wakes.
MAIN_STREAM_TRIES = 3


def client_class_of(peer_id: Any) -> int:
    """The client class a peer id announces; the ordinary one if unreadable."""
    fields = str(peer_id or "").split("_")
    if len(fields) > 1 and fields[1][:1].isdigit():
        return int(fields[1][0])
    return SUB_STREAM_CLIENT_CLASS


def gets_main_stream(client_class: int) -> bool:
    """Whether a camera gives a viewer of this class its main stream."""
    return client_class < SUB_STREAM_CLIENT_CLASS


def _chosen(camera: Any, attribute: str, knob: str) -> bool:
    """The camera's own choice, else the environment variable."""
    own = getattr(camera, attribute, None)
    return own if isinstance(own, bool) else settings.read(knob)


def main_stream_supported(camera: Any) -> bool:
    """Whether a full-resolution live view can be had from ``camera``: an SDES
    camera whose media the bridge decrypts (A001064, A001513). On a DTLS
    camera the main stream comes as H.265 on a video section of its own, which
    the live path (aiortc) cannot receive."""
    return bool(
        getattr(camera, "is_sdes_camera", False) and model_profile_of(camera).plain_rtp
    )


def _main_stream_refusal(camera: Any) -> Optional[str]:
    """Why a full-resolution view cannot be had here, or None."""
    if not main_stream_supported(camera):
        return (
            "only the SDES cameras A001064 and A001513 have it here; the H.265 a"
            " DTLS camera (A000088) would send cannot be received"
        )
    from .client import _ffmpeg_path

    if _ffmpeg_path() is None:
        return "its H.265 is served by ffmpeg, which is not installed"
    return None


def main_stream_on(camera: Any) -> bool:
    """Whether ``camera``'s live views ask for the full resolution: chosen,
    and possible here. Says once why not when it is chosen and not possible."""
    if not _chosen(camera, "sdes_main_stream", "AIDOT_SDES_MAIN_STREAM"):
        return False
    why = _main_stream_refusal(camera)
    if why is None:
        return True
    if getattr(camera, "_main_stream_refusal_logged", None) != why:
        camera._main_stream_refusal_logged = why
        _LOGGER.warning(
            "camera %s: full-resolution live view ignored: %s. The normal stream"
            " is used",
            getattr(camera, "device_id", "?"),
            why,
        )
    return False


def live_peer_fields(
    camera: Any, *, has_viewer: bool, sdes: bool = True
) -> "dict[str, Any]":
    """The peer id fields of one live open, for ``generate_webrtc_peer_id``.

    ``has_viewer``: the picture goes somewhere (a serve, a file, a frame
    callback). A session without one, such as the one a talk opens for itself,
    has no use for a larger or an earlier picture and always asks for the
    normal one. ``sdes`` is the transport of this open, which a caller can force.
    """
    fields: "dict[str, Any]" = {
        "live_type": PLAY_CMD_PRE_LINK,
        "client_class": SUB_STREAM_CLIENT_CLASS,
        "stream": None,
    }
    if not has_viewer:
        return fields
    if _chosen(camera, "live_play_at_connect", "AIDOT_LIVE_PLAY_AT_CONNECT"):
        fields["live_type"] = PLAY_CMD_LIVE
    if main_stream_on(camera) and sdes and not _gave_up_on_main_stream(camera):
        fields["client_class"] = MAIN_STREAM_CLIENT_CLASS
        fields["stream"] = QUALITY_HD
    return fields


def _gave_up_on_main_stream(camera: Any) -> bool:
    return getattr(camera, "_main_stream_no_media", 0) >= MAIN_STREAM_TRIES


def note_live_open(camera: Any, peer_id: Any, *, media: bool) -> None:
    """Count the full-resolution opens that brought no video.

    After ``MAIN_STREAM_TRIES`` in a row the camera's live view uses the normal
    stream. Should that bring nothing either, the stream was not the reason,
    and the next open asks for the full resolution again.
    """
    main = gets_main_stream(client_class_of(peer_id))
    if main and not media:
        camera._main_stream_no_media = getattr(camera, "_main_stream_no_media", 0) + 1
        if camera._main_stream_no_media == MAIN_STREAM_TRIES:
            _LOGGER.warning(
                "camera %s: no video in %d full-resolution opens in a row; its live"
                " view goes back to the normal stream until the option is switched"
                " off and on again",
                getattr(camera, "device_id", "?"),
                MAIN_STREAM_TRIES,
            )
    elif main or not media:
        camera._main_stream_no_media = 0


class MainStreamStills:
    """Notes the H.265 keyframes of a full-resolution view for snapshots.

    The ffmpeg serve hands no pictures back, and a snapshot that finds none
    opens a session of its own, which ends the live view on an SDES camera. So
    the bridge passes this the RTP packets it forwards. Only a keyframe that
    arrived whole is noted.
    """

    def __init__(self, note: Any) -> None:
        from .sd_playback import H265AccessUnits, SeqReorder

        self._note = note
        self._order = SeqReorder()
        self._units = H265AccessUnits(keep_damaged=False)
        # Here and not at the top: sd_playback imports this module's names.
        from .sd_playback import rtp_payload

        self._payload = rtp_payload

    def feed(self, pkt: bytes, now: float) -> None:
        if len(pkt) < 12:
            return
        seq = int.from_bytes(pkt[2:4], "big")
        for held in self._order.push(seq, pkt, now):
            for unit, _ts, keyframe in self._units.feed(
                int.from_bytes(held[2:4], "big"),
                int.from_bytes(held[4:8], "big"),
                bool(held[1] & 0x80),
                self._payload(held),
            ):
                if keyframe:
                    self._note(unit)

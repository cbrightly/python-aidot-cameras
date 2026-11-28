"""File recording of a DTLS session by copying the camera's own streams.

A DTLS ``output_path`` recording to MPEG-TS uses the same copy mux as Home
Assistant's DTLS serve (``_dtls_av_mux_run``): the camera's H.264 is written
as-is, and its A-law audio as 48 kHz AAC. The encoded frames are teed before
decode by ``CameraMixin._install_encoded_tap`` into the queues this owns, so the
recording competes with nothing - not the ``on_frame`` consumer, not the audio
drain - and nothing is re-encoded.

aiortc's MediaRecorder, used before, decoded and re-encoded with libx264 and
read the same track queues as the other consumers. A code review measured half
the frames lost, a 640x480 crop when audio reached it first, aiortc's false
2**32 timestamp wrap carried into the file, and video held back for 10 s while
no audio arrived.

An MP4 (``.mp4``/``.m4v``) or QuickTime (``.mov``) ``output_path`` records
through the same copy mux into an MPEG-TS beside it (``<output_path>.ts``), and
``stop()`` then copies that file's streams into the requested container with
ffmpeg (``-c copy``, ``+faststart``): still nothing re-encoded, and a file that
plays from its first byte. If that last step fails, the MPEG-TS is kept and
named in a WARNING rather than lost. MediaRecorder is still used for every other
container.
"""

from __future__ import annotations

import asyncio
import logging
import os
import queue
import threading
from typing import Optional

from .. import settings
from .protocol import _dtls_av_mux_run

_LOGGER = logging.getLogger(__name__)

#: File suffixes recorded by copying (the copy mux writes MPEG-TS only).
TS_SUFFIXES = (".ts", ".m2ts", ".mts")

#: Frames the taps may queue ahead of the mux thread (as the DTLS serve uses).
_QUEUE_MAX = 600

#: How long stop() waits for the mux thread to write its tail and close.
_JOIN_S = 10.0


#: File suffixes recorded by copying to MPEG-TS and converting at stop, and the
#: ffmpeg muxer each is written with.
MP4_SUFFIXES = {".mp4": "mp4", ".m4v": "mp4", ".mov": "mov"}
#: Ceiling for the conversion at stop: a stream copy, so seconds even for an
#: hour of video; this only bounds a wedged ffmpeg.
_REMUX_TIMEOUT_S = 300.0


def is_ts_path(path: str) -> bool:
    """True when ``path`` names an MPEG-TS file the copy recorder can write."""
    return os.path.splitext(str(path))[1].lower() in TS_SUFFIXES


def is_mp4_path(path: str) -> bool:
    """True when ``path`` names an MP4/QuickTime file recorded by copying."""
    return os.path.splitext(str(path))[1].lower() in MP4_SUFFIXES


def copy_record_path(path: str) -> Optional[str]:
    """The MPEG-TS file the copy mux writes for ``path``: ``path`` itself for
    a .ts, ``<path>.ts`` for an MP4/QuickTime target, None for any other
    container (aiortc's MediaRecorder records those)."""
    if is_ts_path(path):
        return str(path)
    if is_mp4_path(path):
        return f"{path}.ts"
    return None


def _muxer(path: str) -> str:
    return MP4_SUFFIXES.get(os.path.splitext(str(path))[1].lower(), "mp4")


def remux_argv(
    binary: str,
    ts_path: str,
    out_path: str,
    video_codec: Optional[str],
    fmt: Optional[str] = None,
) -> "list[str]":
    """The ffmpeg command that copies a recording's streams from MPEG-TS into
    ``out_path``. The muxer is named (``fmt``, else from ``out_path``'s
    suffix), so a temporary name needs no media suffix. Pure, so testable.

    HEVC is tagged hvc1, the tag Apple's players require; ffmpeg's default
    hev1 does not play there. AAC from MPEG-TS gets the bitstream filter the
    MP4 muxer needs (ffmpeg would insert it itself; named so it always is).
    """
    fmt = fmt or _muxer(out_path)
    argv = [
        binary,
        "-hide_banner",
        "-loglevel",
        "error",
        "-y",
        "-i",
        ts_path,
        "-map",
        "0:v:0?",
        "-map",
        "0:a:0?",
        "-c",
        "copy",
    ]
    if (video_codec or "").lower() in ("hevc", "h265"):
        argv += ["-tag:v", "hvc1"]
    argv += ["-bsf:a", "aac_adtstoasc", "-movflags", "+faststart", "-f", fmt]
    return [*argv, out_path]


def remux_to_mp4(
    ts_path: str,
    out_path: str,
    video_codec: Optional[str] = "h264",
    binary: Optional[str] = None,
) -> bool:
    """Copy ``ts_path``'s streams into ``out_path`` (blocking; run it in an
    executor). Written beside the target and renamed into place, so
    ``out_path`` is either the whole file or untouched. True on success."""
    import subprocess

    part = f"{out_path}.part"
    argv = remux_argv(
        binary or settings.read("AIDOT_FFMPEG"),
        ts_path,
        part,
        video_codec,
        fmt=_muxer(out_path),
    )
    try:
        done = subprocess.run(argv, capture_output=True, timeout=_REMUX_TIMEOUT_S)
    except (OSError, subprocess.SubprocessError) as exc:
        _LOGGER.debug("recording conversion to %s did not run: %r", out_path, exc)
        done = None
    if done is not None and done.returncode == 0 and os.path.getsize(part) > 0:
        os.replace(part, out_path)
        return True
    if done is not None:
        _LOGGER.debug(
            "recording conversion to %s failed rc=%s: %s",
            out_path,
            done.returncode,
            done.stderr.decode("utf-8", "replace")[-300:],
        )
    try:
        os.unlink(part)
    except OSError:
        pass
    return False


class TsCopyRecorder:
    """Record a DTLS session's video and audio to an MPEG-TS file, without
    re-encoding. Same ``start()``/``stop()`` contract as aiortc's MediaRecorder.

    The caller installs the encoded taps on the session's receivers, sending
    video to :attr:`vq` and audio to :attr:`aq`.
    """

    def __init__(
        self,
        path: str,
        device_id: Optional[str] = None,
        video_codec: Optional[str] = "h264",
        file=None,
    ) -> None:
        self._path = path
        # None: the first keyframe names it (SD playback, H264 or H265).
        self._video_codec = video_codec
        self._device_id = device_id or "?"
        self.vq: "queue.Queue" = queue.Queue(maxsize=_QUEUE_MAX)
        self.aq: "queue.Queue" = queue.Queue(maxsize=_QUEUE_MAX)
        self._stop_flag = threading.Event()
        self._progress = [0.0]
        self._thread: Optional[threading.Thread] = None
        self._state: dict = {}
        self._stopped = False
        # Set when stop() leaves the file for _finish_late to close.
        self._finishing_late = False
        # Called first thing in stop(), for whoever still holds packets for
        # this recording (the SD playback tap's reorder buffer).
        self.on_stop: "list" = []
        # Opened before the session connects, so an unwritable path fails
        # while there is nothing to clean up: by the caller in an executor
        # (``file``; an open() on an event loop blocks it), or here. Held open
        # until the mux thread is done with it - no single block encloses
        # that, so no context manager.
        self._file = file if file is not None else open(self._path, "wb")  # noqa: SIM115

    async def start(self) -> None:
        if self._thread is not None or self._stopped:
            return
        self._thread = threading.Thread(
            target=_dtls_av_mux_run,
            args=(self.vq, self.aq, self._file, self._progress, self._stop_flag),
            kwargs={
                "align_audio_start": True,
                "state": self._state,
                "video_codec": self._video_codec,
            },
            name="aidot-dtls-record",
            daemon=True,
        )
        self._thread.start()

    async def stop(self) -> None:
        """Write what has been queued, finish the file and close it. Idempotent."""
        if self._stopped:
            return
        self._stopped = True
        for _cb in self.on_stop:
            try:
                _cb()
            except Exception:
                _LOGGER.debug("recording stop callback failed", exc_info=True)
        if self._thread is None:
            self._close()
            return
        self._stop_flag.set()
        loop = asyncio.get_running_loop()
        await loop.run_in_executor(None, self._thread.join, _JOIN_S)
        if self._thread.is_alive():
            # Still writing its tail: closing the file under it would truncate
            # the recording. Let it finish, then close.
            _LOGGER.warning(
                "camera %s: recording to %s is taking more than %.0f s to"
                " finish; it will be closed when it does",
                self._device_id,
                self._path,
                _JOIN_S,
            )
            self._finishing_late = True
            loop.run_in_executor(None, self._finish_late)
            return
        self._close()

    def _finish_late(self) -> None:
        self._thread.join()
        self._close()

    def _close(self) -> None:
        if self._state.get("failed"):
            _LOGGER.warning(
                "camera %s: recording to %s did not complete - a write failed",
                self._device_id,
                self._path,
            )
        try:
            self._file.close()
        except Exception:
            _LOGGER.debug("swallowed exception in %s", "_close", exc_info=True)


class Mp4CopyRecorder(TsCopyRecorder):
    """Record like :class:`TsCopyRecorder`, into an MPEG-TS beside ``path``
    (see :func:`copy_record_path`), and at stop copy its streams into ``path``
    (MP4 or QuickTime, by suffix) with ffmpeg; nothing is re-encoded.

    On success the MPEG-TS is removed. On failure it is kept and named in a
    WARNING, so a recording is never lost to the conversion. A capture that
    got no data (an open that failed) is removed without a word.
    """

    def __init__(
        self,
        path: str,
        device_id: Optional[str] = None,
        video_codec: Optional[str] = "h264",
        file=None,
    ) -> None:
        self.final_path = str(path)
        super().__init__(
            copy_record_path(path) or f"{path}.ts",
            device_id=device_id,
            video_codec=video_codec,
            file=file,
        )

    async def stop(self) -> None:
        """Finish the MPEG-TS, then convert it to the requested container.
        Idempotent."""
        if self._stopped:
            return
        await super().stop()
        if self._finishing_late:
            return  # _finish_late converts once the mux thread has closed it
        await asyncio.get_running_loop().run_in_executor(None, self._convert)

    def _finish_late(self) -> None:
        super()._finish_late()
        self._convert()

    def _convert(self) -> None:
        ts_path = self._path
        try:
            size = os.path.getsize(ts_path)
        except OSError:
            return
        if size == 0:
            try:
                os.unlink(ts_path)
            except OSError:
                pass
            return
        if remux_to_mp4(ts_path, self.final_path, self._video_codec):
            try:
                os.unlink(ts_path)
            except OSError:
                pass
            return
        _LOGGER.warning(
            "camera %s: the recording could not be converted to %s; it is kept"
            " as %s (MPEG-TS, which VLC and ffplay play)",
            self._device_id,
            self.final_path,
            ts_path,
        )

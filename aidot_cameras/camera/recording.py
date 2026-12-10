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
through the same copy mux into an MPEG-TS beside it (``<output_path>.ts``, or
the first free ``<output_path>.<n>.ts``: an existing file is never written
over), and that file's packets are then copied into the requested container
with PyAV, in process (``+faststart``, HEVC tagged ``hvc1``): still nothing
re-encoded, no ffmpeg binary needed, and a file that plays from its first byte.
The conversion runs after the capture is closed and off the event loop; a
session starts it only after the camera is released, and waits for it last. If it fails, or the capture itself failed to
write, the MPEG-TS is kept and named in a WARNING rather than lost.
MediaRecorder is still used for every other container.

An SDES session's recording is written by ffmpeg, not by this recorder, but
an MP4 or QuickTime target is handled the same way: ffmpeg records into an
MPEG-TS beside it (:func:`reserve_capture`, the same names), and the session
converts it with :func:`convert_capture` once the camera is released.
"""

from __future__ import annotations

import asyncio
import logging
import os
import queue
import threading
from typing import Optional

from .protocol import _dtls_av_mux_run

_LOGGER = logging.getLogger(__name__)

#: File suffixes recorded by copying (the copy mux writes MPEG-TS only).
TS_SUFFIXES = (".ts", ".m2ts", ".mts")

#: Frames the taps may queue ahead of the mux thread (as the DTLS serve uses).
_QUEUE_MAX = 600

#: How long stop() waits for the mux thread to write its tail and close.
_JOIN_S = 10.0


#: File suffixes recorded by copying to MPEG-TS and converting at stop, and the
#: container each is written as.
MP4_SUFFIXES = {".mp4": "mp4", ".m4v": "mp4", ".mov": "mov"}


def is_ts_path(path: str) -> bool:
    """True when ``path`` names an MPEG-TS file the copy recorder can write."""
    return os.path.splitext(str(path))[1].lower() in TS_SUFFIXES


def is_mp4_path(path: str) -> bool:
    """True when ``path`` names an MP4/QuickTime file recorded by copying."""
    return os.path.splitext(str(path))[1].lower() in MP4_SUFFIXES


def copy_record_path(path: str) -> Optional[str]:
    """The MPEG-TS file the copy mux writes for ``path``: ``path`` itself for
    a .ts, ``<path>.ts`` for an MP4/QuickTime target (open_capture takes the
    first free variant of it), None for any other container (aiortc's
    MediaRecorder records those)."""
    if is_ts_path(path):
        return str(path)
    if is_mp4_path(path):
        return f"{path}.ts"
    return None


def open_capture(path: str):
    """Open the MPEG-TS the copy mux writes for ``path`` (blocking; run it in
    an executor). A .ts target is opened as it always was. For an MP4 target
    the capture is a new file beside it, created exclusively: ``<path>.ts``,
    else ``<path>.1.ts``, ``<path>.2.ts``..., so a file already there - say a
    capture an earlier failed conversion kept - is never written over. The
    file's ``name`` is the capture's path."""
    ts_path = copy_record_path(path)
    if ts_path is None:
        raise ValueError(f"not a copy-recorded path: {path!r}")
    if is_ts_path(path):
        return open(ts_path, "wb")  # the recorder closes it
    for n in range(1000):
        candidate = f"{path}.ts" if n == 0 else f"{path}.{n}.ts"
        try:
            return open(candidate, "xb")  # the recorder closes it
        except FileExistsError:
            continue
    raise FileExistsError(f"no free capture name beside {path!r}")


def reserve_capture(path: str) -> str:
    """Create the MPEG-TS capture for an MP4/QuickTime ``path`` the way
    :func:`open_capture` does - a new file, never one already there - and
    return its path, closed, for another process to write: the SDES
    session's ffmpeg, which runs with ``-y`` (blocking; run it in an
    executor)."""
    if not is_mp4_path(path):
        raise ValueError(f"not an MP4 or QuickTime path: {path!r}")
    with open_capture(path) as fh:
        return fh.name


def remux_to_mp4(ts_path: str, out_path: str) -> None:
    """Copy ``ts_path``'s video and audio packets into ``out_path`` (MP4 or
    QuickTime, by suffix) without re-encoding (blocking; run it in an
    executor). HEVC is tagged hvc1, the tag Apple's players require; the MP4
    muxer converts the ADTS AAC itself. Written beside the target and renamed
    into place, so ``out_path`` is either the whole file or untouched.

    An audio stream with no sample rate is left out: the copy mux declares
    its AAC track before any audio arrives, so a camera whose audio never
    came leaves one, and the MP4 muxer refuses it - the whole file would be
    lost for want of a track that is empty anyway. A packet the muxer refuses
    (a timestamp that steps back) is skipped and counted rather than ending
    the copy. Raises, with the reason, when nothing usable could be written.
    """
    import av

    part = f"{out_path}.part"
    fmt = MP4_SUFFIXES.get(os.path.splitext(str(out_path))[1].lower(), "mp4")
    try:
        with av.open(ts_path) as src:
            audio = next(iter(src.streams.audio), None)
            if audio is not None and not audio.codec_context.sample_rate:
                audio = None
            picked = [
                s for s in (next(iter(src.streams.video), None), audio) if s is not None
            ]
            if not picked:
                raise ValueError("no video or audio stream")
            written = skipped = 0
            with av.open(
                part, "w", format=fmt, options={"movflags": "+faststart"}
            ) as dst:
                out = {}
                for stream in picked:
                    copy = dst.add_stream_from_template(stream)
                    if stream.type == "video" and stream.codec_context.name == "hevc":
                        copy.codec_tag = "hvc1"
                    out[stream.index] = copy
                for packet in src.demux(*picked):
                    if packet.dts is None:  # the demuxer's end-of-stream flush
                        continue
                    packet.stream = out[packet.stream.index]
                    try:
                        dst.mux(packet)
                    except av.FFmpegError:  # its subclass varies by PyAV version
                        if not written:
                            raise  # the header itself was refused
                        skipped += 1
                        continue
                    written += 1
            if not written:
                raise ValueError("no packets to copy")
            if skipped:
                _LOGGER.debug(
                    "recording conversion to %s skipped %d packet(s) the muxer refused",
                    out_path,
                    skipped,
                )
        os.replace(part, out_path)
    except BaseException:
        try:
            os.unlink(part)
        except OSError:
            pass
        raise


def convert_capture(
    ts_path: str, out_path: str, device_id: Optional[str] = None
) -> bool:
    """Copy a closed MPEG-TS capture into ``out_path`` (:func:`remux_to_mp4`)
    and remove it (blocking; run it in an executor). Never raises.

    A capture that got no data (an open that failed) is removed without a
    word. When the copy fails the capture is kept and a WARNING names it and
    says why, so a recording is never lost to the conversion. True when
    ``out_path`` was written. Shared by every recording that captures to
    MPEG-TS for an MP4 or QuickTime target: :class:`Mp4CopyRecorder` (DTLS)
    and the SDES session's ffmpeg capture.
    """
    try:
        size = os.path.getsize(ts_path)
    except OSError:
        return False
    if size == 0:
        try:
            os.unlink(ts_path)
        except OSError:
            pass
        return False
    try:
        remux_to_mp4(ts_path, out_path)
    except Exception as exc:
        _LOGGER.warning(
            "camera %s: the recording could not be converted to %s (%r);"
            " it is kept as %s (MPEG-TS, which VLC and ffplay play)",
            device_id or "?",
            out_path,
            exc,
            ts_path,
        )
        return False
    try:
        os.unlink(ts_path)
    except OSError:
        pass
    return True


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
        self._late: Optional[asyncio.Future] = None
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
            self._late = loop.run_in_executor(None, self._finish_late)
            return
        self._close()

    async def wait_converted(self) -> None:
        """Nothing to wait for: an MPEG-TS is finished when stop() returns.
        Mp4CopyRecorder converts here; a session calls this for both, after
        it has let the camera go."""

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
    (see :func:`open_capture`), and convert it into ``path`` (MP4 or
    QuickTime, by suffix) once the capture is closed; nothing is re-encoded.

    ``stop()`` closes the capture as TsCopyRecorder's does;
    :meth:`wait_converted` then converts it. A session calls them apart,
    releasing the camera in between, so nothing of the copy - not even its
    CPU - overlaps the camera's teardown.

    On success the MPEG-TS is removed. On failure, or when the capture itself
    failed to write, it is kept and named in a WARNING, so a recording is
    never lost to the conversion. A capture that got no data (an open that
    failed) is removed without a word.
    """

    def __init__(
        self,
        path: str,
        device_id: Optional[str] = None,
        video_codec: Optional[str] = "h264",
        file=None,
    ) -> None:
        if not is_mp4_path(path):
            # A .ts target is TsCopyRecorder's: converting it "into itself"
            # would delete the recording.
            raise ValueError(f"not an MP4 or QuickTime path: {path!r}")
        self.final_path = str(path)
        if file is None:
            file = open_capture(path)
        self._converted: Optional[asyncio.Future] = None
        super().__init__(
            file.name, device_id=device_id, video_codec=video_codec, file=file
        )

    async def stop(self) -> None:
        """Finish and close the MPEG-TS. The conversion is started by
        :meth:`wait_converted`, which a session calls once it has let the
        camera go. Idempotent."""
        await super().stop()

    async def wait_converted(self) -> None:
        """Convert the closed capture into ``final_path`` and wait for it,
        off the event loop. The first call starts the conversion; every call,
        from any caller, waits for that one. Never raises.

        The exception is the late case: when the mux thread was still
        writing after stop()'s wait (it logged a WARNING saying so), the
        capture is converted once that thread lets go of it, and this does
        not wait for it - as stop() does not wait for that thread.
        """
        if not self._stopped or self._late is not None:
            return
        if self._converted is None:
            self._converted = asyncio.get_running_loop().run_in_executor(
                None, self._convert
            )
        try:
            await asyncio.shield(self._converted)
        except Exception:
            _LOGGER.debug("recording conversion task failed", exc_info=True)

    def _finish_late(self) -> None:
        super()._finish_late()
        self._convert()

    def _convert(self) -> None:
        if self._state.get("failed"):
            # _close has said the write failed, naming this file. Converting a
            # truncated capture would need its size again in free space, and
            # deleting it would lose what was written: keep it as it is.
            return
        convert_capture(self._path, self.final_path, self._device_id)

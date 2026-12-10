"""Does a snapshot take its still from the camera's running live session?

``async_snapshot`` takes its still from a live session's latest keyframe when
the camera has one running, instead of opening a second session (see
``aidot_cameras/camera/live_still.py``). The keyframes are noted only on the
paths Home Assistant's live views use: the DTLS serve's video tap and the SDES
direct publisher. A session opened with ``async_open_webrtc_stream(output_path=
...)``, which is how ``live_validate.py`` streams, feeds none of them, so the
gate's own snapshot probe cannot show the reuse.

This opens each camera the way the integration does - ``start_keepalive`` with
an ``rtsp://`` push URL, which is a DTLS camera's direct publish and an SDES
camera's direct publisher - into :class:`RtspSink`, a throwaway RTSP server on
127.0.0.1 that stands in for go2rtc: it accepts the publish and counts the RTP
it receives, and nothing reads it back. Once media has arrived it calls
``async_snapshot`` and reports:

- ``snapshot_opens``: stream opens the snapshot made itself (0 = the still
  came from the live session), counted by wrapping
  ``async_open_webrtc_stream`` for the call and attributing each open to the
  task that made it, so a serve-loop reconnect in the same window
  (``other_opens``) is not taken for the snapshot's;
- ``snapshot_s``, and whether ``async_snapshot`` said it succeeded;
- ``jpeg``: the file's size, SOI and EOI markers, and its dimensions as PyAV
  decodes them;
- ``fallback_reason``: why the library opened a session after all, from its
  own ``async_snapshot:`` log lines (``library_says``).

Advisory: ``live_validate.py --live-still`` runs it after the gating pass and
adds it to the report; it never changes the exit code.
"""

from __future__ import annotations

import asyncio
import logging
import os
import socket
import struct
import threading
import time
from typing import Callable, Optional

#: The library logger whose ``async_snapshot:`` lines say how a still was taken.
SNAPSHOT_LOGGER = "aidot_cameras.camera.client"

#: Verdicts, per camera.
LIVE = "LIVE"  # the still came from the live session; no second open
FELL_BACK = "FELL_BACK"  # the snapshot opened a session of its own
SNAPSHOT_FAILED = "SNAPSHOT_FAILED"  # no second open, but no usable still
NO_MEDIA = "NO_MEDIA"  # the live session never published media
NO_SESSION = "NO_SESSION"  # the keepalive gave up (a busy camera, say)
ERROR = "ERROR"

#: The library's reasons for opening a session after all, by its log line.
_REASONS = (
    ("keeps no stills", "keeps_no_stills"),
    ("gave no keyframe", "no_keyframe_in_time"),
)


# --------------------------------------------------------------------------- #
# The stand-in for go2rtc
# --------------------------------------------------------------------------- #


class RtspSink:
    """A throwaway RTSP server that accepts publishes and counts their RTP.

    Speaks what the library's publishers send (``RtspPublisher``, and ffmpeg's
    RTSP muxer for an SDES session that keeps ffmpeg): OPTIONS, ANNOUNCE, SETUP
    with TCP-interleaved transport, RECORD, TEARDOWN, all answered 200, any
    path accepted. Interleaved frames on even channels are RTP and are counted
    per path. Binds 127.0.0.1 on a free port; one thread per connection.
    """

    def __init__(self, host: str = "127.0.0.1", port: int = 0) -> None:
        self._srv = socket.socket()
        self._srv.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        self._srv.bind((host, port))
        self._srv.listen(16)
        self.host = host
        self.port = self._srv.getsockname()[1]
        self._lock = threading.Lock()
        self._rtp: dict = {}
        self._conns: list = []
        self._closed = False
        threading.Thread(target=self._accept, name="rtsp-sink", daemon=True).start()

    def url(self, name: str) -> str:
        return f"rtsp://{self.host}:{self.port}/{name}"

    def rtp_packets(self, name: str) -> int:
        """RTP packets received so far for the stream ``name``."""
        with self._lock:
            return self._rtp.get(name, 0)

    def close(self) -> None:
        self._closed = True
        try:
            self._srv.close()
        except OSError:
            pass
        with self._lock:
            conns, self._conns = self._conns, []
        for c in conns:
            try:
                c.close()
            except OSError:
                pass

    def _accept(self) -> None:
        while not self._closed:
            try:
                conn, _ = self._srv.accept()
            except OSError:
                return
            with self._lock:
                self._conns.append(conn)
            threading.Thread(
                target=self._serve, args=(conn,), name="rtsp-sink-conn", daemon=True
            ).start()

    def _count(self, name: Optional[str], channel: int) -> None:
        if name is None or channel % 2:
            return  # before ANNOUNCE, or RTCP
        with self._lock:
            self._rtp[name] = self._rtp.get(name, 0) + 1

    def _serve(self, conn: socket.socket) -> None:
        buf = b""
        name: Optional[str] = None
        try:
            while True:
                progressed = True
                while progressed:
                    progressed = False
                    if buf[:1] == b"$":
                        if len(buf) < 4:
                            break
                        n = struct.unpack_from("!H", buf, 2)[0]
                        if len(buf) < 4 + n:
                            break
                        self._count(name, buf[1])
                        buf = buf[4 + n :]
                        progressed = True
                        continue
                    head, sep, rest = buf.partition(b"\r\n\r\n")
                    if not sep:
                        break
                    lines = head.decode("latin-1").split("\r\n")
                    hdr = {}
                    for ln in lines[1:]:
                        k, _, v = ln.partition(":")
                        hdr[k.strip().lower()] = v.strip()
                    clen = int(hdr.get("content-length", "0") or 0)
                    if len(rest) < clen:
                        break
                    buf = rest[clen:]
                    progressed = True
                    parts = lines[0].split(" ")
                    method = parts[0]
                    uri = parts[1] if len(parts) > 1 else ""
                    extra = ""
                    if method == "ANNOUNCE":
                        name = _stream_name(uri)
                        with self._lock:
                            self._rtp.setdefault(name, 0)
                    elif method == "SETUP":
                        extra = (
                            f"Transport: {hdr.get('transport', '')}\r\n"
                            "Session: 1;timeout=60\r\n"
                        )
                    elif method == "OPTIONS":
                        extra = "Public: OPTIONS, ANNOUNCE, SETUP, RECORD, TEARDOWN\r\n"
                    conn.sendall(
                        (
                            f"RTSP/1.0 200 OK\r\nCSeq: {hdr.get('cseq', '0')}\r\n"
                            f"{extra}\r\n"
                        ).encode()
                    )
                    if method == "TEARDOWN":
                        return
                chunk = conn.recv(65536)
                if not chunk:
                    return
                buf += chunk
        except OSError:
            return
        finally:
            try:
                conn.close()
            except OSError:
                pass


def _stream_name(uri: str) -> str:
    """``rtsp://host:port/name`` -> ``name``."""
    path = uri.split("://", 1)[-1]
    return path.split("/", 1)[1] if "/" in path else ""


# --------------------------------------------------------------------------- #
# The still
# --------------------------------------------------------------------------- #


def jpeg_facts(data: bytes) -> dict:
    """Size, SOI and EOI markers, and the dimensions PyAV decodes ``data`` to."""
    out: dict = {
        "bytes": len(data),
        "soi": data[:2] == b"\xff\xd8",
        "eoi": data[-2:] == b"\xff\xd9",
    }
    try:
        import av

        dec = av.CodecContext.create("mjpeg", "r")
        frames = list(dec.decode(av.Packet(data))) + list(dec.decode(None))
        if frames:
            out["width"], out["height"] = frames[0].width, frames[0].height
        else:
            out["decode_error"] = "no frame"
    except Exception as exc:
        out["decode_error"] = f"{type(exc).__name__}: {exc}"[:120]
    out["valid"] = bool(
        out["soi"] and out["eoi"] and out.get("width") and out.get("height")
    )
    return out


def _read(path: str) -> bytes:
    try:
        with open(path, "rb") as fh:
            return fh.read()
    except OSError:
        return b""


class _SnapshotLines(logging.Handler):
    """The library's ``async_snapshot`` lines, with the camera id masked."""

    def __init__(self, device_id: str) -> None:
        super().__init__(logging.DEBUG)
        self._device_id = str(device_id or "")
        self.lines: list = []

    def emit(self, record: logging.LogRecord) -> None:
        try:
            msg = record.getMessage()
        except Exception:
            return
        if not msg.startswith("async_snapshot"):
            return
        if self._device_id:
            msg = msg.replace(self._device_id, "<camera>")
        self.lines.append(f"{record.levelname} {msg}")


def fallback_reason(lines: list) -> Optional[str]:
    """Why the library opened a session for the still, from its own lines."""
    for line in lines:
        for needle, reason in _REASONS:
            if needle in line:
                return reason
    return None


# --------------------------------------------------------------------------- #
# The probe
# --------------------------------------------------------------------------- #


async def _wait_for(
    pred: Callable[[], bool],
    budget: float,
    *,
    give_up: Optional[Callable[[], bool]] = None,
    poll: float = 0.25,
) -> Optional[float]:
    """Seconds until ``pred()`` held, or None when ``budget`` ran out or
    ``give_up()`` held first."""
    t0 = time.monotonic()
    while True:
        if pred():
            return round(time.monotonic() - t0, 1)
        if give_up is not None and give_up():
            return None
        if time.monotonic() - t0 >= budget:
            return None
        await asyncio.sleep(poll)


def _library_hooks():
    """``(control_session, session_is_live, live_still_of)`` from the library
    under test; ``live_still_of`` is None in a library that predates it, where
    the probe still runs and shows the snapshot opening a session."""
    from aidot_cameras.camera.controls import _session_is_live, control_session

    try:
        from aidot_cameras.camera.live_still import live_still_of
    except ImportError:
        live_still_of = None
    return control_session, _session_is_live, live_still_of


async def probe_live_still(
    dc,
    sink: RtspSink,
    *,
    stream_name: str,
    out_dir: str = "/tmp",
    media_budget_s: float = 120.0,
    keyframe_wait_s: float = 20.0,
    snapshot_timeout_s: float = 30.0,
    hooks=None,
) -> dict:
    """Open ``dc`` through its live serve into ``sink``, wait for media, take a
    snapshot and say where its still came from. Never raises; stops the
    session it started."""
    control_session, session_is_live, live_still_of = hooks or _library_hooks()
    out: dict = {"serve": "rtsp-push"}
    holder = live_still_of(dc) if live_still_of is not None else None
    out["keyframe_store"] = holder is not None
    path = os.path.join(out_dir, f"live_still_{str(dc.device_id)[:8]}.jpg")
    try:
        if os.path.exists(path):
            os.remove(path)
    except OSError:
        pass

    def _live_session():
        session = control_session(dc)
        return session if session is not None and session_is_live(session) else None

    t0 = time.monotonic()
    try:
        await dc.start_keepalive(rtsp_push_url=sink.url(stream_name), stream_idle_s=0)
        media_s = await _wait_for(
            lambda: sink.rtp_packets(stream_name) > 0 and _live_session() is not None,
            media_budget_s,
            give_up=lambda: not getattr(dc, "_streaming_active", True),
        )
        if media_s is None:
            out["rtp_packets"] = sink.rtp_packets(stream_name)
            if not getattr(dc, "_streaming_active", True):
                out["verdict"] = NO_SESSION
                out["error"] = "the keepalive ended before any media (busy camera?)"
            else:
                out["verdict"] = NO_MEDIA
                out["error"] = f"no media published within {media_budget_s:.0f}s"
            return out
        out["media_s"] = media_s
        if holder is not None:
            out["keyframe_s"] = await _wait_for(
                lambda: holder.kept_within(10.0), keyframe_wait_s
            )
        out["rtp_packets"] = sink.rtp_packets(stream_name)
        session_before = _live_session()

        # Count the opens made while the snapshot runs, and which task made
        # each: the snapshot's own, or the serve loop reconnecting.
        opens: list = []
        had_own = "async_open_webrtc_stream" in vars(dc)
        original = dc.async_open_webrtc_stream

        async def _counting_open(*args, **kwargs):
            opens.append(asyncio.current_task())
            return await original(*args, **kwargs)

        lines = _SnapshotLines(getattr(dc, "device_id", ""))
        logger = logging.getLogger(SNAPSHOT_LOGGER)
        level = logger.level
        snap = None
        ok = False
        t_snap = time.monotonic()
        try:
            logger.addHandler(lines)
            # The "taken from the live session" and "keeps no stills" lines
            # are DEBUG; raised for the snapshot only.
            logger.setLevel(logging.DEBUG)
            dc.async_open_webrtc_stream = _counting_open
            snap = asyncio.ensure_future(
                dc.async_snapshot(path, timeout=snapshot_timeout_s)
            )
            ok = await asyncio.wait_for(asyncio.shield(snap), snapshot_timeout_s + 15)
        except TimeoutError:
            snap.cancel()
            out["snapshot_error"] = "timed out"
        except Exception as exc:
            out["snapshot_error"] = f"{type(exc).__name__}: {exc}"[:120]
        finally:
            out["snapshot_s"] = round(time.monotonic() - t_snap, 1)
            if had_own:
                dc.async_open_webrtc_stream = original
            else:
                vars(dc).pop("async_open_webrtc_stream", None)
            logger.removeHandler(lines)
            logger.setLevel(level)

        out["snapshot_ok"] = bool(ok)
        out["snapshot_opens"] = sum(1 for t in opens if t is snap)
        out["other_opens"] = len(opens) - out["snapshot_opens"]
        out["same_session"] = _live_session() is session_before
        out["library_says"] = lines.lines
        data = _read(path)
        if data:
            out["jpeg"] = jpeg_facts(data)
        if out["snapshot_opens"]:
            out["verdict"] = FELL_BACK
            out["fallback_reason"] = fallback_reason(lines.lines) or (
                "no_keyframe_store" if holder is None else "unknown"
            )
        elif ok and out.get("jpeg", {}).get("valid"):
            out["verdict"] = LIVE
        else:
            out["verdict"] = SNAPSHOT_FAILED
        return out
    except Exception as exc:
        out["verdict"] = ERROR
        out["error"] = f"{type(exc).__name__}: {exc}"[:200]
        return out
    finally:
        out["total_s"] = round(time.monotonic() - t0, 1)
        try:
            await dc.async_stop_streaming()
        except Exception as exc:
            out["stop_error"] = f"{type(exc).__name__}: {exc}"[:120]


def summary_line(res: dict) -> str:
    """One line for the run log."""
    parts = [res.get("verdict", "?")]
    for key, fmt in (
        ("media_s", "media={}s"),
        ("keyframe_s", "keyframe={}s"),
        ("snapshot_s", "snapshot={}s"),
        ("snapshot_opens", "snapshot_opens={}"),
        ("other_opens", "other_opens={}"),
        ("fallback_reason", "reason={}"),
    ):
        if res.get(key) is not None:
            parts.append(fmt.format(res[key]))
    jpeg = res.get("jpeg")
    if jpeg:
        size = (
            f"{jpeg['width']}x{jpeg['height']}"
            if jpeg.get("width")
            else jpeg.get("decode_error", "?")
        )
        parts.append(
            f"jpeg={jpeg['bytes']}B {size}"
            f" soi={'y' if jpeg['soi'] else 'n'} eoi={'y' if jpeg['eoi'] else 'n'}"
        )
    for key in ("snapshot_error", "error"):
        if res.get(key):
            parts.append(str(res[key]))
    return "  ".join(parts)

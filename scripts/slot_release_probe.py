"""Does a cancelled open free the camera's viewer slot, so a reopen gets in?

A measurement, not a test. Since 1.5.4 an open that is cancelled (or fails)
after the camera holds a session for it tells the camera to close that session:
an SDES open sends the SCTP ABORT its data channel would get on a normal stop
(``sdes_open._abort_failed_open``), a DTLS open closes its peer connection,
which sends an SCTP ABORT and a DTLS close_notify (``_run_open_abort``). A
camera that is not told holds the session until it times it out, and refuses
a reopen in that window as busy (-50002 / -50015).

One trial: open with ``async_open_webrtc_stream``; cancel the open the moment
the camera holds a session for it (the open's own status line that says so:
an SDES open's LIVING on the data channel, a DTLS open's connectionState
"connected"); then reopen at once, and again every ``AIDOT_SLOT_RETRY_S`` on a
refusal or failure, until a reopen returns a session or ``AIDOT_SLOT_GIVEUP_S``
passes. Recorded per trial: whether the cancel landed before the open returned,
whether the library said it told the camera, and per reopen attempt the time
since the cancel and the outcome (busy code, other error, or a session).

Arms (``AIDOT_SLOT_ARMS``, default ``cancel,silent,stop``):

- ``cancel``: the library as shipped;
- ``silent``: the same cancel with the camera NOT told - SDES: the ABORT
  sender is replaced by a no-op for the trial; DTLS: the vendored aiortc's SCTP
  ABORT and DTLS close_notify are suppressed for the trial (the sockets still
  close). This stands in for 1.5.3, whose SDES open did not tell the camera;
- ``stop``: no cancel - the open completes, is held ``AIDOT_SLOT_HOLD_S``,
  stopped normally (which tells the camera on both paths), and reopened.

Nothing printed or returned identifies a camera.
"""

from __future__ import annotations

import asyncio
import contextlib
import logging
import os
import tempfile
import time
from typing import Optional

ARMS_ENV = "AIDOT_SLOT_ARMS"
REPS_ENV = "AIDOT_SLOT_REPS"
CAMERAS_ENV = "AIDOT_SLOT_CAMERAS"
RETRY_ENV = "AIDOT_SLOT_RETRY_S"
GIVEUP_ENV = "AIDOT_SLOT_GIVEUP_S"
HOLD_ENV = "AIDOT_SLOT_HOLD_S"
REST_ENV = "AIDOT_SLOT_REST_S"

ARMS = ("cancel", "silent", "stop")

#: Status lines that mean the camera now holds a session for this open.
SDES_HELD = "DCEP_WAIT -> LIVING"
DTLS_HELD = "WebRTC connectionState -> connected"

#: The library's INFO line when a cancelled/failed open told the camera.
TOLD_TEXT = "told the camera to close the session"


def parse_arms(text: str) -> list:
    out = []
    for part in (text or "").split(","):
        part = part.strip().lower()
        if not part:
            continue
        if part not in ARMS:
            raise ValueError(f"unknown arm {part!r}")
        out.append(part)
    return out or list(ARMS)


def parse_cameras(text: str) -> list:
    """``"A000088#1,A001064#1"`` -> ``[("A000088", 1), ("A001064", 1)]``."""
    out = []
    for part in (text or "").split(","):
        part = part.strip().upper()
        if not part:
            continue
        model, _, idx = part.partition("#")
        out.append((model, int(idx or 1)))
    return out


def schedule(arms: list, reps: int, cameras: list) -> list:
    """Trials as ``(rep, arm, camera)``, cameras alternating inside each arm so
    one camera rests while the other is tried, arms rotated per repetition so
    no arm always runs first."""
    out = []
    for rep in range(reps):
        k = rep % len(arms) if arms else 0
        for arm in arms[k:] + arms[:k]:
            for cam in cameras:
                out.append((rep, arm, cam))
    return out


def held_line(line: str, sdes: bool) -> bool:
    return (SDES_HELD if sdes else DTLS_HELD) in line


def busy_code(exc: BaseException) -> Optional[int]:
    """The camera's refusal code if ``exc`` is a busy refusal, else None."""
    code = getattr(exc, "code", None)
    if type(exc).__name__ == "AidotCameraBusy" and isinstance(code, int):
        return code
    return None


def summarise_reopens(attempts: list) -> dict:
    """``attempts``: ``[{"at_s", "outcome", "code"?}]`` in order, ``outcome``
    one of ``ok``, ``busy``, ``error``."""
    ok = next((a for a in attempts if a["outcome"] == "ok"), None)
    return {
        "reopen_attempts": len(attempts),
        "busy_refusals": sum(1 for a in attempts if a["outcome"] == "busy"),
        "busy_codes": sorted({a.get("code") for a in attempts if a.get("code")}),
        "other_failures": sum(1 for a in attempts if a["outcome"] == "error"),
        "first_reopen_ok": bool(attempts) and attempts[0]["outcome"] == "ok",
        "reopen_ok_after_s": ok["at_s"] if ok else None,
    }


class _ToldHandler(logging.Handler):
    def __init__(self) -> None:
        super().__init__(logging.INFO)
        self.told = 0

    def emit(self, record) -> None:
        try:
            if TOLD_TEXT in record.getMessage():
                self.told += 1
        except Exception:
            pass


@contextlib.contextmanager
def silence_camera(sdes: bool):
    """For the ``silent`` arm: a cancelled open closes its sockets without
    telling the camera."""
    if sdes:
        from aidot_cameras.camera import sdes_open

        orig = sdes_open._abort_failed_open
        sdes_open._abort_failed_open = lambda *a, **k: False
        try:
            yield
        finally:
            sdes_open._abort_failed_open = orig
        return
    from aidot_cameras._vendor.aiortc import rtcdtlstransport, rtcsctptransport

    sctp_cls = rtcsctptransport.RTCSctpTransport
    dtls_cls = rtcdtlstransport.RTCDtlsTransport
    orig_abort = sctp_cls._abort
    orig_stop = dtls_cls.stop

    async def _no_abort(self):
        return None

    async def _quiet_stop(self):
        # As RTCDtlsTransport.stop, minus the close_notify write.
        task = getattr(self, "_task", None)
        if task is not None:
            task.cancel()
            self._task = None

    sctp_cls._abort = _no_abort
    dtls_cls.stop = _quiet_stop
    try:
        yield
    finally:
        sctp_cls._abort = orig_abort
        dtls_cls.stop = orig_stop


async def _stop(session) -> Optional[str]:
    try:
        await asyncio.wait_for(session.stop(), 15)
        return None
    except BaseException as exc:
        return f"{type(exc).__name__}: {exc}"[:120]


async def _open(dc, out_dir: str, tag: str, status_cb=None, timeout: float = 30.0):
    return await dc.async_open_webrtc_stream(
        timeout=timeout,
        output_path=os.path.join(out_dir, f"{tag}.ts"),
        max_seconds=60,
        status_callback=status_cb,
    )


async def run_trial(
    dc,
    arm: str,
    *,
    sdes: bool,
    retry_s: Optional[float] = None,
    giveup_s: Optional[float] = None,
    hold_s: Optional[float] = None,
) -> dict:
    """One trial on ``dc``. Never raises; leaves no session open."""
    if retry_s is None:
        retry_s = float(os.environ.get(RETRY_ENV) or 4.0)
    if giveup_s is None:
        giveup_s = float(os.environ.get(GIVEUP_ENV) or 150.0)
    if hold_s is None:
        hold_s = float(os.environ.get(HOLD_ENV) or 3.0)
    out: dict = {"arm": arm, "transport": "SDES" if sdes else "DTLS"}
    loop = asyncio.get_running_loop()
    told = _ToldHandler()
    lib_logger = logging.getLogger("aidot_cameras")
    lib_logger.addHandler(told)
    prev_level = lib_logger.level
    if lib_logger.getEffectiveLevel() > logging.INFO:
        lib_logger.setLevel(logging.INFO)
    out_dir = tempfile.mkdtemp(prefix="slotp-")
    t0 = time.monotonic()
    held_at: list = []
    task: Optional[asyncio.Task] = None

    def _status(line: str) -> None:
        if held_at or arm == "stop" or not held_line(str(line), sdes):
            return
        held_at.append(time.monotonic() - t0)
        if task is not None:
            loop.call_soon_threadsafe(task.cancel)

    try:
        ctx = silence_camera(sdes) if arm == "silent" else contextlib.nullcontext()
        with ctx:
            task = asyncio.ensure_future(_open(dc, out_dir, "first", _status))
            session = None
            try:
                session = await task
                out["first_open"] = "returned"
            except asyncio.CancelledError:
                if task.cancelled():
                    out["first_open"] = "cancelled"
                else:
                    raise
            except Exception as exc:
                out["first_open"] = f"failed: {type(exc).__name__}"
                code = busy_code(exc)
                if code is not None:
                    out["first_open_busy_code"] = code
            out["first_open_s"] = round(time.monotonic() - t0, 2)
            out["held_status_s"] = round(held_at[0], 2) if held_at else None
            if session is not None:
                if arm == "stop":
                    await asyncio.sleep(hold_s)
                # A cancel that came too late (the open had returned) ends as
                # a normal stop; the trial says so in first_open.
                out["first_stop_error"] = await _stop(session)
            # Let the teardown (bounded at 3 s in the library) finish.
            await asyncio.sleep(0.2)
        out["told_camera"] = told.told > 0
        t_end = time.monotonic()
        attempts = []
        n = 0
        while True:
            at = round(time.monotonic() - t_end, 2)
            n += 1
            try:
                s2 = await _open(dc, out_dir, f"re{n}")
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                code = busy_code(exc)
                attempts.append(
                    {
                        "at_s": at,
                        "outcome": "busy" if code is not None else "error",
                        "code": code,
                        "error": None if code is not None else type(exc).__name__,
                        "took_s": round(time.monotonic() - t_end - at, 2),
                    }
                )
            else:
                attempts.append(
                    {
                        "at_s": at,
                        "outcome": "ok",
                        "took_s": round(time.monotonic() - t_end - at, 2),
                    }
                )
                await asyncio.sleep(1.0)
                out["reopen_stop_error"] = await _stop(s2)
                break
            if time.monotonic() - t_end > giveup_s:
                break
            await asyncio.sleep(retry_s)
        out["reopens"] = attempts
        out.update(summarise_reopens(attempts))
        out["verdict"] = "OK"
    except Exception as exc:
        out["verdict"] = "ERROR"
        out["error"] = f"{type(exc).__name__}: {exc}"[:200]
    finally:
        lib_logger.removeHandler(told)
        lib_logger.setLevel(prev_level)
        out["total_s"] = round(time.monotonic() - t0, 1)
        try:
            import shutil

            shutil.rmtree(out_dir, ignore_errors=True)
        except Exception:
            pass
    return out


def trial_line(label: str, res: dict) -> str:
    re_ = " ".join(
        f"{a['at_s']}s:{a['outcome']}{'(' + str(a['code']) + ')' if a.get('code') else ''}"
        + (f"[{a['error']}]" if a.get("error") else "")
        for a in res.get("reopens") or []
    )
    return (
        f"{label} arm={res.get('arm')} first_open={res.get('first_open')}"
        f" at={res.get('first_open_s')}s held_status={res.get('held_status_s')}s"
        f" told={res.get('told_camera')} reopen_ok_after={res.get('reopen_ok_after_s')}s"
        f" busy={res.get('busy_refusals')} other_fail={res.get('other_failures')}"
        f" verdict={res.get('verdict')} {res.get('error') or ''} reopens: {re_}"
    )

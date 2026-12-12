"""Does the PTZ camera keep and return to a preset? THIS MOVES THE CAMERA.

A measurement, not a test. The library can send the TUTK PTZ preset commands
(``async_ptz_move`` with ``set_point`` = 10, ``goto`` = 12, ``clear_point`` =
11 and the slot in the payload's third byte), but nothing has shown the camera
acts on them. There is no position query, so the evidence is the picture.

One live session, opened the way Home Assistant opens it (``start_keepalive``
into ``RtspSink``, the SDES direct publisher), so every still is a keyframe the
live session already passed on (``live_still_of(dc)``), decoded in-process and
reduced to a small grayscale image. A still is always taken from a keyframe
that arrived after the camera was told to stop and had ``AIDOT_PTZP_SETTLE_S``
to settle. Differences are mean absolute differences of those images (0-255).

Sequence (direction ``AIDOT_PTZP_DIR``, default right; pan time
``AIDOT_PTZP_PAN_S``; speed ``AIDOT_PTZP_SPEED``; slot ``AIDOT_PTZP_SLOT``):

1. ``s0``, ``s0b``: two stills before anything - the noise floor.
2. Control, no preset: pan away, stop (``c1``); pan back the same time, stop
   (``c2``). ``c1`` says a pan moves the picture; ``c2`` how well a timed pan
   back returns. If ``c1`` barely differs from ``s0`` the camera may be at an
   end stop: the control is repeated once the other way.
3. ``set_point`` at the current position, ``r``: the reference.
4. Pan away, stop (``a1``); ``goto`` the slot; ``g1`` after ``AIDOT_PTZP_GOTO_WAIT_S``.
   ``goto`` worked when ``g1`` is much closer to ``r`` than ``a1`` is.
5. If it did not, pan back by time (``f``), so the camera ends where it began.
6. If it did: ``clear_point``, pan away (``a2``), ``goto`` again (``g2``). A
   cleared slot leaves the camera where it is; then pan back by time (``f``).
   If the camera returned anyway, the clear did not take; it ends at ``r``.
7. ``clear_point`` is sent before the session ends in every case where
   ``set_point`` was sent, and ``z`` is the final still.

Any command the library refuses (returns False) stops the sequence; the camera
is then sent a stop and, if it was panned away, panned back. Nothing printed
or returned identifies a camera.
"""

from __future__ import annotations

import asyncio
import os
import time
from typing import Optional

SLOT_ENV = "AIDOT_PTZP_SLOT"
DIR_ENV = "AIDOT_PTZP_DIR"
PAN_ENV = "AIDOT_PTZP_PAN_S"
SPEED_ENV = "AIDOT_PTZP_SPEED"
SETTLE_ENV = "AIDOT_PTZP_SETTLE_S"
GOTO_WAIT_ENV = "AIDOT_PTZP_GOTO_WAIT_S"
CAMERA_ENV = "AIDOT_PTZP_CAMERA"

OPPOSITE = {"right": "left", "left": "right", "up": "down", "down": "up"}
#: Downscaled still size (width, height).
THUMB = (64, 36)


def mad(a, b) -> Optional[float]:
    """Mean absolute difference of two equal-sized grayscale arrays."""
    if a is None or b is None:
        return None
    import numpy as np

    return round(float(np.mean(np.abs(a.astype("float32") - b.astype("float32")))), 2)


def thumb_of(gray, size=THUMB):
    """Block-mean downscale of a 2-D uint8 array to ``size`` (w, h)."""
    w, h = size
    H, W = gray.shape
    gray = gray[: H - H % h, : W - W % w].astype("float32")
    H2, W2 = gray.shape
    return gray.reshape(h, H2 // h, w, W2 // w).mean(axis=(1, 3))


def decode_keyframe(au: bytes):
    """A keyframe access unit (Annex B H.264) -> its downscaled grayscale."""
    import av

    dec = av.CodecContext.create("h264", "r")
    frames = list(dec.decode(av.Packet(au))) + list(dec.decode(None))
    if not frames:
        return None
    return thumb_of(frames[0].to_ndarray(format="gray"))


def moved(d_ref_move: Optional[float], noise: Optional[float]) -> bool:
    """A pan changed the picture: well above the noise floor."""
    if d_ref_move is None:
        return False
    return d_ref_move >= max(4.0, 4 * (noise or 0.0))


def returned(
    d_ref_back: Optional[float], d_ref_away: Optional[float], noise: Optional[float]
) -> Optional[bool]:
    """After a goto, the picture is back near the reference: much closer to it
    than the panned-away still was, and near the noise floor. None when the
    pan away did not move the picture (nothing to judge)."""
    if d_ref_back is None or d_ref_away is None or not moved(d_ref_away, noise):
        return None
    return d_ref_back <= max(0.35 * d_ref_away, 3 * (noise or 0.0) + 1.0)


class Stills:
    """Keyframes from the live session, each newer than a given moment."""

    def __init__(self, holder) -> None:
        self._holder = holder
        self.images: dict = {}
        self.ages: dict = {}

    async def take(self, name: str, after: float, timeout: float = 15.0):
        """The first keyframe noted after monotonic ``after``, decoded."""
        t_end = time.monotonic() + timeout
        while time.monotonic() < t_end:
            latest = getattr(self._holder, "_latest", None)
            if latest is not None and latest[1] > after:
                img = await asyncio.get_running_loop().run_in_executor(
                    None, decode_keyframe, latest[0]
                )
                if img is not None:
                    self.images[name] = img
                    self.ages[name] = round(latest[1] - after, 2)
                    return img
            await asyncio.sleep(0.1)
        self.images[name] = None
        return None

    def d(self, a: str, b: str) -> Optional[float]:
        return mad(self.images.get(a), self.images.get(b))


async def probe_ptz_presets(
    dc, sink, *, stream_name: str, media_budget_s: float = 90.0
) -> dict:
    """Run the sequence above on ``dc``. Never raises; stops the session."""
    from aidot_cameras.camera.controls import _session_is_live, control_session
    from aidot_cameras.camera.live_still import live_still_of

    slot = int(os.environ.get(SLOT_ENV) or 8)
    away = (os.environ.get(DIR_ENV) or "right").strip().lower()
    pan_s = float(os.environ.get(PAN_ENV) or 1.5)
    speed = int(os.environ.get(SPEED_ENV) or 4)
    settle = float(os.environ.get(SETTLE_ENV) or 2.0)
    goto_wait = float(os.environ.get(GOTO_WAIT_ENV) or 8.0)
    out: dict = {
        "slot": slot,
        "direction": away,
        "pan_s": pan_s,
        "speed": speed,
        "steps": [],
    }
    steps = out["steps"]
    holder = live_still_of(dc)
    stills = Stills(holder)
    state = {
        "offset": 0,
        "slot_set": False,
    }  # pans away not yet undone (in pan_s units)
    t0 = time.monotonic()

    async def cmd(direction: str, preset: int = 0) -> bool:
        ok = await dc.async_ptz_move(direction, speed=speed, preset=preset)
        steps.append(
            {
                "t": round(time.monotonic() - t0, 2),
                "cmd": direction,
                "preset": preset,
                "ok": bool(ok),
            }
        )
        if not ok:
            raise RuntimeError(f"library refused {direction}")
        return ok

    async def pan(direction: str) -> float:
        await cmd(direction)
        await asyncio.sleep(pan_s)
        await dc.async_ptz_stop()
        steps.append({"t": round(time.monotonic() - t0, 2), "cmd": "stop"})
        state["offset"] += 1 if direction == away else -1
        return time.monotonic()

    async def still(name: str):
        await asyncio.sleep(settle)
        return await stills.take(name, time.monotonic() - 0.05)

    try:
        await dc.start_keepalive(rtsp_push_url=sink.url(stream_name), stream_idle_s=0)
        session = None
        while time.monotonic() - t0 < media_budget_s:
            s = control_session(dc)
            if s is not None and _session_is_live(s) and holder._latest is not None:
                session = s
                break
            if not getattr(dc, "_streaming_active", True):
                break
            await asyncio.sleep(0.25)
        if session is None:
            out["verdict"] = "NO_STILLS"
            out["note"] = "no H.264 keyframe noted (no media, or an H.265 session)"
            return out
        out["media_s"] = round(time.monotonic() - t0, 1)
        await still("s0")
        await still("s0b")
        noise = stills.d("s0", "s0b")
        out["noise"] = noise

        # Control: pan away and back by time, no preset.
        await pan(away)
        await still("c1")
        d_c1 = stills.d("s0", "c1")
        if not moved(d_c1, noise):
            # Perhaps an end stop in that direction: the pan did not move the
            # head, so the pan back moves it one unit the other way. Count in
            # the other direction from here on.
            await pan(OPPOSITE[away])
            await still("c1x")
            away = OPPOSITE[away]
            state["offset"] = 1 if moved(stills.d("s0", "c1x"), noise) else 0
            out["direction"] = away
            out["flipped"] = True
            await pan(away)
            await still("c1")
            d_c1 = stills.d("s0", "c1")
        await pan(OPPOSITE[away])
        await still("c2")
        out["control"] = {
            "s0_c1": d_c1,
            "s0_c2": stills.d("s0", "c2"),
            "c1_c2": stills.d("c1", "c2"),
        }

        # Preset.
        await cmd("set_point", slot)
        state["slot_set"] = True
        r_offset = state["offset"]
        await still("r")
        await pan(away)
        await still("a1")
        await cmd("goto", slot)
        await asyncio.sleep(goto_wait)
        await stills.take("g1", time.monotonic() - 0.05)
        d_r_a1 = stills.d("r", "a1")
        d_r_g1 = stills.d("r", "g1")
        goto_ok = returned(d_r_g1, d_r_a1, noise)
        out["preset"] = {
            "s0_r": stills.d("s0", "r"),
            "r_a1": d_r_a1,
            "r_g1": d_r_g1,
            "a1_g1": stills.d("a1", "g1"),
            "goto_returned": goto_ok,
            # The head moved on goto but not back to the reference: somewhere
            # this probe cannot undo by time. Reported, not acted on.
            "goto_moved_elsewhere": bool(
                not goto_ok and moved(stills.d("a1", "g1"), noise)
            ),
        }
        if out["preset"]["goto_moved_elsewhere"]:
            state["lost"] = True  # a timed pan back would not undo this
        if goto_ok:
            state["offset"] = r_offset
            await cmd("clear_point", slot)
            state["slot_set"] = False
            await pan(away)
            await still("a2")
            await cmd("goto", slot)
            await asyncio.sleep(goto_wait)
            await stills.take("g2", time.monotonic() - 0.05)
            cleared_back = returned(stills.d("r", "g2"), stills.d("r", "a2"), noise)
            out["clear"] = {
                "r_a2": stills.d("r", "a2"),
                "r_g2": stills.d("r", "g2"),
                "goto_after_clear_returned": cleared_back,
            }
            if cleared_back:
                state["offset"] = r_offset
        out["verdict"] = "OK"
    except Exception as exc:
        out["verdict"] = "ERROR"
        out["error"] = f"{type(exc).__name__}: {exc}"[:200]
    finally:
        # Always: no slot left set, the head stopped and panned back.
        try:
            await dc.async_ptz_stop()
        except Exception:
            pass
        if state["slot_set"]:
            try:
                ok = await dc.async_ptz_move("clear_point", speed=speed, preset=slot)
                steps.append(
                    {
                        "t": round(time.monotonic() - t0, 2),
                        "cmd": "clear_point",
                        "preset": slot,
                        "ok": bool(ok),
                    }
                )
                state["slot_set"] = not ok
            except Exception as exc:
                out["clear_error"] = f"{type(exc).__name__}: {exc}"[:120]
        try:
            if out.get("media_s") is None:
                raise RuntimeError("no session - nothing moved")
            if state.get("lost"):
                raise RuntimeError("head moved somewhere unknown - not panning back")
            while state["offset"] > 0:
                await pan(OPPOSITE[away])
            while state["offset"] < 0:
                await pan(away)
            await still("z")
            out["final"] = {
                "s0_z": stills.d("s0", "z"),
                "r_z": stills.d("r", "z"),
                "c2_z": stills.d("c2", "z"),
            }
        except Exception as exc:
            out["restore_error"] = f"{type(exc).__name__}: {exc}"[:120]
        out["slot_left_set"] = state["slot_set"]
        out["still_ages_s"] = stills.ages
        out["total_s"] = round(time.monotonic() - t0, 1)
        try:
            await dc.async_stop_streaming()
        except Exception as exc:
            out["stop_error"] = f"{type(exc).__name__}: {exc}"[:120]
    return out


def summary_lines(res: dict) -> list:
    lines = [
        f"verdict={res.get('verdict')} slot={res.get('slot')} dir={res.get('direction')}"
        f" pan={res.get('pan_s')}s speed={res.get('speed')} noise={res.get('noise')}"
        f" total={res.get('total_s')}s slot_left_set={res.get('slot_left_set')}"
        f" {res.get('error') or ''} {res.get('restore_error') or ''}"
    ]
    for k in ("control", "preset", "clear", "final"):
        if res.get(k):
            lines.append(f"{k}: {res[k]}")
    lines.append(f"still ages (s after the moment asked): {res.get('still_ages_s')}")
    lines.append(
        "steps: "
        + " ".join(
            f"{s['t']}:{s['cmd']}{'#' + str(s['preset']) if s.get('preset') else ''}"
            + ("" if s.get("ok", True) else "(REFUSED)")
            for s in res.get("steps") or []
        )
    )
    return lines

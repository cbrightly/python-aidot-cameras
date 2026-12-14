#!/usr/bin/env python3
"""Live A/B of direct publish (AIDOT_DIRECT_PUBLISH) against real cameras.

The validation gate for docs/DESIGN-direct-publish.md. ``live_validate.py``
records through ``output_path``, which deliberately keeps ffmpeg, so it never
exercises the direct publisher; this does. Run it on the camera LAN against a
go2rtc you control (not HA's bundled one - its API is on a unix socket):

    AIDOT_USERNAME=... AIDOT_PASSWORD=... \\
    python scripts/live_publish_ab.py --go2rtc http://127.0.0.1:1984 \\
        --rtsp-port 8554 --view-s 30 --soak-s 1800 --repeats 2

Per camera it alternates arms (``ffmpeg`` = flag off, ``direct`` = flag on;
a DTLS camera publishes directly in both, as it has no ffmpeg push any more),
waiting out the camera's ~120 s viewer-slot hold between opens, and for each
open measures what the integration relies on:

- ``attach_s``    start_keepalive -> go2rtc shows a pushed producer (the
                  integration's ``_await_publisher_attached``);
- ``first_frame_s`` / ``frames`` / ``fps`` / ``codecs``  a real RTSP consumer
                  (PyAV) reading the stream back from go2rtc;
- during ``--soak-s``: publisher churn (producer disappearing), this
                  process's thread and fd counts, and live ffmpeg children
                  (must be 0 for a direct-publish SDES/DTLS live view).

It stops the session between arms and removes the go2rtc stream it made.
Writes ``--report`` (JSON). Exit 0 when every direct-publish open attached and
decoded at least ``--min-frames``; the ffmpeg arm is the baseline, reported
but never failing the run.

Nothing here touches Home Assistant. Close the HA integration's sessions (or
stop HA) first: the camera allows few viewers and answers -50002 when busy.
On a shared (non-owner) account, as CI uses, set AIDOT_INCLUDE_SHARED_HOUSES=1
or no cameras are found.
"""

from __future__ import annotations

import argparse
import asyncio
import itertools
import json
import os
import sys
import threading
import time

import aiohttp

from aidot_cameras.camera.go2rtc import Go2rtcClient
from aidot_cameras.cloud_auth import _make_client
from aidot_cameras.const import (
    CONF_DEVICE_LIST,
    CONF_ID,
    CONF_MODEL_ID,
    CONF_NAME,
    is_camera_model,
)
from aidot_cameras.credentials import load_credentials

#: The camera holds a viewer slot ~120 s after a session ends (CAMERAS.md).
SLOT_HOLD_S = 125.0
ARMS = ("ffmpeg", "direct")
#: How far either side of the idle window a release may be timed and still be
#: on time. Early: the clock here starts once the reader has closed, a moment
#: after the library last saw it. Late: go2rtc takes a few seconds to stop
#: counting a reader that left, and both sides poll.
IDLE_EARLY_SLACK_S = 10.0
IDLE_LATE_SLACK_S = 60.0


def _model(dc) -> str:
    return getattr(getattr(dc, "info", None), "model_id", "") or ""


def _ffmpeg_children() -> int:
    """Live ffmpeg processes whose parent is this process."""
    me, n = os.getpid(), 0
    for pid in os.listdir("/proc"):
        if not pid.isdigit():
            continue
        try:
            with open(f"/proc/{pid}/stat") as f:
                stat = f.read()
            comm = stat[stat.index("(") + 1 : stat.rindex(")")]
            ppid = int(stat[stat.rindex(")") + 2 :].split()[1])
        except (OSError, ValueError):
            continue
        if ppid == me and comm.startswith("ffmpeg"):
            n += 1
    return n


def _fds() -> int:
    try:
        return len(os.listdir("/proc/self/fd"))
    except OSError:
        return -1


async def _stream_info(g2: Go2rtcClient, http, name: str) -> "dict | None":
    """go2rtc's record of one stream, or None when it cannot be read."""
    try:
        async with http.get(
            f"{g2.base_url}/api/streams", params={"src": name}, timeout=3
        ) as r:
            if r.status != 200:
                return None
            return await r.json(content_type=None) or {}
    except Exception:
        return None


def _has_publisher(info: "dict | None") -> bool:
    return any(not p.get("url") for p in (info or {}).get("producers") or [])


def _has_reader(info: "dict | None") -> "bool | None":
    """Whether go2rtc counts a reader of the stream - what the library takes
    for a viewer. None when go2rtc did not say."""
    if info is None:
        return None
    return bool(info.get("consumers"))


async def _publisher_attached(g2: Go2rtcClient, http, name: str) -> bool:
    return _has_publisher(await _stream_info(g2, http, name))


def _read_back(url: str, view_s: float, hold_s: float = 0.0) -> dict:
    """A real consumer: decode video from go2rtc for ``view_s`` seconds, then
    stay attached for ``hold_s`` more, counting packets without decoding.

    Staying attached matters for a soak: with no viewer, the library's idle
    release ends the session, which would read as publisher churn. The hold
    also records the longest gap between video packets (``max_gap_s``) - a
    stall a viewer would see."""
    import av

    out: dict = {
        "frames": 0,
        "decode_errors": 0,
        "damaged_decodes": 0,
        "hold_packets": 0,
        "max_gap_s": 0.0,
    }
    t0 = time.monotonic()
    try:
        c = av.open(url, options={"rtsp_transport": "tcp", "timeout": "15000000"})
    except Exception as exc:
        out["error"] = repr(exc)
        return out
    try:
        out["codecs"] = sorted(s.codec_context.name for s in c.streams)
        video = c.streams.video[0]
        # Packet by packet, so one undecodable packet is counted rather than
        # ending the read: c.decode() raised InvalidDataError on the first,
        # and a viewer (ffmpeg, Home Assistant's stream worker) logs it and
        # carries on. The count is reported; the live gate counts them too
        # (decode_err), so the two can be compared.
        done = False
        # The decoder conceals most damage without raising; it logs it, as
        # "error while decoding MB ..." per damaged slice. Counted as
        # damaged_decodes: pictures a viewer was shown smeared. The capture
        # is process-wide, so only h264 messages of that shape count.
        av.logging.set_level(av.logging.ERROR)
        capture = av.logging.Capture()
        logs = capture.__enter__()
        for packet in c.demux(video):
            try:
                frames = packet.decode()
            except av.error.InvalidDataError:
                out["decode_errors"] += 1
                frames = []
            for _frame in frames:
                if out["frames"] == 0:
                    out["first_frame_s"] = round(time.monotonic() - t0, 2)
                out["frames"] += 1
            if time.monotonic() - t0 >= view_s:
                done = True
                break
        capture.__exit__(None, None, None)
        out["damaged_decodes"] = sum(
            1
            for _lvl, name, msg in logs
            if name == "h264" and ("error while decoding" in msg or "conceal" in msg)
        )
        if not done and out["frames"] == 0:
            out["error"] = "the stream ended before any frame"
        span = time.monotonic() - t0 - out.get("first_frame_s", 0)
        out["fps"] = round(out["frames"] / span, 2) if span > 0 else 0
        if hold_s > 0:
            last = time.monotonic()
            end = last + hold_s
            for _pkt in c.demux(video):
                now = time.monotonic()
                out["max_gap_s"] = max(out["max_gap_s"], round(now - last, 2))
                last = now
                out["hold_packets"] += 1
                if now >= end:
                    break
    except Exception as exc:
        out["error"] = repr(exc)
    finally:
        c.close()
    out.setdefault("fps", 0)
    return out


async def _one_open(dc, g2, http, arm, args, soak_s: float) -> dict:
    name = f"aidot_{dc.device_id[:12]}"
    rtsp_url = g2.rtsp_url(name, args.rtsp_port)
    if arm == "direct":
        os.environ["AIDOT_DIRECT_PUBLISH"] = "1"
    else:
        os.environ.pop("AIDOT_DIRECT_PUBLISH", None)
    res: dict = {
        "arm": arm,
        "threads_before": threading.active_count(),
        "fds_before": _fds(),
    }
    # The integration's order: the stream must exist before a publish, with an
    # inert placeholder source (go2rtc cannot create an empty stream).
    await g2.ensure_stream(name, "http://127.0.0.1:1/placeholder.ts")
    t0 = time.monotonic()
    try:
        await dc.start_keepalive(
            rtsp_push_url=rtsp_url, go2rtc_url=g2.base_url, go2rtc_register=False
        )
        deadline = t0 + args.attach_budget_s
        while time.monotonic() < deadline:
            if await _publisher_attached(g2, http, name):
                res["attach_s"] = round(time.monotonic() - t0, 2)
                break
            await asyncio.sleep(0.25)
        if "attach_s" not in res:
            res["error"] = f"no publisher within {args.attach_budget_s:.0f}s"
            return res
        res["ffmpeg_children_live"] = _ffmpeg_children()
        reader = asyncio.get_running_loop().run_in_executor(
            None, _read_back, rtsp_url, args.view_s, soak_s
        )
        if soak_s:
            # Sample while the reader holds the stream (it runs view_s longer).
            await asyncio.sleep(args.view_s)
            res["soak"] = await _soak(g2, http, name, soak_s)
        res.update(await reader)
        # What the publisher saw over the same view, read before teardown:
        # a viewer's undecodable packets set beside the packets the reorder
        # buffer gave up on (lost) or got too late, which tells loss on the
        # path from damage that arrived whole.
        session = getattr(dc, "_stream_session", None)
        # Which path the media took: "direct" (the camera reached over the
        # LAN) or "relay" (through the cloud TURN server). A host on another
        # subnet than the camera can only use the relay, which is slower and
        # loses more - so a loss figure means nothing without it.
        media_stats = getattr(session, "media_stats", None)
        if callable(media_stats):
            try:
                res["media_path"] = media_stats().get("media_path")
            except Exception:  # a diagnostic must never fail the open
                pass
        pub = _publish_counters(session)
        if pub:
            res["publish"] = pub
        # And what the retransmission requests achieved over the same view.
        nack_stats = getattr(session, "nack_stats", None)
        if callable(nack_stats):
            try:
                if nack := nack_stats():
                    res["nack"] = nack
            except Exception as exc:  # a diagnostic must never fail the open
                res["nack"] = {"error": repr(exc)}
        if args.idle_check:
            res["idle_release"] = await _idle_release(dc, g2, http, name, args)
    finally:
        await dc.async_stop_streaming()
        await asyncio.sleep(3)
        res["threads_after"] = threading.active_count()
        res["fds_after"] = _fds()
        res["ffmpeg_children_after"] = _ffmpeg_children()
        await g2.remove_stream(name)
    return res


def _publish_counters(session) -> dict:
    """The direct publisher's counters for a live session, or {}.

    SDES direct publish runs a LoopbackRtpPublisher as the session's media
    process; its publish_stats() carries the reorder buffer's counts. Other
    transports have no such process and give {}."""
    stats = getattr(getattr(session, "_proc", None), "publish_stats", None)
    if not callable(stats):
        return {}
    try:
        s = stats()
    except Exception as exc:  # a diagnostic must never fail the open
        return {"error": repr(exc)}
    keys = (
        "packets",
        "reorder_skipped",
        "reorder_late",
        "reorder_duplicate",
        "reorder_by_kind",
        "dropped_resent",
        "damaged_episodes",
        "damaged_dropped",
        "damaged_hold_expired",
    )
    return {k: s.get(k) for k in keys if k in s}


def _idle_verdict(
    released_after_s: "float | None", window_s: float, reader_gone_s: float = 0.0
) -> str:
    """How a timed idle release compares with the camera's idle window.

    The window counts from the last moment go2rtc counted a reader, which is
    ``reader_gone_s`` into the wait: go2rtc goes on counting one for a while
    after it has closed, and to the library that is a viewer.

    ``never``: still up when the budget ran out, the battery-drain failure.
    ``early``: let go well before the window, which would cut a viewer that
    is slow to come back. ``late``: held well past it. ``on_time`` otherwise.
    ``no_window``: the camera is set never to release (window <= 0), so there
    is nothing to time.
    """
    if window_s <= 0:
        return "no_window"
    if released_after_s is None:
        return "never"
    since_reader = released_after_s - reader_gone_s
    if since_reader < window_s - IDLE_EARLY_SLACK_S:
        return "early"
    if since_reader > window_s + IDLE_LATE_SLACK_S:
        return "late"
    return "on_time"


def _stream_state(dc) -> "tuple[str | None, str | None]":
    """The camera's stream state and why its last session ended, or Nones."""
    try:
        health = dc.stream_health
        return health.state, health.last_end_reason
    except Exception:  # a diagnostic must never fail the timing
        return None, None


async def _idle_release(dc, g2, http, name, args) -> dict:
    """With the viewer gone and the session NOT stopped, time how long the
    library takes to release it on its own - the idle release that decides how
    long a camera (a battery camera especially) stays awake after a view.

    Released = go2rtc no longer lists a pushed producer AND the client reports
    no live stream URL. Expected: the idle window (AIDOT_STREAM_IDLE_S, default
    120 s) plus the watchdog's polling tick; see _idle_verdict.

    ``reader_gone_s`` is how far into the wait go2rtc last counted a reader
    (it lingers after the reader has closed); the window counts from there.

    ``states`` is the camera's stream state each time it changed during the
    wait, as ``[seconds, state, last end reason]``. The window is only
    counted while a session is being served, and restarts at a reopen when
    the viewer may have dropped with the stream, so a session that ended and
    was reopened in the wait explains a release later than the window;
    ``reopens`` counts those.
    """
    window_s = float(dc._resolve_idle_secs())
    if window_s <= 0:
        return {
            "released_after_s": None,
            "window_s": window_s,
            "verdict": _idle_verdict(None, window_s),
        }
    t0 = time.monotonic()
    deadline = t0 + args.idle_budget_s
    released = None
    reader_gone = 0.0
    states: list = []
    while time.monotonic() < deadline:
        seen = _stream_state(dc)
        if not states or tuple(states[-1][1:]) != seen:
            states.append([round(time.monotonic() - t0, 1), *seen])
        info = await _stream_info(g2, http, name)
        if _has_reader(info):
            reader_gone = round(time.monotonic() - t0, 1)
        if not _has_publisher(info) and getattr(dc, "stream_rtsp_url", None) is None:
            released = round(time.monotonic() - t0, 1)
            break
        await asyncio.sleep(2)
    res = {
        "released_after_s": released,
        "reader_gone_s": reader_gone,
        "window_s": window_s,
        "verdict": _idle_verdict(released, window_s, reader_gone),
        "states": states,
        # Each return to streaming after the first sample is a reopen.
        "reopens": sum(
            1
            for before, after in itertools.pairwise(states)
            if after[1] == "streaming" and before[1] != "streaming"
        ),
    }
    if released is None:
        res["note"] = f"still up after {args.idle_budget_s:.0f}s"
    return res


async def _soak(g2, http, name, soak_s) -> dict:
    samples, lost, t_end = [], 0, time.monotonic() + soak_s
    was_up = True
    while time.monotonic() < t_end:
        await asyncio.sleep(10)
        up = await _publisher_attached(g2, http, name)
        if was_up and not up:
            lost += 1
        was_up = up
        samples.append(
            {
                "t": round(soak_s - (t_end - time.monotonic())),
                "up": up,
                "threads": threading.active_count(),
                "fds": _fds(),
                "ffmpeg": _ffmpeg_children(),
            }
        )
    return {
        "publisher_lost": lost,
        "uptime_pct": round(
            100 * sum(s["up"] for s in samples) / max(1, len(samples)), 1
        ),
        "threads_max": max((s["threads"] for s in samples), default=0),
        "fds_max": max((s["fds"] for s in samples), default=0),
        "ffmpeg_max": max((s["ffmpeg"] for s in samples), default=0),
        "samples": samples,
    }


def _passes(res: dict, min_frames: int) -> bool:
    ok = "attach_s" in res and "error" not in res and res.get("frames", 0) >= min_frames
    if "idle_release" in res:
        # A session the library never lets go of is the battery-drain failure;
        # one let go early or held long is the window being miscounted.
        ok = ok and res["idle_release"].get("verdict") in ("on_time", "no_window")
    if res.get("arm") == "direct":
        # The point of the arm: no ffmpeg anywhere in a live view.
        ok = (
            ok
            and res.get("ffmpeg_children_live", 1) == 0
            and res.get("soak", {}).get("ffmpeg_max", 0) == 0
        )
    return ok


def _write_report(path: str, report: dict) -> None:
    with open(path, "w") as f:
        json.dump(report, f, indent=2)


async def _camera(client, cam, g2, http, args, gate) -> tuple:
    """Every open for one camera, in order; returns ``(entry, ok)``.

    Opens of the SAME camera stay sequential and SLOT_HOLD_S apart (the
    camera's viewer-slot hold). Different cameras may overlap, up to
    ``--parallel`` at once - one login is shared, and the library's own stream
    cap still applies.
    """
    dc = client.get_device_client(cam)
    battery = bool(getattr(dc, "is_battery_camera", False))
    soak_s = args.soak_s
    if soak_s and battery and args.battery_soak_s is not None:
        soak_s = min(soak_s, args.battery_soak_s)
    entry = {
        "camera": cam["_label"],
        "model": _model(dc),
        "battery": battery,
        "soak_s": soak_s,
        "opens": [],
    }
    if args.show_names:
        entry["name"] = cam.get(CONF_NAME)
        entry["device_id"] = cam.get(CONF_ID)
    tag = f"[{entry['camera']}]"
    ok = True
    arms = tuple(a for a in ARMS if a in args.arms)
    async with gate:
        print(f"== {tag} ({entry['model']}{', battery' if battery else ''})")
        for rep in range(args.repeats):
            for arm in arms if rep % 2 == 0 else tuple(reversed(arms)):
                if entry["opens"]:
                    print(f"   {tag} waiting {SLOT_HOLD_S:.0f}s for the viewer slot")
                    await asyncio.sleep(SLOT_HOLD_S)
                res = await _one_open(dc, g2, http, arm, args, soak_s)
                res["pass"] = _passes(res, args.min_frames)
                entry["opens"].append(res)
                soak = res.get("soak") or {}
                print(
                    f"   {tag} {arm:6} attach={res.get('attach_s')}s"
                    f" first_frame={res.get('first_frame_s')}s"
                    f" frames={res.get('frames')} fps={res.get('fps')}"
                    f" path={res.get('media_path')}"
                    f" decode_errors={res.get('decode_errors', 0)}"
                    f" damaged={res.get('damaged_decodes', 0)}"
                    + (
                        f" lost={res['publish'].get('reorder_skipped')}"
                        f" late={res['publish'].get('reorder_late')}"
                        f" duplicate={res['publish'].get('reorder_duplicate')}"
                        f" by kind {res['publish'].get('reorder_by_kind')}"
                        if res.get("publish")
                        else ""
                    )
                    + (
                        f" nack: missed={res['nack'].get('missed')}"
                        f" answered={res['nack'].get('recovered_asked')}"
                        f" {res['nack'].get('recovered_asked_by_s')}"
                        f" reordered={res['nack'].get('recovered_unasked')}"
                        f" abandoned={res['nack'].get('abandoned')}"
                        f" pruned={res['nack'].get('pruned')}"
                        f" sent={res['nack'].get('nack_sent')}"
                        f" pli timer={res['nack'].get('pli_timer_sent')}"
                        f" loss={res['nack'].get('pli_loss_sent')}"
                        if res.get("nack") and "error" not in res["nack"]
                        else ""
                    )
                    + f" codecs={res.get('codecs')}"
                    + f" ffmpeg={res.get('ffmpeg_children_live')}"
                    + (
                        f" soak={soak_s:.0f}s lost={soak.get('publisher_lost')}"
                        f" up={soak.get('uptime_pct')}%"
                        f" max_gap={res.get('max_gap_s')}s"
                        f" threads<={soak.get('threads_max')}"
                        f" fds<={soak.get('fds_max')}"
                        if soak
                        else ""
                    )
                    + (
                        f" idle_release={res['idle_release'].get('released_after_s')}s"
                        f" (reader counted until"
                        f" {res['idle_release'].get('reader_gone_s')}s)"
                        f" of {res['idle_release'].get('window_s')}s"
                        f" ({res['idle_release'].get('verdict')},"
                        f" {res['idle_release'].get('reopens', 0)} reopens)"
                        if "idle_release" in res
                        else ""
                    )
                    + f" {'PASS' if res['pass'] else 'FAIL'}"
                    + (f" error={res['error']}" if "error" in res else "")
                )
                if arm == "direct" and not res["pass"]:
                    ok = False
    return entry, ok


async def _run(args) -> int:
    creds = load_credentials()
    report: dict = {
        "started_utc": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
        "go2rtc": args.go2rtc,
        "env": list(args.env),
        "cameras": [],
    }
    async with aiohttp.ClientSession() as http:
        g2 = Go2rtcClient(http, args.go2rtc)
        if not await g2.available():
            print(f"go2rtc API not reachable at {args.go2rtc}", file=sys.stderr)
            return 2
        client = await _make_client(
            http,
            username=creds["username"],
            password=creds["password"],
            country=creds.get("country", "US"),
        )
        devices = (await client.async_get_all_device())[CONF_DEVICE_LIST]
        # Decided from the cloud record, before any client exists: asking
        # get_device_client of a light builds a light client, which starts the
        # LAN discovery sweep and logs into the light. A live CI run of this
        # script (2026-12-05) logged dozens of light login errors that way;
        # live_validate.py had the same fix on 2026-12-03.
        cams = [d for d in devices if is_camera_model(d.get(CONF_MODEL_ID))]
        # Labelled before any --name filter, so an index is stable across runs.
        # Anonymous labels by default ("A001513 #2"): the output is what ends
        # up pasted into docs and issues, and camera names are the user's own
        # room/location names. --show-names is for a private debugging session.
        seen: dict = {}
        for cam in cams:
            key = _model(client.get_device_client(cam)).rsplit(".", 1)[-1] or "camera"
            seen[key] = seen.get(key, 0) + 1
            cam["_label"] = f"{key} #{seen[key]}"
            if args.show_names:
                cam["_label"] += f" ({cam.get(CONF_NAME)})"
        if args.only:
            cams = [c for c in cams if c["_label"].split(" (")[0] in args.only]
        if args.model:
            want_m = [m.upper() for m in args.model]
            cams = [
                c
                for c in cams
                if any(m in _model(client.get_device_client(c)).upper() for m in want_m)
            ]
        if args.name:
            want = [n.lower() for n in args.name]
            cams = [
                c
                for c in cams
                if any(w in (c.get(CONF_NAME) or "").lower() for w in want)
            ]
        gate = asyncio.Semaphore(max(1, args.parallel))
        results = await asyncio.gather(
            *(_camera(client, cam, g2, http, args, gate) for cam in cams)
        )
        report["cameras"] = [entry for entry, _ok in results]
        ok = all(_ok for _entry, _ok in results)
    report["verdict"] = "PASS" if ok and report["cameras"] else "FAIL"
    await asyncio.get_running_loop().run_in_executor(
        None, _write_report, args.report, report
    )
    print(f"\n{report['verdict']} - report: {args.report}")
    return 0 if report["verdict"] == "PASS" else 1


def main() -> int:
    p = argparse.ArgumentParser(
        description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter
    )
    p.add_argument("--go2rtc", default="http://127.0.0.1:1984", help="go2rtc API base")
    p.add_argument("--rtsp-port", type=int, default=8554)
    p.add_argument("--name", action="append", help="camera name substring (repeatable)")
    p.add_argument(
        "--only",
        action="append",
        help='one camera by its anonymous label, e.g. "A001513 #2" (repeatable)',
    )
    p.add_argument(
        "--model",
        action="append",
        help="model id substring, e.g. A001513 (repeatable); selects cameras without"
        " naming them",
    )

    p.add_argument("--repeats", type=int, default=1, help="A/B pairs per camera")
    p.add_argument("--view-s", type=float, default=30.0)
    p.add_argument("--soak-s", type=float, default=0.0)
    p.add_argument("--attach-budget-s", type=float, default=75.0)
    p.add_argument("--min-frames", type=int, default=60)
    p.add_argument(
        "--arms",
        default="ffmpeg,direct",
        type=lambda v: tuple(a.strip() for a in v.split(",") if a.strip()),
        help="which arms to run (a soak usually wants just: direct)",
    )
    p.add_argument(
        "--battery-soak-s",
        type=float,
        default=300.0,
        help="cap the soak for battery cameras (default 300); a long session is"
        " not how they are used and costs battery",
    )
    p.add_argument(
        "--parallel",
        type=int,
        default=1,
        help="cameras run at once (opens of one camera stay sequential); needs a"
        " single --arms value, because the direct/ffmpeg switch is process-wide",
    )
    p.add_argument(
        "--idle-check",
        action="store_true",
        help="after the view, leave the session running with no viewer and time"
        " how long the library takes to release it (the battery-drain question)",
    )
    p.add_argument(
        "--idle-budget-s",
        type=float,
        default=240.0,
        help="give up waiting for the idle release after this long (a FAIL); a"
        " release more than 10 s before the camera's idle window or 60 s after"
        " it fails too",
    )
    p.add_argument(
        "--show-names",
        action="store_true",
        help="print and record camera names and device ids (default: model + index"
        " only, so the output can be shared without the camera owner's details)",
    )
    p.add_argument(
        "--env",
        action="append",
        default=[],
        metavar="NAME=VALUE",
        help="set an AIDOT_* setting for this run (repeatable), e.g."
        " AIDOT_SDES_LOSS_PLI=1; recorded in the report",
    )
    p.add_argument("--report", default="/tmp/aidot-publish-ab.json")
    args = p.parse_args()
    for pair in args.env:
        name, sep, value = pair.partition("=")
        if not sep or not name.startswith("AIDOT_"):
            p.error(f"--env takes AIDOT_NAME=VALUE, not {pair!r}")
        os.environ[name] = value
    if args.parallel > 1 and len(args.arms) != 1:
        p.error("--parallel > 1 needs exactly one --arms value (e.g. --arms direct)")
    return asyncio.run(_run(args))


if __name__ == "__main__":
    sys.exit(main())

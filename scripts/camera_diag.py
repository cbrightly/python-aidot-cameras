"""Camera connection diagnostics: handshake, frame timeline, ICE path, RTP health.

A maintained on-hardware probe for diagnosing *quality* problems (buffering,
stutter, slow start) on a real camera, beyond the pass/fail that
``smoke_stream.py`` reports.  For each selected camera it opens a live stream
and reports:

  * handshake time and time-to-first-frame (cold-start latency),
  * a per-second decoded-frame-rate timeline + the largest inter-frame gaps
    (the signature of a jittery link: zero-second stalls then catch-up bursts),
  * for an SDES camera (the battery and PTZ models), which decodes nothing in
    this process and so never calls ``on_frame``: the bridge's own count of
    media forwarded (``SdesSession.media_stats``), sampled once a second - the
    packets-per-second timeline, the seconds with none, the media path
    (direct or relay), and what was lost, late or dropped as a duplicate,
  * the nominated ICE candidate pair - host/srflx/relay/prflx - which tells
    relay-vs-direct routing apart,
  * inbound RTP packet loss / jitter from ``session.get_stats()`` (audio is
    reliable; the *video* packet count is undercounted because this path
    decrypts/bridges video through a custom track outside aiortc's RTP
    receiver - trust the fps timeline above for video health),
  * the camera's cloud-reported Wi-Fi RSSI (dBm).

It uses the same public API the Home Assistant component does.  Credentials load
via ``aidot.credentials.load_credentials`` (env ``AIDOT_USERNAME`` /
``AIDOT_PASSWORD`` / ``AIDOT_COUNTRY`` or the encrypted file pair under
``$XDG_CONFIG_HOME/aidot``).  No secrets are stored here.

NOTE - media-slot contention: a camera holds its single live-stream slot for
~120 s after a session.  Probing the SAME camera in rapid succession can fail to
establish or return no media; space repeats ~3 min apart (different cameras are
independent).

Examples::

    # diagnose one camera for 45 s
    python scripts/camera_diag.py --name <substr> --hold 45

    # compare two cameras (run sequentially)
    python scripts/camera_diag.py --name <substr> --name <substr>

    # list cameras and exit
    python scripts/camera_diag.py --list

Requires the ``[webrtc]`` extra (aiortc/av/...).  Exit code is non-zero if any
selected camera produced no media: no decoded frame and, for a session that
counts its own media, no packet forwarded.
"""

from __future__ import annotations

import argparse
import asyncio
import sys
import time

import aiohttp

from aidot_cameras.client import AidotClient
from aidot_cameras.const import CONF_DEVICE_LIST, CONF_NAME
from aidot_cameras.credentials import load_credentials


def _is_camera(device_client) -> bool:
    model = getattr(getattr(device_client, "info", None), "model_id", "") or ""
    return "IPC" in model


def _fmt_timeline(rel: list[float], dur: float) -> str:
    buckets: dict[int, int] = {}
    for r in rel:
        buckets[int(r)] = buckets.get(int(r), 0) + 1
    return " ".join(f"{buckets.get(s, 0):2d}" for s in range(int(dur) + 1))


#: How often a session that counts its own media is asked for the count (s).
_SAMPLE_S = 1.0


def _media_stats(session) -> dict | None:
    """The session's own media count, or None when it keeps none.

    An SDES session decodes nothing in this process (ffmpeg or the publisher
    owns the media), so ``on_frame`` is never called for it and frames cannot
    be counted here; ``media_stats`` is what it offers in their place. A DTLS
    session has no such method.
    """
    fn = getattr(session, "media_stats", None)
    if not callable(fn):
        return None
    try:
        stats = fn()
    except Exception:
        return None
    return stats if isinstance(stats, dict) else None


async def _hold(session, hold: float) -> list[tuple[float, int]]:
    """Hold the stream for ``hold`` seconds.

    Returns ``(seconds since the hold began, packets forwarded so far)`` for
    each sample of a session that counts its own media, and nothing for one
    that does not.
    """
    samples: list[tuple[float, int]] = []
    if _media_stats(session) is None:
        await asyncio.sleep(hold)
        return samples
    begun = time.monotonic()
    while True:
        left = hold - (time.monotonic() - begun)
        if left <= 0:
            break
        await asyncio.sleep(min(_SAMPLE_S, left))
        stats = _media_stats(session)
        if stats is not None:
            samples.append((time.monotonic() - begun, int(stats.get("packets") or 0)))
    return samples


def _report_counted(
    samples: list[tuple[float, int]], stats: dict, since_open: float
) -> None:
    """Print what a session's own media count says (see ``_media_stats``)."""
    print(
        f"    packets={int(stats.get('packets') or 0)}"
        f" bytes={int(stats.get('bytes') or 0)}"
        " (counted by the bridge: this transport decodes nothing here,"
        " so there are no frames to count)"
    )
    first = next((at for at, n in samples if n > 0), None)
    if first is not None:
        # A sample is taken every _SAMPLE_S, so this is an upper bound.
        print(f"    first media: within +{since_open + first:.1f}s of the open")
    per_sample = [
        n - before
        for (_, n), (_, before) in zip(samples, [(0.0, 0), *samples], strict=False)
    ]
    if per_sample:
        print("    pkts/sample: " + " ".join(f"{max(d, 0):3d}" for d in per_sample))
        empty = [
            f"t={at:.0f}s"
            for (at, _), d in zip(samples, per_sample, strict=False)
            if d <= 0 and first is not None and at > first
        ]
        if empty:
            print("    samples with no media after the first: " + ", ".join(empty))
    print(
        f"    media path: {stats.get('media_path') or 'unknown'}"
        f"  video_pt={stats.get('video_pt')} audio_pt={stats.get('audio_pt')}"
    )
    extra = [
        f"{key}={stats[key]}" for key in ("lost", "late", "duplicate") if key in stats
    ]
    if extra:
        print("    " + " ".join(extra))


async def _diag_one(client, device, hold: float) -> bool:
    name = device.get(CONF_NAME)
    dc = client.get_device_client(device)
    model = getattr(getattr(dc, "info", None), "model_id", "") or ""
    # Cloud-reported Wi-Fi signal (refreshed from the device-list properties).
    status = dc.update_status_from_device(device)
    rssi = getattr(status, "wifi_rssi", None)

    ts: list[float] = []
    t0 = time.time()
    session = None
    print(f"\n>>> {name!r} ({model})")
    print(
        f"    wifi_rssi: {rssi} dBm" if rssi is not None else "    wifi_rssi: unknown"
    )
    try:
        session = await dc.async_open_webrtc_stream(
            on_frame=lambda _f: ts.append(time.time()),
            timeout=30.0,
            output_path=None,
            max_seconds=int(hold),
        )
        established = time.time() - t0
        print(f"    handshake: {established:.1f}s via {type(session).__name__}")
        samples = await _hold(session, hold)
        counted = _media_stats(session)

        # Connection health (best-effort; SDES sessions have no .get_stats).
        stats = None
        if hasattr(session, "get_stats"):
            try:
                stats = await session.get_stats()
            except Exception as exc:  # pragma: no cover - defensive
                print(f"    get_stats error: {exc}")

        if ts:
            rel = [t - ts[0] for t in ts]
            dur = rel[-1] or 0.1
            print(
                f"    frames={len(ts)} span={dur:.1f}s avg_fps={len(ts) / dur:.1f} "
                f"first_frame=+{ts[0] - t0:.1f}s"
            )
            print(f"    fps/s: {_fmt_timeline(rel, dur)}")
            gaps = sorted(
                ((rel[i + 1] - rel[i], rel[i]) for i in range(len(rel) - 1)),
                reverse=True,
            )[:3]
            if gaps:
                print(
                    "    largest gaps: "
                    + ", ".join(f"{g:.2f}s@t={at:.1f}s" for g, at in gaps)
                )
        elif counted is not None and int(counted.get("packets") or 0) > 0:
            _report_counted(samples, counted, established)
        else:
            print("    frames=0 (NO MEDIA)")

        if stats:
            ice = stats.get("ice")
            if ice:
                for p in ice:
                    print(
                        f"    ICE comp{p['component']}: "
                        f"{p['local_type']} {p['local']} <-> "
                        f"{p['remote_type']} {p['remote']} ({p['transport']})"
                    )
            else:
                print(
                    f"    ICE: no nominated pair{' - ' + stats['ice_error'] if stats.get('ice_error') else ''}"
                )
            for s in stats.get("inbound", []):
                print(
                    f"    RTP {s['kind']:5}: recv={s['packets_received']} "
                    f"lost={s['packets_lost']} ({s['loss_pct']}%) jitter={s['jitter']}"
                )
            if stats.get("error"):
                print(f"    stats error: {stats['error']}")

        # Frames where the transport decodes here, the bridge's own count
        # where it does not: either is media that reached this host.
        ok = len(ts) > 0 or (
            counted is not None and int(counted.get("packets") or 0) > 0
        )
        print(f"    => {'PASS' if ok else 'NO MEDIA'}")
        return ok
    except Exception as exc:
        print(f"    ERROR {type(exc).__name__}: {exc}")
        return False
    finally:
        if session is not None:
            try:
                await session.stop()
            except Exception:
                pass


async def _run(args) -> int:
    creds = load_credentials()
    async with aiohttp.ClientSession() as http:
        client = AidotClient(
            http,
            country_code=creds.get("country", "US"),
            username=creds["username"],
            password=creds["password"],
        )
        try:
            await client.async_post_login()
            devices = (await client.async_get_all_device())[CONF_DEVICE_LIST]
            cameras = [d for d in devices if _is_camera(client.get_device_client(d))]
            print(f"found {len(cameras)} camera(s) of {len(devices)} device(s)")
            for cam in cameras:
                dc = client.get_device_client(cam)
                model = getattr(getattr(dc, "info", None), "model_id", "") or ""
                print(f"  - {cam.get(CONF_NAME)!r:32} {model}")
            if args.list:
                return 0

            selected = cameras
            if args.name:
                wanted = [n.lower() for n in args.name]
                selected = [
                    c
                    for c in cameras
                    if any(w in (c.get(CONF_NAME) or "").lower() for w in wanted)
                ]
            if not selected:
                print("no cameras matched --name")
                return 1
            print(f"\ndiagnosing {len(selected)} camera(s) sequentially")
            results = [
                (c.get(CONF_NAME), await _diag_one(client, c, args.hold))
                for c in selected
            ]

            print("\n==== SUMMARY ====")
            for name, ok in results:
                print(f"  {'PASS' if ok else 'NO MEDIA'}  {name}")
            return 0 if results and all(ok for _, ok in results) else 1
        finally:
            await client.async_cleanup()


def main() -> int:
    p = argparse.ArgumentParser(
        description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter
    )
    p.add_argument("--list", action="store_true", help="list cameras and exit")
    p.add_argument(
        "--name",
        action="append",
        default=[],
        help="diagnose only cameras whose name contains this (repeatable)",
    )
    p.add_argument(
        "--hold",
        type=float,
        default=45.0,
        help="seconds to hold each stream (default 45)",
    )
    args = p.parse_args()
    return asyncio.run(_run(args))


if __name__ == "__main__":
    sys.exit(main())

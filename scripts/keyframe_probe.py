"""How does a DTLS camera produce keyframes, and does it answer a request?

A measurement, not a test. Opens a camera the way Home Assistant does
(``start_keepalive`` with an ``rtsp://`` push URL into the harness's
``RtspSink``) with the library's own keyframe requests turned off, then runs a
schedule of phases on the one live session. Each phase either sends nothing or
sends one kind of keyframe request at a fixed cadence:

- ``none``: nothing. aiortc's own jitter-buffer PLI is not sent either: the
  library holds it by default (``AIDOT_DTLS_LOSS_PLI``, counted as
  ``held_pli``), and the probe suppresses it when it is let through (counted
  as ``auto_pli``).
- ``pli``: RTCP PLI (RFC 4585, PSFB FMT 1), what the library sends today.
- ``fir``: RTCP FIR (RFC 5104, PSFB FMT 4, one FCI entry with a sequence
  number that advances per request).
- ``fir192``: a FIR as packet type 192 (the RFC 2032 type, which some
  embedded stacks still parse as FIR) carrying sender and media SSRC.

What is recorded, from the raw RTP router tap and the serve's frame tap:

- every video RTP packet: arrival time, sequence number, timestamp, size and
  whether it starts an IDR. From these: keyframes as the camera sent them
  (new and replayed), keyframe spacing and size, packets re-sent with a
  sequence number already received (retransmissions) and frames carrying a
  timestamp older than one already received (replays);
- every frame the serve's tap counted, and whether the serve dropped it as
  re-sent (the health line's ``resent``);
- every request sent, NACK sent, aiortc PLI suppressed (``auto_pli``) and
  aiortc PLI the library held (``held_pli``).

Per phase it reports the counts and, per request, how long until the next new
keyframe and the next replay.

With ``AIDOT_KFP_LIBRARY=1`` the library's own keyframe requests are left as
configured (``AIDOT_GOP_PLI_S``, ``AIDOT_STALL_PLI_S``) and aiortc's
jitter-buffer PLI is left to the library (held by default, sent with
``AIDOT_DTLS_LOSS_PLI=1``); all are counted (``lib_pli``, ``held_pli``,
``auto_pli``; ``auto_pli`` excludes the library's own). With ``AIDOT_KFP_PHASES=none:60`` that measures what the
camera does under the library's defaults rather than under the probe's
schedule. Nothing here identifies a camera: the result
carries no id, name or address.
"""

from __future__ import annotations

import asyncio
import os
import struct
import time
from typing import Optional

DEFAULT_PHASES = "none:30,pli:30,fir:30,fir192:30,none:30"
PHASES_ENV = "AIDOT_KFP_PHASES"
EVERY_ENV = "AIDOT_KFP_EVERY_S"
LIBRARY_ENV = "AIDOT_KFP_LIBRARY"
VIDEO_CLOCK = 90000


def parse_phases(text: str) -> list:
    """``"none:30,pli:30"`` -> ``[("none", 30.0), ("pli", 30.0)]``."""
    out = []
    for part in (text or "").split(","):
        part = part.strip()
        if not part:
            continue
        kind, _, secs = part.partition(":")
        kind = kind.strip().lower()
        if kind not in ("none", "pli", "fir", "fir192"):
            raise ValueError(f"unknown phase kind {kind!r}")
        out.append((kind, float(secs or 30)))
    return out


def h264_nal_starts(payload: bytes) -> set:
    """NAL unit types that START in this RTP payload (RFC 6184)."""
    if not payload:
        return set()
    t = payload[0] & 0x1F
    if 1 <= t <= 23:
        return {t}
    if t == 24:  # STAP-A
        out = set()
        i = 1
        while i + 2 < len(payload):
            n = struct.unpack_from("!H", payload, i)[0]
            if n == 0 or i + 2 + n > len(payload):
                break
            out.add(payload[i + 2] & 0x1F)
            i += 2 + n
        return out
    if t == 28 and len(payload) > 1:  # FU-A
        if payload[1] & 0x80:
            return {payload[1] & 0x1F}
        return set()
    return set()


def _ts_newer(a: int, b: int) -> bool:
    """RTP timestamp ``a`` is after ``b`` (32-bit serial arithmetic)."""
    d = (a - b) & 0xFFFFFFFF
    return d != 0 and d < 0x80000000


def _seq_newer(a: int, b: int) -> bool:
    d = (a - b) & 0xFFFF
    return d != 0 and d < 0x8000


class _RawRtcp:
    """An RTCP packet given as bytes, for aiortc's ``_send_rtcp``."""

    def __init__(self, data: bytes, label: str) -> None:
        self._data = data
        self._label = label

    def __bytes__(self) -> bytes:
        return self._data

    def __repr__(self) -> str:
        return f"RawRtcp({self._label}, {len(self._data)}B)"


def build_pli(sender_ssrc: int, media_ssrc: int) -> bytes:
    # V=2 FMT=1, PT=206, length 2 (words - 1)
    return struct.pack("!BBHLL", 0x81, 206, 2, sender_ssrc, media_ssrc)


def build_fir(sender_ssrc: int, media_ssrc: int, seqnr: int) -> bytes:
    # RFC 5104 4.3.1: PSFB FMT 4, media source SSRC 0, FCI = SSRC, seq, 3 x 0
    return struct.pack(
        "!BBHLLLB3x", 0x84, 206, 4, sender_ssrc, 0, media_ssrc, seqnr & 0xFF
    )


def build_fir192(sender_ssrc: int, media_ssrc: int) -> bytes:
    # Packet type 192 (RFC 2032's FIR) with sender and media SSRC
    return struct.pack("!BBHLL", 0x80, 192, 2, sender_ssrc, media_ssrc)


class Recorder:
    """Everything the taps see, timestamped on one monotonic clock."""

    def __init__(self) -> None:
        self.t0 = time.monotonic()
        self.video_pts: set = set()
        self.packets: list = []  # (t, seq, ts, size, idr, sps, pt, ssrc)
        self.frames: list = []  # (t, ts, kf, resent)
        self.requests: list = []  # (t, kind)
        self.auto_pli: list = []  # t
        self.nacks: list = []  # (t, n)
        self.lib_pli: list = []  # t
        self.held_pli: list = []  # t, aiortc loss PLI the library held
        self.in_lib_pli = False
        self.rtcp_in: dict = {}

    def now(self) -> float:
        return time.monotonic() - self.t0

    def on_rtp(self, packet) -> None:
        if packet.payload_type not in self.video_pts:
            return
        starts = h264_nal_starts(packet.payload)
        self.packets.append(
            (
                self.now(),
                packet.sequence_number,
                packet.timestamp,
                len(packet.payload),
                5 in starts,
                7 in starts,
                packet.payload_type,
                packet.ssrc,
            )
        )


def library_requests_on() -> bool:
    """AIDOT_KFP_LIBRARY: leave the library's and aiortc's keyframe requests
    in place (counted, not suppressed)."""
    return os.environ.get(LIBRARY_ENV, "").strip().lower() in ("1", "true", "yes")


def _install(rec: Recorder, dc, pc, client_mod, *, passthrough: bool = False):
    """Hook the session. Returns (undo callables, video receiver). With
    ``passthrough`` the library's and aiortc's PLIs are counted and still
    sent; otherwise they are counted and suppressed."""
    undo = []
    vrecv = None
    for r in pc.getReceivers():
        tr = getattr(r, "track", None)
        if tr is not None and tr.kind == "video":
            vrecv = r
            break
    if vrecv is None:
        raise RuntimeError("no video receiver")
    codecs = getattr(vrecv, "_RTCRtpReceiver__codecs", {}) or {}
    rec.video_pts = set(codecs.keys())
    rec.rtx_pts = {
        pt for pt, c in codecs.items() if str(c.mimeType).lower().endswith("/rtx")
    }
    rec.codecs = {
        pt: f"{c.mimeType}"
        + (f" apt={c.parameters.get('apt')}" if c.parameters.get("apt") else "")
        for pt, c in codecs.items()
    }

    router = vrecv.transport._rtp_router
    prev_tap = router.raw_tap

    def _tap(packet):
        rec.on_rtp(packet)
        if prev_tap is not None:
            prev_tap(packet)

    router.raw_tap = _tap
    undo.append(lambda: setattr(router, "raw_tap", prev_tap))

    async def _auto_pli(media_ssrc, _orig=vrecv._send_rtcp_pli):
        if rec.in_lib_pli:  # the library's own request, counted as lib_pli
            await _orig(media_ssrc)
            return
        rec.auto_pli.append(rec.now())  # suppressed unless passthrough
        if passthrough:
            await _orig(media_ssrc)

    async def _nack(media_ssrc, lost, _orig=vrecv._send_rtcp_nack):
        rec.nacks.append((rec.now(), len(lost)))
        await _orig(media_ssrc, lost)

    vrecv._send_rtcp_pli = _auto_pli
    vrecv._send_rtcp_nack = _nack
    undo.append(lambda: vars(vrecv).pop("_send_rtcp_pli", None))
    undo.append(lambda: vars(vrecv).pop("_send_rtcp_nack", None))

    _orig_rtcp_in = vrecv._handle_rtcp_packet

    async def _rtcp_in(packet, _orig=_orig_rtcp_in):
        k = type(packet).__name__
        rec.rtcp_in[k] = rec.rtcp_in.get(k, 0) + 1
        await _orig(packet)

    vrecv._handle_rtcp_packet = _rtcp_in
    undo.append(lambda: vars(vrecv).pop("_handle_rtcp_packet", None))

    async def _lib_pli(_pc, _orig=type(dc)._send_video_pli):
        rec.lib_pli.append(rec.now())  # the serve loop's own
        if passthrough:
            rec.in_lib_pli = True
            try:
                await _orig(_pc)
            finally:
                rec.in_lib_pli = False

    dc._send_video_pli = _lib_pli
    undo.append(lambda: vars(dc).pop("_send_video_pli", None))

    from aidot_cameras.camera.webrtc_open import LOSS_PLI_HELD_ATTR

    jb = getattr(vrecv, "_RTCRtpReceiver__jitter_buffer", None)
    if jb is not None and hasattr(vrecv, LOSS_PLI_HELD_ATTR):
        held_add = jb.add  # the library's hook (hold_loss_pli)

        def _held(packet, _orig=held_add):
            before = getattr(vrecv, LOSS_PLI_HELD_ATTR, 0)
            out = _orig(packet)
            if getattr(vrecv, LOSS_PLI_HELD_ATTR, 0) > before:
                rec.held_pli.append(rec.now())
            return out

        jb.add = _held
        undo.append(lambda: setattr(jb, "add", held_add))

    orig_obs = client_mod._observe_video_frame

    def _obs(canary, ts, kf, _orig=orig_obs):
        before = canary.get("resent", 0)
        _orig(canary, ts, kf)
        rec.frames.append((rec.now(), ts, bool(kf), canary.get("resent", 0) > before))

    client_mod._observe_video_frame = _obs
    undo.append(lambda: setattr(client_mod, "_observe_video_frame", orig_obs))
    return undo, vrecv


def _answer_feedback(pc) -> list:
    """The camera's answer, video section: rtpmap, fmtp and rtcp-fb lines only
    (no addresses, no credentials)."""
    try:
        sdp = pc.remoteDescription.sdp
    except Exception:
        return []
    out = []
    in_video = False
    for ln in sdp.splitlines():
        if ln.startswith("m="):
            in_video = ln.startswith("m=video")
            if in_video:
                out.append(ln.split(" ", 3)[0] + " " + ln.split(" ", 3)[-1])
            continue
        if in_video and ln.startswith(("a=rtpmap", "a=rtcp-fb", "a=fmtp")):
            out.append(ln)
    return out


def _median(xs: list) -> Optional[float]:
    if not xs:
        return None
    s = sorted(xs)
    n = len(s)
    return s[n // 2] if n % 2 else (s[n // 2 - 1] + s[n // 2]) / 2


def analyse(rec: Recorder, phases: list) -> dict:
    """Per-phase numbers from the recorder (times are seconds since open)."""
    # Packet-level pass, in arrival order.
    seen_seq: set = set()
    max_seq = None
    max_ts = None
    ts_bytes: dict = {}
    ts_pkts: dict = {}
    ts_first: dict = {}
    ts_idr: set = set()
    new_idr: list = []  # (t, ts)
    replay_idr: list = []
    events = []  # per packet classification: (t, kind)
    replay_runs: list = []  # [start_t, end_t, frames set, back_s]
    in_run = None
    rtx_pts = getattr(rec, "rtx_pts", set())
    ssrcs: dict = {}
    for t, seq, ts, size, idr, _sps, pt, ssrc in rec.packets:
        ssrcs[ssrc] = ssrcs.get(ssrc, 0) + 1
        if pt in rtx_pts:
            events.append((t, "rtx"))
            continue
        if seq in seen_seq:
            events.append((t, "dup_seq"))
            continue
        late_seq = max_seq is not None and not _seq_newer(seq, max_seq)
        seen_seq.add(seq)
        if max_seq is None or _seq_newer(seq, max_seq):
            max_seq = seq
        ts_bytes[ts] = ts_bytes.get(ts, 0) + size
        ts_pkts[ts] = ts_pkts.get(ts, 0) + 1
        ts_first.setdefault(ts, t)
        if late_seq:
            events.append((t, "late_seq"))
            if idr:
                ts_idr.add(ts)
            continue
        old_ts = max_ts is not None and ts != max_ts and not _ts_newer(ts, max_ts)
        if old_ts:
            events.append((t, "old_ts"))
            if in_run is None or t - in_run[1] > 0.5:
                # A replay re-sends frames under their ORIGINAL timestamps, so
                # a replayed keyframe is recognised per run, not by a
                # timestamp never seen before. [start, end, frames, back_s,
                # first replayed ts, replayed keyframe ts]
                in_run = [t, t, set(), (max_ts - ts) / VIDEO_CLOCK, ts, set()]
                replay_runs.append(in_run)
            in_run[1] = t
            in_run[2].add(ts)
            if idr and ts not in in_run[5]:
                in_run[5].add(ts)
                replay_idr.append((t, ts))
        else:
            events.append((t, "new"))
            if max_ts is None or _ts_newer(ts, max_ts):
                max_ts = ts
            if idr and ts not in ts_idr:
                new_idr.append((t, ts))
        if idr:
            ts_idr.add(ts)

    bounds = []
    t = 0.0
    for kind, secs in phases:
        bounds.append((kind, t, t + secs))
        t += secs

    def _in(x, a, b):
        return a <= x < b

    out = []
    for kind, a, b in bounds:
        ph: dict = {"kind": kind, "start_s": round(a, 1), "secs": round(b - a, 1)}
        ev = [e for e in events if _in(e[0], a, b)]
        ph["pkts"] = len(ev)
        for k in ("new", "dup_seq", "late_seq", "old_ts", "rtx"):
            ph[f"pkts_{k}"] = sum(1 for e in ev if e[1] == k)
        idrs = [x for x in new_idr if _in(x[0], a, b)]
        ph["keyframes_new"] = len(idrs)
        ph["keyframes_replayed"] = sum(1 for x in replay_idr if _in(x[0], a, b))
        gaps = []
        prev = [x for x in new_idr if x[0] < a]
        last_ts = prev[-1][1] if prev else None
        for _t, _ts in idrs:
            if last_ts is not None:
                gaps.append(((_ts - last_ts) & 0xFFFFFFFF) / VIDEO_CLOCK)
            last_ts = _ts
        ph["kf_interval_s"] = {
            "min": round(min(gaps), 2) if gaps else None,
            "median": round(_median(gaps), 2) if gaps else None,
            "max": round(max(gaps), 2) if gaps else None,
        }
        sizes = [ts_bytes[_ts] for _t, _ts in idrs]
        npk = [ts_pkts[_ts] for _t, _ts in idrs]
        ph["kf_bytes_median"] = _median(sizes)
        ph["kf_pkts_median"] = _median(npk)
        pf = [
            ts_bytes[_ts]
            for _ts, _t in ts_first.items()
            if _in(_t, a, b) and _ts not in ts_idr
        ]
        ph["pframe_bytes_median"] = _median(pf)
        ph["video_kbps"] = round(
            sum(p[3] for p in rec.packets if _in(p[0], a, b))
            * 8
            / 1000
            / max(b - a, 1e-6),
            1,
        )
        runs = [r for r in replay_runs if _in(r[0], a, b)]
        ph["replays"] = len(runs)
        ph["replay_frames"] = sum(len(r[2]) for r in runs)
        ph["replay_back_s_median"] = (
            round(_median([r[3] for r in runs]), 2) if runs else None
        )
        ph["replays_starting_on_idr"] = sum(1 for r in runs if r[4] in ts_idr)
        fr = [f for f in rec.frames if _in(f[0], a, b)]
        ph["tap_frames"] = len(fr)
        ph["tap_resent"] = sum(1 for f in fr if f[3])
        ph["tap_keyframes"] = sum(1 for f in fr if f[2])
        ph["tap_keyframes_served"] = sum(1 for f in fr if f[2] and not f[3])
        reqs = [r for r in rec.requests if _in(r[0], a, b)]
        ph["requests"] = len(reqs)
        lat_kf = []
        lat_rp = []
        for rt, _k in reqs:
            nk = next((x[0] for x in new_idr if x[0] >= rt), None)
            if nk is not None:
                lat_kf.append(round(nk - rt, 2))
            nr = next((r[0] for r in replay_runs if r[0] >= rt), None)
            if nr is not None:
                lat_rp.append(round(nr - rt, 2))
        ph["req_to_next_keyframe_s"] = lat_kf
        ph["req_to_next_replay_s"] = lat_rp
        ph["replay_after_req_lag_s"] = [
            round(
                r[0] - max((q[0] for q in rec.requests if q[0] <= r[0]), default=-99), 2
            )
            for r in runs
        ]
        ph["auto_pli"] = sum(1 for x in rec.auto_pli if _in(x, a, b))
        ph["lib_pli"] = sum(1 for x in rec.lib_pli if _in(x, a, b))
        ph["held_pli"] = sum(1 for x in rec.held_pli if _in(x, a, b))
        nk = [n for n in rec.nacks if _in(n[0], a, b)]
        ph["nacks"] = len(nk)
        ph["nacked_seqs"] = sum(n[1] for n in nk)
        ph["new_keyframe_times_s"] = [round(x[0], 2) for x in idrs]
        ph["replay_starts_s"] = [round(r[0], 2) for r in runs]
        ph["request_times_s"] = [round(r[0], 2) for r in reqs]
        out.append(ph)
    return {"phases": out, "video_ssrcs": len(ssrcs)}


def phase_line(ph: dict) -> str:
    iv = ph["kf_interval_s"]
    return (
        f"{ph['kind']:>6} {ph['secs']:.0f}s req={ph['requests']}"
        f" kf_new={ph['keyframes_new']} kf_replayed={ph['keyframes_replayed']}"
        f" kf_iv={iv['min']}/{iv['median']}/{iv['max']}s"
        f" kf={ph['kf_bytes_median']}B/{ph['kf_pkts_median']}pk"
        f" p={ph['pframe_bytes_median']}B {ph['video_kbps']}kbps"
        f" pkts={ph['pkts']} new={ph['pkts_new']} dup={ph['pkts_dup_seq']}"
        f" late={ph['pkts_late_seq']} oldts={ph['pkts_old_ts']} rtx={ph['pkts_rtx']}"
        f" replays={ph['replays']}({ph['replay_frames']}f,"
        f" back~{ph['replay_back_s_median']}s, on_idr={ph['replays_starting_on_idr']})"
        f" tap={ph['tap_frames']} resent={ph['tap_resent']}"
        f" tap_kf={ph['tap_keyframes']}/{ph['tap_keyframes_served']}"
        f" nacks={ph['nacks']}({ph['nacked_seqs']}) auto_pli={ph['auto_pli']}"
        f" lib_pli={ph['lib_pli']} held_pli={ph['held_pli']}"
        f" req->kf={ph['req_to_next_keyframe_s']}"
        f" req->replay={ph['req_to_next_replay_s']}"
    )


async def probe_keyframes(
    dc,
    sink,
    *,
    stream_name: str,
    phases: Optional[list] = None,
    every_s: Optional[float] = None,
    media_budget_s: float = 90.0,
) -> dict:
    """Open ``dc`` through its live serve into ``sink`` and run the phases.
    Never raises; stops the session it started and restores every hook."""
    from aidot_cameras.camera import client as client_mod
    from aidot_cameras.camera.controls import _session_is_live, control_session

    if phases is None:
        phases = parse_phases(os.environ.get(PHASES_ENV) or DEFAULT_PHASES)
    if every_s is None:
        every_s = float(os.environ.get(EVERY_ENV) or 2.0)
    library = library_requests_on()
    out: dict = {
        "phases_asked": [f"{k}:{s:g}" for k, s in phases],
        "every_s": every_s,
        "library_requests": library,
    }
    saved_env = {k: os.environ.get(k) for k in ("AIDOT_GOP_PLI_S", "AIDOT_STALL_PLI_S")}
    if not library:
        os.environ["AIDOT_GOP_PLI_S"] = "0"
        os.environ["AIDOT_STALL_PLI_S"] = "0"
    undo: list = []
    t0 = time.monotonic()
    try:
        await dc.start_keepalive(rtsp_push_url=sink.url(stream_name), stream_idle_s=0)
        session = None
        while time.monotonic() - t0 < media_budget_s:
            s = control_session(dc)
            if (
                s is not None
                and _session_is_live(s)
                and sink.rtp_packets(stream_name) > 0
            ):
                session = s
                break
            if not getattr(dc, "_streaming_active", True):
                break
            await asyncio.sleep(0.25)
        if session is None:
            out["verdict"] = "NO_MEDIA"
            return out
        out["media_s"] = round(time.monotonic() - t0, 1)
        pc = getattr(session, "_pc", None)
        out["answer_video"] = _answer_feedback(pc)
        rec = Recorder()
        undo, vrecv = _install(rec, dc, pc, client_mod, passthrough=library)
        from aidot_cameras.camera.webrtc_open import (
            LOSS_PLI_HELD_ATTR,
            START_PLI_SENT_ATTR,
        )

        # Whether the library holds aiortc's loss PLI on this session, and
        # how many start-of-session keyframe requests went out before the
        # phases began (and, at the end, in total).
        out["loss_pli_hook"] = hasattr(vrecv, LOSS_PLI_HELD_ATTR)
        out["start_pli_before"] = getattr(vrecv, START_PLI_SENT_ATTR, 0)
        out["codecs"] = rec.codecs
        sender_ssrc = getattr(vrecv, "_RTCRtpReceiver__rtcp_ssrc", None) or 0
        fir_seq = 0
        for kind, secs in phases:
            end = rec.now() + secs
            next_req = rec.now() + min(0.5, every_s)
            while rec.now() < end:
                if not _session_is_live(session):
                    out["ended_early_s"] = round(rec.now(), 1)
                    break
                if kind != "none" and rec.now() >= next_req:
                    ssrcs = [s.source for s in vrecv.getSynchronizationSources()]
                    for media_ssrc in ssrcs[:1]:
                        if kind == "pli":
                            data = build_pli(sender_ssrc, media_ssrc)
                        elif kind == "fir":
                            fir_seq += 1
                            data = build_fir(sender_ssrc, media_ssrc, fir_seq)
                        else:
                            data = build_fir192(sender_ssrc, media_ssrc)
                        await vrecv._send_rtcp(_RawRtcp(data, kind))
                        rec.requests.append((rec.now(), kind))
                    next_req += every_s
                await asyncio.sleep(0.05)
            if "ended_early_s" in out:
                break
        out.update(analyse(rec, phases))
        out["start_pli_total"] = getattr(vrecv, START_PLI_SENT_ATTR, 0)
        out["rtcp_in"] = rec.rtcp_in
        out["verdict"] = "OK"
        return out
    except Exception as exc:
        out["verdict"] = "ERROR"
        out["error"] = f"{type(exc).__name__}: {exc}"[:200]
        return out
    finally:
        for fn in reversed(undo):
            try:
                fn()
            except Exception:
                pass
        for k, v in saved_env.items():
            if v is None:
                os.environ.pop(k, None)
            else:
                os.environ[k] = v
        out["total_s"] = round(time.monotonic() - t0, 1)
        try:
            await dc.async_stop_streaming()
        except Exception as exc:
            out["stop_error"] = f"{type(exc).__name__}: {exc}"[:120]

"""How does an SDES camera produce keyframes, and does it answer a request?

The SDES counterpart of ``keyframe_probe.py`` (which only works on a DTLS
session: it hooks aiortc, and an SDES session has no aiortc). A measurement,
not a test. Opens a camera the way Home Assistant does (``start_keepalive``
with an ``rtsp://`` push URL into the harness's ``RtspSink``, which is the
SDES direct publisher) and watches the bridge thread from outside, without
changing library code:

- every SRTP packet the bridge decrypts, through a wrapper around the
  module-level ``_ensure_srtp_rx_session`` that hands the bridge a proxy of its
  receive session. The RTP header is read from the packet as it arrived
  (sequence number, timestamp and SSRC are in the clear under SRTP) and the
  NAL unit types from the plaintext, so a packet that failed to decrypt (a
  retransmission the replay window refuses, say) is still counted;
- every keyframe request the library sends. The bridge's PLI goes out through
  ``_bridge_fn._cam_srtp_sock.sendto``; the probe swaps that attribute for a
  proxy socket from inside the bridge thread (on the first video packet,
  before the first PLI tick) that records each PLI and, when the schedule
  says so, holds it (does not send it);
- the NACKs the bridge sends (``_send_video_nack``).

Requests of its own go out FROM THE BRIDGE THREAD, through the bridge's own
SRTCP session (``_pli_tx_sess``, the one its PLI and NACK use) and the same
socket and address its PLI uses: the probe queues them and a wrapper around
``_video_nack_seqs`` (called once per video packet on that thread) sends
them, so nothing touches the SRTCP session from two threads at once.

One open per start-up arm (``AIDOT_SKFP_STARTUP``, default ``lib,none``):

- ``lib``: the library's start-up PLI burst goes out as configured
  (``AIDOT_SDES_PLI_GAPS``; none by default since 1.5.9, set
  ``0,1.5,2,3`` for the burst live sessions sent before);
- ``none``: every library PLI is held from the start, so the first keyframe
  is the one the camera sends unasked.

Each open then runs a schedule of phases (``AIDOT_SKFP_PHASES``), during which
the library's own PLIs (``AIDOT_SDES_PLI_S``, off by default since 1.5.9)
are held unless ``AIDOT_SKFP_LIBRARY=1``. Phase kinds: ``none``; ``pli`` (RTCP PLI over
SRTCP, what the library sends); ``fir`` (RTCP FIR over SRTCP); ``pliplain``
(a PLI with no SRTCP protection, to tell a camera that ignores PLI from one
that refuses our SRTCP). Requests go out every ``AIDOT_SKFP_EVERY_S`` seconds.

Reported per open: start-up (time to the first video packet and to the first
keyframe, whether the stream starts on one, the library PLIs and what followed
each), per-phase numbers from ``keyframe_probe.analyse`` (new and replayed
keyframes, keyframe spacing, replays, request -> next keyframe latency), plus
content repeats (a slice packet whose payload is byte-identical to an earlier
one under a different sequence number: a re-sent picture even if it carries a
new timestamp). Nothing here identifies a camera.
"""

from __future__ import annotations

import asyncio
import collections
import itertools
import os
import struct
import time
import zlib
from typing import Optional

from keyframe_probe import VIDEO_CLOCK, analyse, build_fir, build_pli, h264_nal_starts

PHASES_ENV = "AIDOT_SKFP_PHASES"
EVERY_ENV = "AIDOT_SKFP_EVERY_S"
STARTUP_ENV = "AIDOT_SKFP_STARTUP"
STARTUP_S_ENV = "AIDOT_SKFP_STARTUP_S"
LIBRARY_ENV = "AIDOT_SKFP_LIBRARY"
ATTEMPTS_ENV = "AIDOT_SKFP_ATTEMPTS"
MODELS_ENV = "AIDOT_SKFP_MODELS"

DEFAULT_PHASES = "none:20,pli:30,fir:25,pliplain:20,none:15"
DEFAULT_ARMS = "lib,none"
KINDS = ("none", "pli", "fir", "pliplain")
ARMS = ("lib", "none")

#: The bridge's RTCP sender SSRC (sdes_open._CAM_RTCP_SENDER_SSRC). Its SRTCP
#: policy is keyed on it, so our requests must carry it too.
SENDER_SSRC = 0xAB12CD34

H264_KEY = frozenset((5,))
H264_PARAMS = frozenset((7, 8))
H265_KEY = frozenset((16, 17, 18, 19, 20, 21))  # IRAP pictures
H265_PARAMS = frozenset((32, 33, 34))


def parse_phases(text: str) -> list:
    """``"none:20,pli:30"`` -> ``[("none", 20.0), ("pli", 30.0)]``."""
    out = []
    for part in (text or "").split(","):
        part = part.strip()
        if not part:
            continue
        kind, _, secs = part.partition(":")
        kind = kind.strip().lower()
        if kind not in KINDS:
            raise ValueError(f"unknown phase kind {kind!r}")
        out.append((kind, float(secs or 30)))
    return out


def parse_arms(text: str) -> list:
    """``"lib,none"`` -> ``["lib", "none"]``; unknown arms raise."""
    out = []
    for part in (text or "").split(","):
        part = part.strip().lower()
        if not part:
            continue
        if part not in ARMS:
            raise ValueError(f"unknown start-up arm {part!r}")
        out.append(part)
    return out or ["lib"]


def h265_nal_starts(payload: bytes) -> set:
    """H.265 NAL unit types that START in this RTP payload (RFC 7798)."""
    if len(payload) < 2:
        return set()
    t = (payload[0] >> 1) & 0x3F
    if t < 48:
        return {t}
    if t == 48:  # aggregation packet
        out = set()
        i = 2
        while i + 2 < len(payload):
            n = struct.unpack_from("!H", payload, i)[0]
            if n < 2 or i + 2 + n > len(payload):
                break
            out.add((payload[i + 2] >> 1) & 0x3F)
            i += 2 + n
        return out
    if t == 49 and len(payload) > 2:  # fragmentation unit
        if payload[2] & 0x80:
            return {payload[2] & 0x3F}
        return set()
    return set()


def nal_starts(payload: bytes, codec: str) -> set:
    return h265_nal_starts(payload) if codec == "h265" else h264_nal_starts(payload)


def key_nals(codec: str) -> frozenset:
    return H265_KEY if codec == "h265" else H264_KEY


def param_nals(codec: str) -> frozenset:
    return H265_PARAMS if codec == "h265" else H264_PARAMS


def slice_nals(codec: str) -> frozenset:
    """NAL types that carry picture data (what a re-sent picture repeats)."""
    if codec == "h265":
        return frozenset(range(32))
    return frozenset(range(1, 6))


def rtp_header(pkt: bytes) -> Optional[tuple]:
    """``(pt, seq, ts, ssrc)`` of an RTP packet, or None if it is not one."""
    if len(pkt) < 12 or (pkt[0] >> 6) != 2:
        return None
    pt = pkt[1] & 0x7F
    seq, ts, ssrc = struct.unpack_from("!HII", pkt, 2)
    return pt, seq, ts, ssrc


def rtp_payload(pkt: bytes) -> bytes:
    """The payload of a plaintext RTP packet: past the CSRCs and a header
    extension, without padding. Empty when the packet is malformed."""
    if len(pkt) < 12:
        return b""
    cc = pkt[0] & 0x0F
    off = 12 + 4 * cc
    if pkt[0] & 0x10:
        if len(pkt) < off + 4:
            return b""
        off += 4 + 4 * struct.unpack_from("!H", pkt, off + 2)[0]
    end = len(pkt)
    if pkt[0] & 0x20 and end > off:
        end -= pkt[-1]
    if end <= off:
        return b""
    return pkt[off:end]


def rtcp_kind(data: bytes) -> str:
    """What an outbound RTCP (or SRTCP: its first header is in the clear) is."""
    if len(data) < 4 or (data[0] >> 6) != 2:
        return "other"
    fmt = data[0] & 0x1F
    pt = data[1]
    if pt == 206:
        return {1: "pli", 4: "fir", 15: "remb"}.get(fmt, f"psfb{fmt}")
    if pt == 205:
        return {1: "nack", 3: "tmmbr"}.get(fmt, f"rtpfb{fmt}")
    if pt == 192:
        return "fir192"
    return {200: "sr", 201: "rr", 202: "sdes", 203: "bye"}.get(pt, f"pt{pt}")


def send_indication_payload(data: bytes) -> "bytes | None":
    """The DATA of a TURN Send Indication, or None when ``data`` is not one.

    On a session that reaches the camera through our relay the library wraps
    what it sends in one of these, so that is the form the PLI socket is
    handed; what the probe classifies is the RTCP inside.
    """
    if len(data) < 20 or data[:2] != b"\x00\x16" or data[4:8] != b"\x21\x12\xa4\x42":
        return None
    off = 20
    while off + 4 <= len(data):
        kind, length = struct.unpack_from("!HH", data, off)
        if kind == 0x0013:
            return bytes(data[off + 4 : off + 4 + length])
        off += 4 + length + (-length % 4)
    return None


def guess_codec(payloads: list) -> str:
    """H.264 or H.265 from the first video payloads, when the session does
    not say. An H.265 NAL header's second byte is 0x01 (layer 0, tid 1)."""
    ok265 = set(range(22)) | set(range(32, 41)) | {48, 49}
    votes = 0
    for p in payloads[:50]:
        if (
            len(p) >= 2
            and p[1] == 0x01
            and not p[0] & 0x81
            and (p[0] >> 1) & 0x3F in ok265
        ):
            votes += 1
        else:
            votes -= 1
    return "h265" if votes > 0 else "h264"


def codec_from_pt(pt) -> Optional[str]:
    """The serve's own numbering: 96 H.264, 97 H.265 (sdes_open._SDP_VIDEO_PTS)."""
    return {96: "h264", 97: "h265"}.get(pt)


class SdesRecorder:
    """Everything the hooks see, on one monotonic clock from the open."""

    def __init__(self) -> None:
        self.t0 = time.monotonic()
        # (t, pt, seq, ts, ssrc, size, crc, h264 starts, h265 starts, head2);
        # the last four are None for a packet that did not decrypt.
        self.srtp: list = []
        self.lib_rtcp: list = []  # (t, kind, held)
        self.requests: list = []  # (t, kind, sent)
        self.nacks: list = []  # (t, n)
        self.first_video_t: Optional[float] = None
        self.bridges = 0

    def now(self) -> float:
        return time.monotonic() - self.t0

    def on_srtp(self, cipher: bytes, plain: Optional[bytes]) -> None:
        hdr = rtp_header(cipher)
        if hdr is None:
            return
        pt, seq, ts, ssrc = hdr
        if plain is None:
            self.srtp.append(
                (self.now(), pt, seq, ts, ssrc, len(cipher), None, None, None, None)
            )
            return
        pay = rtp_payload(plain)
        self.srtp.append(
            (
                self.now(),
                pt,
                seq,
                ts,
                ssrc,
                len(pay),
                zlib.crc32(pay),
                frozenset(h264_nal_starts(pay)),
                frozenset(h265_nal_starts(pay)),
                pay[:2],
            )
        )


class _RxProxy:
    """The bridge's SRTP receive session, recording what it unprotects."""

    def __init__(self, inner, rec: SdesRecorder) -> None:
        self._inner = inner
        self._rec = rec

    def unprotect(self, data):
        try:
            out = self._inner.unprotect(data)
        except Exception:
            self._rec.on_srtp(data, None)
            raise
        self._rec.on_srtp(data, out)
        return out

    def __getattr__(self, name):
        return getattr(self._inner, name)


class _SockProxy:
    """Stands in for ``_bridge_fn._cam_srtp_sock``: what the library's PLI is
    sent through. Records each send and holds the PLIs the schedule says to."""

    def __init__(self, real, state: "ProbeState") -> None:
        self._real = real
        self._state = state

    def sendto(self, data, addr):
        # Via our relay the PLI arrives here already wrapped for the camera.
        kind = rtcp_kind(send_indication_payload(data) or data)
        held = kind == "pli" and self._state.hold_library()
        self._state.rec.lib_rtcp.append((self._state.rec.now(), kind, held))
        if held:
            return len(data)
        return self._real.sendto(data, addr)

    def __getattr__(self, name):
        return getattr(self._real, name)

    # The library looks its relay allocation up by the socket it sends on
    # (turn_send_indication: relay_addrs.get(sock)). The proxy has to be
    # found there as the socket it stands in for, or a relayed session's PLI
    # would fall back to a raw write that the TURN server drops.
    def __hash__(self):
        return hash(self._real)

    def __eq__(self, other):
        return other is self or other is self._real


class ProbeState:
    """What the bridge-thread hooks consult. ``mode`` is ``startup`` until the
    phases begin, then ``phases``, then ``after``."""

    def __init__(self, rec: SdesRecorder, arm: str, library: bool = False) -> None:
        self.rec = rec
        self.arm = arm
        self.library = library
        self.mode = "startup"
        self.queue: collections.deque = collections.deque()
        self.bridge = None
        self.real_sock = None
        self.fir_seq = 0
        self.errors: list = []

    def hold_library(self) -> bool:
        """Whether a library PLI should be held right now."""
        if self.mode == "startup":
            return self.arm == "none"
        if self.mode == "phases":
            return not self.library
        return False

    def on_bridge_packet(self, bridge_fn) -> None:
        """Bridge thread, once per video packet: adopt the bridge (swap its
        PLI socket for the proxy) and send whatever requests are queued."""
        if bridge_fn is not self.bridge:
            self.bridge = bridge_fn
            self.rec.bridges += 1
            if self.rec.first_video_t is None:
                self.rec.first_video_t = self.rec.now()
            real = getattr(bridge_fn, "_cam_srtp_sock", None)
            if real is not None and not isinstance(real, _SockProxy):
                self.real_sock = real
                bridge_fn._cam_srtp_sock = _SockProxy(real, self)
        while self.queue:
            kind = self.queue.popleft()
            self.rec.requests.append((self.rec.now(), kind, self._send(kind)))

    def _send(self, kind: str) -> bool:
        b = self.bridge
        media = getattr(b, "_cam_video_ssrc", None)
        addr = getattr(b, "_cam_srtp_src", None)
        if media is None or addr is None or self.real_sock is None:
            self.errors.append(f"{kind}: no camera address yet")
            return False
        if kind == "fir":
            self.fir_seq += 1
            raw = build_fir(SENDER_SSRC, media, self.fir_seq)
        else:
            raw = build_pli(SENDER_SSRC, media)
        try:
            if kind != "pliplain":
                sess = getattr(b, "_pli_tx_sess", None)
                if sess is None:
                    self.errors.append(f"{kind}: no SRTCP session on the bridge")
                    return False
                raw = sess.protect_rtcp(raw)
            # The bridge's own relay-aware sender when it has published one:
            # bound to the real socket (it is taken at the first video
            # packet, before the proxy goes in), so the probe's requests are
            # not counted as the library's, and wrapped for the camera when
            # the session is relayed.
            sender = getattr(b, "_send_to_cam", None)
            if callable(sender):
                sender(raw)
            else:
                self.real_sock.sendto(raw, addr)
            return True
        except Exception as exc:
            self.errors.append(f"{kind}: {type(exc).__name__}: {exc}"[:120])
            return False

    def restore(self) -> None:
        b = self.bridge
        if b is not None and isinstance(getattr(b, "_cam_srtp_sock", None), _SockProxy):
            b._cam_srtp_sock = self.real_sock


def install_hooks(state: ProbeState, sdes_mod=None) -> list:
    """Patch the three module-level helpers the bridge thread calls. Returns
    undo callables. The bridge looks each up in the module's globals at call
    time, so the patch reaches a bridge that is already running."""
    if sdes_mod is None:
        from aidot_cameras.camera import sdes_open as sdes_mod
    undo = []
    proxies: dict = {}
    orig_rx = sdes_mod._ensure_srtp_rx_session

    def _rx(holder, key, build, **kw):
        sess = orig_rx(holder, key, build, **kw)
        if sess is None:
            return None
        p = proxies.get(id(sess))
        if p is None or p._inner is not sess:
            p = _RxProxy(sess, state.rec)
            proxies[id(sess)] = p
        return p

    orig_nack_seqs = sdes_mod._video_nack_seqs

    def _nack_seqs(bridge_fn, seq, now, enabled=None):
        try:
            state.on_bridge_packet(bridge_fn)
        except Exception as exc:
            state.errors.append(f"hook: {type(exc).__name__}: {exc}"[:120])
        return orig_nack_seqs(bridge_fn, seq, now, enabled)

    orig_send_nack = sdes_mod._send_video_nack

    def _send_nack(send, srtcp_sess, sender_ssrc, media_ssrc, lost_seqs):
        ok = orig_send_nack(send, srtcp_sess, sender_ssrc, media_ssrc, lost_seqs)
        if ok:
            state.rec.nacks.append((state.rec.now(), len(lost_seqs)))
        return ok

    sdes_mod._ensure_srtp_rx_session = _rx
    sdes_mod._video_nack_seqs = _nack_seqs
    sdes_mod._send_video_nack = _send_nack
    undo.append(lambda: setattr(sdes_mod, "_ensure_srtp_rx_session", orig_rx))
    undo.append(lambda: setattr(sdes_mod, "_video_nack_seqs", orig_nack_seqs))
    undo.append(lambda: setattr(sdes_mod, "_send_video_nack", orig_send_nack))
    return undo


# --------------------------------------------------------------------------- #
# Analysis
# --------------------------------------------------------------------------- #


def video_packets(rec: SdesRecorder, video_ssrc, codec: str) -> list:
    """The video SSRC's packets as ``(t, seq, ts, size, key, params, pt, ssrc,
    crc, slice)`` in arrival order. A packet that did not decrypt has no NAL
    information (not a keyframe, no crc)."""
    kn, pn, sn = key_nals(codec), param_nals(codec), slice_nals(codec)
    out = []
    for t, pt, seq, ts, ssrc, size, crc, s264, s265, _head in rec.srtp:
        if ssrc != video_ssrc:
            continue
        if crc is None:
            out.append((t, seq, ts, size, False, False, pt, ssrc, None, False))
            continue
        starts = s265 if codec == "h265" else s264
        # A FU continuation starts nothing but is still picture data.
        is_slice = (not starts) or bool(starts & sn)
        out.append(
            (
                t,
                seq,
                ts,
                size,
                bool(starts & kn),
                bool(starts & pn),
                pt,
                ssrc,
                crc,
                is_slice,
            )
        )
    return out


def content_repeats(vp: list) -> list:
    """Arrival times of slice packets whose payload is byte-identical to an
    earlier packet's under a DIFFERENT sequence number (a re-sent picture,
    whatever timestamp it carries). Same-sequence repeats are retransmissions
    and are counted by ``analyse`` as ``dup_seq``."""
    seen: dict = {}
    out = []
    for t, seq, _ts, size, _k, _p, _pt, _ss, crc, is_slice in vp:
        if crc is None or not is_slice or size < 16:
            continue
        key = (crc, size)
        prev = seen.get(key)
        if prev is None:
            seen[key] = seq
        elif prev != seq:
            out.append(t)
    return out


class _Shifted:
    """What ``keyframe_probe.analyse`` reads, with times shifted so the phases
    start at 0. The SDES path has no RTX payload types and no serve tap."""

    def __init__(self, vp, rec: SdesRecorder, shift: float) -> None:
        self.packets = [(p[0] - shift, *p[1:8]) for p in vp]
        self.rtx_pts: set = set()
        self.frames: list = []
        self.requests = [(t - shift, k) for t, k, sent in rec.requests if sent]
        self.auto_pli: list = []
        self.nacks = [(t - shift, n) for t, n in rec.nacks]
        self.lib_pli = [
            t - shift for t, k, held in rec.lib_rtcp if k == "pli" and not held
        ]
        self.held_pli = [
            t - shift for t, k, held in rec.lib_rtcp if k == "pli" and held
        ]


def startup_metrics(vp: list, rec: SdesRecorder, until_t: float) -> dict:
    """The first seconds of the session: when video and the first keyframe
    came, whether the stream opened on one, and what each library PLI got."""
    out: dict = {}
    if not vp:
        out["first_video_s"] = None
        return out
    t_first = vp[0][0]
    out["first_video_s"] = round(t_first, 2)
    first_ts = vp[0][2]
    out["starts_on_keyframe"] = any(p[4] for p in vp if p[2] == first_ts)
    out["first_packets_params"] = any(p[5] for p in vp[:3])
    seen_ts: list = []
    first_kf = None
    for p in vp:
        if p[4]:
            first_kf = p
            break
        if p[2] not in seen_ts:
            seen_ts.append(p[2])
    out["frames_before_first_keyframe"] = len(seen_ts) if first_kf else None
    out["first_keyframe_s"] = round(first_kf[0], 2) if first_kf else None
    out["first_keyframe_after_video_s"] = (
        round(first_kf[0] - t_first, 2) if first_kf else None
    )
    # Keyframes (by distinct timestamp) in the start-up window, as offsets
    # from the first video packet.
    kf_ts: list = []
    kf_t: list = []
    for p in vp:
        if p[0] > until_t:
            break
        if p[4] and p[2] not in kf_ts:
            kf_ts.append(p[2])
            kf_t.append(round(p[0] - t_first, 2))
    out["startup_keyframes_at_s"] = kf_t
    out["startup_kf_spacing_s"] = [
        round(((b - a) & 0xFFFFFFFF) / VIDEO_CLOCK, 2)
        for a, b in itertools.pairwise(kf_ts)
    ]
    plis = [(t, held) for t, k, held in rec.lib_rtcp if k == "pli" and t <= until_t]
    out["startup_lib_pli"] = [
        {"at_s": round(t - t_first, 2), "held": held} for t, held in plis
    ]
    # For each library PLI that went out: the next new keyframe after it.
    resp = []
    for t, held in plis:
        if held:
            continue
        nk = next((p[0] for p in vp if p[4] and p[0] >= t), None)
        resp.append(round(nk - t, 2) if nk is not None else None)
    out["startup_pli_to_next_kf_s"] = resp
    win = [p for p in vp if p[0] <= until_t]
    out["startup_kbytes"] = round(sum(p[3] for p in win) / 1000, 1)
    return out


def analyse_sdes(
    rec: SdesRecorder, phases: list, phase_start: float, video_ssrc, codec: str
) -> dict:
    vp = video_packets(rec, video_ssrc, codec)
    out: dict = {"codec": codec, "video_packets": len(vp)}
    out["decrypt_failed"] = sum(1 for p in vp if p[8] is None)
    out["startup"] = startup_metrics(vp, rec, phase_start)
    shifted = _Shifted(vp, rec, phase_start)
    res = analyse(shifted, phases)
    reps = [t - phase_start for t in content_repeats(vp)]
    for ph in res["phases"]:
        a, b = ph["start_s"], ph["start_s"] + ph["secs"]
        ph["content_repeat_pkts"] = sum(1 for t in reps if a <= t < b)
        lat = ph.get("req_to_next_keyframe_s") or []
        ph["req_kf_within_1s"] = sum(1 for x in lat if x <= 1.0)
        for k in (
            "tap_frames",
            "tap_resent",
            "tap_keyframes",
            "tap_keyframes_served",
            "auto_pli",
        ):
            ph.pop(k, None)
    out["content_repeat_pkts_total"] = len(reps)
    out["requests_failed"] = sum(1 for _t, _k, sent in rec.requests if not sent)
    out.update(res)
    return out


def sdes_phase_line(ph: dict) -> str:
    iv = ph["kf_interval_s"]
    return (
        f"{ph['kind']:>8} {ph['secs']:.0f}s req={ph['requests']}"
        f" kf_new={ph['keyframes_new']} kf_replayed={ph['keyframes_replayed']}"
        f" kf_iv={iv['min']}/{iv['median']}/{iv['max']}s"
        f" kf={ph['kf_bytes_median']}B/{ph['kf_pkts_median']}pk"
        f" p={ph['pframe_bytes_median']}B {ph['video_kbps']}kbps"
        f" pkts={ph['pkts']} new={ph['pkts_new']} dup={ph['pkts_dup_seq']}"
        f" late={ph['pkts_late_seq']} oldts={ph['pkts_old_ts']}"
        f" replays={ph['replays']}({ph['replay_frames']}f,"
        f" back~{ph['replay_back_s_median']}s, on_idr={ph['replays_starting_on_idr']})"
        f" content_rep={ph['content_repeat_pkts']}"
        f" nacks={ph['nacks']}({ph['nacked_seqs']})"
        f" lib_pli={ph['lib_pli']} held_pli={ph['held_pli']}"
        f" req->kf={ph['req_to_next_keyframe_s']} (<=1s: {ph['req_kf_within_1s']})"
        f" req->replay={ph['req_to_next_replay_s']}"
    )


# --------------------------------------------------------------------------- #
# The live run
# --------------------------------------------------------------------------- #


def library_requests_on() -> bool:
    return os.environ.get(LIBRARY_ENV, "").strip().lower() in ("1", "true", "yes")


async def probe_sdes_keyframes(
    dc,
    sink,
    *,
    stream_name: str,
    arm: str = "lib",
    phases: Optional[list] = None,
    every_s: Optional[float] = None,
    startup_s: Optional[float] = None,
    media_budget_s: float = 90.0,
) -> dict:
    """Open ``dc`` through its live serve into ``sink``, record the start-up
    under ``arm``, then run the phases. Never raises; stops the session it
    started and restores every hook."""
    from aidot_cameras.camera.controls import _session_is_live, control_session

    if phases is None:
        phases = parse_phases(os.environ.get(PHASES_ENV) or DEFAULT_PHASES)
    if every_s is None:
        every_s = float(os.environ.get(EVERY_ENV) or 5.0)
    if startup_s is None:
        startup_s = float(os.environ.get(STARTUP_S_ENV) or 12.0)
    rec = SdesRecorder()
    state = ProbeState(rec, arm, library=library_requests_on())
    out: dict = {
        "arm": arm,
        "phases_asked": [f"{k}:{s:g}" for k, s in phases],
        "every_s": every_s,
        "startup_s": startup_s,
        "library_requests": state.library,
        "pli_gaps": os.environ.get("AIDOT_SDES_PLI_GAPS") or "default",
    }
    undo = install_hooks(state)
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
                and rec.first_video_t is not None
            ):
                session = s
                break
            if not getattr(dc, "_streaming_active", True):
                break
            await asyncio.sleep(0.25)
        if session is None:
            out["verdict"] = "NO_MEDIA"
            out["srtp_seen"] = len(rec.srtp)
            return out
        out["media_s"] = round(time.monotonic() - t0, 1)
        out["transport"] = type(session).__name__
        await asyncio.sleep(max(0.0, rec.first_video_t + startup_s - rec.now()))
        state.mode = "phases"
        phase_start = rec.now()
        for kind, secs in phases:
            end = rec.now() + secs
            next_req = rec.now() + min(0.5, every_s)
            while rec.now() < end:
                if not _session_is_live(session):
                    out["ended_early_s"] = round(rec.now() - phase_start, 1)
                    break
                if kind != "none" and rec.now() >= next_req:
                    state.queue.append(kind)
                    next_req += every_s
                await asyncio.sleep(0.05)
            if "ended_early_s" in out:
                break
        state.mode = "after"
        bridge = state.bridge
        video_ssrc = getattr(bridge, "_cam_video_ssrc", None)
        codec = codec_from_pt((getattr(session, "_first_video_pt", None) or [None])[0])
        if codec is None:
            codec = guess_codec([r[9] for r in rec.srtp if r[4] == video_ssrc and r[9]])
        out["media_path"] = (getattr(session, "_media_path", None) or [None])[0]
        out["bridge_pli_count"] = getattr(bridge, "_pli_count", None)
        out["bridge_nack_sent"] = getattr(bridge, "_nack_sent", None)
        out["bridges_seen"] = rec.bridges
        out["first_video_s"] = round(rec.first_video_t, 2)
        out["phase_start_s"] = round(phase_start, 2)
        out["lib_rtcp_kinds"] = dict(
            collections.Counter(
                f"{k}{'(held)' if h else ''}" for _t, k, h in rec.lib_rtcp
            )
        )
        out.update(analyse_sdes(rec, phases, phase_start, video_ssrc, codec))
        out["errors"] = state.errors[:10]
        out["verdict"] = "OK"
        return out
    except Exception as exc:
        out["verdict"] = "ERROR"
        out["error"] = f"{type(exc).__name__}: {exc}"[:200]
        return out
    finally:
        state.mode = "after"
        try:
            state.restore()
        except Exception:
            pass
        for fn in reversed(undo):
            try:
                fn()
            except Exception:
                pass
        out["total_s"] = round(time.monotonic() - t0, 1)
        try:
            await dc.async_stop_streaming()
        except Exception as exc:
            out["stop_error"] = f"{type(exc).__name__}: {exc}"[:120]


def summary_lines(res: dict) -> list:
    """Printable lines for one open (no camera identity)."""
    lines = [
        f"arm={res.get('arm')} verdict={res.get('verdict')} media={res.get('media_s')}s"
        f" total={res.get('total_s')}s codec={res.get('codec')}"
        f" path={res.get('media_path')} bridges={res.get('bridges_seen')}"
        f" lib_rtcp={res.get('lib_rtcp_kinds')} req_failed={res.get('requests_failed')}"
        f" decrypt_failed={res.get('decrypt_failed')}"
        f" content_rep_total={res.get('content_repeat_pkts_total')}"
        f" {res.get('error') or ''}"
    ]
    st = res.get("startup") or {}
    if st:
        lines.append("startup: " + " ".join(f"{k}={v}" for k, v in st.items()))
    for ph in res.get("phases") or []:
        lines.append(sdes_phase_line(ph))
    if res.get("errors"):
        lines.append(f"errors: {res['errors']}")
    return lines

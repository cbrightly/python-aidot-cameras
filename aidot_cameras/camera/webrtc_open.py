"""WebRTC (DTLS-SRTP) stream-open state machine, split out of client.py.

``CameraMixin._async_open_webrtc_stream_impl`` is the DTLS open path (one very long coroutine).
It lives here as a mixin to keep client.py readable; behaviour-preserving (the
method body is unchanged except for a lazy import that breaks the
client<->webrtc_open cycle).  CameraMixin inherits this mixin, so ``self`` is a
full CameraMixin at runtime.
"""

import asyncio
import functools
import json
import random
import re
import struct
import time
import logging
import dataclasses
from typing import TYPE_CHECKING, Any, Callable, Optional

if TYPE_CHECKING:  # import cost stays out of the runtime path
    from av import VideoFrame as AvVideoFrame

from ..exceptions import (
    AidotCameraBusy,
    AidotCameraNotReady,
    AidotDtlsPinMismatch,
    AidotIceNotEstablished,
    AidotLivePlayRefused,
    AidotMqttUnavailable,
    AidotNegotiationFailed,
    AidotNoWebrtcAnswer,
    AidotPlaintextMqttRefused,
    AidotSdPlaybackUnavailable,
)
from .constants import (
    _LIVE_PLAY_NOT_READY,
    CMD_AVIO_CTRL_HEARTHEAT_REQ,
    E_CMD_AVIO_CTRL_SESSION_MODE_RESP,
    IOTYPE_USER_IPCAM_AUDIOSTART,
    IOTYPE_USER_IPCAM_SPEAKERSTART,
    IOTYPE_USER_IPCAM_SPEAKERSTOP,
    fallback_turn_uris,
    stun_server_uris,
)
from .live_view import live_peer_fields
from .sdes_open import _answer_sdp_can_nominate
from .webrtc import WebRTCSession, dtls_send_avio
from .protocol import (
    dispatch_avio_frames,
    ipc_envelope,
    mask_sdp_secrets,
    AvioResponseRouter,
    _avio_cmd_id,
    _compress_sdp_for_camera,
    _dedup_bundle_candidates,
    _filter_sdp_candidates,
    _h264_has_keyframe,
    _install_highport_nomination_patch,
    _ip_looks_ascii_garbled,
    _make_status_pair,
    _make_talk_audio_track,
    _report_failed_transports,
    _mqtt_timestamp,
    _normalize_bundle_ice_credentials,
    _reorder_m_section_ice_attrs,
    _sdp_transport,
    _transport_state_channel,
    answer_inserted_a_section,
    ice_wait_timeout,
    select_answer_section,
    _names_another_peer,
    _terminal_webrtc_ack,
    _upgrade_sctp,
    _webrtc_consume_video,
)

from .. import settings
from .dtls_pins import (
    DtlsPinMismatch,
    DtlsPinStore,
    check_learned_pin,
    normalize_fingerprint,
)
from .._bg_tasks import spawn_bg_for
from ._seq import _ap_seq

_LOGGER = logging.getLogger(__name__)

# Background tasks log their failures where camera/client.py's always have.
_spawn_bg = spawn_bg_for("aidot_cameras.camera.client")


def _resolve_future_threadsafe(loop, fut, value) -> None:
    """Resolve ``fut`` with ``value`` from the MQTT (non-loop) thread.

    The ``done()`` test and the ``set_result`` run in the SAME loop callback.
    Testing off-loop and setting on-loop is not atomic, and the window is wide
    here: the loop blocks for seconds on the synchronous STUN ``select()``
    while MQTT keeps draining, so two messages can both see an unresolved
    future and both schedule a ``set_result`` - the second one raising
    ``InvalidStateError`` inside an asyncio callback, with no camera or peerid
    context to attribute it to.
    """

    def _resolve() -> None:
        if not fut.done():
            fut.set_result(value)

    loop.call_soon_threadsafe(_resolve)


def _answer_is_from_the_camera(*, src_addr, user_id) -> bool:
    """Whether a webrtcResp came from the camera rather than from us.

    The broker echoes our own SDES webrtcResp back on the account topic, it
    carries our own peerid so the accept filter admits it, and its SDP has our
    ice-ufrag, ice-pwd and candidates - so it satisfies the nomination
    precondition just as the camera's answer does.  Without this, our own echo
    would set the answer-is-ready marker and the STUN window would leave having
    heard nothing from the camera at all.

    It gates delivery as well as the marker.  ``answer_fut`` is where the
    nomination reads its SDP, so an echo that resolves it makes the nomination
    address our own host and srflx candidates with our own credentials - a
    session that can never be nominated, whether the window leaves early or
    late.  Nothing downstream wants our own SDP under any circumstance: the
    SDES path built that answer itself and already holds every value in it.

    ``srcAddr`` carries the account's prefix convention - ``2.`` device,
    ``0.`` app, ``9.`` server - and our own messages go out as ``0.{userId}``,
    which is the same test the webrtcReq echo already uses.  Device-channel
    messages that omit srcAddr are treated as the camera's: absent evidence,
    keep the behaviour that existed before this gate.
    """
    if not src_addr:
        return True
    return not str(src_addr).startswith(f"0.{user_id}")


def _deliver_webrtc_answer(
    loop, answer_fut, second_answer_fut, answer, from_camera: bool = True
) -> None:
    """Route a webrtcResp answer to the first-answer or second-answer future.

    Called from the MQTT (non-loop) thread.  The first accepted answer from the
    CAMERA resolves ``answer_fut``; a later one resolves ``second_answer_fut``,
    which the late-ICE-credential recovery reads.

    ``from_camera`` False means the broker echoed our own webrtcResp back at us.
    It is dropped rather than routed: it carries our SDP, so resolving
    ``answer_fut`` with it makes the nomination address our own candidates, and
    resolving ``second_answer_fut`` feeds the same values to the late-credential
    recovery. See :func:`_answer_is_from_the_camera`.

    One hop, for the reason in ``_resolve_future_threadsafe``: two answers
    drained inside one loop stall would otherwise both take the first branch,
    so the second would be dropped without even the debug line below to say it
    arrived.  The log is emitted from the loop thread, where what it asserts
    about ``answer_fut`` is true.
    """

    def _deliver() -> None:
        if not from_camera:
            _LOGGER.debug(
                "SDES: dropping the broker echo of our own webrtcResp"
                " (len=%d) - it carries our SDP, not the camera's",
                len(answer.get("sdp", "")),
            )
            return
        if not answer_fut.done():
            answer_fut.set_result(answer)
            return
        _LOGGER.debug(
            "SDES: second webrtcResp received (answer_fut already set)"
            " - camera real answer SDP (len=%d)",
            len(answer.get("sdp", "")),
        )
        if not second_answer_fut.done():
            second_answer_fut.set_result(answer)

    loop.call_soon_threadsafe(_deliver)


def _pc_reaches_the_camera(pc) -> bool:
    """Whether closing ``pc`` tells the camera the session is over.

    aiortc's close sends the camera an RTCP BYE and a DTLS close_notify, which
    each end the session there, but only over a DTLS transport that is up.
    Before that nothing tells the camera: a session it made for our offer
    stays until its own connection check fails, 20 s on an A000088 (read in
    the firmware). Our next open ends it, as it comes under the same terminal
    id; another viewer has to wait. Read before the close, which
    moves every transport to "closed". Never raises: it only decides whether
    the teardown is worth an INFO line.
    """
    try:
        transports = [t.receiver.transport for t in pc.getTransceivers()]
        if pc.sctp is not None:
            transports.append(pc.sctp.transport)
        return any(getattr(t, "state", None) == "connected" for t in transports)
    except Exception:
        return False


def _resolve_ice_budget(timeout: float, ice_wait_timeout_s: "Optional[float]") -> float:
    """How long the ICE wait gets, given the caller's two budgets.

    The open runs two SEQUENTIAL waits - signalling then ICE - and both used to
    read ``timeout``, so a longer open timeout doubled the worst case. A caller
    may hand ICE its own, shorter budget instead.

    Clamped to ``timeout`` because ``ice_wait_timeout`` promises it: "Never
    extends a caller's own timeout - a caller asking for 5 s means 5 s". The two
    values are independent env reads on the serve-loop path
    (AIDOT_DTLS_SERVE_OPEN_TIMEOUT_S, AIDOT_DTLS_SERVE_ICE_WAIT_S), so they can
    disagree: without the clamp, lowering the OPEN timeout to 20s to fail faster
    would buy 20s signalling + 30s ICE, worse than leaving it alone.
    """
    if ice_wait_timeout_s is None:
        return timeout
    return min(timeout, ice_wait_timeout_s)


def _normalize_fingerprint(value: str) -> str:
    """Normalize a sha-256 fingerprint for comparison.

    Accepts either the colon-separated uppercase hex aiortc emits or an operator-
    supplied pin that may differ in case, contain/omit colons, or carry stray
    whitespace. Reduces both to lowercase hex with no separators.
    """
    return normalize_fingerprint(value)


def _dtls_pin_matches(real_fp: str, pinned_fp: str) -> bool:
    """True if a cert's fingerprint matches the pin (format-insensitive)."""
    return _normalize_fingerprint(real_fp) == _normalize_fingerprint(pinned_fp)


def _local_fingerprints(transport) -> list:
    """Our own sha-256 fingerprints on ``transport``, or [] when unreadable."""
    try:
        return [
            f.value
            for f in transport.getLocalParameters().fingerprints
            if str(f.algorithm).lower() == "sha-256"
        ]
    except Exception:
        return []


def _check_signaled_fingerprint(
    real_fp: "Optional[str]", remote_params, local_fps=()
) -> None:
    """Raise ``ValueError`` unless ``real_fp`` matches every sha-256
    fingerprint the camera signaled (what aiortc's own check requires).

    An answer whose fingerprints are all our OWN (``local_fps``) is the
    camera echoing our offer back: it says nothing about the camera's
    certificate, so it is treated like the empty-fingerprint shape and left
    to the pin. That gives an attacker on signaling nothing an empty
    fingerprint did not already give them."""
    signaled = [
        f.value
        for f in remote_params.fingerprints
        if str(f.algorithm).lower() == "sha-256"
    ]
    if (
        signaled
        and local_fps
        and all(any(_dtls_pin_matches(v, own) for own in local_fps) for v in signaled)
    ):
        return
    if (
        real_fp is None
        or not signaled
        or not all(_dtls_pin_matches(real_fp, v) for v in signaled)
    ):
        raise ValueError(
            "DTLS certificate does not match the fingerprint the camera signaled"
        )


def _learned_pin_store(cam) -> "Optional[DtlsPinStore]":
    """The camera's per-camera pin store, or None when learning is off.

    None when ``AIDOT_DTLS_PIN_LEARN`` is off or the camera has no store (a
    test double, or a device client built without its account client)."""
    if not settings.read("AIDOT_DTLS_PIN_LEARN"):
        return None
    store = getattr(cam, "dtls_pin_store", None)
    return store if isinstance(store, DtlsPinStore) else None


def _pin_is_enforced(pin_store, device_id) -> bool:
    """True when ``device_id`` has an enforced pin in ``pin_store``."""
    if pin_store is None:
        return False
    try:
        record = pin_store.get(str(device_id))
    except Exception:
        return False
    return isinstance(record, dict) and record.get("enforced") is True


def _warn_unpinned_peer(device_id, pin_store=None) -> None:
    """Say once per open how the camera's DTLS certificate will be checked.

    With learning on, the pin store's own log lines say what happens, so this
    is DEBUG unless the certificate cannot be checked at all."""
    if pin_store is not None:
        if not _pin_is_enforced(pin_store, device_id):
            _LOGGER.debug(
                "camera %s: DTLS certificate not pinned yet; learning it",
                device_id,
            )
        return
    _LOGGER.warning(
        "camera %s: DTLS peer certificate is NOT authenticated "
        "(signaling carries no fingerprint of its own); the media channel "
        "is exposed to an on-path MITM. Leave AIDOT_DTLS_PIN_LEARN on to pin "
        "each camera's certificate, or set AIDOT_DTLS_PINNED_FP to the "
        "camera's sha-256 fingerprint.",
        device_id,
    )


def _dtls_pin_in_play(dev) -> "tuple[str, Any]":
    """What a DTLS open checks the camera's certificate against.

    ``(pinned_fp, pin_store)``: the one sha-256 fingerprint
    ``AIDOT_DTLS_PINNED_FP`` pins for the process (else ""), and, when that is
    not set, the store ``dev``'s learned pin lives in (else None).
    """
    pinned_fp = (settings.read("AIDOT_DTLS_PINNED_FP") or "").strip()
    return pinned_fp, (None if pinned_fp else _learned_pin_store(dev))


def _dtls_peer_check(
    dev,
    fingerprint_cls,
    cert_fp_fn,
    pinned_fp: str,
    pin_store,
    *,
    verify_signaled: bool = False,
):
    """The peer-certificate validator a DTLS open installs for ``dev``.

    Both DTLS paths (role reversal and the normal answer) build it here: it
    says how the certificate will be checked (``_warn_unpinned_peer``), and
    a pin that refuses the handshake is noted on ``dev`` as
    ``_dtls_pin_refused``, so the open can name that as its failure.
    """
    if not pinned_fp:
        _warn_unpinned_peer(dev.device_id, pin_store)
    return _camera_cert_acceptor(
        pinned_fp,
        dev.device_id,
        fingerprint_cls,
        cert_fp_fn,
        pin_store,
        functools.partial(setattr, dev, "_dtls_pin_refused", True),
        verify_signaled=verify_signaled,
    )


def _camera_cert_acceptor(
    pinned_fp: str,
    device_id,
    fingerprint_cls,
    cert_fp_fn,
    pin_store=None,
    on_refused: "Optional[Callable[[], None]]" = None,
    verify_signaled: bool = False,
):
    """A ``_validate_peer_identity`` for aiortc's DTLS transport.

    The camera's SDP carries no trustworthy value to verify it against: on
    role reversal it echoes OUR fingerprint, and its answer has empty
    fingerprint lines (or, from some firmware, our own echoed back). aiortc's
    own check would compare the camera's certificate against that and fail
    every handshake. The returned method overwrites the stored fingerprint
    with the camera's actual certificate digest, verified against
    ``pinned_fp`` when one is set, else against the camera's learned pin in
    ``pin_store`` (see ``camera/dtls_pins.py``).

    Fails CLOSED under a pin (``pinned_fp``, or an enforced learned pin): a
    missing certificate or any error computing or comparing the fingerprint
    fails the handshake rather than silently accepting an unverified peer.
    Otherwise an unreadable certificate is accepted and noted at DEBUG. Both
    DTLS paths (role reversal and the normal answer) install this, through
    ``_dtls_peer_check``.

    The learned pin is counted once per DTLS transport, so one handshake is
    one handshake however many transceivers share the transport.

    ``on_refused`` is called when a pin refuses the handshake, so the open can
    name that as its failure rather than the ICE or connection loss that
    follows.

    ``verify_signaled`` keeps aiortc's own check as well: the certificate must
    also match the fingerprint the camera put in its SDP. For an answer that
    carried a real fingerprint (not the empty-fingerprint quirk), which
    aiortc checked before learned pins replaced its validator here. An answer
    that only echoes our own fingerprint skips that check and is left to the
    pin, as the empty shape is. Ignored under ``pinned_fp``, which always
    replaced it.
    """

    def _refused() -> None:
        if on_refused is not None:
            try:
                on_refused()
            except Exception:
                _LOGGER.debug("on_refused callback failed", exc_info=True)

    def _accept_camera_cert(self, remote_params):
        try:
            cam_cert = self._ssl.get_peer_certificate(as_cryptography=True)
            real_fp = _verified_dtls_fingerprint(cam_cert, pinned_fp, cert_fp_fn)
            if verify_signaled and not pinned_fp:
                _check_signaled_fingerprint(
                    real_fp, remote_params, _local_fingerprints(self)
                )
            if not pinned_fp and pin_store is not None:
                if not getattr(self, "_aidot_pin_checked", False):
                    check_learned_pin(pin_store, str(device_id), real_fp)
                    self._aidot_pin_checked = True
            if real_fp is not None:
                remote_params.fingerprints[:] = [
                    fingerprint_cls(algorithm="sha-256", value=real_fp)
                ]
        except ValueError as exc:
            if pinned_fp or isinstance(exc, DtlsPinMismatch):
                _refused()
            raise  # pin mismatch / no cert under pin: fail the handshake
        except Exception:
            if pinned_fp or _pin_is_enforced(pin_store, device_id):
                _refused()
                raise  # fail closed: never accept an unverifiable cert
            _LOGGER.debug(
                "camera %s: DTLS cert retrieval failed; accept-any (unpinned)",
                device_id,
                exc_info=True,
            )

    return _accept_camera_cert


def answer_section_stub(
    ice_ufrag_ln, ice_pwd_ln, fp_ln, setup_ln, _m: str, _kind: str
) -> list:
    if _kind == "application":
        # Synthesize a VALID m=application section so aiortc's SCTP
        # transport can start.  Camera (KVS firmware) answers mid:2
        # with m=video H265 instead of m=application but always
        # opens SCTP on port 5000 regardless.  Without these attrs
        # aiortc crashes in serialize_packet (port=None).
        # port=9 per RFC 8842 = "use sctp-port".
        _hdr = "m=application 9 UDP/DTLS/SCTP webrtc-datachannel"
        _block = [_hdr, "c=IN IP4 0.0.0.0", f"a=mid:{_m}"]
        for _x in (ice_ufrag_ln, ice_pwd_ln, fp_ln, setup_ln):
            if _x:
                _block.append(_x)
        _block.append("a=sctp-port:5000")
        _block.append("a=max-message-size:262144")
        return _block
    if _kind == "audio":
        _hdr = "m=audio 0 UDP/TLS/RTP/SAVPF 0"
    else:
        # PT=0 (PCMU/audio) in a video stub causes aiortc to fail
        # "Failed to set remote video description send parameters"
        # because PT=0 is not in aiortc's video codec registry.
        # PT=97 is always in aiortc's video codec list (VP8 or H264
        # variant) and satisfies codec lookup for a rejected section.
        _hdr = "m=video 0 UDP/TLS/RTP/SAVPF 97"
    _block = [_hdr, "c=IN IP4 0.0.0.0", f"a=mid:{_m}"]
    for _x in (ice_ufrag_ln, ice_pwd_ln, fp_ln, setup_ln):
        if _x:
            _block.append(_x)
    # aiortc's __validate_description requires a=rtcp-mux in every
    # m-section that appears in the answer when the offer had it.
    # Our offer always includes a=rtcp-mux; stub sections must echo
    # it or setRemoteDescription raises "RTCP mux is not enabled".
    _block.append("a=rtcp-mux")
    _block.append("a=inactive")
    return _block


def _install_sd_h265_tap(pc, h265, status) -> int:
    """Take a playback session's H265 raw from aiortc's RTP router.

    aiortc has no H265, so the section a recording held as H265 arrives on is
    one it never negotiated, and its packets are discarded unrouted. The tap
    (``RtpRouter.raw_tap``, see the vendored VENDOR.md) sees them first and
    hands each completed access unit to the recorder as ``"hevc"``. The
    payload type is the camera answer's H265 one; with none, the first
    payload type no aiortc receiver takes whose payload is an H265 NAL. An
    A000088 answered its extra video section on PT 0 (2026-10-27) - static
    PCMU by number, but its answer's audio was PCMA alone, so nothing else
    claims it. Returns the routers tapped.
    """
    from .._vendor.aiortc.rtcrtpreceiver import NackGenerator
    from .sd_playback import SeqReorder, starts_h265_stream

    if h265 is None:
        return 0
    import queue as _q

    routers = []
    for t in pc.getTransceivers():
        router = getattr(getattr(t.receiver, "transport", None), "_rtp_router", None)
        if router is not None and router not in routers:
            routers.append(router)

    def _make(router):
        # A video receiver on this transport sends the NACKs: aiortc only
        # asks for resends on streams it routes, and this one it does not.
        rx = None
        for t in pc.getTransceivers():
            r = t.receiver
            if getattr(getattr(r, "transport", None), "_rtp_router", None) is router:
                if rx is None or getattr(t, "kind", None) == "video":
                    rx = r
        reorder = SeqReorder()
        nack_gen = NackGenerator()
        # The loop holds tasks weakly: a NACK not referenced here can be
        # collected before it is sent.
        nack_tasks: "set" = set()

        def _feed(packet) -> None:
            units = h265["units"]
            lost_before = units.dropped
            damaged_before = units.damaged
            for data, ts, kf in units.feed(
                packet.sequence_number,
                packet.timestamp,
                bool(packet.marker),
                packet.payload,
            ):
                try:
                    h265["recorder"].vq.put_nowait((data, ts, kf, "hevc"))
                except _q.Full:
                    h265["dropped"] += 1
                    if h265["dropped"] == 1:
                        status("SD playback: the recorder fell behind - H265 dropped")
            if units.dropped and not lost_before:
                status("SD playback: an H265 frame with a lost packet was dropped")
            if units.damaged and not damaged_before:
                status(
                    "SD playback: an H265 frame with a lost packet was passed on"
                    " damaged (the decoder conceals it)"
                )

        def _flush() -> None:
            for held in reorder.flush():
                _feed(held)

        on_stop = getattr(h265["recorder"], "on_stop", None)
        if on_stop is not None:
            on_stop.append(_flush)

        def _tap(packet) -> None:
            pt = h265["pt"]
            if pt is None:
                if packet.payload_type in router.payload_type_table or not (
                    starts_h265_stream(packet.payload)
                ):
                    return
                h265["pt"] = pt = packet.payload_type
                status(f"SD playback: taking pt={pt} as the recording's H265")
            if packet.payload_type != pt:
                return
            # Ask for what never arrived; the resend is put back in place
            # by the reorder buffer before the assembler sees it.
            if nack_gen.add(packet) and rx is not None and nack_gen.missing:
                h265["nacks"] = h265.get("nacks", 0) + 1
                if h265["nacks"] == 1:
                    status("SD playback: asking the camera to resend lost H265 (NACK)")
                try:
                    task = asyncio.get_running_loop().create_task(
                        rx._send_rtcp_nack(packet.ssrc, sorted(nack_gen.missing))
                    )
                except RuntimeError:
                    pass  # no loop: nothing to send on
                else:
                    nack_tasks.add(task)
                    task.add_done_callback(nack_tasks.discard)
            for ready in reorder.push(packet.sequence_number, packet, time.monotonic()):
                _feed(ready)

        return _tap

    for router in routers:
        router.raw_tap = _make(router)
    return len(routers)


def build_aiortc_answer(
    stub,
    media_declined,
    offer_video_pts,
    status,
    ice_ufrag_ln,
    ice_pwd_ln,
    fp_ln,
    setup_ln,
    sdp: str,
) -> str:
    """Produce a 3-section answer SDP for aiortc (audio/H264/DC),
    in aiortc's fixed transceiver order regardless of how the camera
    ordered or padded its reply.

    aiortc matches answer m-sections to its transceivers BY POSITION:
    audio(mid:0), H264(mid:1), DC(mid:2).  H265-capable firmware
    (A000088) sometimes answers with 4 sections AND reorders them
    (e.g. video / audio / video / application) and/or includes a bogus
    single-PT video stub.  Positional matching then fails with
    "Media sections in answer do not match offer".

    This selects by CONTENT and re-emits in offer order:
      1. audio  = first m=audio section.
      2. video  = the m=video section whose payload types intersect
         our offer's video PTs (the real H264 answer), preferring the
         one with the most overlap; falls back to the m=video with the
         most PTs.  Bogus/H265 stubs are dropped.
      3. DC     = first m=application section, or a synthesised stub
         using the camera's ICE credentials.
    Each selected section's a=mid is rewritten to 0/1/2 and BUNDLE is
    normalised to "0 1 2".
    """
    _lines2 = re.split(r"\r?\n", sdp)
    _secs2, _cur2 = [], []
    for _l2 in _lines2:
        if _l2.startswith("m=") and _cur2:
            _secs2.append(_cur2)
            _cur2 = [_l2]
        else:
            _cur2.append(_l2)
    if _cur2:
        _secs2.append(_cur2)

    # A valid m= line is "m=<media> <port> <proto> <fmt>..." (>=4
    # tokens).  Drop malformed/forged sections here so the later
    # s[0].split()[1] / [3:] accesses cannot raise IndexError on an
    # attacker-influenced answer (an unguarded IndexError here would
    # crash the connect coroutine -> repeatable stream DoS).
    _audio_secs = [
        s for s in _secs2 if s and s[0].startswith("m=audio") and len(s[0].split()) >= 4
    ]
    _video_secs = [
        s for s in _secs2 if s and s[0].startswith("m=video") and len(s[0].split()) >= 4
    ]
    _app_secs = [s for s in _secs2 if s and s[0].startswith("m=application")]

    def _set_mid(_sec: list, _mid: str) -> list:
        _seen_mid = False
        _res = []
        for _l in _sec:
            if _l.startswith("a=mid:"):
                _res.append(f"a=mid:{_mid}")
                _seen_mid = True
            else:
                _res.append(_l)
        if not _seen_mid:
            # Insert mid right after the m= line.
            _res.insert(1, f"a=mid:{_mid}")
        return _res

    _out_secs: list[list[str]] = []
    _dc_only_video = False
    _dc_only_audio = False

    # 1. audio -> mid:0
    if _audio_secs:
        if _audio_secs[0][0].split()[1] == "0":
            # Full datachannel-only answer: the camera also rejected
            # audio (port 0, a=inactive).  Re-emit a port-0 stub that
            # still carries an a=rtpmap, otherwise aiortc's
            # find_common_codecs() is empty and setRemoteDescription
            # raises "Failed to set remote audio description send
            # parameters" (rtcpeerconnection.py:909).  PT 0 (PCMU) is
            # always present in our offer.  Flag it so mid:0 is also
            # EXCLUDED from BUNDLE below (aiortc rejects a port-0
            # section inside the BUNDLE group).  Verified offline:
            # audio+video stubs WITH rtpmap -> SRD accepted.
            _astub = [
                "m=audio 0 UDP/TLS/RTP/SAVPF 0",
                "c=IN IP4 0.0.0.0",
                "a=mid:0",
            ]
            for _xa in (ice_ufrag_ln, ice_pwd_ln, fp_ln, setup_ln):
                if _xa:
                    _astub.append(_xa)
            _astub += ["a=rtpmap:0 PCMU/8000", "a=rtcp-mux", "a=inactive"]
            _out_secs.append(_astub)
            _dc_only_audio = True
        else:
            _out_secs.append(_set_mid(_audio_secs[0], "0"))

    # 2. real video -> mid:1 (pick best PT overlap with our offer)
    _best_video = None
    _best_overlap = -1
    for _vs in _video_secs:
        _pts = set(_vs[0].split()[3:])
        if _vs[0].split()[1] == "0":
            continue  # port-0 stub
        _overlap = len(_pts & offer_video_pts)
        # Prefer real PT overlap; tie-break on PT count (richer section).
        _score = (_overlap, len(_pts))
        if _score > (_best_overlap, -1) and (_overlap > 0 or _best_video is None):
            _best_video = _vs
            _best_overlap = _overlap
    if _best_video is None and _video_secs:
        # No overlap at all - fall back to the richest non-stub video.
        _best_video = max(
            (s for s in _video_secs if s[0].split()[1] != "0"),
            key=lambda s: len(s[0].split()[3:]),
            default=None,
        )
    if _best_video is not None:
        _out_secs.append(_set_mid(_best_video, "1"))
    else:
        # DC-only answer: the camera rejected video (port 0, no
        # usable H264).  Keep a rejected port-0 video placeholder at
        # mid:1 so the section count/order still matches our
        # 3-section offer and aiortc accepts the answer instead of
        # throwing - we then fail cleanly into retry rather than
        # crashing setRemoteDescription.  (Driving media over the
        # datachannel was tested and ruled out: a DC-only answer is
        # the camera declining media and always co-fails DTLS, so the
        # channel never opens.)
        _vstub = [
            "m=video 0 UDP/TLS/RTP/SAVPF 97",
            "c=IN IP4 0.0.0.0",
            "a=mid:1",
        ]
        for _xv in (ice_ufrag_ln, ice_pwd_ln, fp_ln, setup_ln):
            if _xv:
                _vstub.append(_xv)
        # rtpmap required or aiortc rejects with "Failed to set remote
        # video description send parameters" (find_common_codecs empty).
        # PT 97 H264 is always in our offer.  Verified offline.
        _vstub += [
            "a=rtpmap:97 H264/90000",
            (
                "a=fmtp:97 level-asymmetry-allowed=1;"
                "packetization-mode=1;profile-level-id=42e01f"
            ),
            "a=rtcp-mux",
            "a=inactive",
        ]
        _out_secs.append(_vstub)
        _dc_only_video = True

    # 3. datachannel -> mid:2
    if _app_secs:
        _out_secs.append(_set_mid(_app_secs[0], "2"))
    else:
        _dc_stub = [
            "m=application 9 UDP/DTLS/SCTP webrtc-datachannel",
            "c=IN IP4 0.0.0.0",
            "a=mid:2",
        ]
        for _x2 in (ice_ufrag_ln, ice_pwd_ln, fp_ln, setup_ln):
            if _x2:
                _dc_stub.append(_x2)
        _dc_stub.extend(["a=sctp-port:5000", "a=max-message-size:262144"])
        _out_secs.append(_dc_stub)

    # Session header = everything before the first m= section.
    _header = _secs2[0] if (_secs2 and not _secs2[0][0].startswith("m=")) else []
    _out2: list[str] = list(_header)
    for _sec in _out_secs:
        _out2.extend(_sec)
    sdp2 = "\r\n".join(_out2)
    # Ensure BUNDLE lists only the ACTIVE mids in order.  Any port-0
    # (rejected) section must be EXCLUDED - aiortc rejects a port-0
    # section inside the BUNDLE group.  A full datachannel-only answer
    # rejects both audio and video, leaving BUNDLE just "2".
    _bundle_mids = []
    if not _dc_only_audio:
        _bundle_mids.append("0")
    if not _dc_only_video:
        _bundle_mids.append("1")
    if _app_secs:
        _bundle_mids.append("2")
    _bundle_str = "a=group:BUNDLE " + " ".join(_bundle_mids)
    if _dc_only_audio or _dc_only_video:
        media_declined[0] = True
        status(
            f"DC-only answer: audio_rejected={_dc_only_audio}"
            f" video_rejected={_dc_only_video} -> {_bundle_str}"
            " (camera declined media; encoder not ready - fast-retry)"
        )
    if "a=group:BUNDLE" in sdp2:
        sdp2 = re.sub(
            r"a=group:BUNDLE [0-9 ]+",
            _bundle_str,
            sdp2,
            count=1,
        )
    return sdp2


#: Attribute on a hooked video receiver counting the loss-triggered keyframe
#: requests aiortc wanted to send and did not (see hold_loss_pli).
LOSS_PLI_HELD_ATTR = "_aidot_loss_pli_held"


def hold_loss_pli(receiver) -> bool:
    """Stop aiortc sending a keyframe request (RTCP PLI) on its own after
    packet loss on this video receiver. Returns True when the hook is in.

    aiortc's jitter buffer flags a PLI whenever it has to throw packets away
    (a gap wider than its 128-packet window, or a big misorder), and the
    receiver sends it at once. The A000088 never makes a keyframe on request:
    it keeps a fixed 3.0 s keyframe interval and answers each PLI by
    replaying everything since its last keyframe within 10-40 ms (15-140 KB),
    which is_resent_video_frame then drops; with no requests at all,
    nothing is re-sent and keyframes still come every 3.0 s (measured
    2026-12-11 on three cameras). On a clean LAN the buffer rarely needs to
    drop packets (none in a 60 s measurement per camera), so this mostly
    guards a lossy link, where a burst of requests would add to the load.

    Only the flag is cleared: the frame the buffer assembled is returned as
    before, NACK (sent ahead of the buffer) is untouched, and the library's
    own requests (cold start, serve cycle) call the receiver's _send_rtcp_pli
    directly and still go out. The count of held requests is kept on the
    receiver (LOSS_PLI_HELD_ATTR).
    Reads aiortc's private jitter buffer: if that is ever renamed the hook is
    skipped (False) and aiortc behaves as upstream."""
    if hasattr(receiver, LOSS_PLI_HELD_ATTR):
        return True  # already hooked
    jb = getattr(receiver, "_RTCRtpReceiver__jitter_buffer", None)
    add = getattr(jb, "add", None)
    if add is None:
        return False
    setattr(receiver, LOSS_PLI_HELD_ATTR, 0)

    def _add(packet, _orig=add):
        pli_flag, frame = _orig(packet)
        if pli_flag:
            setattr(
                receiver, LOSS_PLI_HELD_ATTR, getattr(receiver, LOSS_PLI_HELD_ATTR) + 1
            )
        return False, frame

    jb.add = _add
    return True


#: Attribute on a video receiver counting the start-of-session keyframe
#: requests (_keyframe_prompter tries that found an SSRC to ask).
START_PLI_SENT_ATTR = "_aidot_start_pli_sent"


#: RTO.Initial of RFC 9260 (section 16). aiortc has RFC 4960's 3 s.
_SCTP_RTO_INITIAL_S = 1.0


def _resend_handshake_sooner(pc) -> None:
    """Have ``pc``'s data channel handshake repeat a lost packet after 1 s.

    A DTLS camera sends nothing before SESSION_MODE has reached it on the data
    channel, so each packet lost on the way there costs a viewer one timeout:
    of 111 sessions in two days of a log 13 had their picture about 3 s late,
    and of 50 provoked reopens (2026-12-24) five came 3 s late and one 6 s. Once a round
    trip has been measured aiortc sets the timer from that, to 1 s at least.
    Set on the connection: the vendored aiortc stays as upstream has it.
    """
    sctp = getattr(pc, "sctp", None)
    if hasattr(sctp, "_rto"):
        sctp._rto = _SCTP_RTO_INITIAL_S


def watch_first_keyframe(receiver, event: asyncio.Event) -> bool:
    """Set ``event`` when this video receiver assembles its first H.264
    keyframe (an IDR or SPS), whether or not anything decodes it. Returns
    True when the watch is in. Reads aiortc's private jitter buffer, as
    hold_loss_pli does: if that is ever renamed the watch is skipped and the
    caller's decoded-frame signal is all that is left."""
    jb = getattr(receiver, "_RTCRtpReceiver__jitter_buffer", None)
    add = getattr(jb, "add", None)
    if add is None:
        return False

    def _add(packet, _orig=add):
        out = _orig(packet)
        if not event.is_set():
            frame = out[1]
            data = getattr(frame, "data", None)
            if data and _h264_has_keyframe(bytes(data)):
                event.set()
        return out

    jb.add = _add
    return True


def hold_empty_sender_reports(sender) -> None:
    """Keep ``sender``'s RTCP reports from the camera, but not its BYE.

    aiortc sends the BYE when the sender is stopped, which is when the session
    is closed. An A000088 ends the session on it at once, as it does on the
    DTLS close_notify that follows (read in the firmware). Held back with the
    reports, that left the close_notify alone to say so: one UDP packet, and a
    session kept for up to 20 s when it is lost.
    """
    from .._vendor.aiortc.rtp import RtcpByePacket

    send = sender._send_rtcp

    async def _bye_only(packets) -> None:
        if any(isinstance(p, RtcpByePacket) for p in packets):
            await send(packets)

    sender._send_rtcp = _bye_only


def dtls_on_track(
    self,
    pc,
    on_frame,
    talk_pcm_provider,
    track_tasks,
    spawn_bg,
    status,
    trace,
    track,
    *,
    playback: bool = False,
) -> None:
    """Take up a track of a DTLS session. ``playback``: the session plays a
    recording off the card, whose video is never asked for a keyframe."""
    if track.kind == "audio":
        status(f"audio track: id={track.id} kind={track.kind}")

        # The audio transceiver is sendrecv (no actual sender track).
        # aiortc's RTCRtpSender fires RTCP SR every ~1 s with
        # packet_count=0.  Camera firmware interprets 25 s of
        # zero-packet SR as "viewer not transmitting audio -> stop
        # sending audio to them."  So none of its SRs reaches the camera
        # (hold_empty_sender_reports).
        #
        # In talk mode we attach a REAL PCMA sender, so its RTCP SR
        # carries genuine packet counts - skip the suppression so the
        # camera sees a properly-transmitting viewer.
        async def _suppress_audio_sender_rtcp() -> None:
            # The RTCP SR loop keeps running and its reports are dropped.
            # Cancelling the task instead would send the RTCP BYE now,
            # and the camera ends the session on that.
            await asyncio.sleep(1.5)  # wait for sender to start
            for _t in pc.getTransceivers():
                if _t.kind == "audio":
                    hold_empty_sender_reports(_t.sender)
                    trace(
                        "audio sender: reports held back"
                        " (suppresses 0-packet SR audio watchdog)"
                    )
                    break

        if talk_pcm_provider is None:
            spawn_bg(_suppress_audio_sender_rtcp())

        # Drain decoded audio frames so the queue doesn't grow unbounded.
        async def _drain_audio() -> None:
            try:
                while True:
                    await track.recv()
            except Exception:
                _LOGGER.debug(
                    "camera %s: swallowed exception in %s",
                    self.device_id,
                    "_drain_audio",
                    exc_info=True,
                )

        t = asyncio.ensure_future(_drain_audio())
        track_tasks.append(t)
    elif track.kind == "video":
        # Every DTLS session (serve, recording, snapshot, SD playback) gets
        # its tracks here, before RTP flows.
        _vrecv = next((r for r in pc.getReceivers() if r.track is track), None)
        # No keyframe request from aiortc after packet loss (hold_loss_pli).
        if _vrecv is not None and hold_loss_pli(_vrecv):
            trace("video track: aiortc's loss-triggered PLI held")
        # Request an IDR keyframe via RTCP PLI so we start decoding from
        # a complete frame.  Without this, if the camera's first IDR
        # arrived before our SRTP path was ready (seq gap at the start),
        # H264 decoding silently drops every subsequent delta frame and
        # we receive zero decoded frames.  Previously a SINGLE PLI was
        # sent once an SSRC appeared (and only after a 0.5s sleep); if
        # that PLI was lost, decoding stalled until the next natural IDR
        # (seconds of black on cold start).  Drive it with
        # _keyframe_prompter instead: fire immediately and repeat every
        # 0.5s until the first keyframe arrives, so a lost PLI is retried.
        _first_video_frame = asyncio.Event()
        if _vrecv is not None:
            # The first keyframe the receiver assembles stops the prompter
            # (watch_first_keyframe). It used to stop only on the first
            # DECODED frame, and a serve or a copy recording never decodes
            # (_install_encoded_tap skips the decoder), so on those paths
            # all 12 tries went out, two PLIs each (video and RTX SSRC),
            # every session. The A000088 answers each with a replay of its
            # current GOP that is dropped as re-sent video: measured
            # 2026-12-11, 7-22 such requests and 2-3 replays in the first
            # seconds of every serve.
            watch_first_keyframe(_vrecv, _first_video_frame)

        async def _send_pli_once() -> None:
            # aiortc 1.14 requires the remote SSRC for _send_rtcp_pli;
            # the SSRC is only known once RTP starts arriving.  No-op
            # (no receiver/SSRC yet) until RTP flows - the prompter
            # retries on its own cadence.
            try:
                _recv = next(
                    (r for r in pc.getReceivers() if r.track is track),
                    None,
                )
                if _recv is None:
                    return
                _ssrcs = [s.source for s in _recv.getSynchronizationSources()]
                if not _ssrcs:
                    return
                for _ssrc in _ssrcs:
                    await _recv._send_rtcp_pli(_ssrc)
                setattr(
                    _recv,
                    START_PLI_SENT_ATTR,
                    getattr(_recv, START_PLI_SENT_ATTR, 0) + 1,
                )
                trace(f"video track: sent RTCP PLI (keyframe request) ssrc={_ssrcs}")
            except Exception as _pli_exc:
                _LOGGER.debug("RTCP PLI attempt failed: %s", _pli_exc)

        # Not in a playback: the camera cannot make a keyframe out of a
        # recording. Asked for one, it drops everything up to the next that
        # is stored, some 3 s of the clip (A000088 V1.05.09 and V2.00.01).
        if not playback:
            spawn_bg(
                _keyframe_prompter(
                    _send_pli_once,
                    _first_video_frame,
                    interval=0.5,
                    max_tries=12,
                )
            )
        if on_frame is not None:

            def _on_frame_signal(_f, _on_frame=on_frame):
                # The first decoded frame stops the PLI prompter too (when
                # the keyframe watch could not be installed).
                _first_video_frame.set()
                return _on_frame(_f)

            t = asyncio.ensure_future(_webrtc_consume_video(track, _on_frame_signal))
            track_tasks.append(t)


def make_mqtt_message_handler(
    *,
    self,
    _spawn_bg,
    _status,
    _trace,
    _wake_keepalive_sent,
    answer_fut,
    camera_offer_fut,
    camera_ready_ev,
    camera_reconnect_ev,
    device_id,
    ice_cands_seen,
    ice_config_fut,
    ice_q,
    liveplay_echo_ev,
    liveplay_resp_fut,
    loop,
    peer_id,
    second_answer_fut,
    terminal_error_fut,
    user_id,
    webrtc_req_echo_fut,
):
    """Build the DTLS open's MQTT message handler for one open.

    The handler was a 282-line closure inside the open reading 21 of its
    names, every one bound once before the handler was defined and never
    rebound, so they arrive here by value. The body is the closure's,
    verbatim; the open registers the returned function on the MQTT stream
    exactly as before.
    """
    # True once this open has said that it ignored another peer's answer.
    foreign_peer_said = [False]

    def _for_another_peer(method, topic: str, msg, inner) -> bool:
        """Whether this is our camera answering somebody else's open.

        Another client on the same account (the phone app, a second Home
        Assistant), or an earlier open of ours. The answers arrive on the
        account's topic with our camera's devId, so the devId rules below
        would take them. Another camera's messages are left to those rules,
        which refuse them: with several opens at once they are routine and
        not worth a line.
        """
        if method not in ("webrtcResp", "iceCandidateReq", "livePlayResp"):
            return False
        if not _names_another_peer(inner.get("peerid"), peer_id):
            return False
        if device_id not in (inner.get("devId"), _signal_device_id(topic, msg)):
            return False
        if not foreign_peer_said[0]:
            foreign_peer_said[0] = True
            loop.call_soon_threadsafe(
                _status,
                f"{method} IGNORED - camera {device_id} answered another peer id:"
                " another client on this account, or an earlier open of ours"
                " (said once per open)",
            )
        return True

    def _trace_reply(method, topic: str, msg) -> None:
        # The origin is read here, on the MQTT thread; only the trace line
        # itself is handed to the loop.
        origin = _signal_origin(topic, msg, device_id)
        loop.call_soon_threadsafe(
            lambda: _trace(
                f"camera replied  method={method!r}"
                f"  endpoint={topic.rsplit('/', 1)[-1]}  {origin}"
            )
        )

    def _on_mqtt_message(topic: str, payload_str: str) -> None:
        # Never the body: the broker echoes our own webrtcReq (with its
        # psk) and getIceConfigResp carries the TURN credentials.
        _LOGGER.debug("webrtc rx  topic=%s  bytes=%d", topic, len(payload_str))
        try:
            msg = json.loads(payload_str)
        except Exception:
            loop.call_soon_threadsafe(
                lambda t=topic, p=payload_str: _status(
                    f"camera raw (non-JSON)  topic={t}  data={p[:200]!r}"
                )
            )
            return
        method = msg.get("method") or ""
        inner = msg.get("payload") or {}
        # Fire camera_ready_ev the moment the camera appears on MQTT.  See
        # _is_camera_present_signal for what counts as evidence and why the
        # server's wake-ACK is not enough for a battery camera.
        if _is_camera_present_signal(topic, msg, device_id):
            loop.call_soon_threadsafe(camera_ready_ev.set)
        # ...and separately, note when the CAMERA itself was heard from.
        # The gate above is happy with the cloud's ack; the stale-offer
        # detector is not, and this is the only place that distinction is
        # visible.
        if _is_camera_present_signal(topic, msg, device_id, accept_server_ack=False):
            self._camera_device_seen_ts = time.monotonic()
            # App parity, and the fix for a battery camera that wakes and
            # then sleeps again mid-handshake.  The official client's live
            # view fires keepAliveHandle() the moment the device becomes
            # usable, and gates the view on lowPowerActiveState "wakeup"
            # until then.  We send setKeepAliveTime once at open time -
            # which for a cold camera is BEFORE it is awake, so it is sent
            # into the void - and then renew on a fixed cadence measured
            # from the open rather than from the camera's own wake.
            #
            # Measured 2026-09-03: the camera woke at +10.9 s, stayed awake
            # long enough to emit motion events, and went back to sleep at
            # +39.8 s while the handshake was still running; the attempt
            # then died with no media.  Re-asserting here restarts the
            # camera's own window from the moment it is actually listening.
            #
            # One-shot per open (the renew loop covers the rest), battery
            # only - a mains camera has no window to restart - and fired
            # from the loop because this runs on the MQTT thread.
            if (
                getattr(self, "is_battery_camera", False)
                and not _wake_keepalive_sent[0]
            ):
                _wake_keepalive_sent[0] = True
                loop.call_soon_threadsafe(
                    lambda: _spawn_bg(self._async_set_keep_alive())
                )
        # After the evidence above: a camera that answers somebody else is awake.
        if _for_another_peer(method, topic, msg, inner):
            return
        # livePlayResp: explicit camera ack/nack for start-play command.
        # The camera echoes our peer_id (verified live); its payload has NO
        # devId, so the old devId-only match never fired and this future never
        # resolved (the wait always timed out).  Match on the echoed peer_id
        # (per-open, precise); keep devId as a fallback for any camera that
        # does send it.  dstAddr is the account-wide userId - too loose to use.
        if method == "livePlayResp" and (
            inner.get("peerid") == peer_id or inner.get("devId") == device_id
        ):
            # Record the code whether or not anyone is waiting on the future
            # (sdes_fast_liveplay skips that wait by default).  Hopped onto the
            # loop thread rather than assigned here - this runs on the MQTT
            # thread.
            loop.call_soon_threadsafe(self._note_live_play_resp, inner)
            _resolve_future_threadsafe(loop, liveplay_resp_fut, inner)
        # livePlayReq echo: broker/camera confirmed delivery of our livePlayReq.
        # Signal _open_sdes_stream to proceed with webrtcReq.
        if method == "livePlayReq" and inner.get("devId") == device_id:
            loop.call_soon_threadsafe(liveplay_echo_ev.set)
        if method == "webrtcResp":
            # GAP D: a terminal ack (-50002 max-streams / -50015 SD-cap) means the
            # camera refused - retrying is futile (mirrors the official app, which
            # shows an error and does NOT retry). Signal it so the connect raises
            # AidotCameraBusy instead of timing out into a generic retry.
            _term = _terminal_webrtc_ack(msg)
            if _term is not None:
                # Isolate per camera/stream BEFORE accepting the refusal.  We
                # subscribe to the account-wide topic (iot/v1/c/{user_id}/#),
                # so without this a -50002 for a DIFFERENT camera aborts this
                # camera's healthy open with AidotCameraBusy.  That matters
                # now that the SDES path polls terminal_error_fut across the
                # whole first-media wait rather than reading it once.
                # Same accept rule the answer branch below uses: an exact
                # peerid match, or BOTH devId and dstAddr (dstAddr alone is
                # the shared account id and matches every camera).
                _t_pid = inner.get("peerid")
                if not (
                    _t_pid == peer_id
                    or (
                        inner.get("devId") == device_id
                        and inner.get("dstAddr") == user_id
                    )
                ):
                    loop.call_soon_threadsafe(
                        lambda rp=_t_pid, c=_term[0]: _status(
                            f"terminal ack {c} IGNORED - belongs to another"
                            f" camera/stream: peerid {rp!r}"
                        )
                    )
                    return
                _resolve_future_threadsafe(loop, terminal_error_fut, _term)
                return
            resp_pid = inner.get("peerid")
            answer = inner.get("offer") or inner.get("answer") or {}
            if not answer.get("sdp"):
                return  # empty / incomplete response - ignore
            if resp_pid == peer_id:
                pass  # exact peerid match - accept (fast path)
            elif inner.get("devId") == device_id and inner.get("dstAddr") == user_id:
                # No peerid, or one in a form _names_another_peer cannot read
                # (a readable one that is not ours left above).  Accept only if
                # BOTH devId and dstAddr match - dstAddr alone matches every
                # message to our account.
                loop.call_soon_threadsafe(
                    lambda rp=resp_pid: _status(
                        f"webrtcResp accepted (by devId) -"
                        f" got {rp!r}"
                        f" expected ...{peer_id[-12:]}"
                    )
                )
            else:
                loop.call_soon_threadsafe(
                    lambda rp=resp_pid: _trace(
                        f"webrtcResp IGNORED - peerid/devId/dstAddr mismatch:"
                        f" got {rp!r}"
                    )
                )
                return
            _from_cam = _answer_is_from_the_camera(
                src_addr=(inner.get("srcAddr") or msg.get("srcAddr") or ""),
                user_id=user_id,
            )
            if (
                self._camera_answer_ice_ready_ts is None
                and _from_cam
                and _answer_sdp_can_nominate(answer.get("sdp", ""))
            ):
                self._camera_answer_ice_ready_ts = time.monotonic()
            _deliver_webrtc_answer(
                loop,
                answer_fut,
                second_answer_fut,
                answer,
                from_camera=_from_cam,
            )
        elif method == "iceCandidateReq":
            resp_pid = inner.get("peerid")
            # Isolate per camera/stream.  NOTE: dstAddr is the shared account
            # user_id (identical for every camera), so it must NOT gate
            # isolation - including it made the filter never reject, letting a
            # FOREIGN camera's ICE candidates leak into this connection (the
            # cross-contamination / wrong-feed bug).  peer_id is per-stream and
            # devId is per-camera; either is a valid isolation key.
            if resp_pid != peer_id and inner.get("devId") != device_id:
                return  # candidate for a different camera/session
            cand = inner.get("candidate") or {}
            if cand.get("candidate"):
                ice_cands_seen.append(cand)
                loop.call_soon_threadsafe(ice_q.put_nowait, cand)
        elif method == "webrtcReq":
            # Camera acting as WebRTC offerer (role reversal observed on
            # LK.IPC.A001064).  Set camera_offer_fut so the DTLS path can
            # respond with a proper webrtcResp answer.
            resp_pid = inner.get("peerid")
            cam_offer = inner.get("offer") or {}
            src_addr = inner.get("srcAddr") or msg.get("srcAddr") or ""
            own_prefix = f"0.{user_id}"
            is_echo = src_addr.startswith(own_prefix) or src_addr == own_prefix
            if is_echo:
                # Broker echoes our own webrtcReq back with our srcAddr.
                # Signal the SDES path so it can send webrtcResp to the camera.
                if not webrtc_req_echo_fut.done():
                    loop.call_soon_threadsafe(webrtc_req_echo_fut.set_result, cam_offer)
            elif (
                cam_offer.get("sdp")
                # Same isolation as iceCandidateReq: accept the offer only
                # if it's for THIS camera/stream.  dstAddr is the shared
                # account id, so it must not be an accept key (it would
                # accept every camera's offer).
                and (resp_pid == peer_id or inner.get("devId") == device_id)
            ):
                if not camera_offer_fut.done():
                    loop.call_soon_threadsafe(camera_offer_fut.set_result, cam_offer)
            # Extract IceServerList from the camera's webrtcReq and seed
            # ice_config_fut so RTCPeerConnection can use TURN servers.
            # Only process when not an echo - we sent those servers ourselves.
            if not is_echo:
                _req_ice_list = inner.get("IceServerList") or []
                if _req_ice_list and not ice_config_fut.done():
                    loop.call_soon_threadsafe(
                        ice_config_fut.set_result,
                        {"IceServerList": _req_ice_list},
                    )
            _trace_reply(method, topic, msg)
        elif method in ("setDevAttrNotif", "getDevAttrResp"):
            # Attribute notifications: nothing to do here. (They used to
            # feed a camera-IP pipeline that no longer has a consumer.)
            pass
        elif method == "getIceConfigResp":
            # Capture TURN server credentials so aiortc can use them.
            # getIceConfigResp arrives before RTCPeerConnection is created,
            # so we store it in ice_config_fut and consumed later when
            # building the RTCPeerConnection configuration.
            #
            # Accept any non-empty response regardless of key names -
            # the actual structure is normalised in the extraction code
            # below.  Previously this block silently dropped responses
            # whose payload didn't have top-level "app"/"dev" keys,
            # which prevented TURN credentials from reaching aiortc.
            _ice_inner = inner if isinstance(inner, dict) else {}
            if not _ice_inner and isinstance(msg.get("data"), dict):
                _ice_inner = msg["data"]
            # Accept anything that looks like ICE config data.
            _has_known_keys = (
                "app" in _ice_inner
                or "dev" in _ice_inner
                or "iceServers" in _ice_inner
                or "turnServers" in _ice_inner
            )
            if not _has_known_keys and _ice_inner:
                # Log the actual structure so we can learn the format.
                _LOGGER.warning(
                    "getIceConfigResp: unexpected structure (no app/dev/iceServers)"
                    " - storing raw for extraction attempt.  keys=%s",
                    list(_ice_inner.keys())[:20],
                )
            if _ice_inner and not ice_config_fut.done():
                loop.call_soon_threadsafe(ice_config_fut.set_result, _ice_inner)
                # getIceConfigResp arriving means the broker session is
                # active and TURN credentials are available.  Wake the
                # camera_ready_ev so we don't burn the full 12-second
                # timeout when the server responds promptly.
                loop.call_soon_threadsafe(camera_ready_ev.set)
            elif not _ice_inner and not ice_config_fut.done():
                # No usable payload - store the whole message as fallback.
                _LOGGER.warning(
                    "getIceConfigResp: empty inner payload; storing full msg."
                    " msg_keys=%s",
                    list(msg.keys()),
                )
                if msg and not ice_config_fut.done():
                    loop.call_soon_threadsafe(ice_config_fut.set_result, msg)
        elif method == "connect":
            # Camera re-connected (quickConn cycle after WebRTC signaling).
            # Signal the ICE wait loop so it can re-send webrtcResp + ICE
            # candidates - the camera may have reset its WebRTC session state
            # and needs fresh signaling to continue ICE connectivity checks.
            if inner.get("devId") == device_id:
                loop.call_soon_threadsafe(camera_reconnect_ev.set)
            _trace_reply(method, topic, msg)
        else:
            _trace_reply(method, topic, msg)

    return _on_mqtt_message


def dtls_on_dc_open(
    dc_label,
    kvs_dc,
    spawn_bg,
    status,
    talk_pcm_provider,
    track_tasks,
    send_avio_living,
    send_avio_audiostart,
    send_avio_speaker,
    send_avio_heartbeat,
) -> None:
    async def _dcep_open_then_living() -> None:
        # The official KVS Android client uses DCEP
        # (createDataChannel with default Init), so the camera
        # registers stream 0 only after receiving DATA_CHANNEL_OPEN
        # (PPID=50, RFC 8832 section 5.1).  Our pre-negotiated DC skips
        # DCEP, so AVIO LIVING (PPID=51) arrives on an unregistered
        # stream and is silently discarded at the application layer
        # (SCTP SACK confirms transport delivery, but no response).
        # Send DATA_CHANNEL_OPEN first so the camera registers
        # stream 0, then send AVIO LIVING.
        try:
            _label_bytes = dc_label.encode("utf-8")
            _dc_open_msg = (
                struct.pack(
                    "!BBHLHH",
                    0x03,
                    0x00,  # OPEN, DATA_CHANNEL_RELIABLE
                    0,
                    0,  # priority, reliability_param
                    len(_label_bytes),
                    0,  # label_len, proto_len
                )
                + _label_bytes
            )
            await kvs_dc.transport._send(0, 50, _dc_open_msg)
            status(
                f"DC[{dc_label}] sent DATA_CHANNEL_OPEN (PPID=50) {len(_dc_open_msg)}B"
            )
            # LIVING may follow at once: stream 0 is reliable and ordered, so
            # it cannot overtake the OPEN. A pause of 0.3 s here only delayed
            # every picture by that (2026-12-28: 40 opens with it and 40
            # without on two A000088, V1.05.09 and V2.00.01; all had one).
        except Exception as _dc_open_exc:
            status(f"DC[{dc_label}] DATA_CHANNEL_OPEN failed: {_dc_open_exc}")
        send_avio_living(kvs_dc, dc_label + " (PreCon)")
        send_avio_audiostart(kvs_dc)
        # Talk mode: open the camera speaker so it plays our audio.
        if talk_pcm_provider is not None:
            send_avio_speaker(kvs_dc, True)

        # Periodic keepalive loop:
        # - HEARTBEAT (5156) every 10 s: prevents camera's ~22 s
        #   DTLS watchdog (the app's 10 s Timer, KVSWebRTCChannel$9.smali:456-459).
        # - AUDIOSTART (768) every 10 s: does nothing on an A000088, see
        #   send_avio_audiostart. Harmless, and left as it is.
        async def _heartbeat_loop() -> None:
            try:
                while True:
                    await asyncio.sleep(10.0)
                    send_avio_heartbeat(kvs_dc)
                    send_avio_audiostart(kvs_dc)
            except asyncio.CancelledError:
                pass

        _hb_task = asyncio.ensure_future(_heartbeat_loop())
        track_tasks.append(_hb_task)

    spawn_bg(_dcep_open_then_living())


def _verified_dtls_fingerprint(cam_cert, pinned_fp: str, cert_fp_fn) -> Optional[str]:
    """Return the peer cert's sha-256 fingerprint, enforcing the pin if set.

    Fails CLOSED under pinning: if a pin is configured, a missing peer cert or a
    fingerprint that does not match the pin raises ``ValueError`` (which the
    caller propagates to fail the DTLS handshake). Any error computing the
    fingerprint is the caller's responsibility to treat as a failure when pinned.

    Returns the fingerprint string, or ``None`` when no cert is present and no
    pin is configured (accept-any default - the caller may skip verification).
    """
    if cam_cert is None:
        if pinned_fp:
            raise ValueError(
                "DTLS peer presented no certificate; cannot verify against pin"
            )
        return None
    real_fp = cert_fp_fn(cam_cert, "sha-256")
    if pinned_fp and not _dtls_pin_matches(real_fp, pinned_fp):
        raise ValueError(
            f"DTLS fingerprint mismatch: camera presented {real_fp}, pinned {pinned_fp}"
        )
    return real_fp


#: Added to "no answer" on a DTLS open. rtc_offer_handle of the A000088
#: (V1.05.09 0x70260b8a, V2.00.01 the same) returns without an answer or an
#: error in these cases, so the silence has a reason that can be looked at. The
#: clock: an offer stamped earlier than the one of our session still running.
_SILENT_REFUSALS = (
    " (a camera that is switched off, that is set to H.265 only, or that has"
    " seen a later time from this host does not answer at all)"
)


async def _keyframe_prompter(
    send_pli, first_frame, interval: float = 0.7, max_tries: int = 8
) -> int:
    """Send an RTCP PLI (keyframe request) immediately and then every `interval`
    seconds until `first_frame` is set or `max_tries` PLIs have been sent.
    Handles a lost first PLI instead of waiting for the next natural IDR.
    `send_pli` may be sync or a coroutine function. Returns PLIs sent."""
    sent = 0
    for _ in range(max_tries):
        try:
            res = send_pli()
            if asyncio.iscoroutine(res):
                await res
        except Exception:
            pass
        sent += 1
        if first_frame.is_set():
            return sent
        try:
            await asyncio.wait_for(first_frame.wait(), timeout=interval)
            return sent
        except TimeoutError:
            continue
    return sent


def _narrow_pc_ice(ice_servers, *, host_only: bool) -> list:
    """Return the LOCAL RTCPeerConnection's ICE server list for fast_connect.

    When `host_only` is set the local pc gathers host candidates only, so
    setLocalDescription returns immediately instead of blocking aioice's ~5s
    srflx gather timeout on networks where the outbound STUN query is
    unanswered.  A live A/B (2026-06-26) confirmed the ~5s is a *fixed timeout*,
    not server count or a slow server: deduping or using a single fast STUN both
    still took ~5020ms, while host-only took ~16ms.

    This narrows ONLY the local pc.  `ice_servers` is the source of the
    camera-facing webrtcReq IceServerList, which must keep its STUN entries
    (emptying it starves the camera's own ICE agent), so this function never
    mutates the input and the caller keeps the two lists separate.

    Returns [] for host-only, else a shallow copy of `ice_servers`.
    """
    if host_only:
        return []
    return list(ice_servers)


async def _wait_or_event(ev: "asyncio.Event", timeout: float) -> bool:
    """Sleep up to `timeout` seconds, returning as soon as `ev` is set.

    An interruptible poll cadence: same spacing as a bare ``asyncio.sleep`` when
    `ev` is unset, but wakes immediately once it fires (e.g. the connect loop
    waking the instant connectionState reaches "connected" instead of waiting out
    the remainder of a fixed 0.1s tick).  Returns True if the event fired within
    the window, else False after the full timeout."""
    try:
        await asyncio.wait_for(ev.wait(), timeout=timeout)
        return True
    except TimeoutError:
        return False


def _is_camera_present_signal(topic, msg, device_id, *, accept_server_ack=True):
    """Whether this inbound MQTT message releases the pre-offer wake wait.

    Two of these clauses recognise the camera's own device-channel traffic and
    were missing.  The client subscribes to iot/v1/cb/{device_id}/# but only
    ever checked iot/v1/c/{device_id}/ ("c", no "b"), so no device-channel
    topic matched; and wakeupStatus - the camera announcing it is awake -
    carries no devId at top level or in payload, identifying itself only via
    srcAddr ("2.{device_id}"), which nothing read.  Both additions are strictly
    additive: they can only recognise more real camera traffic.

    lowPowerActiveStateResp stays sufficient on its own for THE GATE, and that
    is deliberate.  It is a cloud ack rather than the camera - published by the
    server (clientId "server-...") on the user channel with no devId - and on a
    warm camera it lands in 0.0-0.3 s, which is a fair proxy for "reachable".
    Holding a battery camera back for device evidence instead was built and
    measured on hardware 2026-09-03 and made the case it targets worse - a 30 s
    gate turned a 75 s failure into a 117 s one - so the gate is left alone.
    Widening it is not the answer either: a cold battery camera normally
    announces itself within about 5 s and serves media by 5-10 s, which is why
    the vendor app pulls these cameras up almost instantly, and the opens that
    stall do not stall for want of waiting.  See
    AIDOT-FINDINGS-battery-first-open-2026-09-03.md.

    ``accept_server_ack=False`` therefore exists for OBSERVATION, not gating:
    the stale-offer detector in sdes_open needs to know when the camera itself
    turned up, and must not be fooled by the cloud answering on its behalf.
    """
    inner = msg.get("payload") or {}
    return bool(
        topic.startswith(f"iot/v1/cb/{device_id}/")
        or topic.startswith(f"iot/v1/c/{device_id}/")
        or topic.startswith(f"lds/v1/cb/{device_id}/")
        or inner.get("devId") == device_id
        or msg.get("devId") == device_id
        or str(msg.get("srcAddr") or "").endswith(device_id)
        or (
            accept_server_ack and (msg.get("method") or "") == "lowPowerActiveStateResp"
        )
    )


def _signal_device_id(topic, msg):
    """Which camera a signalling message is from, or None if it is not a camera.

    The MQTT connection carries the whole account and every concurrent open's
    dispatcher sees every message, so a log line without this cannot be
    attributed to a camera at all.

    ``srcAddr`` carries the account's prefix convention - ``2.`` device,
    ``0.`` app, ``9.`` server - so it names the sender exactly and keeps a
    server message from being mislabelled as a camera.  ``devId`` is the
    fallback for the device-channel messages that omit srcAddr.  The topic is
    deliberately NOT parsed: ``iot/v1/c/<id>/...`` carries a user id in that
    position as often as a device id, and both are 32 hex characters.

    Total: this runs on the MQTT thread for every inbound message, so it
    swallows anything malformed rather than killing signalling.
    """
    try:
        src = msg.get("srcAddr")
        if isinstance(src, str) and src.startswith("2.") and len(src) > 2:
            return src[2:]
        inner = msg.get("payload")
        if isinstance(inner, dict) and inner.get("devId"):
            return str(inner["devId"])
        if msg.get("devId"):
            return str(msg["devId"])
    except Exception:
        pass
    return None


def _signal_origin(topic, msg, device_id) -> str:
    """A short "who sent this" tag for a signalling log line.

    Three outcomes, and the difference between them is the whole point: this
    camera, a different camera on the same account, or nothing that can be
    named as a camera at all (the cloud's acks and our own echoes, which carry
    a user id rather than a device id).  Calling that last case "not this
    camera" would be technically true and actively misleading - it reads as a
    camera that exists somewhere.
    """
    d = _signal_device_id(topic, msg)
    if d is None:
        return "dev=-"
    if d == device_id:
        return f"dev={d[:12]}"
    return f"dev={d[:12]} (not this camera)"


class _SignalQueue:
    """The open's outgoing signalling queue: any thread hands off, the loop drains.

    Producers call ``put_nowait`` from the loop, from an executor thread or
    from a session's ``stop()``; each item crosses to the loop through
    ``call_soon_threadsafe``, in order, into an ``asyncio.Queue``. The drain
    awaits that queue on the loop, so it needs no worker thread and is
    cancellable like any other await. It used to park an executor thread on
    ``queue.Queue.get``, polling once a second because an unbounded blocking
    get could never be cancelled (an A001064 open that ignored a 130 s hard
    cap, 2026-08-14).
    """

    def __init__(self, loop: "asyncio.AbstractEventLoop") -> None:
        self._loop = loop
        self._q: "asyncio.Queue[Any]" = asyncio.Queue()

    def put_nowait(self, item: Any) -> None:
        try:
            self._loop.call_soon_threadsafe(self._q.put_nowait, item)
        except RuntimeError:
            pass  # the loop is closed, and with it the drain: nothing to wake

    async def get(self) -> Any:
        return await self._q.get()


async def _drain_outgoing_queue(outgoing_q: _SignalQueue, publish) -> None:
    """Publish queued signalling messages until the stop sentinel (``None``)."""
    while True:
        out = await outgoing_q.get()
        if out is None:  # stop sentinel from WebRTCSession.stop()
            return
        await publish(out[0], out[1])


class _PhaseReturn:
    """A phase or region returning on its caller's behalf: the open, or the
    loop, returns ``value``. The one definition; camera/client.py imports it."""

    __slots__ = ("value",)

    def __init__(self, value):
        self.value = value


@dataclasses.dataclass(slots=True, eq=False, repr=False)
class _DtlsOpenState:
    """What the phases of one call of ``_async_open_webrtc_stream_impl`` share.

    One field per name that crosses a phase boundary; each phase reads and
    writes them on ``ps`` instead of through the caller's ``locals()``.
    The orchestrator's arguments are the constructor arguments. Every
    other field starts unset: reading one before something writes it
    raises ``AttributeError``, as reading the unbound local did. The
    comment on a field names what writes it. Generated by
    ``scripts/codemods/explicit_phase_state.py``; see docs/CODEMODS.md.
    """

    on_frame: "Optional[Callable[[AvVideoFrame], None]]"
    stream_id: "int"
    timeout: "float"
    output_path: "Optional[str]"
    max_seconds: "Optional[float]"
    status_callback: "Optional[Callable[[str], None]]"
    force_sdes: "Optional[bool]"
    _skip_ice_config: "bool"
    _ice_config: "Optional[dict[Any, Any]]"
    _sdes_answer_timeout: "Optional[float]"
    rtsp_push_url: "Optional[str]"
    talk_pcm_provider: "Optional[Callable[[], Optional[bytes]]]"
    talk: "bool"
    reuse_peer_id: "Optional[str]"
    _ice_wait_timeout_s: "Optional[float]"
    _abort_holder: "Optional[list[Any]]"
    #: An SD playback request (``sd_playback.SdPlaybackStart``); None for live.
    _sd_playback: "Any" = None
    #: SD playback over DTLS: the PLAY_START reply waiter, and the H265 tap's
    #: state ({"pt", "units", "recorder", "dropped"}). None for live.
    _sd_start_waiter: "Any" = dataclasses.field(init=False, default=None)
    _sd_end_waiter: "Any" = dataclasses.field(init=False, default=None)
    _sd_h265: "Any" = dataclasses.field(init=False, default=None)
    use_sdes: "Any" = dataclasses.field(init=False)  # head
    _fast_connect: "Any" = dataclasses.field(init=False)  # head
    RTCPeerConnection: "Any" = dataclasses.field(init=False)  # head
    RTCSessionDescription: "Any" = dataclasses.field(init=False)  # head
    candidate_from_sdp: "Any" = dataclasses.field(init=False)  # head
    user_id: "Any" = dataclasses.field(init=False)  # credentials_and_mqtt_setup
    mqtt_cid: "Any" = dataclasses.field(init=False)  # credentials_and_mqtt_setup
    mqtt_url: "Any" = dataclasses.field(init=False)  # credentials_and_mqtt_setup
    _fetch_http_ice: "Any" = dataclasses.field(init=False)  # credentials_and_mqtt_setup
    # credentials_and_mqtt_setup
    _http_ice_config: "Any" = dataclasses.field(init=False)
    # credentials_and_mqtt_setup
    _numeric_uid_raw: "Any" = dataclasses.field(init=False)
    numeric_user_id: "Any" = dataclasses.field(init=False)  # credentials_and_mqtt_setup
    _cam_local_ip: "Any" = dataclasses.field(init=False)  # credentials_and_mqtt_setup
    # credentials_and_mqtt_setup
    device_id: "Any" = dataclasses.field(init=False)  # credentials_and_mqtt_setup
    peer_id: "Any" = dataclasses.field(init=False)  # credentials_and_mqtt_setup
    loop: "Any" = dataclasses.field(init=False)  # credentials_and_mqtt_setup
    sub_topics: "Any" = dataclasses.field(init=False)  # credentials_and_mqtt_setup
    # credentials_and_mqtt_setup
    webrtc_req_topic: "Any" = dataclasses.field(init=False)
    ice_cand_topic: "Any" = dataclasses.field(init=False)  # credentials_and_mqtt_setup
    live_play_topic: "Any" = dataclasses.field(init=False)  # credentials_and_mqtt_setup
    outgoing_q: "Any" = dataclasses.field(init=False)  # mqtt_asyncio_bridge
    # mqtt_asyncio_bridge
    answer_fut: "asyncio.Future[Any]" = dataclasses.field(init=False)
    # mqtt_asyncio_bridge
    second_answer_fut: "asyncio.Future[Any]" = dataclasses.field(init=False)
    # mqtt_asyncio_bridge
    terminal_error_fut: "asyncio.Future[Any]" = dataclasses.field(init=False)
    # mqtt_asyncio_bridge
    camera_offer_fut: "asyncio.Future[Any]" = dataclasses.field(init=False)
    # mqtt_asyncio_bridge
    webrtc_req_echo_fut: "asyncio.Future[Any]" = dataclasses.field(init=False)
    # mqtt_asyncio_bridge
    ice_config_fut: "asyncio.Future[Any]" = dataclasses.field(init=False)
    ice_q: "asyncio.Queue[Any]" = dataclasses.field(init=False)  # mqtt_asyncio_bridge
    ice_cands_seen: "list[Any]" = dataclasses.field(init=False)  # mqtt_asyncio_bridge
    # mqtt_asyncio_bridge
    camera_ready_ev: "asyncio.Event" = dataclasses.field(init=False)
    # mqtt_asyncio_bridge
    liveplay_echo_ev: "asyncio.Event" = dataclasses.field(init=False)
    # mqtt_asyncio_bridge
    liveplay_resp_fut: "asyncio.Future[Any]" = dataclasses.field(init=False)
    _wake_keepalive_sent: "Any" = dataclasses.field(init=False)  # mqtt_asyncio_bridge
    # mqtt_asyncio_bridge
    camera_reconnect_ev: "asyncio.Event" = dataclasses.field(init=False)
    _status: "Any" = dataclasses.field(init=False)  # mqtt_asyncio_bridge
    _trace: "Any" = dataclasses.field(init=False)  # mqtt_asyncio_bridge
    mqtt_fut: "Any" = dataclasses.field(init=False)  # ice_config_and_user_info
    _live_power_type: "Any" = dataclasses.field(init=False)  # wake_and_liveplay
    _live_p2p_cache: "Any" = dataclasses.field(init=False)  # wake_and_liveplay
    _ice_servers: "Any" = dataclasses.field(init=False)  # peer_connection_setup
    _pc_ice_servers: "Any" = dataclasses.field(init=False)  # peer_connection_setup
    pc: "Any" = dataclasses.field(init=False)  # peer_connection_setup
    _audio_sender: "Any" = dataclasses.field(init=False)  # peer_connection_setup
    _talk_holder: "Any" = dataclasses.field(init=False)  # peer_connection_setup
    _talk_track: "Any" = dataclasses.field(init=False)  # peer_connection_setup
    _avio_responses: "Any" = dataclasses.field(init=False)  # peer_connection_setup
    track_tasks: "list[Any]" = dataclasses.field(init=False)  # peer_connection_setup
    _kvs_dc: "Any" = dataclasses.field(init=False)  # peer_connection_setup
    recorder: "Any" = dataclasses.field(init=False)  # peer_connection_setup
    _abort_open: "Any" = dataclasses.field(init=False)  # peer_connection_setup
    _rr_webrtc_resp_topic: "str" = dataclasses.field(init=False)  # offer_and_answer
    _rr_webrtc_resp_payload: "str" = dataclasses.field(init=False)  # offer_and_answer
    _rr_ice_payloads: "list[Any]" = dataclasses.field(init=False)  # offer_and_answer
    _answer_inserted: "Any" = dataclasses.field(init=False)  # offer_and_answer


def _install_dtls_version_patch() -> None:
    """Scope aiortc's DTLS to what the cameras speak: 1.0 to 1.2, keys on P-256.

    Applied once per process, to certificates tagged ``_aidot_dtls10`` (an
    aidot camera session's); every other aiortc peer connection in the
    process keeps aiortc's own settings.
    """
    # Allow DTLS 1.0 client hellos.  An A001513, and likely other
    # KVS-derived camera firmware sends DTLS 1.0 ClientHello (0xfeff).
    # OpenSSL 3.x disables DTLS 1.0 by default, so aiortc's SSL context
    # aborts the handshake immediately ("Unexpected EOF") without
    # responding.  Monkey-patch RTCCertificate._create_ssl_context to
    # set the min protocol version to DTLS 1.0.  Safe: A000088 cameras
    # that negotiate DTLS 1.2 still get DTLS 1.2; this only widens
    # the floor.
    try:
        from cryptography.hazmat.primitives.asymmetric.ec import SECP256R1 as _P256

        from aidot_cameras._vendor.aiortc.rtcdtlstransport import (
            RTCCertificate as _AidotRTCCert,
        )

        if not getattr(_AidotRTCCert, "_aidot_dtls10_patched", False):
            _orig_create_ctx = _AidotRTCCert._create_ssl_context
            _DTLS1_VERSION = 0xFEFF  # not exposed in pyOpenSSL; raw OpenSSL constant
            _DTLS1_2_VERSION = 0xFEFD  # likewise

            def _aidot_create_ssl_context(self, srtp_profiles):
                try:
                    _ctx = _orig_create_ctx(self, srtp_profiles)
                except TypeError:
                    # Older pyOpenSSL (<24) requires OpenSSL.crypto.X509
                    # / PKey for use_certificate / use_privatekey, but
                    # aiortc 1.14 passes cryptography objects directly,
                    # raising "cert must be an X509 instance".  This hit
                    # on a Pi deployment and crashed every DTLS attempt
                    # in RTCPeerConnection.__connect().  Convert the
                    # cert/key to legacy pyOpenSSL types in place
                    # (idempotent via isinstance) and retry the original
                    # builder so its cipher list, SRTP profiles and
                    # verify settings are preserved.  Keeps DTLS working
                    # across pyOpenSSL versions (HA addons may ship old).
                    from OpenSSL import crypto as _ossl_crypto

                    if not isinstance(self._cert, _ossl_crypto.X509):
                        self._cert = _ossl_crypto.X509.from_cryptography(self._cert)
                    if not isinstance(self._key, _ossl_crypto.PKey):
                        self._key = _ossl_crypto.PKey.from_cryptography_key(self._key)
                    _ctx = _orig_create_ctx(self, srtp_profiles)
                # Self-scoped: only lower the DTLS floor for certificates
                # WE tagged for an aidot camera session (tagged right
                # after RTCPeerConnection creation below). Other aiortc
                # peer connections in the same process (e.g. another Home
                # Assistant integration) use untagged certs and keep the
                # modern DTLS 1.2 floor - the class-level patch is now a
                # no-op for them.
                if getattr(self, "_aidot_dtls10", False):
                    try:
                        _ctx.set_min_proto_version(_DTLS1_VERSION)
                    except Exception as _e:
                        _LOGGER.warning("DTLS 1.0 enable failed: %s", _e)
                    # And cap it at DTLS 1.2. OpenSSL 4.1 (in cryptography
                    # 51's wheels) offers DTLS 1.3 by default, with a
                    # post-quantum key share that makes our ClientHello about
                    # 1650 bytes. aiortc sends each datagram with
                    # bio_read(1500), so that hello went out cut short and no
                    # peer could answer it: when we are the DTLS client (role
                    # reversal) the session never connected. Capped at 1.2
                    # the hello has no key share and is under 200 bytes. The
                    # cameras speak 1.0 and 1.2 only, so they see the same
                    # hello as before.
                    try:
                        _ctx.set_max_proto_version(_DTLS1_2_VERSION)
                    except Exception as _e:
                        _LOGGER.warning("DTLS 1.2 cap failed: %s", _e)
                    # Exchange keys on P-256. Left alone OpenSSL follows the
                    # camera's order, and an A000088 lists P-521 first: 0.77 s
                    # for the handshake, most of it the camera's arithmetic,
                    # against 0.48 s on P-256 (both firmwares, 2026-12-28).
                    # It shuts no camera out: our certificate is a P-256 one,
                    # as is each camera's, and OpenSSL refuses a certificate
                    # on a curve that is not in this list.
                    try:
                        _ctx.set_tmp_ecdh(_P256())
                    except Exception as _e:
                        _LOGGER.debug("DTLS curve left to OpenSSL: %s", _e)
                return _ctx

            _AidotRTCCert._create_ssl_context = _aidot_create_ssl_context
            _AidotRTCCert._aidot_dtls10_patched = True
            _LOGGER.debug("aiortc DTLS min version lowered to 1.0")
    except Exception as _patch_exc:
        _LOGGER.warning("DTLS 1.0 patch could not be applied: %s", _patch_exc)


async def _dtls_open_head(self, ps: _DtlsOpenState) -> None:
    """Phase of the DTLS open: head.

    Split out of ``_async_open_webrtc_stream_impl``; reads and writes the open's
    state through ``ps`` (a ``_DtlsOpenState``).
    """
    """Open a liveType=2 WebRTC stream via MQTT signaling.

    Performs the full WebRTC handshake over MQTT, then delivers decoded
    video frames to ``on_frame`` (and/or records to ``output_path``).

    Supports both DTLS-SRTP cameras (aiortc path, peerid suffix ``_2``)
    and SDES-SRTP cameras (ffmpeg path, peerid suffix ``_1``).  The
    transport is auto-detected from ``self.is_sdes_camera`` unless
    overridden by ``force_sdes``.

    Protocol (confirmed from live MQTT capture, 2025-03 / 2026-03):
      1. Subscribe ``iot/v1/c/{userId}/#`` on the authorised MQTT clientId
      2. Publish to ``iot/v1/s/{userId}/IPC/getIceConfigReq`` (server-side wake)
         -> wait up to 12 s for the camera to signal awake (``camera_ready_ev``)
      3. Publish to ``iot/v1/s/{userId}/IPC/livePlayReq`` (camera-side arm)
      4. Create peer connection (aiortc or SDES SDP), add recvonly tracks
      5. Generate SDP offer -> publish to ``iot/v1/s/{userId}/IPC/webrtcReq``
      6. Receive ``IPC/webrtcResp`` on ``iot/v1/c/{userId}/#`` -> set remote description
      7. Exchange ICE candidates on ``iot/v1/s/{userId}/IPC/iceCandidateReq``
      8. Receive media tracks -> call ``on_frame`` for each av.VideoFrame

    Topic routing: ALL IPC publish messages (getIceConfigReq, livePlayReq,
    webrtcReq, iceCandidateReq) go to ``iot/v1/s/{userId}/IPC/...``.
    The broker routes to the specific camera using the ``devId`` field in
    the JSON payload, NOT based on the MQTT topic path.  Confirmed from
    iOS app telemetry (2025-03-23): explicit publish logs show userId in
    the topic for iceCandidateReq and livePlayReq.

    Parameters
    ----------
    on_frame : callable or None
        Called with each ``av.VideoFrame`` from the camera (DTLS path only).
        This is PyAV's frame, not ``aidot_cameras.camera.models.VideoFrame``:
        use ``pts`` / ``time_base`` / ``to_ndarray()``. Reading ``timestamp``
        or ``data`` on it yields nothing and looks like a dead stream.
        SDES cameras decode out of process, so ``on_frame`` never fires there -
        use ``output_path`` or ``rtsp_push_url``.
    stream_id : int
        Stream index: 0 = main stream, 1 = sub-stream.
    timeout : float
        Seconds to wait for the camera's webrtcResp, and - unless
        ``_ice_wait_timeout_s`` is given - for the ICE connection too.
        These are two SEQUENTIAL waits, so the worst case is both.
    _ice_wait_timeout_s : float, optional
        Separate budget for the ICE wait, clamped to ``timeout``. ``None``
        (default) makes ICE inherit ``timeout``, the historical behaviour.
    output_path : str or None
        Record the stream to this file (e.g. ``/tmp/live.ts``).  SDES
        cameras record with ffmpeg ``-c copy``; an ``.mp4``/``.m4v``/``.mov``
        is recorded into ``<output_path>.ts`` and copied into the requested
        container when the session stops, as on DTLS.  DTLS cameras recording to
        MPEG-TS (``.ts``/``.m2ts``/``.mts``) copy the camera's H.264 as-is,
        with its audio as 48 kHz AAC - the same mux Home Assistant's DTLS
        path uses.  ``.mp4``/``.m4v``/``.mov`` record the same way into
        ``<output_path>.ts`` and are copied into the requested container
        when the session stops (still no re-encode; the MPEG-TS is kept if
        that fails).  Other containers go through aiortc's MediaRecorder,
        which re-encodes and, sharing the track queues, keeps only about
        half the frames when ``on_frame`` is also set - prefer ``.mp4`` or
        ``.ts``.  ``.ts`` is streamable via vlc/ffplay while recording.
    max_seconds : float or None
        Stop recording after this many seconds (SDES path: passed as
        ``-t`` to ffmpeg so it exits cleanly; an MP4/QuickTime target is
        still written by ``session.stop()``).  For DTLS, the caller is
        responsible for calling ``session.stop()`` after the desired
        duration; max_seconds is ignored on the DTLS path.
    force_sdes : bool or None
        Override transport auto-detection.  ``True`` -> SDES path,
        ``False`` -> DTLS path, ``None`` -> auto (uses ``is_sdes_camera``).

    Returns
    -------
    WebRTCSession or SdesSession
        Call ``await session.stop()`` to close the stream.

    Raises
    ------
    ImportError
        If ``aiortc`` is not installed (DTLS path only).
        (``pip install python-aidot[webrtc]``).
    AidotStreamOpenError
        If the MQTT connection fails, the camera refuses or does not answer,
        or ICE does not complete within ``timeout`` seconds. Each subclass
        (``AidotMqttUnavailable``, ``AidotLivePlayRefused``,
        ``AidotNoWebrtcAnswer``, ``AidotNegotiationFailed``,
        ``AidotFfmpegMissing``) is also a ``RuntimeError``.
    """
    # Cold-start instrumentation: stamp t0 so phase markers below (and in the
    # bridge/serve threads) log elapsed-ms.  Grep ``cold-start[``.
    self._cold_open_t0 = time.monotonic()

    ps.use_sdes = ps.force_sdes if ps.force_sdes is not None else self.is_sdes_camera
    if ps._sd_playback is not None and not ps.use_sdes:
        # Over DTLS a recording held as H265 is taken raw from aiortc's RTP
        # router into the MPEG-TS recorder (sd_playback.H265AccessUnits);
        # there is no decode for on_frame and no serve, so playback needs a
        # .ts output_path here. Played on an A000088, 2026-10-27.
        from .recording import is_ts_path
        from .sd_playback import DTLS_PLAYBACK_UNSUPPORTED

        if (
            not ps.output_path
            or not is_ts_path(ps.output_path)
            or ps.on_frame is not None
            or ps.rtsp_push_url
        ):
            raise AidotSdPlaybackUnavailable(DTLS_PLAYBACK_UNSUPPORTED)

    # One line, once per camera, naming the decisions that determine whether
    # media can arrive at all.  This failure class - a session that negotiates
    # and then delivers nothing - is almost always one of these resolving the
    # wrong way (most often a camera not recognized as battery, so the TURN
    # relay that is its only return path gets skipped), and it is otherwise
    # invisible: the handshake logs look perfect either way.  Logged at INFO so
    # a bug report carries it without needing DEBUG re-enabled and the failure
    # reproduced.
    if not getattr(self, "_open_profile_logged", False):
        self._open_profile_logged = True
        _LOGGER.info(
            "camera %s: model=%s transport=%s battery=%s (cloud-reported=%s) "
            "powerType=%d turn-prealloc=%s",
            self.device_id,
            getattr(getattr(self, "info", None), "model_id", None) or "?",
            "SDES" if ps.use_sdes else "DTLS",
            self.is_battery_camera,
            bool(self._battery_evidence()),
            self.live_power_type,
            "skipped" if self._resolve_sdes_skip_turn() else "kept",
        )

    # The cloud liveStreamParam pre-connect (app parity:
    # KVSPreConnectStrategy.fetchKvsParams) provisions a battery camera's live
    # session toward AWS KVS.  We stream over MQTT/SDES, not KVS, so on an
    # A001513 "L2" the camera then sends its media to KVS and the SDES bridge
    # receives no video RTP at all - validated live: with the call the L2
    # serves nothing, without it h264 1280x960 + PCMA.  It is made for battery
    # cameras only, i.e. exactly the cameras it breaks, so the decision is
    # centralized (and is "no") in _resolve_live_stream_param - which also
    # warns a caller that still asks.  Kept as a call site rather than deleted
    # so re-enabling it for a camera that demonstrably needs it is one line.
    if self._resolve_live_stream_param():
        _lsp_ok = await self._async_fetch_live_stream_param()
        _LOGGER.debug(
            "camera %s: liveStreamParam provisioned ok=%s", self.device_id, _lsp_ok
        )

    # AIDOT_FAST_CONNECT (default off): LAN-direct mode.  Both transports stall
    # the offer on a TURN relay allocation to the cloud TURN server before ICE
    # can even start - for DTLS, aiortc's setLocalDescription blocks until ICE
    # gathering (incl. TURN Allocate) completes; for SDES we synchronously
    # pre-allocate relay before building the offer.  On a LAN the camera's host
    # candidate wins anyway, so this is pure cold-start latency (~2-3 s).  When
    # set, we skip relay allocation so the offer goes out immediately and the
    # LAN host candidate connects in ~1 s.  TRADE-OFF: no relay means cameras
    # on a different network segment / behind strict NAT cannot connect, so
    # this is opt-in and off by default.
    # Prefer an explicit per-camera setting (e.g. HA config-entry option via
    # start_keepalive(fast_connect=...)); fall back to the env var otherwise.
    ps._fast_connect = getattr(self, "_fast_connect_opt", None)
    if ps._fast_connect is None:
        ps._fast_connect = settings.read("AIDOT_FAST_CONNECT")
    # fast_connect (skip livePlay/ICE waits + strip TURN) is validated for the
    # DTLS path only.  On SDES cameras those skips leave the SCTP handshake
    # under-armed and the session churns/re-establishes (~every 60-90s),
    # dropping the live view to a snapshot.  Force the full, stable handshake
    # for SDES regardless of the option/env.
    if self.is_sdes_camera:
        ps._fast_connect = False

    # Wake battery cameras via the cloud HTTP low-power endpoint before the
    # handshake (matches the app, which fires the HTTP wake so a sleeping camera
    # gets the signal even with no live MQTT session; the MQTT
    # lowPowerActiveStateReq is also published during signaling).  No-op for
    # non-battery / already-awake cameras; failures are non-fatal.
    if self.is_battery_camera:
        try:
            await self.async_wake_camera()
        except Exception:
            _LOGGER.debug(
                "camera %s: swallowed exception in %s",
                self.device_id,
                "_dtls_open_head",
                exc_info=True,
            )

    if not ps.use_sdes:
        try:
            from aidot_cameras._vendor.aiortc import (
                RTCPeerConnection,
                RTCSessionDescription,
            )

            ps.RTCPeerConnection = RTCPeerConnection
            ps.RTCSessionDescription = RTCSessionDescription
            from aidot_cameras._vendor.aiortc.sdp import candidate_from_sdp

            ps.candidate_from_sdp = candidate_from_sdp
        except ImportError:
            raise ImportError(
                "aiortc is required for WebRTC streaming. "
                "Install with: pip install python-aidot[webrtc]"
            )

        # A000088 two-port DTLS nomination fix (validated 2026-06-01): nominate
        # only the higher of the camera's consecutive [P, P+1] ICE ports (its
        # live DTLS socket). aioice's aggressive nomination of BOTH ports made
        # the camera latch the lower one and withhold DTLS - the dominant ~25%
        # failure. A/B on an A000088: high-port-only ~87% vs ~25% baseline vs
        # ~12% low-port. Self-gating no-op for non-A000088 peers.
        # See _install_highport_nomination_patch.
        _install_highport_nomination_patch()

        _install_dtls_version_patch()


async def _dtls_open_credentials_and_mqtt_setup(self, ps: _DtlsOpenState) -> None:
    """Phase of the DTLS open: credentials_and_mqtt_setup.

    Split out of ``_async_open_webrtc_stream_impl``; reads and writes the open's
    state through ``ps`` (a ``_DtlsOpenState``).
    """
    ps.user_id = str(self.user_id)
    # Only the clientId is needed here. This path alone also honours the raw
    # user config's client id, ahead of the ``app-<user>`` fallback that
    # ``_mqtt_credentials`` applies, which is asked only when both are absent.
    ps.mqtt_cid = (
        self._mqtt_client_id()
        or (self._user_info.get("_userConfigRaw") or {}).get("mqtt", {}).get("clientId")
        or (await self._mqtt_credentials())[2]
    )
    # terminalIndex is the session prefix of mqtt_cid (e.g. "1i1h3m" from "1i1h3m-{userId}").
    # The camera validates srcAddr against active MQTT sessions; "0.{userId}" matches nothing.
    ps.mqtt_url = await self._async_get_mqtt_url()
    if not ps.mqtt_url:
        # A refused plaintext broker URL is the more useful error to surface.
        _refused = getattr(self, "_mqtt_url_refused_scheme", None)
        if isinstance(_refused, str) and _refused:
            raise AidotPlaintextMqttRefused(_refused)
        raise AidotMqttUnavailable("async_open_webrtc_stream: no MQTT URL available")

    # Fetch camera's registered numeric userId.  Used for:
    # 1. Additional MQTT subscriptions (cameras may route webrtcResp by numeric ID)
    # 2. Injecting "userId" into the IPC message envelope so camera firmware can
    #    validate the caller (LK.IPC.A001064 silently ignores offers without it).
    # Run batchGetDeviceUserInfo and HTTP ICE config fetch concurrently -
    # both are independent HTTP calls; sequencing them wastes up to ~10 s.
    ps._fetch_http_ice = not ps._skip_ice_config and ps._ice_config is None
    if ps._fetch_http_ice:
        _cam_user_info, ps._http_ice_config = await asyncio.gather(
            self.async_get_device_user_info(
                all_device_ids=self._all_device_ids or None
            ),
            self.async_get_ice_config_http(),
        )
    else:
        _cam_user_info = await self.async_get_device_user_info(
            all_device_ids=self._all_device_ids or None
        )
        ps._http_ice_config = None
    ps._numeric_uid_raw = (_cam_user_info or {}).get("userId")
    if ps._numeric_uid_raw is not None:
        try:
            ps._numeric_uid_raw = int(ps._numeric_uid_raw)
        except (TypeError, ValueError):
            _LOGGER.warning(
                "async_open_webrtc_stream: unexpected userId type %r - skipping injection",
                ps._numeric_uid_raw,
            )
            ps._numeric_uid_raw = None
    ps.numeric_user_id = (
        str(ps._numeric_uid_raw) if ps._numeric_uid_raw is not None else None
    )
    if ps.numeric_user_id is None:
        _LOGGER.warning(
            "async_open_webrtc_stream: no numeric userId from batchGetDeviceUserInfo"
            " for %s - user_info_keys=%s.  Camera firmware may reject WebRTC offers"
            " without a matching userId, and getIceConfigResp may not be routed to"
            " us (TURN credentials unavailable, ICE will likely fail over segmented"
            " networks).",
            self.device_id,
            sorted((_cam_user_info or {}).keys()),
        )

    # Also extract the camera's local IP address from batchGetDeviceUserInfo if present.
    # Used to pre-seed cam_ip_q in the role-reversal ICE wait loop as a fallback when
    # setDevAttrNotif doesn't arrive or uses an unexpected IP field name.
    # Final fallback: self._ip_address populated by LAN broadcast discovery
    # (update_ip_address / Discover.send_broadcast) - covers ICE-lite cameras such as
    # LK.IPC.A001064 whose batchGetDeviceUserInfo response contains no IP field.
    # NB: the raw-device "properties" fields below are the SAME cloud values
    # that can be ASCII-garbled (e.g. "49.57.50.46"); self._ip_address is
    # already guarded but those fallbacks are not, so filter every source
    # through _ip_looks_ascii_garbled.  A garbled value here would otherwise
    # become a synthetic host candidate pointing at a nonexistent address.
    _cam_ip_sources = [
        (_cam_user_info or {}).get("localIp"),
        (_cam_user_info or {}).get("ipAddress"),
        (_cam_user_info or {}).get("ip"),
        (_cam_user_info or {}).get("localIPAddress"),
        self._ip_address,
        ((self._raw_device or {}).get("properties") or {}).get("ipAddress"),
        ((self._raw_device or {}).get("properties") or {}).get("ip"),
    ]
    ps._cam_local_ip = next(
        (
            str(_s)
            for _s in _cam_ip_sources
            if _s and not _ip_looks_ascii_garbled(str(_s))
        ),
        None,
    )
    if not ps._cam_local_ip:
        _LOGGER.debug(
            "async_open_webrtc_stream: camera LAN IP unknown for %s"
            " (no IP field in batchGetDeviceUserInfo, device properties, or"
            " LAN-discovered IP).  Relying on the camera's real ICE candidates"
            " (iceCandidateReq trickle + TURN relay), same as the official app.",
            self.device_id,
        )

    # Extract the camera's userUuid from batchGetDeviceUserInfo.
    # Some camera firmware (e.g. LK.IPC.A001064) publishes its real
    # webrtcResp/webrtcReq to MQTT topics keyed by the camera's own
    # userUuid rather than the app user's UUID.  If we don't subscribe
    # to those topics, the camera's answer (with its actual ICE candidates)
    # is silently dropped and we fall into the broken echo-only path.
    _cam_user_uuid: str | None = (_cam_user_info or {}).get("userUuid") or None
    _LOGGER.debug(
        "batchGetDeviceUserInfo: device=%s  userId=%s  userUuid=%s",
        self.device_id,
        ps._numeric_uid_raw,
        _cam_user_uuid,
    )

    ps.device_id = self.device_id
    # One id for one attempt: an SDES camera drops an offer under an id it still
    # has a session for. ``reuse_peer_id`` lets a caller choose the id (a card
    # playback's says what it is for), not keep it.
    ps.peer_id = ps.reuse_peer_id or self.generate_webrtc_peer_id(
        stream_id=ps.stream_id,
        sdes=ps.use_sdes,
        device_id=ps.device_id,
        **live_peer_fields(
            self,
            # An SDES open never calls on_frame.
            has_viewer=bool(ps.rtsp_push_url or ps.output_path)
            or (ps.on_frame is not None and not ps.use_sdes),
            sdes=ps.use_sdes,
        ),
    )
    ps.loop = asyncio.get_running_loop()

    # Broad wildcard subscriptions - the camera's full namespace is not
    # documented, and narrowing to specific service paths (IPC/IPCAM/device)
    # missed camera wake signals on other paths.  The # wildcard ensures we
    # receive all messages regardless of what service prefix the camera uses.
    ps.sub_topics = [
        f"iot/v1/c/{ps.user_id}/#",
        f"iot/v1/cb/{ps.user_id}/#",
        f"iot/v1/cb/{ps.device_id}/#",
        f"iot/v1/c/{ps.device_id}/#",
        f"lds/v1/c/{ps.user_id}/#",
        f"lds/v1/cb/{ps.device_id}/#",
    ]
    # Some firmware routes responses on topics keyed by the camera's numeric
    # userId rather than the account UUID.
    if ps.numeric_user_id and ps.numeric_user_id != ps.user_id:
        ps.sub_topics += [
            f"iot/v1/c/{ps.numeric_user_id}/#",
            f"iot/v1/cb/{ps.numeric_user_id}/#",
            f"lds/v1/c/{ps.numeric_user_id}/#",
        ]
    # Some firmware routes webrtcResp on topics keyed by the camera's own
    # userUuid from batchGetDeviceUserInfo instead of the app user UUID.
    _known_ids = {ps.user_id, ps.device_id, ps.numeric_user_id or ""}
    if _cam_user_uuid and _cam_user_uuid not in _known_ids:
        ps.sub_topics += [
            f"iot/v1/c/{_cam_user_uuid}/#",
            f"iot/v1/cb/{_cam_user_uuid}/#",
            f"lds/v1/c/{_cam_user_uuid}/#",
        ]
        _LOGGER.debug(
            "webrtc: adding camera userUuid subscriptions for %s (uuid=%s)",
            self.device_id,
            _cam_user_uuid,
        )
    # iOS app telemetry (2025-03-23) confirms ALL IPC publish topics use
    # the userId path.  The broker routes to the specific camera using the
    # ``devId`` field inside the JSON payload, NOT the MQTT topic path.
    ps.webrtc_req_topic = f"iot/v1/s/{ps.user_id}/IPC/webrtcReq"
    ps.ice_cand_topic = f"iot/v1/s/{ps.user_id}/IPC/iceCandidateReq"
    ps.live_play_topic = f"iot/v1/s/{ps.user_id}/IPC/livePlayReq"


async def _dtls_open_mqtt_asyncio_bridge(self, ps: _DtlsOpenState) -> None:
    """Phase of the DTLS open: mqtt_asyncio_bridge.

    Split out of ``_async_open_webrtc_stream_impl``; reads and writes the open's
    state through ``ps`` (a ``_DtlsOpenState``).
    """
    ps.outgoing_q = _SignalQueue(ps.loop)
    ps.answer_fut = ps.loop.create_future()
    ps.second_answer_fut = (
        ps.loop.create_future()
    )  # captures discarded broker-echo camera's real webrtcResp
    ps.terminal_error_fut = (
        ps.loop.create_future()
    )  # set to (code, desc) on a terminal webrtcResp ack (-50002/-50015)
    ps.camera_offer_fut = (
        ps.loop.create_future()
    )  # set when camera sends webrtcReq (role-reversal)
    ps.webrtc_req_echo_fut = (
        ps.loop.create_future()
    )  # set when broker echoes our own webrtcReq back (is_echo=True)
    ps.ice_config_fut = (
        ps.loop.create_future()
    )  # TURN credentials from getIceConfigResp
    ps.ice_q = asyncio.Queue()
    # Non-destructive record of every candidate the camera trickles to us.
    # The SDES path needs these too (for TURN permissions and nomination) but
    # must not consume ice_q: the DTLS fallback re-reads that queue, and a
    # candidate taken by SDES would never reach aiortc.
    ps.ice_cands_seen = []
    ps.camera_ready_ev = asyncio.Event()  # set when camera is on MQTT
    ps.liveplay_echo_ev = asyncio.Event()  # set when livePlayReq echo arrives
    ps.liveplay_resp_fut = ps.loop.create_future()  # set on livePlayResp
    # Per-open record of the camera's livePlayResp code, kept even when nobody
    # waits for the future.  sdes_fast_liveplay is ON by default, so the SDES
    # path skips the livePlayResp wait entirely - which meant the one signal by
    # which a battery camera shows that it is awake (-50019) was
    # discarded on exactly the cameras that emit it.  Recorded here, read after
    # the fact by _live_play_not_ready to classify a session that delivered no
    # media.  Cleared per open so a stale code can't misclassify a later one.
    self._last_live_play_code = None
    # When this open last heard from the CAMERA itself (monotonic), as
    # opposed to the cloud acking on its behalf.  Read by the SDES
    # first-media wait to tell a stale offer from a slow one - see
    # sdes_open._stale_offer_abandon_due.  Cleared per open so a previous
    # open's evidence cannot disarm this one's detector.  Written from the
    # MQTT thread and read from the loop: a lone float rebind, never
    # read-modify-write, so no lock is needed.
    self._camera_device_seen_ts = None
    # When this open first saw an answer carrying the ICE credentials and
    # candidates the nomination needs (monotonic).  Read by the SDES STUN
    # responder window, which blocks the event loop and so cannot see
    # answer_fut resolve - call_soon_threadsafe only QUEUES that.  Stamped
    # here, on the MQTT thread, so the window can leave the moment there is
    # nothing left to wait for.  Cleared per open, or the second open would
    # leave its window instantly on the first open's answer.  Same lone
    # float rebind as above, so no lock.
    self._camera_answer_ice_ready_ts = None
    # One-shot per open: the keep-alive re-assert fired when the camera
    # first announces itself.  See the dispatcher below.
    ps._wake_keepalive_sent = [False]
    ps.camera_reconnect_ev = asyncio.Event()  # set when camera sends device/connect

    # _status = the lifecycle channel (INFO when nothing else routes it);
    # _trace = the steady-state channel (always DEBUG).  See
    # _make_status_pair for why the channel is split in two.
    ps._status, ps._trace = _make_status_pair(ps.status_callback, _LOGGER)

    if ps._numeric_uid_raw is not None and ps.numeric_user_id != ps.user_id:
        _LOGGER.debug(
            "webrtc: numeric userId for payload injection: %s", ps._numeric_uid_raw
        )


async def _dtls_open_ice_config_and_user_info(self, ps: _DtlsOpenState) -> None:
    """Phase of the DTLS open: ice_config_and_user_info.

    Split out of ``_async_open_webrtc_stream_impl``; reads and writes the open's
    state through ``ps`` (a ``_DtlsOpenState``).
    """
    if ps._fetch_http_ice:
        if ps._http_ice_config:
            ps._status("ICE config fetched via HTTP (primary path, parallel fetch)")
        else:
            ps._status("HTTP ICE config unavailable - will use MQTT path")

    _on_mqtt_message = make_mqtt_message_handler(
        self=self,
        _spawn_bg=_spawn_bg,
        _status=ps._status,
        _trace=ps._trace,
        _wake_keepalive_sent=ps._wake_keepalive_sent,
        answer_fut=ps.answer_fut,
        camera_offer_fut=ps.camera_offer_fut,
        camera_ready_ev=ps.camera_ready_ev,
        camera_reconnect_ev=ps.camera_reconnect_ev,
        device_id=ps.device_id,
        ice_cands_seen=ps.ice_cands_seen,
        ice_config_fut=ps.ice_config_fut,
        ice_q=ps.ice_q,
        liveplay_echo_ev=ps.liveplay_echo_ev,
        liveplay_resp_fut=ps.liveplay_resp_fut,
        loop=ps.loop,
        peer_id=ps.peer_id,
        second_answer_fut=ps.second_answer_fut,
        terminal_error_fut=ps.terminal_error_fut,
        user_id=ps.user_id,
        webrtc_req_echo_fut=ps.webrtc_req_echo_fut,
    )

    # MQTT transport for the stream signaling: the SAME account-level
    # persistent connection commands and attribute reads use (the stream's
    # mqtt_cid IS the authorized mqttClientId, so there is only the one).
    # Subscribe, register a handler and drain outgoing_q through it, and do
    # NOT tear the connection down on stop - the app keeps its one connection
    # for the login session too.  There is no per-stream fallback: a second
    # connect with the same clientId would evict this one.
    # A prior open may have left a drain running (e.g. a reopen with no
    # async_stop_streaming between them); reap it before starting a new one
    # so we don't orphan its task + handler on the shared conn.
    await self._reap_stream_drain()
    _pm_stream = await self._get_persistent_mqtt()
    if _pm_stream is None:
        raise AidotMqttUnavailable(
            "async_open_webrtc_stream: no MQTT connection for the stream signaling"
        )
    await _pm_stream.subscribe(ps.sub_topics)
    _pm_stream.add_handler(_on_mqtt_message)

    ps.mqtt_fut = asyncio.ensure_future(
        _drain_outgoing_queue(ps.outgoing_q, _pm_stream.publish)
    )
    # The handler goes when the drain ends, however it ends. A done callback
    # rather than a finally in the drain: a drain cancelled before its first
    # step never runs its body, so a finally there would leave the handler.
    ps.mqtt_fut.add_done_callback(
        lambda _f: _pm_stream.remove_handler(_on_mqtt_message)
    )
    # Track the drain AND its queue so teardown (or a replacing open) can
    # reap it even if this open is cancelled before a WebRTCSession takes
    # ownership.  _reap_stream_drain pushes the outgoing_q sentinel and
    # cancels the drain, which removes the handler from the shared
    # persistent connection.
    self._stream_mqtt_drain = ps.mqtt_fut
    self._stream_mqtt_outq = ps.outgoing_q
    ps._status(f"MQTT connected (clientId={ps.mqtt_cid})")


async def _dtls_open_host_candidate_and_ice_config_req(
    self, ps: _DtlsOpenState
) -> None:
    """Phase of the DTLS open: host_candidate_and_ice_config_req.

    Split out of ``_async_open_webrtc_stream_impl``; reads and writes the open's
    state through ``ps`` (a ``_DtlsOpenState``).
    """
    ps.outgoing_q.put_nowait(
        (
            f"iot/v1/cb/{ps.user_id}/user/connect",
            json.dumps(
                {
                    "service": "user",
                    "method": "connect",
                    "srcAddr": f"0.{ps.user_id}",
                    "payload": {"timestamp": _mqtt_timestamp()},
                }
            ),
        )
    )

    # ------------------------------------------------------------------ #
    # Send getIceConfigReq first - this warms up the broker-side WebRTC
    # session and registers the camera routing so the subsequent webrtcReq
    # is forwarded to the device.  iOS app telemetry confirms getIceConfigReq
    # is always sent before webrtcReq.  Without this step the broker echoes
    # webrtcReq back to us but never routes it to the camera.
    #
    # Skipped on SDES->DTLS fallback retries (_skip_ice_config=True): the
    # camera is already awake from the SDES attempt so the wake phase is
    # unnecessary; skipping saves up to 17 s of timeout overhead.
    # ------------------------------------------------------------------ #
    # Build getIceConfigReq payload unconditionally - used in both the
    # normal wake-wait path and the DTLS-fallback no-wait path below.
    _ice_req_payload = ipc_envelope(
        "getIceConfigReq",
        ps.device_id,
        ps.user_id,
        ps._numeric_uid_raw,
        seq=_ap_seq(),
        payload={"devId": ps.device_id, "userId": ps.user_id},
    )

    if ps._skip_ice_config:
        ps.camera_ready_ev.set()  # camera already awake; skip wake handshake
        ps._status(
            "Skipping getIceConfigReq wake wait (DTLS fallback - camera already awake)"
        )
        # Still send getIceConfigReq so TURN credentials can be gathered
        # asynchronously.  The server may respond now that the camera already
        # has an active MQTT session from the preceding SDES attempt.
        ps.outgoing_q.put_nowait(
            (f"iot/v1/s/{ps.user_id}/IPC/getIceConfigReq", _ice_req_payload)
        )
        # Seed ice_config_fut from pre-loaded config (caller-supplied or
        # HTTP pre-fetch) so RTCPeerConnection picks up TURN servers.
        _effective_ice = ps._ice_config or ps._http_ice_config
        if _effective_ice is not None and not ps.ice_config_fut.done():
            ps.loop.call_soon_threadsafe(ps.ice_config_fut.set_result, _effective_ice)
    else:
        # Seed ice_config_fut from HTTP pre-fetch if available, so TURN
        # credentials are ready before the camera even wakes.
        _effective_ice = ps._ice_config or ps._http_ice_config
        if _effective_ice is not None and not ps.ice_config_fut.done():
            ps.loop.call_soon_threadsafe(ps.ice_config_fut.set_result, _effective_ice)

        # Wake the camera via two parallel channels (n.java DeviceWakeUpRepos k()+l()):
        #   1. MQTT lowPowerActiveStateReq - reaches cameras already on MQTT
        #   2. HTTP lowPowerActiveState    - cloud push for deep-sleep cameras
        # Both are fire-and-forget; getIceConfigReq below confirms wakeup.
        # Payload from n.java l() - publishes extendsObj directly (no outer wrapper).
        _wake_mqtt_payload = json.dumps(
            {
                "method": "lowPowerActiveStateReq",
                "devId": ps.device_id,
                "userId": ps.user_id,
                "service": "IPC",
                "payload": {
                    "devId": ps.device_id,
                    "status": "wakeup",
                },
            }
        )
        ps.outgoing_q.put_nowait(
            (
                f"iot/v1/s/{ps.user_id}/IPCAM/lowPowerActiveStateReq",
                _wake_mqtt_payload,
            )
        )

        _spawn_bg(self._async_platform_wake())
        # setKeepAliveTime keeps the camera active for ~25 s after wake so the
        # SCTP + LIVING handshake can complete. For BATTERY cameras a renewal
        # loop (CameraMixin._keepalive_renew_loop, started by start_keepalive)
        # then re-issues it every 20 s for the whole view - app parity so the
        # camera doesn't return to sleep mid-stream.
        _spawn_bg(self._async_set_keep_alive())

        ps.outgoing_q.put_nowait(
            (f"iot/v1/s/{ps.user_id}/IPC/getIceConfigReq", _ice_req_payload)
        )
        ps._status("getIceConfigReq sent - waiting for camera to wake (up to 12s)")
        try:
            await asyncio.wait_for(ps.camera_ready_ev.wait(), timeout=12.0)
            ps._status("Camera awake - got MQTT signal")
        except TimeoutError:
            # First 12s window elapsed without a camera MQTT signal.
            # Resend both the wake signal and ICE config req, then give
            # a shorter 5s window before proceeding regardless - cameras
            # either wake quickly or take >24s, so the extra wait rarely
            # catches the slow case but always costs time for the fast one.
            ps._status("Camera wake timeout - retrying ...")
            ps.outgoing_q.put_nowait(
                (
                    f"iot/v1/s/{ps.user_id}/IPCAM/lowPowerActiveStateReq",
                    _wake_mqtt_payload,
                )
            )
            ps.outgoing_q.put_nowait(
                (f"iot/v1/s/{ps.user_id}/IPC/getIceConfigReq", _ice_req_payload)
            )
            _spawn_bg(self._async_platform_wake())
            try:
                await asyncio.wait_for(ps.camera_ready_ev.wait(), timeout=5.0)
                ps._status("Camera awake - got MQTT signal (after retry)")
            except TimeoutError:
                ps._status("Camera not responding - proceeding anyway")
                if ps.use_sdes:
                    ps._status(
                        "Note: getIceConfigReq timed out for claimed-SDES camera"
                        " - will fall back to DTLS if SDES handshake fails"
                    )


async def _dtls_open_wake_and_liveplay(self, ps: _DtlsOpenState) -> None:
    """Phase of the DTLS open: wake_and_liveplay.

    Split out of ``_async_open_webrtc_stream_impl``; reads and writes the open's
    state through ``ps`` (a ``_DtlsOpenState``).
    """
    ps._live_power_type = self.live_power_type
    ps._live_p2p_cache = 2  # All cameras report p2pCache:2 in device attrs

    # ------------------------------------------------------------------ #
    # Send livePlayReq BEFORE the SDP offer.  iOS app telemetry confirms
    # this message is always sent first to arm the camera's WebRTC
    # subsystem; the camera silently ignores webrtcReq without it.
    # ------------------------------------------------------------------ #
    _live_req_payload = ipc_envelope(
        "livePlayReq",
        ps.device_id,
        ps.user_id,
        ps._numeric_uid_raw,
        seq=_ap_seq(),
        payload={
            "peerid": ps.peer_id,
            "devId": ps.device_id,
            # Decompiled reference app (tyrus/o.java) sets payload.dstAddr
            # to the target deviceId for livePlayReq.
            "dstAddr": ps.device_id,
            # App payload compatibility fields (see LiveRequestParamsBean /
            # LivePlayPaylodBean in decompiled app).
            "livePlay": 1,
            "powerType": ps._live_power_type,
            "p2pCache": ps._live_p2p_cache,
            "dseq": self._next_dseq(),
        },
    )
    if not ps.use_sdes:
        # SDES path sends its own livePlayReq inside _open_sdes_stream;
        # only send here for the DTLS path to avoid a duplicate.
        ps.outgoing_q.put_nowait((ps.live_play_topic, _live_req_payload))
        ps._status(f"livePlayReq sent  peerid={ps.peer_id}")
        # Neither the broker's echo of this nor the camera's livePlayResp is
        # waited for: the official app waits for neither, and the waits cost
        # about 2.5 s of a cold open (measured 2026-06-07), mostly to time
        # out.  A refusal that arrives in time is still caught below.
        # Short extra wait for getIceConfigResp - the server may only respond
        # once a live camera session is active (i.e. after livePlayReq).
        # Waiting here ensures TURN credentials arrive before RTCPeerConnection
        # is created.  MEASURED (2026-06-07, live): this wait is the DOMINANT
        # cold-start cost - ~2.5 s for getIceConfigResp to arrive after camera
        # wake (NOT the TURN gather, which is ~70 ms).  AIDOT_FAST_CONNECT
        # skips it: we proceed immediately on STUN/host candidates (no relay),
        # so a LAN camera connects in ~1 s.  getIceConfigResp only supplies the
        # per-session TURN relay credentials, which LAN-direct doesn't need;
        # remote/strict-NAT cameras do, hence this is opt-in (see flag above).
        if not ps.ice_config_fut.done() and not ps._fast_connect:
            _ic_t0 = time.monotonic()
            _ic_arrived = False
            try:
                await asyncio.wait_for(asyncio.shield(ps.ice_config_fut), timeout=3.0)
                _ic_arrived = True
                ps._status("getIceConfigResp received (post-livePlayReq)")
            except TimeoutError:
                pass  # proceed without TURN; synthetic candidates are fallback
            _LOGGER.info(
                "signaling-wait[%s] getIceConfigResp elapsed=%dms arrived=%s",
                self.device_id,
                int((time.monotonic() - _ic_t0) * 1000),
                _ic_arrived,
            )
        elif ps._fast_connect:
            ps._status(
                "AIDOT_FAST_CONNECT: skipping getIceConfigResp wait"
                " (~2.5s) - STUN/host candidates only, LAN-direct"
            )
        # A livePlayResp that arrived while we waited for ice_config: a
        # camera that refuses start-play answers STUN and sends no media.
        if not ps._fast_connect and ps.liveplay_resp_fut.done():
            try:
                _lp_resp2 = ps.liveplay_resp_fut.result()
                _lp_code2 = int(_lp_resp2.get("code", 200))
                _lp_on2 = int(_lp_resp2.get("livePlay", 1))
                if _lp_on2 == 0:
                    ps.outgoing_q.put_nowait(None)  # stop MQTT thread (avoid orphan)
                    raise AidotLivePlayRefused(
                        f"livePlay refused by camera (livePlay=0, code={_lp_code2})"
                    )
                elif _lp_code2 not in (0, 200):
                    ps._status(
                        f"livePlayResp: non-OK code {_lp_code2}"
                        f"{' (no offer yet, as expected)' if _lp_code2 == _LIVE_PLAY_NOT_READY else ''}"
                        " - proceeding"
                    )
            except RuntimeError:
                raise
            except Exception:
                _LOGGER.debug(
                    "camera %s: swallowed exception in %s",
                    self.device_id,
                    "_dtls_open_wake_and_liveplay",
                    exc_info=True,
                )


async def _dtls_open_sdes_branch(self, ps: _DtlsOpenState) -> _PhaseReturn | None:
    """Phase of the DTLS open: sdes_branch.

    Split out of ``_async_open_webrtc_stream_impl``; reads and writes the open's
    state through ``ps`` (a ``_DtlsOpenState``).
    """
    if ps.use_sdes:

        def _raise_if_camera_refused():
            """Surface a terminal webrtcResp ack on the SDES path too.

            GAP D was only wired into the DTLS branch: the shared message
            handler records -50002 (max concurrent streams) / -50015 into
            ``terminal_error_fut`` for BOTH transports, but only the DTLS
            connect ever read it.  So when a battery camera answered "no
            free session", the SDES keepalive loop treated it as a generic
            failure and retried on the short backoff - hammering the very
            camera that had just said it was full, and registering yet
            another peerid each time.  Raising AidotCameraBusy lets the
            loop back off for the camera's release window instead.
            """
            if ps.terminal_error_fut.done():
                _code, _desc = ps.terminal_error_fut.result()
                ps._status(f"camera refused the stream (code={_code}) - not retrying")
                raise AidotCameraBusy(_code, _desc)

        _raise_if_camera_refused()
        _sdes_session = await self._open_sdes_stream(
            peer_id=ps.peer_id,
            user_id=ps.user_id,
            device_id=ps.device_id,
            outgoing_q=ps.outgoing_q,
            answer_fut=ps.answer_fut,
            camera_offer_fut=ps.camera_offer_fut,
            loop=ps.loop,
            timeout=ps.timeout,
            output_path=ps.output_path,
            max_seconds=ps.max_seconds,
            _status=ps._status,
            _trace=ps._trace,
            mqtt_fut=ps.mqtt_fut,
            liveplay_echo_ev=ps.liveplay_echo_ev,
            liveplay_resp_fut=ps.liveplay_resp_fut,
            numeric_uid_raw=ps._numeric_uid_raw,
            second_answer_fut=ps.second_answer_fut,
            ice_config=(
                ps.ice_config_fut.result()
                if ps.ice_config_fut.done()
                else ps._http_ice_config
            ),
            sdes_answer_timeout=ps._sdes_answer_timeout,
            rtsp_push_url=ps.rtsp_push_url,
            talk=ps.talk,
            ice_cands_seen=ps.ice_cands_seen,
            terminal_error_fut=ps.terminal_error_fut,
            sd_playback=ps._sd_playback,
        )
        # Success: the SdesSession now owns outgoing_q + mqtt_fut and
        # reaps them on stop(); clear the backstop slot so a concurrent
        # open on this camera cannot reap this live session's drain.
        self._release_stream_drain_to_session()
        return _PhaseReturn(_sdes_session)
    return None


async def _dtls_open_peer_connection_setup(self, ps: _DtlsOpenState) -> None:
    """Phase of the DTLS open: peer_connection_setup.

    Split out of ``_async_open_webrtc_stream_impl``; reads and writes the open's
    state through ``ps`` (a ``_DtlsOpenState``).
    """
    from aidot_cameras._vendor.aiortc import RTCConfiguration
    from aidot_cameras._vendor.aiortc import RTCIceServer

    def _sanitize_ice_uris(uris):
        """Remove ?transport= from stun: URIs - invalid per RFC 7064."""
        result = []
        for u in uris:
            if isinstance(u, str) and u.startswith("stun:") and "?" in u:
                u = u.split("?")[0]
            result.append(u)
        return result

    # Omit the entry entirely when the URI list is empty (STUN disabled
    # via AIDOT_STUN_SERVERS=""): RTCIceServer(urls=[]) is not the same as
    # "no server" - it is an ICE server that advertises nothing.
    _stun_uris = stun_server_uris()
    ps._ice_servers = [RTCIceServer(urls=_stun_uris)] if _stun_uris else []
    if ps.ice_config_fut.done():
        try:
            _ice_data = ps.ice_config_fut.result()

            # Normalise multiple possible response shapes:
            #   Arnoo format:   {app: [{uris, id, token}, ...], dev: [...]}
            #   Standard W3C:  {iceServers: [{urls, username, credential}, ...]}
            #   Nested:        {data: {app: [...], ...}} or {data: {iceServers: [...]}}
            #   Wrapped:       {payload: {app: [...], ...}} or {code, data: {...}}
            def _unwrap(d):
                """Recursively unwrap common envelope keys to reach the list."""
                if not isinstance(d, dict):
                    return d
                for _k in ("data", "payload", "result"):
                    if _k in d and isinstance(d[_k], dict):
                        inner = d[_k]
                        if any(
                            k in inner
                            for k in ("app", "dev", "iceServers", "turnServers")
                        ):
                            return inner
                        # one more level
                        unwrapped = _unwrap(inner)
                        if unwrapped is not inner:
                            return unwrapped
                return d

            _ice_data = _unwrap(_ice_data)

            # Arnoo app/dev lists: [{uris/Uris/dnsUris, id/Username, token/Password}, ...]
            # app = user-level TURN entries; dev = per-device TURN entries.
            # The camera needs its device-specific credential (dev entry, Username=deviceId)
            # to allocate a TURN relay when direct / srflx connectivity is unavailable.
            # Both sections must be extracted and included in the webrtcReq IceServerList
            # so the camera receives those credentials and can initiate ICE via TURN.
            for _sect in ("app", "dev"):
                for _entry in _ice_data.get(_sect) or []:
                    _uris = _sanitize_ice_uris(
                        _entry.get("uris")
                        or _entry.get("Uris")
                        or _entry.get("dnsUris")
                        or []
                    )
                    _uid = str(
                        _entry.get("id")
                        or _entry.get("Username")
                        or _entry.get("username")
                        or ""
                    )
                    _cred = str(
                        _entry.get("token")
                        or _entry.get("Password")
                        or _entry.get("credential")
                        or ""
                    )
                    if _uris:
                        ps._ice_servers.append(
                            RTCIceServer(urls=_uris, username=_uid, credential=_cred)
                        )
            # Standard W3C / plain iceServers list
            for _entry in (
                _ice_data.get("iceServers") or _ice_data.get("turnServers") or []
            ):
                _uris = (
                    _entry.get("urls")
                    or _entry.get("uris")
                    or _entry.get("dnsUris")
                    or []
                )
                if isinstance(_uris, str):
                    _uris = [_uris]
                _uris = _sanitize_ice_uris(_uris)
                _uid = str(_entry.get("username") or _entry.get("id") or "")
                _cred = str(_entry.get("credential") or _entry.get("token") or "")
                if _uris:
                    ps._ice_servers.append(
                        RTCIceServer(urls=_uris, username=_uid, credential=_cred)
                    )
            # Camera IceServerList format (from webrtcReq echo):
            # [{Uris: ['stun:...', 'turn:...'], id: '...', token: '...'}]
            # Uses capital 'Uris' key and may carry TURN credentials.
            for _entry in _ice_data.get("IceServerList") or []:
                _uris = (
                    _entry.get("Uris")
                    or _entry.get("uris")
                    or _entry.get("dnsUris")
                    or []
                )
                if isinstance(_uris, str):
                    _uris = [_uris]
                _uris = _sanitize_ice_uris(_uris)
                _uid = str(
                    _entry.get("id")
                    or _entry.get("username")
                    or _entry.get("Username")
                    or ""
                )
                _cred = str(
                    _entry.get("token")
                    or _entry.get("credential")
                    or _entry.get("Password")
                    or ""
                )
                if _uris:
                    ps._ice_servers.append(
                        RTCIceServer(urls=_uris, username=_uid, credential=_cred)
                    )
            _has_turn_in_resp = any(
                any(
                    u.startswith(("turn:", "turns:"))
                    for u in (srv.urls if isinstance(srv.urls, list) else [srv.urls])
                )
                for srv in ps._ice_servers[1:]
            )
            if len(ps._ice_servers) > 1:
                ps._trace(
                    f"ICE config from getIceConfigResp"
                    f" ({'TURN' if _has_turn_in_resp else 'STUN-only'}):"
                    f" {[s.urls for s in ps._ice_servers[1:]]}"
                )
            else:
                _LOGGER.warning(
                    "getIceConfigResp received but no ICE servers extracted."
                    " ice_data keys=%s",
                    list(_ice_data.keys())[:20],
                )
        except Exception as _ice_exc:
            _LOGGER.warning("Failed to parse getIceConfigResp ICE config: %s", _ice_exc)
            _has_turn_in_resp = False
    else:
        _has_turn_in_resp = False
    # Always ensure a TURN relay is available.  getIceConfigResp often returns
    # only STUN (e.g. when ice_config_fut is seeded from the camera's webrtcReq
    # echo which carries only Google STUN).  Without relay, ICE fails for cameras
    # that are on a different network segment or behind strict NAT.  The Arnoo
    # TURN server (confirmed from browser webrtc_internals - ALL candidates are
    # relay type) accepts connections without explicit per-session credentials.
    # AIDOT_TURN_SERVERS overrides the hardcoded pair (empty disables it).
    _arnoo_fallback = fallback_turn_uris()
    if not _has_turn_in_resp and _arnoo_fallback:
        ps._ice_servers.append(RTCIceServer(urls=_arnoo_fallback))
    # Log the final ICE server configuration.
    _stun_url = (
        ps._ice_servers[0].urls[0]
        if ps._ice_servers and ps._ice_servers[0].urls
        else "none"
    )
    _turn_entries = [s.urls for s in ps._ice_servers[1:]]
    ps._status(f"ICE servers: STUN={_stun_url}  relayx{len(_turn_entries)}")
    ps._trace(f"ICE servers: relay urls {_turn_entries}")
    # Local-pc ICE servers default to the same list the camera receives.
    # fast_connect may narrow the LOCAL pc's gather (TURN-strip, and the
    # opt-in host-only) WITHOUT touching _ice_servers, which still feeds the
    # camera-facing webrtcReq IceServerList below (emptying that breaks the
    # camera's own ICE agent -> no connectivity).
    ps._pc_ice_servers = ps._ice_servers
    if ps._fast_connect:
        # Strip TURN URIs so aiortc's setLocalDescription doesn't block on a
        # TURN Allocate round-trip during ICE gathering - the LAN host
        # candidate then connects in ~1 s.  Keep STUN (cheap, no allocate).
        _stun_only = []
        for _srv in ps._ice_servers:
            _su = [
                u
                for u in (_srv.urls if isinstance(_srv.urls, list) else [_srv.urls])
                if not str(u).startswith(("turn:", "turns:"))
            ]
            if _su:
                _stun_only.append(
                    RTCIceServer(
                        urls=_su, username=_srv.username, credential=_srv.credential
                    )
                )
        _fallback_stun = stun_server_uris()
        ps._ice_servers = _stun_only or (
            [RTCIceServer(urls=_fallback_stun)] if _fallback_stun else []
        )
        ps._status(
            "AIDOT_FAST_CONNECT: stripped TURN (STUN-only, LAN-direct) -"
            f" {len(ps._ice_servers)} ICE server(s), no relay gather stall"
        )
        # Opt-in (default off): narrow the LOCAL pc to host candidates only.
        # On networks where the outbound srflx STUN query goes unanswered,
        # aioice's gather blocks the full ~5s timeout (aioice/ice.py:1041,
        # asyncio.wait(..., timeout=5)) before completing with host
        # candidates anyway; host-only skips that, so setLocalDescription
        # returns in ~15ms.  The camera-facing webrtcReq IceServerList (built
        # from _ice_servers below) is left untouched, so the camera still
        # gathers STUN.  Safe only on-subnet (the host candidate must be
        # routable to the camera) - off-subnet/strict-NAT users need srflx,
        # so default stays STUN-only.  See _narrow_pc_ice for the A/B that
        # showed dedupe/single-STUN do NOT help (the 5s is a fixed timeout).
        _host_only = settings.read("AIDOT_FAST_CONNECT_HOST_ONLY")
        ps._pc_ice_servers = _narrow_pc_ice(ps._ice_servers, host_only=_host_only)
        if _host_only:
            ps._status(
                "AIDOT_FAST_CONNECT_HOST_ONLY: local pc host-only "
                "(camera IceServerList keeps STUN; on-subnet only)"
            )
    ps.pc = ps.RTCPeerConnection(
        configuration=RTCConfiguration(iceServers=ps._pc_ice_servers)
    )
    # Tag THIS pc's DTLS certificate(s) so the self-scoped DTLS-1.0 floor
    # (see _aidot_create_ssl_context) applies only to aidot camera sessions,
    # not to other aiortc peer connections in the same process. Best-effort:
    # if aiortc's internal layout changes, the tag is simply absent and the
    # session keeps the default DTLS 1.2 floor.
    try:
        for _aidot_cert in (
            getattr(ps.pc, "_RTCPeerConnection__certificates", None) or []
        ):
            _aidot_cert._aidot_dtls10 = True
    except Exception:
        _LOGGER.debug(
            "camera %s: could not tag DTLS cert for 1.0 scope",
            self.device_id,
            exc_info=True,
        )
    # Audio: sendrecv WITHOUT a real audio sender.  Empirical findings
    # from 2026-04-26 testing (commits aa341a1b, aeaea893):
    #
    #   recvonly             -> camera tears down at ~22s after SCTP up
    #                          (REMOTE-initiated DTLS Alert)
    #   sendrecv, no track   -> camera patient-waits indefinitely
    #                          (no remote tear-down within test window)
    #   sendrecv + silent
    #     PCMA RTP track     -> camera tears down at ~24s after SCTP up
    #                          (REMOTE-initiated DTLS Alert)
    #
    # Sendrecv flips a "viewer is a real client" gate in the camera's
    # KVS-WebRTC firmware (verified against reference offer in
    # research/webrtc_internals_dump.json:5433 which also uses sendrecv).
    # But actually emitting audio RTP from our side regresses the
    # camera - the firmware appears to dislike receiving viewer audio
    # in some way (possibly: codec mismatch, SSRC routing bug, or
    # firmware bug processing inbound audio).  Camera answer keeps
    # sendrecv on its mid:0 audio (line 327 of test log) so it's not
    # a direction-mismatch issue at the SDP layer.
    #
    # No sender tracks - camera is sendonly (a=sendonly in its answer SDP).
    # sendrecv on audio prevents direction-mismatch errors in the answer.
    #
    # Two-way audio (talk): when a talk_pcm_provider is supplied we attach a
    # real PCMA sender track from the start, mirroring the official app
    # (KVSWebRTCChannel.smali:6908 createAudioTrack, disabled at :6915, added
    # to the PeerConnection at :2834, enabled only in startTalk at :9664).
    # The track emits silence until the provider returns PCM, so the camera
    # sees a genuine, continuously-present sender - the APK keeps the track
    # present the whole session, so track presence is NOT the ~24s-teardown
    # cause.  Audio is enabled on the wire by also sending AVIO SPEAKERSTART
    # (848) once the DataChannel opens (see _send_avio_speaker below).
    # Audio mid:0 - ALWAYS a sendrecv transceiver (not addTrack), so we keep the
    # RTCRtpSender and can toggle the talk track on/off at runtime via replaceTrack.
    # That is the app's setEnabled(false) equivalent: present-but-idle = no RTP, so
    # no ~24s silence-RTP teardown and no renegotiation. The talk track reads from a
    # mutable holder so async_start_talk()/async_stop_talk() control it on a LIVE
    # session. If talk_pcm_provider is supplied at open we attach immediately
    # (backward compatible; SPEAKERSTART then fires on DC open).
    _audio_tcvr = ps.pc.addTransceiver("audio", direction="sendrecv")  # mid:0
    ps._audio_sender = getattr(_audio_tcvr, "sender", None)
    ps._talk_holder = {"provider": ps.talk_pcm_provider}
    ps._talk_track = _make_talk_audio_track(
        lambda: ps._talk_holder["provider"]() if ps._talk_holder["provider"] else None
    )
    if (
        ps.talk_pcm_provider is not None
        and ps._talk_track is not None
        and ps._audio_sender is not None
    ):
        ps._audio_sender.replaceTrack(ps._talk_track)
        ps._status("talk: attached PCMA sender track (two-way audio enabled)")
    ps.pc.addTransceiver("video", direction="recvonly")  # mid:1  H264 video

    # Wire capture (2026-05-02) of an official iOS Aidot session against
    # A000088 showed the camera answers with FOUR BUNDLE'd m-sections:
    #   mid:0  audio      sendrecv  PCMA/8000
    #   mid:1  H264 video sendonly  PT 127 + RTX 124
    #   mid:2  H265 video sendonly  PT 98  + RTX 99   <- separate section!
    #   mid:3  datachannel sctp-port:5000
    # Our old 3-section offer (audio/video/DC at mids 0/1/2) caused the
    # camera's H265 answer on mid:2 to collide with our DC declaration
    # (application != video), so the answer-rebuild stubbed it as DC and
    # discarded H265 entirely.  The camera never got confirmation that
    # video negotiation succeeded and sent nothing on mid:1 either.
    # HISTORICAL, and the rest of this paragraph used to describe an
    # injector that no longer exists.  _inject_h265_section() was orphaned
    # dead code - referenced by this comment, called by nothing - and was
    # removed in #35.  **We do not offer H265 at any payload type.**  Read
    # that literally before reasoning from it: a comment claiming otherwise
    # sent one investigation chasing an H265 decode path the stack does not
    # need, on the theory that the camera was already negotiating H265.
    #
    # Measured 2026-08-13 on an A000088: offered H265 as an extra payload
    # type in the video section, the camera answered H264 only; offered it
    # as its own m=video section, the camera dropped the section entirely.
    # It will not negotiate H265 with us in either shape.
    #
    # What remains true is why no injector would help anyway: aiortc has no
    # H265 in its codec registry and raises OperationError on any stub we
    # give it for an H265 transceiver.  The camera still SENDS an H265
    # section in some answers - see select_answer_section, which exists to
    # pick our H264 section out of the shifted answer that results.
    # SCTP data channel - KVS firmware ALWAYS opens SCTP regardless of
    # whether m=application is in the negotiated answer.  Decoded the
    # post-handshake 0x17 records as SCTP INIT chunks (srcPort=5000
    # dstPort=5000 verifTag=0 chunkType=0x01).  Camera retransmits INIT
    # at ~6s intervals and tears DTLS down with close_notify after ~22s
    # if it never receives INIT-ACK.  Adding the data channel here
    # creates an SCTP endpoint on our side that answers the INIT.
    # With no H265 transceiver, DC stays at mid:2 in aiortc's eyes.
    # Skipped only for A001064 (see ModelProfile.offer_datachannel).
    # Helper: build the 36-byte AVIO LIVING TUTK frame and send via dc.
    # Extracted so it can be invoked from either dc.on("open") (we created
    # the channel) or pc.on("datachannel") (camera initiated DCEP).
    def _send_avio_living(_dc_ref, _label_for_log: str) -> None:
        try:
            from .sd_playback import session_mode_is
            from .sdes_open import _sd_session_mode, _session_mode_req

            _mode = _sd_session_mode(ps._sd_playback)
            # SD playback: wait for the camera to echo SD before PLAY_START,
            # as the SDES open does - a play that overtakes the switch plays
            # nothing. Registered before the send; the echo can beat it back.
            _echo = (
                ps._avio_responses.expect(
                    E_CMD_AVIO_CTRL_SESSION_MODE_RESP, session_mode_is(_mode)
                )
                if ps._sd_playback is not None
                else None
            )
            # The counter, not a random seq: see _session_mode_req.
            _seq = self._next_dseq()
            _frame = _session_mode_req(
                _seq, int(time.time() * 1000), _mode, avstream=False
            )
            _dc_ref.send(_frame)
            ps._status(
                f"DC[{_label_for_log}] OPEN -> sent AVIO SESSION_MODE {_mode}"
                f" (5376) {len(_frame)}B seq=0x{_seq:08x}"
            )
            if _echo is not None:
                _spawn_bg(_sd_play_after_echo(_dc_ref, _echo))
        except Exception as _dc_send_exc:
            ps._status(f"DC[{_label_for_log}] LIVING send failed: {_dc_send_exc}")

    async def _sd_play_after_echo(_dc_ref, _echo) -> None:
        """PLAY_START once the camera has confirmed SD mode - retried, as the
        SDES open retries, since in SD mode nothing plays without it."""
        from .sd_playback import RECORD_PLAYCONTROL_REQ_CMD, session_mode_is
        from .sdes_open import _sd_session_mode, _session_mode_req

        _mode = _sd_session_mode(ps._sd_playback)
        for _ask in range(3):
            if await _echo.result(5.0) is not None:
                break
            if _ask == 2:
                ps._status(
                    "SD playback: the camera did not confirm SD mode - PLAY_START"
                    " not sent"
                )
                return
            # Asked again with a fresh seq: the firmware ignores a mode
            # request whose seq is not above the last it accepted.
            _echo = ps._avio_responses.expect(
                E_CMD_AVIO_CTRL_SESSION_MODE_RESP, session_mode_is(_mode)
            )
            _seq = self._next_dseq()
            try:
                _dc_ref.send(
                    _session_mode_req(
                        _seq, int(time.time() * 1000), _mode, avstream=False
                    )
                )
            except Exception:
                pass
            ps._status("SD playback: SD mode not confirmed - asking again")
        _req = ps._sd_playback.request
        for _try in range(3):
            try:
                dtls_send_avio(
                    _dc_ref, self._next_dseq(), RECORD_PLAYCONTROL_REQ_CMD, _req
                )
                ps._status("SD playback: PLAY_START sent")
                return
            except Exception as _ps_exc:
                ps._status(f"SD playback: PLAY_START send failed: {_ps_exc}")
                await asyncio.sleep(0.5)

    def _send_avio_heartbeat(_dc_ref) -> None:
        # CMD_AVIO_CTRL_HEARTHEAT_REQ (5156).
        # Official app sends this every 10 s (KVSWebRTCChannel$9.smali:456-459,
        # Timer period 10000 ms -> sendHeartbeat, KVSWebRTCChannel.smali:14988)
        # to prevent the camera's 22-second watchdog from
        # tearing down the DTLS session.  Empty payload, header only.  A
        # random seq, not the dSeq counter: the app's sendHeartbeat is the one
        # control send that does not number itself.
        try:
            dtls_send_avio(
                _dc_ref, random.randint(0, 0x7FFFFFFF), CMD_AVIO_CTRL_HEARTHEAT_REQ
            )
        except Exception:
            _LOGGER.debug(
                "camera %s: swallowed exception in %s",
                self.device_id,
                "_send_avio_heartbeat",
                exc_info=True,
            )

    def _send_avio_audiostart(_dc_ref) -> None:
        # IOTYPE_USER_IPCAM_AUDIOSTART (768), a command of the older TUTK
        # path (a.java:1126, 8 zero bytes). It was added to keep the camera's
        # audio from stopping after ~25 s. The A000088, the one DTLS model,
        # has no case for it: its data channel handler
        # (lds_process_dataChannel, V1.05.09 0x7025e904) drops every command
        # below 0x318 unread. Whatever keeps the audio running, it is not
        # this. It is still sent, since it does no harm and leaving it out
        # has not been tried on a camera.
        try:
            # The app numbers control commands from the dSeq counter.
            dtls_send_avio(
                _dc_ref, self._next_dseq(), IOTYPE_USER_IPCAM_AUDIOSTART, b"\x00" * 8
            )
        except Exception:
            _LOGGER.debug(
                "camera %s: swallowed exception in %s",
                self.device_id,
                "_send_avio_audiostart",
                exc_info=True,
            )

    def _send_avio_speaker(_dc_ref, start: bool) -> None:
        # IOTYPE_USER_IPCAM_SPEAKERSTART (848) / SPEAKERSTOP (849).  The
        # official app sends SPEAKERSTART
        # when talk begins (KVSWebRTCChannel.smali:9684, in startTalk) to
        # open the camera's speaker, and SPEAKERSTOP (:11939, stopTalk) to
        # close it.  Payload is
        # SMsgAVIoctrlAVStream.parseContent(0) = 8 bytes, channel=0 LE.
        try:
            _cmd = (
                IOTYPE_USER_IPCAM_SPEAKERSTART
                if start
                else IOTYPE_USER_IPCAM_SPEAKERSTOP
            )
            # The app numbers control commands; payload is channel=0.
            dtls_send_avio(_dc_ref, self._next_dseq(), _cmd, b"\x00" * 8)
            ps._status(
                f"talk: sent AVIO SPEAKER{'START' if start else 'STOP'} ({_cmd})"
            )
        except Exception as _spk_exc:
            ps._status(
                f"talk: SPEAKER{'START' if start else 'STOP'} failed: {_spk_exc}"
            )

    # Matches the camera's AVIO replies to the commands that asked for
    # them.  Created here rather than in the session because the message
    # handlers below are registered while the session does not exist yet;
    # it is handed to the session at the end so both sides share one.
    ps._avio_responses = AvioResponseRouter()
    if ps._sd_playback is not None:
        from .sd_playback import PLAY_START, RECORD_PLAYCONTROL_RESP_CMD, answers
        from .sd_playback import play_end_waiter

        # Registered now, before anything can answer: PLAY_START goes out
        # from the data channel's open, and its reply comes ~6 s later.
        ps._sd_start_waiter = ps._avio_responses.expect(
            RECORD_PLAYCONTROL_RESP_CMD, answers(PLAY_START)
        )
        ps._sd_end_waiter = play_end_waiter(ps._avio_responses)

    # Camera-initiated DCEP path: KVS firmware on A000088 doesn't include
    # m=application in its answer SDP, suggesting the data channel may
    # actually be opened by the camera (master), not the viewer.  Hook
    # pc.on("datachannel") so we receive whatever channel arrives.
    @ps.pc.on("datachannel")
    def _on_remote_datachannel(channel) -> None:
        ps._status(
            f"pc.on(datachannel) FIRED - label={channel.label!r}"
            f" id={channel.id} state={channel.readyState}"
        )

        @channel.on("open")
        def _on_remote_dc_open() -> None:
            ps._status(f"DC[remote:{channel.label}] OPEN (camera-initiated)")

        @channel.on("message")
        def _on_remote_dc_message(message) -> None:
            try:
                if isinstance(message, (bytes, bytearray)):
                    dispatch_avio_frames(ps._avio_responses, bytes(message))
                    ps._trace(
                        f"DC[remote:{channel.label}] RX {len(message)}B"
                        f" cmd={_avio_cmd_id(message)}"
                        f" hex={bytes(message)[:32].hex()}"
                    )
                else:
                    ps._trace(f"DC[remote:{channel.label}] RX text {message!r}")
            except Exception:
                _LOGGER.debug(
                    "camera %s: swallowed exception in %s",
                    self.device_id,
                    "_on_remote_dc_message",
                    exc_info=True,
                )

    ps.track_tasks = []

    def _cancel_track_tasks() -> None:
        """Cancel the per-session background tasks.

        Only ``WebRTCSession.stop()`` cancels these, and it is reached only
        when a session is actually returned.  Every failure exit below closes
        the peer connection and re-raises, which leaves them running - and the
        AVIO heartbeat loop has no terminal condition (its senders swallow
        every error), so a camera that fails to open repeatedly accumulates
        one immortal 10s-tick task per attempt, each pinning the closed
        RTCPeerConnection graph in memory.
        """
        for _t in ps.track_tasks:
            if not _t.done():
                _t.cancel()
        ps.track_tasks.clear()

    ps._kvs_dc = None
    if self._offer_should_include_datachannel:
        # Match the official client's label exactly: KVSWebRTCChannel.smali:2882
        # uses "data-channel-of-" + mClientId, where mClientId is the peer_id we
        # already generate (deviceId_random_count_0_streamID).  Camera
        # firmware likely pattern-matches this label.
        _dc_label = f"data-channel-of-{ps.peer_id}"
        # Pre-negotiated channel (negotiated=True, id=0): skip DCEP
        # entirely.  Tested default (DCEP) createDataChannel on
        # 2026-04-25 - DTLS regression: aiortc allocates a second
        # ICE/DTLS transport for the DCEP-mode datachannel that doesn't
        # survive the answer-rebuild BUNDLE rewrite, and `__connect()`
        # raises InvalidStateError("RTCIceTransport is closed") before
        # DTLS handshake can complete.  Pre-negotiated mode rides on the
        # bundled transport, so DTLS comes up.  AVIO LIVING send below is
        # disabled separately to test whether the camera tolerates its
        # absence (per BaseKVSCameraView.k():805-815, the official client
        # only sends LIVING for PreCon cameras).
        ps._kvs_dc = ps.pc.createDataChannel(_dc_label, negotiated=True, id=0)
        _resend_handshake_sooner(ps.pc)
        ps._trace(
            f"offer: including SCTP datachannel label={_dc_label!r}"
            f" (pre-negotiated; KVS opens SCTP regardless)"
        )

        # AVIO LIVING (E_CMD_AVIO_CTRL_SESSION_MODE_REQ=5376) is sent
        # unconditionally when DC opens.  2026-05-03 testing confirmed:
        # A000088 cameras connect via DTLS,
        # SCTP comes up, DC opens at t+1-2s - but camera tears down at
        # t+22s if LIVING is not sent.  This is the PreCon watchdog:
        # without LIVING the camera gives up waiting for a viewer.
        # Previously LIVING was gated on setDevAttrNotif(sptPreconn:1),
        # but setDevAttrNotif only arrives during quickConn reset cycles
        # (now eliminated) - so the flag never gets set.
        # Per BaseKVSCameraView.k():805-815, non-PreCon cameras ignore
        # LIVING; sending it unconditionally is safe.

        @ps._kvs_dc.on("open")
        def _on_kvs_dc_open() -> None:
            dtls_on_dc_open(
                _dc_label,
                ps._kvs_dc,
                _spawn_bg,
                ps._status,
                ps.talk_pcm_provider,
                ps.track_tasks,
                _send_avio_living,
                _send_avio_audiostart,
                _send_avio_speaker,
                _send_avio_heartbeat,
            )

        @ps._kvs_dc.on("message")
        def _on_kvs_dc_message(message) -> None:
            try:
                if isinstance(message, (bytes, bytearray)):
                    dispatch_avio_frames(ps._avio_responses, bytes(message))
                    ps._trace(
                        f"DC[{_dc_label}] RX {len(message)}B"
                        f" cmd={_avio_cmd_id(message)}"
                        f" hex={bytes(message)[:32].hex()}"
                    )
                else:
                    ps._trace(f"DC[{_dc_label}] RX text {message!r}")
            except Exception:
                _LOGGER.debug(
                    "camera %s: swallowed exception in %s",
                    self.device_id,
                    "_on_kvs_dc_message",
                    exc_info=True,
                )

        # Periodic readyState diagnostic - last run had no "DC OPEN"
        # log line, so we want to see whether readyState ever transitions
        # away from "connecting" or stays stuck.  Polls for 30s then stops.
        async def _poll_dc_state():
            _last = None
            for _ in range(30):
                try:
                    _cur = ps._kvs_dc.readyState
                except Exception:
                    _cur = "<error>"
                if _cur != _last:
                    ps._trace(f"DC[{_dc_label}] readyState: {_last} -> {_cur}")
                    _last = _cur
                if _cur in ("open", "closed"):
                    break
                await asyncio.sleep(1.0)

        ps.track_tasks.append(asyncio.ensure_future(_poll_dc_state()))
    else:
        ps._status(
            "offer: SCTP datachannel skipped (model profile: offer_datachannel off)"
        )

    @ps.pc.on("track")
    def _on_track(track) -> None:
        dtls_on_track(
            self,
            ps.pc,
            ps.on_frame,
            ps.talk_pcm_provider,
            ps.track_tasks,
            _spawn_bg,
            ps._status,
            ps._trace,
            track,
            playback=ps._sd_playback is not None,
        )

    # Opened off the event loop: a caller such as Home Assistant flags (and
    # may be stalled by) a blocking open() on it. The recorder takes the open
    # file, so an unwritable path still fails before the session connects.
    _rec_file = await _open_ts_output(ps.output_path)
    try:
        ps.recorder = self._attach_file_recorder(
            ps.pc,
            ps.output_path,
            ps.on_frame,
            # SD playback: H264 or H265, whichever the recording is; the first
            # keyframe names it.
            video_codec=None if ps._sd_playback is not None else "h264",
            file=_rec_file,
        )
    finally:
        # A recorder that took the file closes it; nobody else will.
        if getattr(ps, "recorder", None) is None:
            await _release_unused_capture(_rec_file, ps.output_path)
    if ps._sd_playback is not None and ps.recorder is not None:
        from .sd_playback import H265AccessUnits

        ps._sd_h265 = {
            "pt": None,
            "units": H265AccessUnits(),
            "recorder": ps.recorder,
            "dropped": 0,
        }
    # [ran, told the camera]: the second answers every later call.
    _aborted = [False, False]

    async def _abort_open() -> bool:
        """Undo everything this open holds when it cannot complete.

        One place instead of a copy at every failure exit: the MQTT
        thread's stop sentinel, the track tasks, the recorder (whose file
        was opened above and used to be left open), and the peer
        connection. Runs once: the gated entry point also calls it when
        the open ends by any exception, a cancellation included, because
        nothing between here and the return guards the signalling and ICE
        waits.

        Closing the peer connection is also what tells the camera: the RTCP
        BYE and DTLS close_notify a normal stop sends, so it frees its
        viewer slot at once instead of timing the session out. The cameras
        also take a webrtcDisconnectReq naming the peer id, which would do
        before DTLS is up too. The vendor's app never sends it, and whether
        the broker lets an account publish it is not known, so neither do we.
        Returns whether the camera could be told (_pc_reaches_the_camera),
        so the caller can say so.
        """
        if _aborted[0]:
            return _aborted[1]
        _aborted[0] = True
        _aborted[1] = _pc_reaches_the_camera(ps.pc)
        ps.outgoing_q.put_nowait(None)  # stop MQTT thread
        _cancel_track_tasks()
        if ps.recorder is not None:
            try:
                await ps.recorder.stop()
            except Exception:
                _LOGGER.debug(
                    "camera %s: swallowed exception in %s",
                    self.device_id,
                    "_abort_open",
                    exc_info=True,
                )
        await ps.pc.close()
        # An MP4 capture is converted after the camera is let go (see
        # recording.Mp4CopyRecorder); a failed open's is empty and only
        # removed.
        from .recording import TsCopyRecorder

        if isinstance(ps.recorder, TsCopyRecorder):
            await ps.recorder.wait_converted()
        return _aborted[1]

    ps._abort_open = _abort_open

    if ps._abort_holder is not None:
        ps._abort_holder.append(_abort_open)


async def _dtls_open_offer_and_answer(self, ps: _DtlsOpenState) -> None:
    """Phase of the DTLS open: offer_and_answer.

    Split out of ``_async_open_webrtc_stream_impl``; reads and writes the open's
    state through ``ps`` (a ``_DtlsOpenState``).
    """
    import re as _fp_strip_re
    import secrets as _secrets_psk_dtls

    try:
        offer = await ps.pc.createOffer()
        _gather_t0 = asyncio.get_running_loop().time()
        await ps.pc.setLocalDescription(offer)
    except BaseException:
        # createOffer/setLocalDescription can raise (an ICE gather that
        # cannot bind, a cancelled open); before this nothing cleaned up.
        await ps._abort_open()
        raise
    ps._status(
        "ICE gather (setLocalDescription) took "
        f"{(asyncio.get_running_loop().time() - _gather_t0) * 1000.0:.0f}ms"
        f" ({len(ps._pc_ice_servers)} local ICE server(s))"
    )
    _LOGGER.debug(
        "webrtc: SDP offer (first 500 chars):\n%s",
        mask_sdp_secrets(ps.pc.localDescription.sdp[:500]),
    )

    # Scope the A000088 high-port nomination fix to THIS DTLS camera's aioice
    # connection only. The build_request monkeypatch is process-global, but it
    # acts solely on connections carrying this tag - so SDES cameras and every
    # non-camera device are provably unaffected (they are never tagged).
    if not ps.use_sdes:
        try:
            _hp_xport = ps.pc.getTransceivers()[0].receiver.transport.transport
            _hp_conn = getattr(_hp_xport, "_connection", None)
            if _hp_conn is not None:
                _hp_conn._aidot_highport = True
                _LOGGER.debug("highport-fix: scoped to this DTLS camera connection")
        except Exception:
            _LOGGER.debug(
                "camera %s: swallowed exception in %s",
                self.device_id,
                "_dtls_open_offer_and_answer",
                exc_info=True,
            )

    _sdp = ps.pc.localDescription.sdp
    ps._status(
        f"SDP offer  m=video={_sdp_transport(_sdp, 'video')}"
        f"  m=audio={_sdp_transport(_sdp, 'audio')}"
    )
    _mlines = [ln for ln in _sdp.splitlines() if ln.startswith("m=")]
    ps._trace("SDP m-sections (%d): %s" % (len(_mlines), " | ".join(_mlines)))

    _seq = _ap_seq

    _offer_sdp = _dedup_bundle_candidates(
        _filter_sdp_candidates(
            _reorder_m_section_ice_attrs(
                _normalize_bundle_ice_credentials(
                    _upgrade_sctp(ps.pc.localDescription.sdp)
                )
            )
        )
    )
    # Strip a=fingerprint:sha-384 and sha-512 lines.  aiortc emits all three
    # algorithm fingerprints; the camera's KVS-derived DTLS validator picks
    # one and fails when it doesn't match (closes the handshake with
    # "Unexpected EOF" after we send our certificate).  Browser WebRTC sends
    # sha-256 only - verified from a recorded successful session on the
    # same A001513 camera.  Keep only sha-256 to mirror that behaviour.
    _offer_sdp = _fp_strip_re.sub(
        r"(?m)^a=fingerprint:sha-(?:384|512)[^\r\n]*\r?\n", "", _offer_sdp
    )
    _patched_mlines = [ln for ln in _offer_sdp.splitlines() if ln.startswith("m=")]
    ps._trace("Offer m-sections (patched): %s" % " | ".join(_patched_mlines))
    # Build IceServerList from available _ice_servers for inclusion in
    # webrtcReq.  The browser always sends IceServerList; without it some
    # camera firmware (e.g. LK.IPC.A001064) does not activate its ICE
    # agent and never sends STUN probes, causing ICE to time out.
    # Deduplicate by URI tuple - getIceConfigResp commonly returns the
    # same TURN server 8x (one entry per relay slot).  Sending all 8
    # bloats the webrtcReq payload past A001064's MQTT receive buffer.
    _ice_server_list: list = []
    _seen_uris: set = set()
    for _srv in ps._ice_servers:
        _uris = _srv.urls if isinstance(_srv.urls, list) else [_srv.urls]
        _key = tuple(_uris)
        if _key in _seen_uris:
            continue
        _seen_uris.add(_key)
        _entry: dict = {"Uris": _uris}
        if getattr(_srv, "username", None):
            _entry["Username"] = _srv.username
        if getattr(_srv, "credential", None):
            _entry["Password"] = _srv.credential
        _ice_server_list.append(_entry)

    # Use a CSPRNG: the PSK is media-keying material carried over signaling,
    # so it must not come from the predictable Mersenne-Twister (random).
    _psk_charset_dtls = "123456789abcdef"
    _psk_dtls = "".join(_secrets_psk_dtls.choice(_psk_charset_dtls) for _ in range(64))

    # Compress SDP for wPayload.offer.sdp.  encOffer=1 in the official
    # client signals "compact SDP" - the camera's parser only consumes
    # the lines kept by _compress_sdp_for_camera.  Sending the full
    # aiortc-generated SDP (~5 KB+ of extmap/rtcp-fb/ssrc/msid) overflows
    # A001064's MQTT receive buffer and the camera quickConn-resets the
    # broker session before processing the request.
    _compressed_offer_sdp = _compress_sdp_for_camera(_offer_sdp)
    if ps._sd_playback is not None:
        from .sd_playback import offer_with_h265

        # Name H265 next to H264: only then does a class 0/1 viewer get the
        # H265 track a recording held as H265 is sent on. aiortc never sees
        # it (_offer_video_pts below reads aiortc's own offer).
        _compressed_offer_sdp, _h265_pt = offer_with_h265(_compressed_offer_sdp)
        ps._status(f"SD playback: offered H265 as pt={_h265_pt}")

    webrtc_req_payload = ipc_envelope(
        "webrtcReq",
        ps.device_id,
        ps.user_id,
        ps._numeric_uid_raw,
        seq=_seq(),
        payload={
            # Browser-style nested fields - newer firmware (e.g. A001064)
            # parses payload.wPayload.peerid / payload.wPayload.offer and
            # requires IceServerList to activate its ICE agent.
            # HAR captures from the official AiDot web app confirm this is
            # the canonical format; flat fields are kept for older firmware.
            # wPayload.offer.sdp must carry the FULL SDP (not the
            # compressed form): the camera's compressed-answer codepath
            # appears to skip its fingerprint-fill step when fed a
            # compressed offer, returning a malformed
            # `a=fingerprint:sha-256 ` line with empty value that
            # aiortc then rejects with "not enough values to unpack".
            # The legacy flat payload.offer.sdp gets the COMPRESSED SDP
            # so the total request still fits under the camera's MQTT
            # receive buffer (~10 KB threshold; we want < ~7-8 KB).
            "wPayload": {
                "peerid": ps.peer_id,
                "sts": int(time.time() * 1000),
                "psk": _psk_dtls,
                "offer": {"type": ps.pc.localDescription.type, "sdp": _offer_sdp},
            },
            "IceServerList": _ice_server_list,
            # Legacy flat fields - older firmware parses payload.peerid directly.
            "peerid": ps.peer_id,
            "devId": ps.device_id,
            "offer": {
                "type": ps.pc.localDescription.type,
                "sdp": _compressed_offer_sdp,
            },
            "trackId": 0,
            # Decompiled reference app (tyrus/o.java) sets dstAddr=deviceId
            # for webrtcReq.
            "dstAddr": ps.device_id,
            "liveMqtt": 1,
            "encOffer": 1,
            # powerType/p2pCache: both fields are present on every webrtcReq
            # the reference app sends.  Defaults used here match the
            # fallback behaviour in the decompiled reference app when IPC
            # device info is unavailable.
            "powerType": ps._live_power_type,
            "p2pCache": ps._live_p2p_cache,
        },
    )
    ps.outgoing_q.put_nowait((ps.webrtc_req_topic, webrtc_req_payload))
    self._cold_phase("webrtcReq")
    ps._status(
        f"webrtcReq sent  peerid={ps.peer_id}"
        f"  IceServerListx{len(_ice_server_list)}"
        f"  payload={len(webrtc_req_payload)}B"
    )

    # Offer resend: our own deliberate divergence, NOT app parity (the "GAP B
    # parity" label in the status line below is historical).  An older APK was
    # read as re-publishing webrtcReq up to ~3x; in the current app the resend
    # timer is dead code - mSendOfferTimer (KVSWebRTCChannel.smali:175) is only
    # cancelled and nulled (:1892/:1900, :11887/:11897), never assigned a Timer -
    # so the app sends one offer per attempt.  We re-publish up to 2 more times,
    # ~15 s apart, when no webrtcResp arrives, targeting the "camera never
    # answered" loss.  Gated on answer_fut / camera_offer_fut, so it is a no-op
    # the instant the camera answers and cannot disturb the connect path.
    #
    # It helps only when the offer never reached the camera.  An A000088 that
    # has a session for this peer id drops a second offer for it, whatever its
    # seq and tst (firmware V1.05.09): if its ANSWER was lost, only the resend
    # at 30 s can work, once the camera has given that session up (20 s).  Not
    # a new open instead: that ends the first session, and some answers came
    # only after 30 s or more (13 of 118 opens, 2026-08-18).
    async def _resend_webrtcreq() -> None:
        for _ in range(2):  # up to 2 resends (3 total)
            await asyncio.sleep(15.0)
            if ps.answer_fut.done() or ps.camera_offer_fut.done():
                return
            try:
                _rs = json.loads(webrtc_req_payload)
                _rs["seq"] = _seq()
                _rs["tst"] = int(time.time() * 1000)
                ps.outgoing_q.put_nowait((ps.webrtc_req_topic, json.dumps(_rs)))
                ps._status("webrtcReq resent (no webrtcResp in 15 s - GAP B parity)")
            except Exception:
                return

    ps.track_tasks.append(asyncio.ensure_future(_resend_webrtcreq()))

    # Re-announce user presence now that the camera is confirmed awake
    # (it responded to livePlayReq).  The first user/connect was sent at
    # MQTT-setup time; this second send gives ICE-lite cameras a better
    # chance of pushing setDevAttrNotif with their LAN IP before the ICE
    # wait loop starts.  Replaces the invented getDevAttrReq.
    if not ps._cam_local_ip:
        ps.outgoing_q.put_nowait(
            (
                f"iot/v1/cb/{ps.user_id}/user/connect",
                json.dumps(
                    {
                        "service": "user",
                        "method": "connect",
                        "srcAddr": f"0.{ps.user_id}",
                        "payload": {"timestamp": _mqtt_timestamp()},
                    }
                ),
            )
        )

    # aiortc gathers every candidate inside setLocalDescription and never
    # emits "icecandidate", so there is nothing to trickle from here: our
    # candidates travel in the offer SDP. (A handler for that event lived
    # here for a year and never ran.)

    # Wait for EITHER webrtcResp (normal) OR webrtcReq from camera (role reversal).
    # Some firmware (e.g. LK.IPC.A001064) responds to our offer by sending back
    # its own webrtcReq (counter-offer) instead of a webrtcResp answer.
    #
    # Also include webrtc_req_echo_fut: for "echo-only" cameras (e.g.
    # LK.IPC.A001064) the broker echo of our webrtcReq is the camera's ONLY
    # signal - no separate webrtcResp or non-echo webrtcReq ever arrives.
    # If only the echo fires we do a brief secondary wait; if still no real
    # response we synthesise camera_offer_fut from the echo SDP so the
    # existing role-reversal path can proceed (it already handles mirrored
    # ICE credentials - see comment below at "Observed behaviour").
    #
    # Note: _patch_answer_mid2_for_aiortc is no longer needed.  With 3-section
    # SDP the camera's answer mid:1=H264 video and mid:2=datachannel - aiortc
    # accepts both without patching.
    # Initial signaling wait: poll so we can also notice a quickConn reset
    # that arrives BEFORE any of the three signaling futures fire.  Some
    # firmware (LK.IPC.A001064 with isDTLS=0/enableSdes=1) drops the MQTT
    # session immediately on receiving our DTLS webrtcReq - neither echoes
    # it back nor sends a webrtcResp - and only re-subscribes ~3 s later.
    # Without re-publishing webrtcReq + ICE candidates after the reconnect,
    # the camera silently ignores the original request and we time out.
    _init_done: set = set()
    _init_pending: set = {
        ps.answer_fut,
        ps.camera_offer_fut,
        ps.webrtc_req_echo_fut,
        ps.terminal_error_fut,
    }
    _init_deadline = asyncio.get_running_loop().time() + ps.timeout
    _init_reconnect_resends = 0
    while asyncio.get_running_loop().time() < _init_deadline:
        _init_remaining = _init_deadline - asyncio.get_running_loop().time()
        _init_done, _init_pending = await asyncio.wait(
            _init_pending,
            timeout=min(1.0, max(0.01, _init_remaining)),
            return_when=asyncio.FIRST_COMPLETED,
        )
        if _init_done:
            break
        if ps.camera_reconnect_ev.is_set() and _init_reconnect_resends < 2:
            ps.camera_reconnect_ev.clear()
            _init_reconnect_resends += 1
            ps._status(
                f"camera quickConn-reset before signaling reply"
                f" (resend {_init_reconnect_resends})"
                " - re-sending DTLS webrtcReq"
            )
            await asyncio.sleep(1.5)  # let camera re-subscribe to MQTT
            ps.outgoing_q.put_nowait((ps.webrtc_req_topic, webrtc_req_payload))
    _rr_done, _rr_pending = _init_done, _init_pending

    async def _raise_if_refused(pending: set) -> None:
        # GAP D on the DTLS path: the camera said -50002/-50015. Before
        # this the refusal was only read when nothing else had answered,
        # so with the broker's echo in hand the open ran into a 30 s ICE
        # wait and failed as a timeout, and the loop retried a camera
        # that had said no.  Checked after the first wait and after each
        # echo-reversal wait, which keep the refusal in their wait set.
        if not ps.terminal_error_fut.done():
            return
        _code, _desc = ps.terminal_error_fut.result()
        ps._status(f"camera refused: ack {_code} {_desc} - terminal, not retrying")
        for _f in pending:
            if _f is not ps.terminal_error_fut:
                _f.cancel()
        await ps._abort_open()
        raise AidotCameraBusy(_code, _desc)

    await _raise_if_refused(_rr_pending)
    _rr_pending.discard(ps.terminal_error_fut)
    _rr_done.discard(ps.terminal_error_fut)

    # Echo-reversal path: echo arrived but no proper response yet.
    # Poll up to 20 s for a real webrtcResp; handle camera quickConn resets
    # by re-sending webrtcReq + ICE candidates so the camera gets a fresh offer.
    # LK.IPC.A001064: SDES path (run before us) poisons its session; camera
    # resets (quickConn=1) on receiving our DTLS webrtcReq, then comes back
    # clean after ~3-5 s.  Re-sending the offer after reconnect gets the
    # camera to respond with its real DTLS answer in ~242 ms.
    _rr_echo_only = (
        False  # True only for cameras that echo but never send a real webrtcResp
    )
    if (
        ps.webrtc_req_echo_fut in _rr_done
        and ps.answer_fut not in _rr_done
        and ps.camera_offer_fut not in _rr_done
    ):
        ps._status("webrtcReq echo received - waiting for camera webrtcResp...")
        _rr_secondary_limit = 20.0
        _rr_secondary_deadline = asyncio.get_running_loop().time() + _rr_secondary_limit
        _rr_done2: set = set()
        # {answer_fut, camera_offer_fut}, plus the refusal: the broker's
        # echo usually lands first, and a camera that refuses after it
        # must end the open here rather than at role reversal or ICE.
        _rr_pending2 = _rr_pending | {ps.terminal_error_fut}
        _rr_reconnect_resends = 0
        while asyncio.get_running_loop().time() < _rr_secondary_deadline:
            _remaining = _rr_secondary_deadline - asyncio.get_running_loop().time()
            _rr_done2, _rr_pending2 = await asyncio.wait(
                _rr_pending2,
                timeout=min(1.0, max(0.01, _remaining)),
                return_when=asyncio.FIRST_COMPLETED,
            )
            if _rr_done2:
                break  # Real response arrived
            # Camera quickConn reset: came back clean, needs a fresh offer.
            if ps.camera_reconnect_ev.is_set() and _rr_reconnect_resends < 2:
                ps.camera_reconnect_ev.clear()
                _rr_reconnect_resends += 1
                ps._status(
                    f"camera reconnected during webrtcResp wait"
                    f" (resend {_rr_reconnect_resends})"
                    " - re-sending webrtcReq + ICE candidates"
                )
                await asyncio.sleep(1.5)  # let camera re-subscribe
                ps.outgoing_q.put_nowait((ps.webrtc_req_topic, webrtc_req_payload))
        await _raise_if_refused(_rr_pending2)
        if _rr_done2:
            # Real response arrived - proceed normally
            _rr_done, _rr_pending = _rr_done2, _rr_pending2
        else:
            # No real webrtcResp in 20 s.  Camera (e.g. LK.IPC.A001064) is
            # likely still in its prior SDES session (SDES webrtcReq was sent
            # before us; camera waits ~25-30 s for a webrtcResp that never
            # comes).  Re-send DTLS webrtcReq now and wait another 20 s;
            # once the SDES session clears the camera answers in ~242 ms.
            ps._status(
                "echo-reversal: no real webrtcResp after 20 s"
                " - re-sending DTLS webrtcReq (camera clearing SDES session)"
            )
            ps.outgoing_q.put_nowait((ps.webrtc_req_topic, webrtc_req_payload))

            _rr_ext_limit = 20.0
            _rr_ext_deadline = asyncio.get_running_loop().time() + _rr_ext_limit
            _rr_done3: set = set()
            _rr_reconnect_ext = 0
            while asyncio.get_running_loop().time() < _rr_ext_deadline:
                _ext_rem = _rr_ext_deadline - asyncio.get_running_loop().time()
                _rr_done3, _rr_pending2 = await asyncio.wait(
                    _rr_pending2,
                    timeout=min(1.0, max(0.01, _ext_rem)),
                    return_when=asyncio.FIRST_COMPLETED,
                )
                if _rr_done3:
                    break
                if ps.camera_reconnect_ev.is_set() and _rr_reconnect_ext < 2:
                    ps.camera_reconnect_ev.clear()
                    _rr_reconnect_ext += 1
                    ps._status(
                        f"camera reconnected (extended wait, resend {_rr_reconnect_ext})"
                        " - re-sending DTLS webrtcReq"
                    )
                    await asyncio.sleep(1.5)
                    ps.outgoing_q.put_nowait((ps.webrtc_req_topic, webrtc_req_payload))
            await _raise_if_refused(_rr_pending2)

            if _rr_done3:
                # Camera finally answered - proceed via normal path
                _rr_done, _rr_pending = _rr_done3, _rr_pending2
            else:
                # Still no response after ~40 s total.  Last-resort role-reversal.
                _rr_echo_only = True
                ps._status(
                    "echo-reversal: no real webrtcResp after extended wait"
                    " - role-reversal as last resort"
                )
                ps.camera_offer_fut.set_result(ps.webrtc_req_echo_fut.result())
                _rr_done = {ps.camera_offer_fut}
                _rr_pending = _rr_pending2
        # The refusal future is read again below; never cancel it.
        _rr_pending.discard(ps.terminal_error_fut)

    for _f in _rr_pending:
        _f.cancel()

    if not _rr_done:
        # GAP D: distinguish a TERMINAL refusal (camera said -50002/-50015) from a
        # generic no-answer. A terminal refusal must NOT be retried.
        await _raise_if_refused(set())
        ps._status(f"no webrtcResp in {ps.timeout}s")
        await ps._abort_open()
        raise AidotNoWebrtcAnswer(
            f"async_open_webrtc_stream: no webrtcResp received within {ps.timeout}s"
            + _SILENT_REFUSALS
        )

    # Stored webrtcResp + ICE candidate payloads for reconnect re-send.
    # Set in the role-reversal block; consumed in the ICE wait loop when the
    # camera sends device/connect (quickConn reconnect) during ICE checking.
    ps._rr_webrtc_resp_topic = ""
    ps._rr_webrtc_resp_payload = ""
    ps._rr_ice_payloads = []  # list of (topic, json_str) tuples
    # How many answer sections came from a mid other than the offer's. Set
    # by the normal path's rebuild below; declared here so the ICE wait can
    # read it whichever path ran.
    _shifted_picks = 0
    # True only when the camera ADDED a section, which is the shape the
    # ICE cap was measured against.
    ps._answer_inserted = False

    if ps.camera_offer_fut in _rr_done and ps.answer_fut not in _rr_done:
        # ---- ROLE REVERSAL path (e.g. LK.IPC.A001064) ---------------------- #
        # Camera sent webrtcReq (its offer) instead of webrtcResp.
        # Protocol: we send webrtcResp (our answer to the camera's counter-offer),
        # then the camera sends its real second webrtcResp (captured in
        # second_answer_fut, ignored here - ICE timing).
        # We call setRemoteDescription NOW using a synthetic answer built from
        # pc.localDescription.sdp (for correct codec PTs) but patched with the
        # camera's own ICE credentials from the counter-offer (so aioice can
        # authenticate the camera's incoming STUN binding requests).
        ps._status(
            "camera sent webrtcReq (role reversal) - answering and sending webrtcResp"
        )
        # ---- Fingerprint bypass for echo-reversal --------------------------- #
        # The camera echoes our fingerprint in its SDP.  When the camera
        # (DTLS active/client) presents its own self-signed certificate during
        # the handshake, aiortc's _validate_peer_identity would compare the
        # camera's cert digest against our echoed fingerprint -> always fails,
        # leaving the DTLS transport in State.FAILED and producing 0 frames.
        #
        # Patch each DTLS transport to overwrite the stored fingerprint with
        # the camera's actual certificate digest so verification always succeeds.
        # This must be applied before the DTLS handshake starts (i.e. before
        # ICE connects), but does NOT require setRemoteDescription first.
        import types as _types

        try:
            from aidot_cameras._vendor.aiortc.rtcdtlstransport import (
                RTCDtlsFingerprint as _RRFp,
                certificate_digest as _rr_cert_fp,
            )

            # Certificate pinning. The camera echoes OUR fingerprint in its
            # SDP, so signaling carries no trustworthy value to verify the
            # camera against. AIDOT_DTLS_PINNED_FP pins one sha-256
            # fingerprint for the process; otherwise each camera's own
            # certificate is learned and then pinned (camera/dtls_pins.py).
            # Under either pin a mismatching cert fails the handshake.
            _pinned_fp, _pin_store = _dtls_pin_in_play(self)
            _accept_camera_cert = _dtls_peer_check(
                self, _RRFp, _rr_cert_fp, _pinned_fp, _pin_store
            )

            for _rr_tc in ps.pc.getTransceivers():
                _rr_tc.receiver.transport._validate_peer_identity = _types.MethodType(
                    _accept_camera_cert, _rr_tc.receiver.transport
                )
            ps._status(
                "role-reversal fingerprint bypass applied"
                f" ({len(ps.pc.getTransceivers())} transceivers)"
            )
        except Exception as _rr_fp_exc:
            ps._status(f"role-reversal fingerprint bypass skipped: {_rr_fp_exc}")
        # ---- Early setRemoteDescription from camera's counter-offer ---------- #
        # The camera starts STUN probing as soon as it receives our webrtcResp +
        # iceCandidateReq.  If we wait for second_answer_fut (up to 8 s) before
        # calling setRemoteDescription, the camera's initial binding checks may
        # expire before aiortc's ICE agent starts - leaving ICE stuck in
        # "checking" indefinitely.  Instead, call setRemoteDescription NOW with
        # a synthetic answer (built from our local offer but with the camera's
        # ICE credentials injected).  aiortc enters ICE "checking" immediately;
        # when the camera's STUN probes arrive after iceCandidateReq, aioice
        # creates peer-reflexive candidates and ICE connects.
        import re as _rr_re

        # Extract camera's ICE credentials from its counter-offer.
        # Observed behaviour for LK.IPC.A001064: the camera echoes our ICE
        # credentials exactly (ufrag/pwd are identical in both the counter-offer
        # and the real second answer).  The substitution below is therefore a
        # no-op in practice for this model, but is kept for correctness in case
        # a future firmware version uses its own credentials.  Without the
        # substitution, any camera that does generate different credentials would
        # cause every STUN probe to fail auth -> ICE stuck checking.
        _cam_counter_sdp = (ps.camera_offer_fut.result() or {}).get("sdp", "")
        _cam_ice_ufrag: str | None = None
        _cam_ice_pwd: str | None = None
        for _rr_cln in _cam_counter_sdp.splitlines():
            if _rr_cln.startswith("a=ice-ufrag:") and _cam_ice_ufrag is None:
                _cam_ice_ufrag = _rr_cln.strip()
            if _rr_cln.startswith("a=ice-pwd:") and _cam_ice_pwd is None:
                _cam_ice_pwd = _rr_cln.strip()
        # Use pc.localDescription.sdp (the unpatched aiortc offer) as the
        # synthetic answer base so the codec list matches aiortc's internal state
        # (VP8/H264 PT=97-102 for all m-sections, no PT=103=H265).
        _rr_synth_sdp = ps.pc.localDescription.sdp
        _rr_synth_sdp = _normalize_bundle_ice_credentials(_rr_synth_sdp)
        # Strip our own local ICE candidates - they are useless as "remote"
        # candidates for the answer.  aioice will discover peer-reflexive
        # candidates when the camera probes after iceCandidateReq.
        _rr_synth_sdp = _rr_re.sub(r"a=candidate:[^\r\n]*\r?\n", "", _rr_synth_sdp)
        _rr_synth_sdp = _rr_synth_sdp.replace("a=end-of-candidates\r\n", "").replace(
            "a=end-of-candidates\n", ""
        )
        # Strip local SSRC lines - they belong to our own transceivers and must
        # not appear as remote sender SSRCs.  Removing them lets aiortc accept
        # incoming RTP from the camera regardless of its actual SSRC.
        _rr_synth_sdp = _rr_re.sub(
            r"a=ssrc(?:-group)?:[^\r\n]*\r?\n", "", _rr_synth_sdp
        )
        # Replace our local ICE credentials with the camera's so aioice
        # authenticates the camera's STUN probes correctly.
        if _cam_ice_ufrag:
            _rr_synth_sdp = _rr_re.sub(
                r"a=ice-ufrag:[^\r\n]*", _cam_ice_ufrag, _rr_synth_sdp
            )
        if _cam_ice_pwd:
            _rr_synth_sdp = _rr_re.sub(
                r"a=ice-pwd:[^\r\n]*", _cam_ice_pwd, _rr_synth_sdp
            )
        # Camera sends media to us -> its answer direction is sendonly.
        _rr_synth_sdp = _rr_synth_sdp.replace("a=recvonly\r\n", "a=sendonly\r\n")
        # DTLS setup role depends on whether the camera is echo-only or real-reversal.
        # Echo-only (e.g. LK.IPC.A001064): camera never sends its own webrtcResp, so
        # we cannot know its DTLS preference.  We declare setup:passive in our
        # webrtcResp, making the camera DTLS active/ICE-controlling.  The camera then
        # allocates a TURN relay and sends iceCandidateReq -> ICE connects via relay.
        # Tell aiortc the remote is DTLS active so aiortc becomes passive/server.
        # RFC 5763: remote=active -> local=passive (server).
        #
        # Real role-reversal (camera sent setup:passive in its second webrtcResp):
        # we send setup:active so we are DTLS client and initiate the ClientHello.
        # Tell aiortc the remote is passive so aiortc becomes active/client.
        # RFC 5763: remote=passive -> local=active (client).
        _rr_synth_sdp = _rr_synth_sdp.replace(
            "a=setup:actpass\r\n",
            "a=setup:active\r\n" if _rr_echo_only else "a=setup:passive\r\n",
        )
        try:
            await ps.pc.setRemoteDescription(
                ps.RTCSessionDescription(sdp=_rr_synth_sdp, type="answer")
            )
            _install_sd_h265_tap(ps.pc, ps._sd_h265, ps._status)
            ps._status(
                "role-reversal: setRemoteDescription from counter-offer"
                " - ICE now checking"
            )
        except Exception as _rr_srd_exc:
            ps._status(
                f"role-reversal: early setRemoteDescription failed: {_rr_srd_exc}"
            )
            await ps._abort_open()
            raise AidotNegotiationFailed(
                f"async_open_webrtc_stream: setRemoteDescription failed: {_rr_srd_exc}"
            ) from _rr_srd_exc
        # APK parity: do NOT pre-seed cam_ip_q for synthetic candidate injection
        # (that injection is removed below).  We rely only on the camera's REAL
        # candidates - TURN relay + the camera's second webrtcResp SDP
        # (second_answer_fut) + the iceCandidateReq trickle - exactly as the
        # official app does (verbatim addIceCandidate, no fabricated candidates).

        # Send webrtcResp so the camera knows our DTLS fingerprint and ICE params.
        # setup value is role-dependent (see comment above the synth-SDP replace):
        #   echo-only  -> setup:passive (we are DTLS server; camera is DTLS client/
        #                               ICE-controlling; camera allocates relay and
        #                               sends iceCandidateReq -> ICE via TURN relay)
        #   real-reversal -> setup:active (we initiate DTLS ClientHello after ICE)
        # aiortc generates SDPs with \r\n so a simple replace is safe here.
        _rr_setup_val = "passive" if _rr_echo_only else "active"
        _rr_answer_sdp = _normalize_bundle_ice_credentials(
            ps.pc.localDescription.sdp.replace(
                "a=setup:actpass\r\n", f"a=setup:{_rr_setup_val}\r\n"
            )
        )
        _webrtc_resp_topic = f"iot/v1/s/{ps.user_id}/IPC/webrtcResp"
        _webrtc_resp_payload = ipc_envelope(
            "webrtcResp",
            ps.device_id,
            ps.user_id,
            ps._numeric_uid_raw,
            seq=_seq(),
            payload={
                "peerid": ps.peer_id,
                "devId": ps.device_id,
                "answer": {"type": "answer", "sdp": _rr_answer_sdp},
                "trackId": 0,
                "dstAddr": ps.device_id,
                # wPayload mirrors the webrtcReq format.  Newer firmware
                # (e.g. LK.IPC.A001064) parses wPayload.answer.sdp to
                # extract our ICE credentials and candidates; without this
                # the camera cannot form valid STUN binding requests and
                # never initiates ICE connectivity checks -> ICE closed.
                "wPayload": {
                    "peerid": ps.peer_id,
                    "answer": {"type": "answer", "sdp": _rr_answer_sdp},
                },
            },
        )
        ps.outgoing_q.put_nowait((_webrtc_resp_topic, _webrtc_resp_payload))
        # Save for potential reconnect re-send in the ICE wait loop.
        ps._rr_webrtc_resp_topic = _webrtc_resp_topic
        ps._rr_webrtc_resp_payload = _webrtc_resp_payload
        ps._status(f"webrtcResp sent (role-reversal answer, setup={_rr_setup_val})")

        # Re-announce ALL our gathered ICE candidates (host + srflx/prflx) after
        # sending webrtcResp.  The @pc.on("icecandidate") callbacks fired during
        # ICE gathering (possibly before the camera's MQTT session was ready to
        # process them).  We resend here to ensure the camera sees every candidate
        # at the right time so it can initiate STUN checks against us.
        #
        # Key fix: the previous version only sent the first private-LAN host
        # candidate (e.g. 192.0.2.175), which is unreachable from a remote
        # camera.  We now send ALL gathered candidates including server-reflexive
        # ones (e.g. 198.51.100.30 public IP) so a remote camera can reach us
        # even when NAT traversal without TURN is possible.
        _rr_local_sdp = ps.pc.localDescription.sdp
        _rr_ice_topic = f"iot/v1/s/{ps.user_id}/IPC/iceCandidateReq"
        _rr_cand_count = 0
        _rr_cur_midx = -1
        for _rr_ln in _rr_re.split(r"\r?\n", _rr_local_sdp):
            if _rr_ln.startswith("m="):
                _rr_cur_midx += 1
                if (
                    _rr_cur_midx > 1
                ):  # only mid:0 audio, mid:1 video (skip mid:2 datachannel)
                    break
            elif _rr_ln.startswith("a=candidate:") and _rr_cur_midx >= 0:
                # Skip loopback candidates (unreachable from any remote peer).
                _rr_cip_m = _rr_re.search(r"a=candidate:\S+ \d+ \w+ \d+ (\S+)", _rr_ln)
                if _rr_cip_m:
                    _rr_cip = _rr_cip_m.group(1)
                    if _rr_cip.startswith("127.") or _rr_cip == "::1":
                        continue
                # Convert SDP attribute form (a=candidate:...) to MQTT form
                # (candidate:...) - the leading "a=" is an SDP-layer decoration.
                _rr_cand_str = "candidate:" + _rr_ln.split("a=candidate:", 1)[-1]
                _rr_cand_obj = {
                    "candidate": _rr_cand_str,
                    "sdpMid": str(_rr_cur_midx),
                    "sdpMLineIndex": _rr_cur_midx,
                }
                _rr_ice_json = ipc_envelope(
                    "iceCandidateReq",
                    ps.device_id,
                    ps.user_id,
                    ps._numeric_uid_raw,
                    seq=_seq(),
                    payload={
                        "dstAddr": ps.device_id,
                        "wPayload": {
                            "peerid": ps.peer_id,
                            "candidate": _rr_cand_obj,
                        },
                        "peerid": ps.peer_id,
                        "devId": ps.device_id,
                        "candidate": _rr_cand_obj,
                    },
                )
                ps.outgoing_q.put_nowait((_rr_ice_topic, _rr_ice_json))
                ps._rr_ice_payloads.append((_rr_ice_topic, _rr_ice_json))
                _rr_cand_count += 1
        ps._status(
            f"iceCandidateReq sent (role-reversal, post-webrtcResp,"
            f" {_rr_cand_count} candidates)"
        )

    else:
        # ---- NORMAL path: camera sent webrtcResp ---------------------------- #
        answer = ps.answer_fut.result()
        _ans_sdp = answer["sdp"]
        if ps._sd_h265 is not None:
            from .sd_playback import answer_h265_pt

            ps._sd_h265["pt"] = answer_h265_pt(_ans_sdp)
            from .sd_playback import answer_h265_parameter_sets

            ps._sd_h265["units"].parameter_sets = answer_h265_parameter_sets(
                _ans_sdp, ps._sd_h265["pt"]
            )
            ps._status(
                "SD playback: the answer names H265 as pt=%s" % ps._sd_h265["pt"]
                if ps._sd_h265["pt"] is not None
                else "SD playback: the answer names no H265 rtpmap - the tap"
                " will take the first unrouted H265 payload type"
            )
        _ans_mlines = [ln for ln in _ans_sdp.splitlines() if ln.startswith("m=")]
        ps._status(
            f"webrtcResp received - m=video={_sdp_transport(_ans_sdp, 'video')}"
            f"  m=audio={_sdp_transport(_ans_sdp, 'audio')}"
        )
        ps._status(
            "Answer m-sections (%d): %s" % (len(_ans_mlines), " | ".join(_ans_mlines))
        )
        # Log negotiated direction per m-section so we can see whether
        # camera renegotiated audio sendrecv->sendonly (or kept sendrecv).
        # Also expose ssrc/msid lines - useful when diagnosing why media
        # doesn't flow even though signaling completes.
        try:
            _ans_dirs = []
            _cur_mid = None
            for _ln in _ans_sdp.splitlines():
                if _ln.startswith("m="):
                    _cur_mid = _ln.split()[0][2:]  # "audio", "video", "application"
                elif _ln.startswith("a=mid:"):
                    _cur_mid = f"{_cur_mid}/mid={_ln[6:]}"
                elif _ln in (
                    "a=sendrecv",
                    "a=sendonly",
                    "a=recvonly",
                    "a=inactive",
                ):
                    _ans_dirs.append(f"{_cur_mid}={_ln[2:]}")
            ps._status(f"Answer m-section directions: {_ans_dirs}")
        except Exception as _ans_dir_exc:
            ps._status(f"Answer m-section direction log failed: {_ans_dir_exc}")

        # ---- Fingerprint placeholder + bypass -------------------------------- #
        # A001064 (and family) returns answer SDP with empty
        # ``a=fingerprint:sha-256 `` lines (template not filled in by the
        # camera's compressed-answer codepath; behaviour is identical
        # whether we send a compressed or uncompressed offer in
        # wPayload).  aiortc's SDP parser then fails at the empty value
        # with "not enough values to unpack".  Substitute a placeholder
        # 32-byte zero fingerprint so the parse succeeds, then patch
        # _validate_peer_identity on each DTLS transport so the actual
        # camera certificate is accepted at handshake time (same pattern
        # used in the role-reversal branch above).  With no fingerprint in
        # signaling, the certificate is checked against the camera's pin
        # (AIDOT_DTLS_PINNED_FP, or its learned pin; camera/dtls_pins.py).
        import re as _fp_re

        _ZERO_FP = ":".join(["00"] * 32)
        _ans_sdp_patched, _fp_subs = _fp_re.subn(
            r"(?m)^(a=fingerprint:sha-256)\s*$",
            rf"\1 {_ZERO_FP}",
            _ans_sdp,
        )
        if _fp_subs:
            ps._status(
                f"answer SDP: filled in {_fp_subs} empty"
                " a=fingerprint:sha-256 line(s) with placeholder"
            )
            _ans_sdp = _ans_sdp_patched

        # ---- Rebuild answer m-sections to match offer's mid+kind ------------ #
        # A001064 firmware violates RFC 3264 section 6 in three observed ways:
        #   1. Drops rejected m-sections entirely instead of port=0.
        #   2. Replaces a rejected section with a different KIND (e.g.
        #      datachannel -> second video for H265).
        #   3. Adds m-sections for kinds we never offered (e.g. extra
        #      H265 video at mid:2 when offer was audio+video only).
        # aiortc enforces strict count + kind match.  Rebuild the answer
        # by walking the offer's mid order: for each offer mid take the
        # answer's matching same-kind section if present, otherwise
        # synthesise a rejected (port=0) stub.  Answer mids not in the
        # offer are dropped.  Result has exactly the same mid order +
        # kind sequence as the offer.
        # Use _offer_sdp (the sent offer with injected H265 mid:2 + DC mid:3)
        # to drive the rebuild, NOT pc.localDescription.sdp which only has
        # 3 sections (audio/H264/DC at mids 0/1/2 without H265).  This gives
        # _offer_mids=['0','1','2','3'] matching the camera's 4-section answer.
        _offer_mids: list = []
        _offer_kinds: dict = {}
        _cur_kind: str = ""
        for _ln in _offer_sdp.splitlines():
            if _ln.startswith("m="):
                _cur_kind = _ln.split(" ", 1)[0][2:]  # audio/video/application
            elif _ln.startswith("a=mid:"):
                _mid = _ln[len("a=mid:") :].strip()
                _offer_mids.append(_mid)
                _offer_kinds[_mid] = _cur_kind

        # Split answer into header (pre-first-m=) + per-section blocks.
        # Each section block runs from its m= line through the line
        # before the next m= (or end-of-SDP).
        def _first_attr(_sdp: str, _attr: str) -> str:
            for _ln2 in _sdp.splitlines():
                if _ln2.startswith(_attr):
                    return _ln2
            return ""

        _ice_ufrag_ln = _first_attr(_ans_sdp, "a=ice-ufrag:")
        _ice_pwd_ln = _first_attr(_ans_sdp, "a=ice-pwd:")
        _fp_ln = _first_attr(_ans_sdp, "a=fingerprint:")
        _setup_ln = _first_attr(_ans_sdp, "a=setup:")

        _ans_lines = _ans_sdp.splitlines()
        _ans_sections: dict = {}  # mid -> list[str] of section's lines
        _ans_header: list = []
        _cur_block: list = []
        _cur_mid: str = ""
        _cur_block_kind: str = ""
        _seen_first_m = False

        def _flush():
            if _cur_block and _cur_mid:
                _ans_sections[_cur_mid] = (_cur_block_kind, list(_cur_block))

        for _ln in _ans_lines:
            if _ln.startswith("m="):
                _flush()
                _seen_first_m = True
                _cur_block = [_ln]
                _cur_mid = ""
                _cur_block_kind = _ln.split(" ", 1)[0][2:]
            elif not _seen_first_m:
                _ans_header.append(_ln)
            else:
                _cur_block.append(_ln)
                if _ln.startswith("a=mid:"):
                    _cur_mid = _ln[len("a=mid:") :].strip()
        _flush()

        _stub = functools.partial(
            answer_section_stub, _ice_ufrag_ln, _ice_pwd_ln, _fp_ln, _setup_ln
        )

        # PTs we assigned to H265 in _replace_mid2_codecs_with_h265.
        # If the camera answers a video section using only these PTs,
        # aiortc fails with "Failed to set remote video description send
        # parameters" because H265 is not in its codec registry.  Stub
        # those sections so aiortc sees port=0/inactive for H265 - we
        # still benefit from the camera negotiating H265 (it proves the
        # 4-section BUNDLE is aligned) but we only decode H264 and audio.
        # Our offer's video payload types, used both here (to tell the
        # camera's real video answer from an H265 section it added) and
        # again by _aiortc_answer below.
        _offer_video_pts: set = set()
        for _ol in _offer_sdp.splitlines():
            if _ol.startswith("m=video"):
                _offer_video_pts = set(_ol.split()[3:])
                break

        _rebuilt: list = list(_ans_header)
        _kept_count = 0
        _stub_count = 0
        _dropped_mids: list = []
        _claimed_ans_mids: set = set()
        _rejected_mids: set = set()  # mids whose stub has port=0 (excluded from BUNDLE)
        for _m in _offer_mids:
            _expected_kind = _offer_kinds[_m]
            # Same mid first, then kind + payload-type overlap.  This camera
            # sometimes adds an H265 video section at mid 0 and shifts every
            # later mid by one; matching on mid alone then puts H265 in our
            # video slot (hard setRemoteDescription failure) or mismatches
            # every kind at once (reads as declined media).  See
            # select_answer_section.
            _pick = select_answer_section(
                _m,
                _expected_kind,
                _ans_sections,
                _offer_video_pts,
                _claimed_ans_mids,
            )
            if _pick is not None:
                _claimed_ans_mids.add(_pick[0])
                if _pick[0] != _m:
                    _shifted_picks += 1
                    ps._status(
                        f"answer mid {_pick[0]} taken for offer mid {_m}"
                        f" ({_expected_kind}): the camera shifted its mids"
                    )
            _ans_kind = _expected_kind if _pick is not None else ""
            _ans_block = list(_pick[1]) if _pick is not None else []
            if _pick is not None and _pick[0] != _m:
                # Renumber to the slot it now occupies. _aiortc_answer
                # renumbers again downstream, but leaving a section
                # carrying another slot's a=mid inside _rebuilt would make
                # the intermediate SDP disagree with its own BUNDLE line.
                _ans_block = [
                    f"a=mid:{_m}" if _bl.startswith("a=mid:") else _bl
                    for _bl in _ans_block
                ]
            if _ans_block and _ans_kind == _expected_kind:
                _rebuilt.extend(_ans_block)
                _kept_count += 1
            else:
                _s = _stub(_m, _expected_kind)
                _rebuilt.extend(_s)
                _stub_count += 1
                if _s and _s[0].split()[1] == "0":
                    _rejected_mids.add(_m)
        # Sections the walk never took. An INSERTED section (the camera's
        # H265 one) ends up here; a dropped-and-renumbered answer leaves
        # nothing. That is what separates the shape the ICE cap was
        # measured on from the one it was not - see
        # answer_inserted_a_section.
        _unclaimed_ans_mids = [
            _am for _am in _ans_sections if _am not in _claimed_ans_mids
        ]
        ps._answer_inserted = answer_inserted_a_section(
            shifted_sections=_shifted_picks,
            unclaimed_answer_mids=len(_unclaimed_ans_mids),
        )
        _dropped_mids.extend(_unclaimed_ans_mids)

        if _stub_count or _dropped_mids:
            ps._status(
                f"answer SDP rebuilt: kept={_kept_count}"
                f" stubbed={_stub_count} dropped={_dropped_mids}"
                f" (offer mids={_offer_mids})"
                + (
                    f" rejected_from_bundle={sorted(_rejected_mids)}"
                    if _rejected_mids
                    else ""
                )
            )

        # Fix a=group:BUNDLE: use offer mid order but exclude port=0 (rejected)
        # stubs.  RFC 8843 prohibits rejected m-sections in BUNDLE; aiortc
        # raises "Failed to set remote video description send parameters"
        # when a port=0 section is in the BUNDLE group.
        _bundle_mids = [m for m in _offer_mids if m not in _rejected_mids]
        _rebuilt2: list = []
        _bundle_replaced = False
        for _ln in _rebuilt:
            if _ln.startswith("a=group:BUNDLE") and not _bundle_replaced:
                _rebuilt2.append("a=group:BUNDLE " + " ".join(_bundle_mids))
                _bundle_replaced = True
            else:
                _rebuilt2.append(_ln)
        _ans_sdp = "\r\n".join(_rebuilt2) + "\r\n"

        # Apply DTLS cert bypass - always, whenever we patched
        # fingerprints (camera's empty-fingerprint quirk applies on
        # every webrtcResp from this firmware family).
        # Install our peer-cert validator when EITHER the camera's empty-
        # fingerprint quirk needs the workaround (_fp_subs) OR a pin is in
        # play (AIDOT_DTLS_PINNED_FP, or the camera's learned pin). Pinning
        # must be enforced even when the camera sent a REAL fingerprint: that
        # fingerprint rides attacker-influenceable signaling, so a MITM can
        # present a well-formed value matching its own cert and aiortc's
        # native check would pass. Gating the pin on _fp_subs (empty-
        # fingerprint only) left it silently inert for cameras that present a
        # real fingerprint.
        _np_pinned_fp, _np_pin_store = _dtls_pin_in_play(self)
        if _fp_subs or _np_pinned_fp or _np_pin_store is not None:
            import types as _np_types

            try:
                from aidot_cameras._vendor.aiortc.rtcdtlstransport import (
                    RTCDtlsFingerprint as _NPFp,
                    certificate_digest as _np_cert_fp,
                )

                _np_accept_cam_cert = _dtls_peer_check(
                    self,
                    _NPFp,
                    _np_cert_fp,
                    _np_pinned_fp,
                    _np_pin_store,
                    verify_signaled=not _fp_subs,
                )

                # Diag: log PC/ICE state at patch-application time so we
                # can see whether DTLS handshake has *already* started by
                # the time we install the bypass (some aiortc versions
                # kick off DTLS during setRemoteDescription itself).
                ps._status(
                    "fingerprint bypass: pre-patch"
                    f" pc.connectionState={ps.pc.connectionState}"
                    f" pc.iceConnectionState={ps.pc.iceConnectionState}"
                )
                for _np_idx, _np_tc in enumerate(ps.pc.getTransceivers()):
                    _np_dtls = _np_tc.receiver.transport
                    _np_ice = _np_dtls.transport
                    _np_pre_vpi = getattr(
                        getattr(_np_dtls, "_validate_peer_identity", None),
                        "__qualname__",
                        "missing",
                    )
                    ps._trace(
                        f"  patch[{_np_idx}] id(dtls)={id(_np_dtls)}"
                        f" id(ice)={id(_np_ice)}"
                        f" dtls.state={getattr(_np_dtls, 'state', '?')}"
                        f" ice.state={getattr(_np_ice, 'state', '?')}"
                        f" pre.vpi={_np_pre_vpi}"
                    )
                    _np_dtls._validate_peer_identity = _np_types.MethodType(
                        _np_accept_cam_cert, _np_dtls
                    )
                    _np_post_vpi = getattr(
                        getattr(_np_dtls, "_validate_peer_identity", None),
                        "__qualname__",
                        "missing",
                    )
                    ps._trace(f"  patch[{_np_idx}] post.vpi={_np_post_vpi}")
                ps._status(
                    "fingerprint bypass applied"
                    f" ({len(ps.pc.getTransceivers())} transceivers)"
                )
            except Exception as _np_fp_exc:
                ps._status(f"fingerprint bypass skipped: {_np_fp_exc}")

        # Rebuild the camera's answer into the 3 sections aiortc manages
        # (audio/H264/DC at mids 0/1/2), in aiortc's offer order.  H265-capable
        # firmware (A000088) may answer with 4 sections, reorder them, or pad a
        # bogus single-PT video stub - all of which break aiortc's positional
        # matching.  _aiortc_answer() below selects by content and re-emits.
        # _offer_video_pts (our H264 + RTX payload types) is computed above,
        # where the mid walk needs it, and reused here.

        # Set by _aiortc_answer when the camera returns a DC-only answer
        # (both audio and video rejected = media declined, encoder cold).
        # The open then fast-retries via AidotCameraNotReady (Unit 3) rather
        # than letting DTLS co-fail into the generic 15s-gated retry.
        _media_declined = [False]

        _aiortc_answer = functools.partial(
            build_aiortc_answer,
            _stub,
            _media_declined,
            _offer_video_pts,
            ps._status,
            _ice_ufrag_ln,
            _ice_pwd_ln,
            _fp_ln,
            _setup_ln,
        )

        _aiortc_sdp = _aiortc_answer(_ans_sdp)

        if _media_declined[0]:
            # Camera answered cleanly but declined media (DC-only): its
            # encoder is still cold.  Tear down and raise so the serve loop
            # fast-retries in a bounded burst instead of letting DTLS
            # co-fail into the full 15s-gated generic retry.  The abort
            # also stops the recorder, whose file this exit used to leave
            # open.
            try:
                await ps._abort_open()
            except Exception:
                _LOGGER.debug(
                    "camera %s: swallowed exception in %s",
                    self.device_id,
                    "_dtls_open_offer_and_answer",
                    exc_info=True,
                )
            raise AidotCameraNotReady(self.device_id)

        try:
            await ps.pc.setRemoteDescription(
                ps.RTCSessionDescription(
                    sdp=_aiortc_sdp,
                    type=answer.get("type", "answer"),
                )
            )
            _install_sd_h265_tap(ps.pc, ps._sd_h265, ps._status)
            # Diag: per-transceiver DTLS/ICE state immediately after
            # setRemoteDescription returns.  If dtls.state already !=
            # "new" here, aiortc has kicked off DTLS handshake on the
            # setRemoteDescription call itself - meaning our patch
            # (applied above) ran before, but any handshake that
            # already failed earlier wouldn't show that here either.
            try:
                for _srd_idx, _srd_tc in enumerate(ps.pc.getTransceivers()):
                    _srd_dtls = _srd_tc.receiver.transport
                    _srd_ice = _srd_dtls.transport
                    _srd_vpi = getattr(
                        getattr(_srd_dtls, "_validate_peer_identity", None),
                        "__qualname__",
                        "missing",
                    )
                    # Log id() of dtls/ice transports per transceiver:
                    # if BUNDLE merged correctly, all transceivers share
                    # the SAME RTCDtlsTransport + RTCIceTransport
                    # objects.  Different ids => BUNDLE failed and aiortc
                    # is running parallel transports - RTP would arrive
                    # on whichever transport's DTLS is up but the
                    # decoder receivers may be bound to the other one.
                    _srd_kind = getattr(
                        getattr(_srd_tc, "receiver", None),
                        "_kind",
                        getattr(_srd_tc, "kind", "?"),
                    )
                    _srd_mid = getattr(_srd_tc, "mid", "?")
                    ps._trace(
                        f"  post-SRD[{_srd_idx}]"
                        f" mid={_srd_mid} kind={_srd_kind}"
                        f" dtls.id=0x{id(_srd_dtls):x}"
                        f" ice.id=0x{id(_srd_ice):x}"
                        f" dtls.state={getattr(_srd_dtls, 'state', '?')}"
                        f" ice.state={getattr(_srd_ice, 'state', '?')}"
                        f" vpi={_srd_vpi}"
                    )
            except Exception as _srd_diag_exc:
                ps._status(f"  post-SRD diag failed: {_srd_diag_exc}")

            # --- Manual iceCandidateReq trickle (DTLS path) ----------- #
            # The official Android app sends iceCandidateReq for every local
            # ICE candidate AFTER receiving webrtcResp.  The camera waits
            # for this trickle, and tears down the DTLS session if it never
            # arrives - even when the same candidates are present in the
            # SDP offer's a=candidate lines.  aiortc gathers candidates
            # synchronously during setLocalDescription so the @pc.on(
            # "icecandidate") hook above never fires (vanilla-ICE);
            # parse pc.localDescription.sdp directly and publish each.
            try:
                import re as _re_lc

                _lsdp = ps.pc.localDescription.sdp if ps.pc.localDescription else ""
                _cur_mid: str | None = None
                _cur_idx: int = -1
                _sent_n = 0
                for _ln in _lsdp.splitlines():
                    if _ln.startswith("m="):
                        _cur_idx += 1
                        _cur_mid = None
                        continue
                    _mid_m = _re_lc.match(r"^a=mid:(\S+)", _ln)
                    if _mid_m:
                        _cur_mid = _mid_m.group(1)
                        continue
                    _cand_m = _re_lc.match(r"^a=candidate:(.+)$", _ln)
                    if not _cand_m or _cur_mid is None:
                        continue
                    _cand_str = "candidate:" + _cand_m.group(1).strip()
                    # Skip Docker bridge / CGNAT / IPv6 - same filters as
                    # the dead @pc.on("icecandidate") handler above.
                    _cand_ip_m = _re_lc.search(
                        r"\s(\d+\.\d+\.\d+\.\d+|[0-9a-fA-F:]+)\s\d+\s+typ\s",
                        _cand_str,
                    )
                    _cand_ip = _cand_ip_m.group(1) if _cand_ip_m else ""
                    if (
                        _cand_ip.startswith("172.17.")
                        or _cand_ip.startswith("100.")
                        or ":" in _cand_ip
                    ):
                        continue
                    _cand_obj = {
                        "candidate": _cand_str,
                        "sdpMid": _cur_mid,
                        "sdpMLineIndex": _cur_idx,
                    }
                    _ic_payload = ipc_envelope(
                        "iceCandidateReq",
                        ps.device_id,
                        ps.user_id,
                        ps._numeric_uid_raw,
                        seq=_seq(),
                        payload={
                            "dstAddr": ps.device_id,
                            "wPayload": {
                                "peerid": ps.peer_id,
                                "candidate": _cand_obj,
                            },
                            "peerid": ps.peer_id,
                            "devId": ps.device_id,
                            "candidate": _cand_obj,
                        },
                    )
                    ps.outgoing_q.put_nowait((ps.ice_cand_topic, _ic_payload))
                    _sent_n += 1
                ps._status(
                    f"iceCandidateReq trickle (post-SRD): {_sent_n} candidate(s)"
                    f" sent from local SDP"
                )
            except Exception as _trickle_exc:
                ps._status(f"  manual iceCandidateReq trickle failed: {_trickle_exc}")
        except Exception as exc:
            # Dump full SDP and traceback so we can pinpoint where aiortc
            # is choking (the {exc} message alone - e.g. "not enough
            # values to unpack" - does not identify the offending line).
            import traceback as _tb_dtls

            _LOGGER.warning(
                "setRemoteDescription failed: %s\n--- camera answer SDP ---\n%s\n--- traceback ---\n%s",
                exc,
                mask_sdp_secrets(_ans_sdp),
                _tb_dtls.format_exc(),
            )
            ps._status(f"setRemoteDescription failed: {exc}")
            await ps._abort_open()
            raise AidotNegotiationFailed(
                f"async_open_webrtc_stream: setRemoteDescription failed: {exc}"
            ) from exc

        # Extract ICE candidates embedded in the SDP answer body.
        # The AiDot camera includes its host candidate as a=candidate: lines
        # inside the answer SDP.  The browser WebRTC API processes these
        # automatically; aiortc requires explicit addIceCandidate() calls.
        # Track m-section index / mid so we can set sdpMid+sdpMLineIndex.
        import re as _re

        _sdp_cand_midx = -1
        _sdp_cand_smid = "0"
        for _sdp_ans_ln in _re.split(r"\r?\n", _ans_sdp):
            if _sdp_ans_ln.startswith("m="):
                _sdp_cand_midx += 1
                _sdp_cand_smid = str(_sdp_cand_midx)
            elif _sdp_ans_ln.startswith("a=mid:"):
                _sdp_cand_smid = _sdp_ans_ln[len("a=mid:") :].strip()
            elif _sdp_ans_ln.startswith("a=candidate:"):
                _sdp_cand_line = _re.sub(
                    r"\s+generation\s+\d+.*$",
                    "",
                    _sdp_ans_ln[len("a=candidate:") :].strip(),
                )
                try:
                    _sdp_ice = ps.candidate_from_sdp(_sdp_cand_line)
                    _sdp_ice.sdpMid = _sdp_cand_smid
                    _sdp_ice.sdpMLineIndex = max(_sdp_cand_midx, 0)
                    await ps.pc.addIceCandidate(_sdp_ice)
                    ps._trace(f"addIceCandidate (answer SDP): {_sdp_cand_line[:80]}")
                except Exception as _sdp_exc:
                    _LOGGER.debug("addIceCandidate (answer SDP) error: %s", _sdp_exc)


async def _dtls_open_ice_candidates_and_connect(
    self, ps: _DtlsOpenState
) -> _PhaseReturn | None:
    """Phase of the DTLS open: ice_candidates_and_connect.

    Split out of ``_async_open_webrtc_stream_impl``; reads and writes the open's
    state through ``ps`` (a ``_DtlsOpenState``).
    """
    connected_ev = asyncio.Event()

    @ps.pc.on("connectionstatechange")
    async def _on_conn_state() -> None:
        # Read once: the property is live, so reading it for the channel
        # and again for the text could report one state at the other's
        # level.
        _conn_state = ps.pc.connectionState
        _transport_state_channel(_conn_state, ps._status, ps._trace)(
            f"WebRTC connectionState -> {_conn_state}"
        )
        if _conn_state == "failed":
            # Which transport died, on the INFO channel: aiortc fails the
            # whole connection on the first transport to reach dtls.state
            # or ice.state "failed", so this is the evidence for why.
            _report_failed_transports(ps.pc.getTransceivers, ps._status)
        if ps.pc.connectionState in ("connected", "completed"):
            connected_ev.set()
        elif ps.pc.connectionState in ("failed", "closed"):
            connected_ev.set()  # unblock the wait; session will detect failure

    @ps.pc.on("iceconnectionstatechange")
    async def _on_ice_state() -> None:
        _ice_state = ps.pc.iceConnectionState
        _transport_state_channel(_ice_state, ps._status, ps._trace)(
            f"ICE connectionState -> {_ice_state}"
        )

    @ps.pc.on("icegatheringstatechange")
    async def _on_ice_gather() -> None:
        _LOGGER.debug("webrtc: ICE gatheringState -> %s", ps.pc.iceGatheringState)

    # A shifted answer gets a shorter ICE deadline, not a refusal: 6 of 7
    # measured shifts never connected, but the seventh came up in 8.8 s.
    # See ice_wait_timeout for the measurement behind the cap.
    _ice_budget = _resolve_ice_budget(ps.timeout, ps._ice_wait_timeout_s)
    _ice_timeout = ice_wait_timeout(
        shifted_sections=1 if ps._answer_inserted else 0,
        default_timeout=_ice_budget,
    )
    if _ice_timeout != _ice_budget:
        ps._status(
            f"answer shifted mids: ICE deadline capped to {_ice_timeout:.0f}s"
            f" (from {_ice_budget:.0f}s)"
        )
    deadline = time.monotonic() + _ice_timeout
    _last_ice_log = time.monotonic()
    _userconnect_midloop_sent = (
        False  # guard: re-send user/connect once at half-timeout
    )
    _second_ans_processed = False  # guard: process second_answer_fut candidates once
    _reconnect_resent_count = (
        0  # counter: re-send webrtcResp+ICE on each reconnect (max 3)
    )
    while (
        not connected_ev.is_set()
        and not getattr(self, "_dtls_pin_refused", False)
        and time.monotonic() < deadline
    ):
        # Drain incoming ICE candidates from the camera
        while True:
            try:
                cand_dict = ps.ice_q.get_nowait()
            except asyncio.QueueEmpty:
                break
            cand_line = cand_dict.get("candidate", "")
            if cand_line.startswith("candidate:"):
                cand_line = cand_line[len("candidate:") :]
            # Strip non-standard trailing extensions (generation, network-cost)
            # that aioice's candidate_from_sdp cannot parse.
            import re as _re

            cand_line = _re.sub(r"\s+generation\s+\d+.*$", "", cand_line).strip()
            try:
                ice_cand = ps.candidate_from_sdp(cand_line)
                _smid_val = cand_dict.get("sdpMid")
                _smidx_val = cand_dict.get("sdpMLineIndex")
                ice_cand.sdpMid = (
                    str(_smid_val)
                    if _smid_val is not None
                    else (str(_smidx_val) if _smidx_val is not None else "0")
                )
                ice_cand.sdpMLineIndex = _smidx_val
                await ps.pc.addIceCandidate(ice_cand)
                ps._status(f"addIceCandidate: {cand_line[:80]}")
            except Exception as exc:
                _LOGGER.debug(
                    "async_open_webrtc_stream: addIceCandidate error: %s", exc
                )
        # APK parity: the official app only relays the camera's REAL ICE
        # candidates verbatim (addIceCandidate of the signaled candidate string)
        # - it never fabricates host candidates from a LAN IP.  We used to
        # synthesize `typ host` candidates from cam_ip_q (setDevAttrNotif /
        # user-info IP) as an ICE-lite A001064 role-reversal fallback; that was
        # non-parity, so it is removed.  The camera's real candidates are still
        # processed below from its second webrtcResp SDP (second_answer_fut) and
        # from the iceCandidateReq trickle.  Drain the queue so it cannot grow.
        # Process camera's real second webrtcResp SDP for ICE candidates.
        # For LK.IPC.A001064 (role-reversal), the camera's counter-offer echoes
        # our SDP (it echoes OUR ports, not the camera's).  The camera's
        # real second webrtcResp (captured in second_answer_fut) typically
        # contains the camera's actual a=candidate: host lines with its real
        # ICE port.  Without this, aiortc probes wrong ports forever and ICE
        # times out.
        if not _second_ans_processed and ps.second_answer_fut.done():
            _second_ans_processed = True
            try:
                _sa_result = ps.second_answer_fut.result()
                _sa_sdp = (_sa_result or {}).get("sdp", "")
                if _sa_sdp:
                    import re as _re3

                    _sa_midx = -1
                    _sa_smid = "0"
                    for _sa_ln in _re3.split(r"\r?\n", _sa_sdp):
                        if _sa_ln.startswith("m="):
                            _sa_midx += 1
                            _sa_smid = str(_sa_midx)
                        elif _sa_ln.startswith("a=candidate:"):
                            _sa_cand = _sa_ln[len("a=candidate:") :]
                            _sa_cand = _re3.sub(
                                r"\s+generation\s+\d+.*$", "", _sa_cand
                            ).strip()
                            try:
                                _sa_ice = ps.candidate_from_sdp(_sa_cand)
                                _sa_ice.sdpMid = _sa_smid
                                _sa_ice.sdpMLineIndex = max(_sa_midx, 0)
                                await ps.pc.addIceCandidate(_sa_ice)
                                ps._status(
                                    f"addIceCandidate (2nd-answer SDP): {_sa_cand[:80]}"
                                )
                            except Exception as _sa_ce:
                                _LOGGER.debug(
                                    "addIceCandidate (2nd-answer SDP) error: %s",
                                    _sa_ce,
                                )
                else:
                    ps._status("second_answer_fut resolved but SDP is empty")
            except Exception as _sa_exc:
                _LOGGER.debug("second_answer_fut result() error: %s", _sa_exc)
        # Periodic ICE state heartbeat so we know the loop is alive.
        if time.monotonic() - _last_ice_log >= 5.0:
            ps._status(
                f"ICE wait  connState={ps.pc.connectionState}"
                f"  iceState={ps.pc.iceConnectionState}"
                f"  remaining={deadline - time.monotonic():.0f}s"
            )
            _last_ice_log = time.monotonic()
        # Mid-loop user/connect retry: if no camera IP yet and ~half of the
        # ICE timeout has elapsed, re-announce user presence so the camera
        # pushes setDevAttrNotif again.  Replaces the invented getDevAttrReq.
        # Halve the deadline this loop is actually running to (_ice_timeout),
        # not the caller's: a capped wait compared against the uncapped
        # timeout is already past half on its first tick, which fires the
        # one-shot re-announce at t=0 and leaves nothing for mid-loop.
        _remaining = deadline - time.monotonic()
        if (
            not _userconnect_midloop_sent
            and _remaining > 0
            and _remaining <= _ice_timeout / 2.0
        ):
            ps.outgoing_q.put_nowait(
                (
                    f"iot/v1/cb/{ps.user_id}/user/connect",
                    json.dumps(
                        {
                            "service": "user",
                            "method": "connect",
                            "srcAddr": f"0.{ps.user_id}",
                            "payload": {"timestamp": _mqtt_timestamp()},
                        }
                    ),
                )
            )
            _userconnect_midloop_sent = True
            ps._status("user/connect re-sent (mid-loop, waiting for camera IP)")
        # Re-send webrtcResp + ICE candidates if camera reconnected during ICE.
        # LK.IPC.A001064 performs a quickConn MQTT reconnect after receiving
        # our webrtcResp; the reconnect resets its ICE agent so it no longer
        # has our ICE credentials or candidates.  We must re-send webrtcResp
        # first (to restore credentials/fingerprint) then ICE candidates.
        # ICE candidates alone are not sufficient - without webrtcResp the
        # camera has no credentials to validate STUN, so it never probes us.
        # Guard: only for echo-only role-reversal cameras (_rr_ice_payloads
        # is empty for all other paths) and at most 3 times per session.
        if (
            ps.camera_reconnect_ev.is_set()
            and _reconnect_resent_count < 3
            and ps._rr_ice_payloads
        ):
            _reconnect_resent_count += 1
            ps.camera_reconnect_ev.clear()
            ps._status(
                f"camera reconnected during ICE (retry {_reconnect_resent_count})"
                " - re-sending webrtcResp + ICE candidates"
            )
            await asyncio.sleep(1.5)  # let camera re-subscribe before re-send
            if ps._rr_webrtc_resp_topic and ps._rr_webrtc_resp_payload:
                ps.outgoing_q.put_nowait(
                    (ps._rr_webrtc_resp_topic, ps._rr_webrtc_resp_payload)
                )
            for _rr_ice_p in ps._rr_ice_payloads:
                ps.outgoing_q.put_nowait(_rr_ice_p)
        # Interruptible 0.1s poll tick: wake the instant the connection
        # completes (connected_ev set synchronously in the state handler)
        # instead of waiting out the remaining sleep.
        await _wait_or_event(connected_ev, 0.1)

    if getattr(self, "_dtls_pin_refused", False) and ps.pc.connectionState not in (
        "connected",
        "completed",
    ):
        # A pin refused the camera's certificate. aiortc leaves the connection
        # at "connecting" after a refused handshake, so without this the open
        # would wait out the whole ICE budget before saying so.
        await ps._abort_open()
        raise AidotDtlsPinMismatch(
            f"async_open_webrtc_stream: camera {self.device_id}: its DTLS "
            "certificate does not match its pin"
        )

    if ps.pc.connectionState not in ("connected", "completed"):
        await ps._abort_open()
        if ps._answer_inserted:
            # Before the answer sections were matched by content, a shifted
            # answer on the live path stubbed every section and raised this
            # same error, which the caller retries in a fast bounded burst.
            # Keep that: a shifted answer that did not connect inside the
            # cap is the camera declining, not a transport fault, and the
            # generic 15s-gated retry is the wrong response to it.
            raise AidotCameraNotReady(self.device_id)
        raise AidotIceNotEstablished(
            f"async_open_webrtc_stream: ICE connection not established "
            f"(connState={ps.pc.connectionState}"
            f"  iceState={ps.pc.iceConnectionState}) within {_ice_timeout}s"
        )

    if ps.recorder:
        await ps.recorder.start()

    _LOGGER.info("WebRTC stream open for %s (peerid=%s)", ps.device_id, ps.peer_id)
    # Ownership of the signaling drain passes to this session (its stop()
    # reaps outgoing_q + mqtt_fut); clear the backstop slot so a concurrent
    # open on this camera cannot reap this live session's drain.
    self._release_stream_drain_to_session()
    if ps._abort_holder is not None:
        ps._abort_holder.clear()  # the session owns teardown from here
    return _PhaseReturn(
        WebRTCSession(
            pc=ps.pc,
            outgoing_q=ps.outgoing_q,
            mqtt_fut=ps.mqtt_fut,
            recorder=ps.recorder,
            track_tasks=ps.track_tasks,
            dc=ps._kvs_dc,
            audio_sender=ps._audio_sender,
            talk_track=ps._talk_track,
            talk_holder=ps._talk_holder,
            responses=ps._avio_responses,
            playback_waiter=ps._sd_start_waiter,
            playback_end_waiter=ps._sd_end_waiter,
            playback=ps._sd_playback,
            next_seq=self._next_dseq,
            device_id=self.device_id,
        )
    )


async def _release_unused_capture(fh, output_path) -> None:
    """Close a capture file no recorder took. An MP4 target's capture is also
    removed: it is a new, empty file beside the target (recording.open_capture),
    and left there it would push the next recording's capture to the next free
    name. A .ts target is the output itself, left as it always was."""
    if fh is None:
        return
    fh.close()
    if fh.name == str(output_path):
        return
    import os

    try:
        await asyncio.get_running_loop().run_in_executor(None, os.unlink, fh.name)
    except OSError:
        pass


async def _open_ts_output(path):
    """The MPEG-TS the copy recorder writes for ``path`` (``path`` itself, or
    a new file beside an MP4 target - see recording.open_capture), opened in
    an executor, or None: not a copy-recorded output (the recorder is not
    ours), or the open failed - the recorder then tries itself and reports the
    error as it always has."""
    from .recording import copy_record_path, open_capture

    if not path or copy_record_path(path) is None:
        return None
    try:
        return await asyncio.get_running_loop().run_in_executor(
            None, open_capture, path
        )
    except OSError:
        return None


class _WebRTCOpenMixin:
    def _attach_file_recorder(
        self, pc, output_path, on_frame, video_codec="h264", file=None
    ):
        """The recorder for a DTLS ``output_path``, wired to ``pc``'s tracks.

        MPEG-TS paths copy the camera's own streams (``TsCopyRecorder``): the
        encoded frames are teed before decode, so the recording takes nothing
        from the ``on_frame`` consumer or the audio drain, and nothing is
        re-encoded. Video is only decoded when ``on_frame`` will read it.
        MP4/QuickTime paths record the same way and are converted at stop
        (``Mp4CopyRecorder``). Other containers keep aiortc's MediaRecorder,
        which re-encodes and keeps its known defects (it shares the track
        queues, so it records about half the frames when ``on_frame`` is
        set); record to ``.mp4`` or ``.ts`` to avoid them.
        ``None`` when there is nothing to record or no recorder can be built.
        """
        if not output_path:
            return None
        from .recording import (
            Mp4CopyRecorder,
            TsCopyRecorder,
            copy_record_path,
            is_ts_path,
        )

        if copy_record_path(output_path) is not None:
            _cls = TsCopyRecorder if is_ts_path(output_path) else Mp4CopyRecorder
            try:
                recorder = _cls(
                    output_path,
                    device_id=getattr(self, "device_id", None),
                    video_codec=video_codec,
                    file=file,
                )
            except OSError as exc:
                _LOGGER.warning(
                    "camera %s: cannot write %s (%s) - the stream will not be recorded",
                    self.device_id,
                    output_path,
                    exc,
                )
                return None
            _decode_video = on_frame is not None
            _video_tapped = [False]

            @pc.on("track")
            def _on_track_tap(track) -> None:
                is_video = track.kind == "video"
                if is_video and _video_tapped[0]:
                    return
                receiver = next(
                    (r for r in pc.getReceivers() if r.track is track), None
                )
                if receiver is None:
                    _LOGGER.warning(
                        "camera %s: no receiver for the %s track - it will not"
                        " be recorded",
                        self.device_id,
                        track.kind,
                    )
                    return
                tapped = self._install_encoded_tap(
                    receiver,
                    recorder.vq if is_video else recorder.aq,
                    is_video,
                    serve=is_video and not _decode_video,
                    device_id=getattr(self, "device_id", None),
                )
                if is_video and tapped:
                    _video_tapped[0] = True

            return recorder
        try:
            from aidot_cameras._vendor.aiortc.contrib.media import MediaRecorder

            recorder = MediaRecorder(output_path)
        except Exception as exc:
            _LOGGER.warning(
                "async_open_webrtc_stream: MediaRecorder not available: %s", exc
            )
            return None
        _video_recorded = [False]

        @pc.on("track")
        def _on_track_rec(track) -> None:
            if track.kind == "video":
                if not _video_recorded[0]:
                    recorder.addTrack(track)
                    _video_recorded[0] = True
            else:
                recorder.addTrack(track)

        return recorder

    async def _async_open_webrtc_stream_impl(
        self,
        on_frame: Optional[Callable[["AvVideoFrame"], None]] = None,
        *,
        stream_id: int = 0,
        timeout: float = 30.0,
        output_path: Optional[str] = None,
        max_seconds: Optional[float] = None,
        status_callback: Optional[Callable[[str], None]] = None,
        force_sdes: Optional[bool] = None,
        _skip_ice_config: bool = False,
        _ice_config: "Optional[dict]" = None,
        _sdes_answer_timeout: Optional[float] = None,
        rtsp_push_url: Optional[str] = None,
        talk_pcm_provider: "Optional[Callable[[], Optional[bytes]]]" = None,
        talk: bool = False,
        reuse_peer_id: Optional[str] = None,
        _ice_wait_timeout_s: Optional[float] = None,
        _abort_holder: "Optional[list]" = None,
        _sd_playback=None,
    ) -> "WebRTCSession":
        ps = _DtlsOpenState(
            on_frame=on_frame,
            stream_id=stream_id,
            timeout=timeout,
            output_path=output_path,
            max_seconds=max_seconds,
            status_callback=status_callback,
            force_sdes=force_sdes,
            _skip_ice_config=_skip_ice_config,
            _ice_config=_ice_config,
            _sdes_answer_timeout=_sdes_answer_timeout,
            rtsp_push_url=rtsp_push_url,
            talk_pcm_provider=talk_pcm_provider,
            talk=talk,
            reuse_peer_id=reuse_peer_id,
            _ice_wait_timeout_s=_ice_wait_timeout_s,
            _abort_holder=_abort_holder,
            _sd_playback=_sd_playback,
        )
        await _dtls_open_head(self, ps)

        # ------------------------------------------------------------------ #
        # Credentials + MQTT setup
        # ------------------------------------------------------------------ #
        await _dtls_open_credentials_and_mqtt_setup(self, ps)

        # ------------------------------------------------------------------ #
        # MQTT <-> asyncio bridge
        # ------------------------------------------------------------------ #
        await _dtls_open_mqtt_asyncio_bridge(self, ps)

        # ------------------------------------------------------------------ #
        # HTTP-first ICE config pre-fetch (matches official app behaviour)
        # ------------------------------------------------------------------ #
        # HTTP ICE config was fetched concurrently with batchGetDeviceUserInfo
        # above (parallel gather).  Just log the outcome here.
        await _dtls_open_ice_config_and_user_info(self, ps)

        # ------------------------------------------------------------------ #
        # Announce user presence (l.java P()) so the camera pushes its current
        # state via setDevAttrNotif.  The setDevAttrNotif handler enqueues
        # the camera's LAN IP into cam_ip_q so the ICE wait loop can
        # synthesise a host candidate for direct LAN probing.
        # Replaces the invented getDevAttrReq which does not exist in the APK.
        # ------------------------------------------------------------------ #
        await _dtls_open_host_candidate_and_ice_config_req(self, ps)

        # ------------------------------------------------------------------ #
        # powerType / p2pCache - source: IpcServiceImpl.java:B()
        # B() returns 2 for battery/low-power cameras and 1 for everything else;
        # derived from is_battery_camera (see live_power_type) so the wire value
        # and the battery guards cannot drift apart.  p2pCache is the camera's prop
        # value (all tested cameras report p2pCache=2).  Both fields appear in
        # livePlayReq, webrtcReq, and the SDES webrtcReq.
        # App parity: LivePlayPaylodBean declares powerType/p2pCache as INT (not
        # String) - send ints so a strict camera JSON parser accepts livePlayReq.
        await _dtls_open_wake_and_liveplay(self, ps)

        # ------------------------------------------------------------------ #
        # Branch: SDES-SRTP cameras use ffmpeg; DTLS cameras use aiortc
        # ------------------------------------------------------------------ #
        _o = await _dtls_open_sdes_branch(self, ps)
        if isinstance(_o, _PhaseReturn):
            return _o.value

        # ------------------------------------------------------------------ #
        # aiortc peer connection (DTLS-SRTP path)
        # ------------------------------------------------------------------ #
        # NOTE: do NOT force aioice to DEBUG here.  It floods the log on every DTLS
        # open, and the package-init cap (aidot/__init__.py) holds aioice.ice /
        # aioice.turn at INFO anyway, so forcing DEBUG was both self-defeating and
        # noisy.  To debug ICE, set the aioice logger level explicitly (that
        # overrides the NOTSET-guarded cap).
        await _dtls_open_peer_connection_setup(self, ps)

        # ------------------------------------------------------------------ #
        # Create SDP offer and publish webrtcReq
        # ------------------------------------------------------------------ #
        await _dtls_open_offer_and_answer(self, ps)

        # ------------------------------------------------------------------ #
        # Apply remote ICE candidates + wait for ICE connection
        # ------------------------------------------------------------------ #
        _o = await _dtls_open_ice_candidates_and_connect(self, ps)
        if isinstance(_o, _PhaseReturn):
            return _o.value
        return None

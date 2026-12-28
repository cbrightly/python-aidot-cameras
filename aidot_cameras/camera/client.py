"""Camera / WebRTC / SDES extensions, layered additively over the core DeviceClient."""

import inspect
import json
import logging
from urllib.parse import urlparse
import os
import time
import threading
import asyncio
import dataclasses
from typing import TYPE_CHECKING, Any, Callable, List, NamedTuple, Optional, Union

if TYPE_CHECKING:  # annotation only; keeps av off the import path
    from av import VideoFrame as AvVideoFrame

from ..exceptions import (
    AidotCameraBusy,
    AidotCameraNoMedia,
    AidotCameraNotReady,
    AidotCameraWrongCodec,
    AidotDtlsPinMismatch,
    AidotIceNotEstablished,
)
from ..const import APP_ID as _AIDOT_APP_ID
from ..const import (
    LOGIN_INFO_MQTT_CREDENTIALS_KEY,
    LOGIN_INFO_MQTT_PASSWORD_KEYS,
    LOGIN_INFO_PERSISTENT_MQTT_KEY,
    LOGIN_INFO_PERSISTENT_MQTT_LOCK_KEY,
    LOGIN_INFO_ACCOUNT_WATCHES_KEY,
)

# Wire/protocol constants live in constants.py; re-imported here so all
# in-module references (and any external importers) keep resolving.
from .constants import (
    _LEEDARSON_APP_ID,
    _LIVE_PLAY_NOT_READY,
    _SMARTHOME_URL_TEMPLATE,  # noqa: F401 - re-exported for back-compat; reads go through smarthome_base()
    SDES_SPEAKERSTART_DELAY,  # noqa: F401 - used by the sdes_open mixin; kept re-exported
    aidot_api_base,
    mqtt_fallback_url,
    plaintext_mqtt_scheme,
    smarthome_base,
)
from .constants import (  # noqa: F401 - re-exported for device_client / back-compat
    TALK_PCM_FRAME_BYTES,
    TALK_PCM_RATE,
)
from .models import (  # re-exported: data models split into models.py
    CameraDeviceInformation,
    CameraStatusData,
    _as_int,
    _as_bool,
    _battery_is_flat,
    _camera_powered_off,
    _cloud_reports_offline,
    _cloud_says_unavailable,
)
from .account_watches import AccountWatches
from .webrtc import WebRTCSession  # re-exported (split into webrtc.py)
from . import h264_sps as _h264_sps
from .ts_fanout import TsServer
from .rtsp_publish import (
    RESENT_MAX_BACK_S,
    PublishHold,
    dtls_rtp_publish_run,
    is_publishable_url,
    redact_url,
)
from .sdes import (
    SdesSession,
)  # re-exported (split into sdes.py); also the SDES return type
from .controls import _CameraControlsMixin, _session_is_live, control_session
from .live_still import jpeg_from_keyframe, live_still_of
from .sd_listing import _CameraSdExtrasMixin, _CameraSdMixin
from .sd_playback import _CameraSdPlaybackMixin
from .webrtc_open import _PhaseReturn, _WebRTCOpenMixin
from .sdes_open import _SdesOpenMixin
from .protocol import (  # noqa: F401 - used here and/or by the webrtc_open mixin; kept re-exported for back-compat
    _mqtt_timestamp,
    is_resent_video_frame,
    ReconnectPacer,
    _repeat_log_level,
    _build_stun_binding_success_response,
    _terminal_webrtc_ack,
    _install_highport_nomination_patch,
    _compress_sdp_for_camera,
    _make_talk_audio_track,
    _webrtc_consume_video,
    _write_text_file,
    _make_sdp_tempfile,
    _terminate_proc,
    _extract_param_sets_from_rtp,
    _build_sprop,
    _load_sprop,
    _save_sprop,
    _inject_sprop,
    _sdes_serve_port,
    sdes_ice_teardown,
    _serve_host,
    _warn_lan_serve,
    _tcp_table_has_established_on_port,
    _idle_release_due,
    _busy_yield_due,
    _no_viewer_carries,
    _ViewerClock,
    _battery_cap_spans_sessions_due,
    _battery_unknown_release_s,
    _stream_startup_grace_s,
    _serve_port,
    _dtls_av_mux_run,
    _h264_has_keyframe,
    _ip_looks_ascii_garbled,
    _normalize_bundle_ice_credentials,
    _reorder_m_section_ice_attrs,
    _filter_sdp_candidates,
    _dedup_bundle_candidates,
    _upgrade_sctp,
    _sdp_transport,
)
from .protocol import (  # noqa: F401 - re-exported for device_client / back-compat
    _CAMERA_ALARM_TYPES,
    _WEBRTC_TERMINAL_ACK_CODES,
    _highport_nomination_decision,
    _parse_alarm_event,
)
from .. import settings
from .._bg_tasks import _BG_TASKS, spawn_bg_for  # noqa: F401 - re-exported
from ._seq import _ap_seq
from .live_view import (
    live_peer_fields,
    main_stream_on,
    main_stream_supported,
    note_live_open,
)
from .model_profiles import model_profile_of
from ..mqtt_config2 import broker_url as _mqtt_broker_url
from .health import HealthReporter, dtls_snapshot as _dtls_snapshot
from . import stream_health as _sh

_LOGGER = logging.getLogger(__name__)

#: Response codes that mean the access token expired; the refresh token fixes
#: them (LDSAutoRetryHttpRequest.smali: 21026, 630009 -> refresh).
_AUTH_REFRESH_CODES = (21026, 630009, "21026", "630009")
#: Codes that mean the session is void and need a full login. 21025 and 21027
#: are the app's; 21041 is upstream's (aidot.client voids the token on it).
_AUTH_LOGIN_CODES = (21025, 21027, 21041, "21025", "21027", "21041")

#: Guards every client's ``_live_dseq``; see ``_next_dseq``.
_DSEQ_LOCK = threading.Lock()


def _is_transient_cloud_error(exc: BaseException) -> bool:
    """True for the network failures a retry is expected to clear.

    Deliberately a list of KNOWN classes rather than "anything from aiohttp":
    a surprise should keep its ERROR on the first occurrence. What is here is
    what the vendor cloud actually produces on a bad day - measured on the live
    box, a 30 s request timeout and a DNS resolution failure, at about 2% of
    polls while streaming was unaffected.
    """
    import aiohttp

    transient = [
        TimeoutError,
        asyncio.TimeoutError,
        aiohttp.ClientConnectorError,  # covers ClientConnectorDNSError
        aiohttp.ClientOSError,
        aiohttp.ServerDisconnectedError,
        aiohttp.ServerTimeoutError,
        aiohttp.ClientPayloadError,
    ]
    return isinstance(exc, tuple(transient))


#: How long _async_get_mqtt_url may keep failing transiently (DNS, connect,
#: timeout) before its log escalates from WARNING to ERROR. A box-side DNS blip
#: clears in seconds; a minute of it is an outage worth an ERROR.
_MQTT_URL_TRANSIENT_GRACE_S = 60.0
#: ...and only once that many failures in a row have been seen: two separate
#: blips on a camera released between them (nothing retried) are not an
#: outage, while a real outage keeps its callers retrying and gets there.
_MQTT_URL_RUN_MIN_FAILURES = 3
#: When getServerUrlConfig failed and the mqttConfig2 broker stood in, its "ip"
#: (the srflx candidate) is still owed: a later call starts a background lookup
#: for it, at most this often, until it is learned.
_MQTT_IP_RETRY_S = 60.0


class _LookupCancelled(RuntimeError):
    """A cloud lookup's task was cancelled while the task awaiting it was not."""


def _cancelled_lookup_as_failure(result: Any, lookup: str) -> Any:
    """``result`` from ``gather(..., return_exceptions=True)``, with a
    CancelledError turned into an ordinary failure of that lookup.

    Re-raised instead when the current task is itself being cancelled: a real
    cancellation is never swallowed.
    """
    if not isinstance(result, asyncio.CancelledError):
        return result
    task = asyncio.current_task()
    if task is not None and task.cancelling():
        raise result
    exc = _LookupCancelled(f"{lookup} lookup was cancelled")
    exc.__cause__ = result
    return exc


def _mqtt_url_run_gap_s() -> float:
    """Transient failures further apart than this are separate runs, not one
    long outage: only a success ends a run otherwise, and a camera nobody
    opens again (idle release, offline pause) would carry its last failure
    for hours. Half again the slowest open retry - the serve pacer's cap or
    the offline probe interval, whichever is longer - so an outage retried at
    that pace stays one run."""
    return 1.5 * max(_DTLS_RETRY_CAP_S, float(_OFFLINE_PROBE_S or 0))


# Offline keepalive pause (see CameraMixin._backoff_or_offline_pause): while the
# cloud explicitly reports a device offline, failed-open retries re-check the
# flag every RECHECK seconds and only probe a real open every PROBE seconds,
# instead of consuming an open-gate slot on the normal reconnect cadence.
class _ServeUnavailable(RuntimeError):
    """The serve cannot run (its URL names no serve, or its port is taken);
    see _release_after_loop_error."""


_OFFLINE_RECHECK_S = settings.read("AIDOT_OFFLINE_RECHECK_S")
_OFFLINE_PROBE_S = settings.read("AIDOT_OFFLINE_PROBE_S")

# DTLS serve loop, failed opens: ONE jittered-backoff pacer for the ways an
# open fails (ICE never connected, encoder not ready, anything else), from
# 15 s up to a 600 s cap. Three things bend it:
#
# - a floor of AIDOT_BUSY_RETRY_S after an ICE failure: every retry 15 s after
#   one was refused as busy (2026-11-04, an A000088). Why is not known. It was
#   put down to the session that never connected, but the camera takes that one
#   off its count when an offer comes under the same terminal id (read in the
#   firmware), as ours did. Another viewer, or no memory left, gives the same
#   refusal. Do not shorten it before a retry after 3 s is seen to be answered;
# - at the cap the wait is 0.9-1.0 x the cap, never less;
# - a camera the cloud reports offline waits the cap at once, ending early
#   (never before the floor) if the cloud reports it back.
#
# A busy refusal stays on its own flat AIDOT_BUSY_RETRY_S and an encoder still
# cold gets a short burst of quick retries first; neither moves the pacer.
# The wide cap is for a camera that is idle but cloud-online: it never trips
# the offline flag, and each retry costs an open timeout. At the cap the
# per-attempt WARNING drops to an INFO line every _PACER_LOG_EVERY failures. A
# successful open resets it.
_DTLS_RETRY_BASE_S, _DTLS_RETRY_CAP_S = 15.0, 600.0
#: Failures in a row between INFO lines once a pacer is quiet (the rest DEBUG).
_PACER_LOG_EVERY = 6
# Sleep increment for the loops' long waits (_chunked_wait): never one blocking
# asyncio.sleep(interval) call, so stop() is not delayed by up to 10 minutes.
_WAIT_CHUNK_S = settings.read("AIDOT_DTLS_SLOW_PROBE_CHUNK_S")


#: Quick retries for an encoder still cold (a DC-only answer), and how many.
_NOT_READY_BURST_S, _NOT_READY_BURST_MAX = 3.0, 4


def _not_ready_burst_delay(
    burst: int, burst_max: int = _NOT_READY_BURST_MAX
) -> Optional[float]:
    """The quick retry for the ``burst``-th not-ready answer in a row (from 1),
    or None once ``burst_max`` are spent: then the caller's own pacing, so a
    persistently-cold camera is not hammered."""
    return _NOT_READY_BURST_S if 0 < burst <= burst_max else None


def _parse_env_float(name: str, default: float) -> float:
    """A float env var with ``default`` for a missing, malformed or non-finite
    value. Kept for its callers and tests; the rules live in ``settings``."""
    return settings.read_knob(settings.Knob(name, float(default), "float"))


# DTLS serve-open timeout: how long a single async_open_webrtc_stream() call
# in the serve loop is allowed to take before giving up. Tunable via
# AIDOT_DTLS_SERVE_OPEN_TIMEOUT_S for operators who want faster-failing
# retries against a known-dead camera.
#
# 75s, not the impl default of 30s. At 30s this cut the offer-resend short:
# _resend_webrtcreq (webrtc_open.py:2337) re-publishes the same offer at 15s
# and again at 30s, and the second resend died with the attempt that issued
# it. Measured on the live fleet 2026-08-18 16:35-17:29, 118 serve-loop opens:
# 40 answered inside 30s, 65 never answered, and 13 answered LATE at 30.7s to
# 99.5s - every one of them code=200, i.e. the camera accepted the offer and
# our timeout simply expired first. Ten of those thirteen land inside 75s, on
# the peer connection that made the offer, so the answer is directly usable.
#
# The cost is real: async_open_webrtc_stream holds the global
# _WEBRTC_OPEN_GATE (cap AIDOT_MAX_CONCURRENT_OPENS, default 2) for the whole
# open, so a slow open makes other cameras wait longer. It is worth paying
# because two thirds of opens were failing, so the gate was already being
# spent almost entirely on attempts that could not succeed.
_DTLS_SERVE_OPEN_TIMEOUT_S = settings.read("AIDOT_DTLS_SERVE_OPEN_TIMEOUT_S")

# ICE gets its OWN budget, and deliberately not the one above. The open runs two
# SEQUENTIAL waits - signalling (_init_deadline, webrtc_open.py:2467) then ICE
# (webrtc_open.py:3734) - and both used to read `timeout`, so raising the open
# timeout to 75s doubled the worst case to ~150s while holding the global open
# gate (cap AIDOT_MAX_CONCURRENT_OPENS, default 2).
#
# Nothing measured asked for that. Every late answer (30.7-99.5s, all code=200)
# was signalling latency. And ice_wait_timeout's own docstring says why a long
# ICE wait is actively wrong: 45s "is past the ~30 s deadline Home Assistant's
# stream worker allows, which is the failure this project already learned the
# hard way". So signalling gets the long wait; ICE keeps the 30s it always had.
_DTLS_SERVE_ICE_WAIT_S = settings.read("AIDOT_DTLS_SERVE_ICE_WAIT_S")

# Fire-and-forget tasks, held by a strong ref until done (see _bg_tasks.py).
_spawn_bg = spawn_bg_for(__name__)

# The status error of a persistent request that found no connection to use.
_NO_PERSISTENT_MQTT = "no persistent MQTT connection"

# Minimum gap between MQTT credential refetches after the broker refused one.
# One rotation is normal (another login happened); a second refusal that fast
# means refetching is not helping, so back off rather than loop.
_MQTT_CREDENTIAL_REFETCH_FLOOR = 30.0

# How often the "is anyone watching" question may actually reach go2rtc. The
# watchdog loops tick twice a second; asking that often opens a fresh HTTP
# session per camera per tick against the service that also has to serve the
# video. Idle release is measured in minutes, so seconds of staleness here costs
# nothing.
_VIEWER_CHECK_INTERVAL_S = 10.0

# How often a talk in progress looks at the session carrying it.
_TALK_SESSION_CHECK_S = 0.5


async def _cloud_request(
    self,
    method: str,
    url: str,
    *,
    headers: "Callable[[], dict]",
    timeout: float,
    json_body: Any = None,
    data: Optional[str] = None,
    params: Optional[dict] = None,
    with_status: bool = False,
    refresh_timeout: Optional[float] = None,
    read_only: bool = False,
) -> Any:
    """One cloud REST call, as its decoded JSON, with the single auth retry.

    ``method`` is ``"get"`` or ``"post"``. ``headers`` is called for each
    attempt, because the retry must carry the token the refresh just issued.
    Only a dict body is auth-checked: an endpoint that answers with a bare list
    has already succeeded. A function rather than a method so it serves
    whatever ``self`` a caller was bound to.

    The HTTP status is not checked: a 4xx or 5xx reply is decoded like any
    other, and one whose body is not JSON raises. ``with_status`` returns
    ``(status, body)`` instead, the status of the last attempt, and a body
    that does not decode is None rather than an exception, so a caller that
    must tell an error reply from a success can.

    ``data`` is a body that is already JSON text. ``refresh_timeout`` bounds
    the wait for the new token (0: do not ask for one); see
    ``_refresh_for_retry``.

    ``read_only`` says that the request changes nothing and may be sent twice.
    It then goes over the account client's connections, which stay open between
    requests: a new one costs 0.12 s of a request's 0.2 s (measured 2026-12-28).
    The cloud may close such a connection just as it is used again, and aiohttp
    does not repeat a POST by itself, so that one is sent again on a new one.
    """
    import aiohttp

    used_token = ""

    async def _fetch():
        shared = _account_session(self) if read_only else None
        if shared is not None:
            try:
                return await _fetch_over(shared)
            except aiohttp.ClientConnectorError:
                raise  # there is no connection to be had
            except (aiohttp.ServerDisconnectedError, aiohttp.ClientOSError) as exc:
                _LOGGER.debug("cloud: connection was closed, once more: %r", exc)
        async with aiohttp.ClientSession() as session:
            return await _fetch_over(session)

    async def _fetch_over(session):
        nonlocal used_token
        used_token = _access_token(self)
        kwargs: dict = {}
        if data is not None:
            kwargs["data"] = data
        if json_body is not None:
            kwargs["json"] = json_body
        if params is not None:
            kwargs["params"] = params
        async with getattr(session, method)(
            url,
            headers=headers(),
            timeout=aiohttp.ClientTimeout(total=timeout),
            **kwargs,
        ) as resp:
            if not with_status:
                return None, await resp.json(content_type=None)
            try:
                return resp.status, await resp.json(content_type=None)
            except ValueError:  # aiohttp's ContentTypeError included
                return resp.status, None

    status, body = await _fetch()
    if (
        isinstance(body, dict)
        and refresh_timeout != 0
        and self._is_auth_error(body)
        and await _refresh_for_retry(self, body, used_token, refresh_timeout)
    ):
        status, body = await _fetch()  # retry once with the refreshed token
    return (status, body) if with_status else body


#: The longest a request made while a view is opening waits for a new token.
#: The account client's login has no timeout of its own, and an open that
#: waited 10 s for such a request must not come to wait minutes for it.
_OPEN_REFRESH_MAX_S = 8.0


def _account_session(self) -> Any:
    """The HTTP session the account client was given, or None without one.

    Never closed here: it is the application's.
    """
    session = getattr(getattr(self, "client", None), "session", None)
    return session if getattr(session, "closed", None) is False else None


def _access_token(self) -> str:
    """The account's access token as the shared login data holds it now."""
    info = getattr(self, "_user_info", None)
    if not isinstance(info, dict):
        return ""
    return info.get("accessToken") or info.get("access_token") or ""


async def _refresh_for_retry(
    self, body: dict, used_token: str, timeout: Optional[float]
) -> bool:
    """Is there a token worth a second try, after ``body`` refused the first?

    An open asks for several things at once, so one expired token is refused
    several times. One refresh serves them all: a caller that finds the token
    changed since its request went out does not ask for another, which could
    void the one the others are using.

    With ``timeout`` a refresh that takes longer is left to finish on its own,
    for the next request, and this caller goes on without it. It is not
    cancelled: the server may already have replaced the old token.
    """

    async def _one() -> bool:
        lock = getattr(self, "_auth_refresh_lock", None)
        if not isinstance(lock, asyncio.Lock):
            lock = self._auth_refresh_lock = asyncio.Lock()
        async with lock:
            if used_token and _access_token(self) not in ("", used_token):
                return True
            return bool(await self._async_refresh_auth_token(body))

    if timeout is None:
        return await _one()
    task = _spawn_bg(_one())
    done, _ = await asyncio.wait({task}, timeout=timeout)
    if not done:
        _LOGGER.debug(
            "camera %s: no new token within %.0f s, going on without it",
            self.device_id,
            timeout,
        )
        return False
    return not task.cancelled() and task.exception() is None and task.result()


def _event_recording_list_body(
    device_ids: List[str], start_ts: int, end_ts: int, page: int, page_size: int
) -> dict:
    """The ``eventRecordingList`` request body (EventListRequestParamsBean)."""
    return {
        "deviceIds": device_ids,
        "pageNum": page,
        "pageSize": page_size,
        "recordSta": start_ts,
        "recordEnd": end_ts,
    }


async def _event_recording_list_raw(self, body: dict, *, timeout: float) -> Any:
    """POST ``body`` to ``eventRecordingList``; the decoded reply, unchecked."""
    return await _cloud_request(
        self,
        "post",
        f"{self._aidot_v32_base}/playback/eventRecordingList",
        json_body=body,
        headers=self._aidot_headers,
        timeout=timeout,
        read_only=True,
    )


def _parse_account_notice(
    payload, methods: "tuple[str, ...]", device_id: str, *, window: int
) -> "Optional[tuple[dict, dict, Any]]":
    """``(msg, inner, dev)`` of an account notice meant for ``device_id``.

    None for anything else: a payload that names none of ``methods`` in its
    first ``window`` characters (the cheap test, before any JSON is parsed),
    one that does not parse, one whose ``method`` is not in ``methods``, or
    one that names another device. ``dev`` is falsy when the notice names no
    device at all; such a notice is passed on.
    """
    text = str(payload)[:window]
    if not any(method in text for method in methods):
        return None
    try:
        msg = json.loads(payload)
    except Exception:
        return None
    if (msg.get("method") or "") not in methods:
        return None
    inner = msg.get("payload") if isinstance(msg.get("payload"), dict) else {}
    src = str(msg.get("srcAddr") or "")
    dev = (
        inner.get("devId")
        or inner.get("deviceId")
        or msg.get("devId")
        or (src.rsplit(".", 1)[-1] if src else None)
    )
    if dev and dev != device_id:
        return None
    return msg, inner, dev


def _mqtt_publish_delivered(status) -> bool:
    """True if an MQTT command reached the broker (connection up, no error).

    Distinguishes a genuine fire-and-forget publish (broker connected, the device
    simply doesn't ACK) from a refused/failed connection - which returns an empty
    message list too, and must NOT be reported as "sent".
    """
    if not status:
        return True  # no status available: preserve prior best-effort behavior
    if status.get("error"):
        return False
    return status.get("connected", True) is not False


# Failed DTLS sessions (2026-11-04, an A000088): for half an hour its sessions
# died within seconds of opening and, because a connected open resets the
# open-failure pacer, it was reopened on the bare 15 s gate every time -
# hammering an A000088 like that is what wedges its DTLS stack (see
# _DTLS_RETRY_BASE_S). A session FAILED when it ends sooner than
# AIDOT_DTLS_SHORT_SESSION_S (read at each session end) after its open
# succeeded, or ends known to have delivered no video (that camera answers the
# same way on every open, measured 2026-08-17). Only a session that ends on its
# own counts: an idle release (no viewer) returns from the loop before any
# session-end pacing runs, so a camera nobody is watching is never paced here
# however briefly its last session ran.
#
# The wait after a failed session: 30 s after the first, then jittered in
# [30, 45] s, never more than 45 s. On its own ReconnectPacer on the loop
# state, kept apart from the open-failure pacer, so failed sessions neither
# inherit open failures from before a session nor push the open pacer up.
# Capped at 45 s, not the open pacer's 600 s, for the viewer: the serve
# (TsServer) holds a pull for up to 90 s. In the typical case a pull that arrives during
# the wait is still held when the serve comes back: at most 45 s of wait, then
# a 16-25 s cold open and about 8 s to serve-ready. The worst case can exceed
# 90 s - a slow open (up to AIDOT_DTLS_SERVE_OPEN_TIMEOUT_S), up to 12 s to
# install the taps, a slow serve-ready, or an ICE failure on the reopen with
# its own AIDOT_BUSY_RETRY_S floor - and then the pull times out and the
# viewer's player retries. After AIDOT_DTLS_FUTILE_VIDEO_LIMIT failures in a
# row the serve stops reopening and goes dormant (_futile_video_limit).
_SHORT_SESSION_BASE_S, _SHORT_SESSION_CAP_S = 30.0, 45.0


# A camera that closes a session itself after serving video is not a failed
# session, however short. Measured 2026-11-08 on an A000088 viewed from
# outside its network: about one session in three ends 19.5-20.4 s after the
# DTLS handshake with a DTLS close_notify from the camera - consent checks
# answered to the end, the same signalling and data-channel traffic as a
# session that runs on, never seen from the camera's own LAN. The cause found
# since is ours: the camera was not told which path was in use (_pair_in_use in
# protocol.py). This stays for the closes that are the camera's. Pacing one as
# a failure cost a viewer 30-45 s of no picture per close and sent the serve
# dormant after AIDOT_DTLS_FUTILE_VIDEO_LIMIT of them in a row. Such a session
# reopens on the open gate instead, as one that lasted does. It must have
# delivered video and lived _CAMERA_CLOSE_MIN_S, so a camera that closes every
# session at once still meets the backoff, and only _CAMERA_CLOSE_RUN_MAX of
# them in a row reopen at once: a camera that keeps closing (another viewer
# taking its one media slot, say) is paced as before rather than fought for
# the slot. At one close in three, four in a row is about one run in eighty.
_CAMERA_CLOSE_MIN_S = 10.0
_CAMERA_CLOSE_RUN_MAX = 3


# How long a serve cycle waits for a session's first frame. A session with no
# RTP at all by then is ended (_dtls_session_silent): the camera never started
# sending, and would close it 21 s after connect. In two days of one Home
# Assistant's log (2026-12-23/24, 111 sessions of three A000088) 109 had their
# first picture 0.2 to 0.8 s (96) or 3.2 to 3.8 s (13) after connect, and two
# had none. The late ones had lost a packet before SESSION_MODE arrived, which
# was repeated after 3 s then and is after 1 s now (_resend_handshake_sooner),
# so this lets a session lose several. Waiting longer than a dead session
# needs costs a viewer nothing here: the next open is held until 15 s after the
# last one began (AIDOT_DTLS_RETRY_GATE_S), about 13 s after connect.
_FIRST_MEDIA_WAIT_S = 8.0


async def _dtls_session_silent(self, ps: "_DtlsServeLoopState") -> bool:
    """Is it known that not one RTP packet has come in on this session?

    Asked once _FIRST_MEDIA_WAIT_S has passed without a frame. Only silence
    counts: audio alone, or pictures without a keyframe, stay with the
    presence check (AIDOT_DTLS_VIDEO_GRACE_S), and so does a session whose
    canary or packet counts cannot be read. That check's 0 turns this off
    too."""
    if settings.read("AIDOT_DTLS_VIDEO_GRACE_S") <= 0:
        return False
    canary = _current_video_canary(self, ps.pc)
    if canary is None or canary.get("frames", 0) > 0:
        return False
    try:
        stats = await ps.session.get_stats()
    except Exception:
        return False
    # aiortc lists an inbound stream from its first packet on.
    return (
        "error" not in stats
        and "inbound" in stats
        and not any(row.get("packets_received") for row in stats["inbound"])
    )


def _data_channel_state(pc: Any) -> str:
    """What became of a silent session's data channel, for its log line.

    The camera sends only once SESSION_MODE has reached it there. This tells an
    association that never came up, and messages the camera never took, from a
    camera that took them and sent nothing. Best-effort: aiortc's privates."""
    try:
        sctp = pc.sctp
        return "data channel %s, %d message(s) unacknowledged" % (
            sctp._association_state.name.lower().replace("_", " "),
            len(sctp._sent_queue) + len(sctp._outbound_queue),
        )
    except Exception:
        return "data channel state unknown"


def _camera_closed_session(pc: Any) -> bool:
    """Did the camera close ``pc``'s DTLS session itself (a close_notify)?

    Read from OpenSSL's shutdown state on the peer connection's DTLS
    transports: RECEIVED_SHUTDOWN is set only by the peer's close_notify,
    while our own teardown sets SENT_SHUTDOWN (and only on a transport still
    connected), so it can be read after the session has been stopped. aiortc
    keeps the connection in
    a private attribute, so any surprise reads as False - the session is then
    paced as before."""
    try:
        from OpenSSL import SSL

        transports = [t.receiver.transport for t in pc.getTransceivers()]
        sctp = getattr(pc, "sctp", None)
        if sctp is not None:
            transports.append(sctp.transport)
        conns = [t._ssl for t in transports if getattr(t, "_ssl", None) is not None]
        # Every DTLS transport: one unbundled transport closed while the
        # session died of something else is not the camera ending it.
        return bool(conns) and all(
            c.get_shutdown() & SSL.RECEIVED_SHUTDOWN for c in conns
        )
    except Exception:
        return False


def _session_end_wait(
    pacer: "ReconnectPacer",
    lived_s: float,
    *,
    no_video: bool,
    threshold_s: float,
    limit: int,
    camera_closed: bool = False,
    silent: bool = False,
) -> Optional[float]:
    """Seconds to wait before reopening after a DTLS session that lived
    ``lived_s``, on the loop's session ``pacer``; None to stop reopening.

    A session that lasted ``threshold_s`` and is not known to have had no
    video resets the pacer and the loop reopens on its open gate (0), and so
    does one the camera closed itself once it lived _CAMERA_CLOSE_MIN_S:
    ``camera_closed`` is the caller's word that the camera sent a close_notify
    after video was SEEN and that the run of such closes is within
    _CAMERA_CLOSE_RUN_MAX. Any other session is a
    failure: 30 s the first time, then up to 45 s, and None once ``limit``
    (0: no limit) failures have come in a row. A ``silent`` session (ended for
    want of any media, _dtls_session_silent) is counted the same, but as the
    first failure in a row it reopens on the open gate too (0): the next
    session normally streams. A camera that stays silent is paced from the
    second one on."""
    if not no_video and (
        lived_s >= threshold_s or (camera_closed and lived_s >= _CAMERA_CLOSE_MIN_S)
    ):
        pacer.reset()
        return 0.0
    first_failure = pacer.attempt == 0
    delay = pacer.fail_delay()
    if limit and pacer.attempt >= limit:
        return None
    return 0.0 if silent and first_failure else delay


def _open_gate_delay(last_open_at: float, now: float, open_gate: float) -> float:
    """Seconds to wait before the next open to honour the inter-attempt gate.

    The DTLS serve loop spaces OPEN attempts >= open_gate apart, keyed to the
    PREVIOUS open's start (`last_open_at`).  Returns 0 when there is no prior
    open (`last_open_at` is the 0.0 sentinel - monotonic time is never 0) or the
    gate has already elapsed (e.g. after a long healthy session that just died,
    so it reopens immediately), else the remaining gate time.  It is the floor:
    a fast death is spaced at least a full gate from its open-start
    (anti-hammer), and so is the reopen after a silent one.  Any other session
    that ended short has, before the loop gets here,
    already waited at least 30 s from its end (_dtls_serve_loop_session_end),
    so at the default gate (15 s, under that 30 s) it has elapsed; a gate set
    longer than 30 s still owes its remainder."""
    if not last_open_at:
        return 0.0
    remaining = open_gate - (now - last_open_at)
    return remaining if remaining > 0 else 0.0


#: RTP timestamps are 32 bits wide.
_TS_MODULO = 2**32

#: A forward step larger than this is not a frame interval. Half the counter is
#: about 13 hours of a 90 kHz clock, so nothing legitimate comes near it.
_TS_BOGUS_UNWRAP = 2**31


def _unwrap_state() -> dict:
    """Fresh timestamp-correction state for one video tap."""
    return {"prev_raw": None, "offset": 0}


def _correct_ts(state: dict, raw: int) -> int:
    """Undo unwraps that should not have happened, cumulatively.

    aiortc hands the tap an unwrapped, session-rebased timestamp, and it treats
    ANY backward step as the 32-bit counter wrapping - so a reordered or
    re-sent frame comes through as an advance of nearly 2**32, and every
    timestamp after it stays 2**32 too high. The error accumulates: probed on
    the live tap 2026-08-18, 1200 frames carried 22 such artifacts and spanned
    94,493,540,302 ticks, which is 22 x 2**32 on top of the real 7,061,580.

    Each artifact is 2**32 minus a plausible interval (4294961266 is
    2**32 - 6030), so the frame really moved backward a few thousand ticks.
    Holding a running offset restores the whole sequence; correcting one step
    in isolation would leave everything downstream of it shifted.

    The serve mux writes this straight into `pkt.pts`/`pkt.dts`, so uncorrected
    it puts jumps of about 47,721 seconds into a container whose PTS field is
    33 bits wide. The content underneath was always fine: those same 1200
    frames carry an honest 15.3 fps at 6030 ticks per frame, matching the wire.
    """
    _prev = state["prev_raw"]
    if _prev is not None and raw - _prev > _TS_BOGUS_UNWRAP:
        state["offset"] += _TS_MODULO
    state["prev_raw"] = raw
    return raw - state["offset"]


def _new_serve_canary() -> dict:
    """The served-stream video canary, counting at the tap.

    ``frames`` and ``keyframes`` count everything the receiver hands over,
    which is what the presence watchdog reads (``_video_has_started``).
    ``pictures``, ``pict_keyframes`` and ``pict_max_gap`` count what a viewer
    is served: see ``_observe_video_frame``.
    """
    return {
        "frames": 0,
        "keyframes": 0,
        "gap": 0,
        "max_gap": 0,
        "unwrapped": 0,
        "pictures": 0,
        "pict_keyframes": 0,
        "pict_gap": 0,
        "pict_max_gap": 0,
        "resent": 0,
        "pre_keyframe": 0,
        "resent_filter_resets": 0,
        "_v0": None,
        "_hw": {},
    }


def _observe_video_frame(canary: dict, ts: int, kf: bool) -> None:
    """Count one tapped video frame, both as handed over and as served.

    The camera re-sends runs of frames it has already sent: on the A000088
    tap fixture 489 of 1200 frames repeat a presentation time already served
    (40.75%, matching 41-46% measured live), and every consumer - the direct
    publisher, the PyAV mux and the TS recorder - drops them with
    ``is_resent_video_frame``. The raw ``frames`` count therefore runs about
    1.7x the picture rate, which is what the health line showed in 1.0.0rc49
    and why its frame figures came off in rc51.

    ``pictures`` applies the consumers' own rules to the same corrected
    timestamp they receive: nothing counts before the first keyframe (the
    muxes start on one), the presentation time is taken relative to that
    keyframe, a time at or below the high-water mark is a re-send, and a jump
    back of more than ``RESENT_MAX_BACK_S`` is a new timestamp base, which
    restarts the mark as the publisher does rather than counting nothing until
    the old mark is caught up to. Keyframes and the keyframe gap are counted
    on pictures only, so a re-sent keyframe is not a second keyframe.
    """
    canary["frames"] += 1
    if kf:
        canary["keyframes"] += 1
        canary["gap"] = 0
    else:
        canary["gap"] += 1
        if canary["gap"] > canary["max_gap"]:
            canary["max_gap"] = canary["gap"]
    v0 = canary["_v0"]
    if v0 is None:
        if not kf:
            canary["pre_keyframe"] += 1
            return
        canary["_v0"] = v0 = ts
    rel = ts - v0
    hw = canary["_hw"].get("hw")
    if hw is not None and rel < hw - RESENT_MAX_BACK_S * 90000:
        canary["resent_filter_resets"] += 1
        canary["_hw"] = {}
        canary["_v0"] = v0 = ts
        rel = 0
    if is_resent_video_frame(canary["_hw"], rel):
        canary["resent"] += 1
        return
    canary["pictures"] += 1
    if kf:
        canary["pict_keyframes"] += 1
        canary["pict_gap"] = 0
    else:
        canary["pict_gap"] += 1
        if canary["pict_gap"] > canary["pict_max_gap"]:
            canary["pict_max_gap"] = canary["pict_gap"]


def _log_serve_canary(device_id: Optional[str], canary: dict) -> None:
    """One line per N tapped video frames, naming the camera it counts.

    The canary is the only video-rate measurement upstream of every queue, pipe
    and muxer, which makes it the number an investigation reaches for - and
    without the device id it cannot say which camera it describes on a
    multi-camera host.
    """
    _LOGGER.debug(
        "camera %s: serve h264 canary: frames=%d keyframes=%d"
        " max_keyframe_gap=%d cur_gap=%d unwrap_fixed=%d"
        " pictures=%d resent=%d",
        device_id or "?",
        canary["frames"],
        canary["keyframes"],
        canary["max_gap"],
        canary["gap"],
        canary.get("unwrapped", 0),
        canary.get("pictures", 0),
        canary.get("resent", 0),
    )


def _live_video_canary(pc, stored):
    """The canary that is actually being fed, not the one we happened to store.

    `_install_av_taps` records a reference to the canary of the first video
    receiver it taps. If the session ends up delivering on a DIFFERENT receiver
    - or the reference is cleared and not re-set - that stored dict stays at
    zero frames for the life of the session while another one fills up. The
    video-presence watchdog then reads "no video" from a session that is
    streaming perfectly and tears it down.

    Measured 2026-08-18: a camera serving at 0.993x wall clock, canary logging
    frames=3600 and climbing, and the watchdog firing "delivered no video in
    30s" every 35 seconds. Its sibling on the released build fired that warning
    zero times in two and a half hours.

    So prefer the stored reference when it has frames, and otherwise ask the
    peer connection directly. Best-effort: this must never be the reason a
    healthy session is judged dead.
    """
    if stored and stored.get("frames", 0) > 0:
        return stored
    _best = stored
    try:
        for _r in pc.getReceivers():
            _tr = getattr(_r, "track", None)
            if _tr is None or _tr.kind != "video":
                continue
            _qd = getattr(_r, "_RTCRtpReceiver__decoder_queue", None)
            _c = getattr(_qd, "_aidot_serve_canary", None)
            if _c and _c.get("frames", 0) > (_best.get("frames", 0) if _best else 0):
                _best = _c
    except Exception:
        _LOGGER.debug("swallowed exception in _live_video_canary", exc_info=True)
    return _best


#: Quick retries of a battery camera that answered and brought no media, before
#: the pacer takes over. Module-level so the loop and its tests share one number.
_SDES_RETRY_BURST_MAX = 3


def _video_presence_verdict(
    first_video_at: Optional[float],
    connected_at: Optional[float],
    now: float,
    grace: float,
) -> str:
    """Has this session produced video within `grace` seconds of connecting?

    The serve loop's only other liveness test is the ICE/peer-connection state,
    which a session receiving audio and no video passes forever.  Measured
    2026-08-17: an A000088 held one for hours - 62823 audio packets, zero video
    - while Home Assistant retried every 10-40 s and nothing ever re-opened.

    Returns "waiting" while the window is open (or the check is disabled with
    grace <= 0, or the connection has not completed), "ok" once any video frame
    has been seen, and "give-up" when the window closed with none.

    Deliberately one-shot: a session that delivered video and then stopped is a
    different failure with a different remedy, and this check must not claim it.
    """
    if first_video_at is not None:
        return "ok"
    if grace <= 0 or connected_at is None:
        return "waiting"
    return "give-up" if (now - connected_at) > grace else "waiting"


def _current_video_canary(dev: Any, pc: Any) -> Optional[dict]:
    """The serve's video canary as it stands: the one stored on ``dev`` or
    the one actually being fed on ``pc`` (_live_video_canary)."""
    return _live_video_canary(pc, getattr(dev, "_serve_video_canary", None))


def _note_video_started(dev: Any, canary: Optional[dict]) -> bool:
    """Has ``canary`` seen usable video yet (a keyframe)? If so, also store it
    on ``dev`` as the serve's canary, so the canary log line describes the
    live session. Used by the serve cycle's in-loop check and by its re-read
    at the end of the cycle, with the canary from _current_video_canary."""
    if _video_has_started(canary):
        dev._serve_video_canary = canary
        return True
    return False


def _video_has_started(canary: Optional[dict]) -> bool:
    """Has this session delivered video a consumer can actually use?

    "Frames arrived" is not enough. The serve mux begins on a keyframe and
    discards everything before it, so a session carrying only P-frames yields
    an empty stream however many frames come in. Measured 2026-08-17 on an
    A000088: 600 frames, zero keyframes, ~15 PLIs, three empty segments - and
    the presence watchdog quiet throughout because it read the frame count.

    So the answer is the keyframe count when the canary keeps one. A canary
    that never learned to count keyframes falls back to frames, so an older
    shape is not read as permanently video-less.
    """
    if not canary:
        return False
    if "keyframes" in canary:
        return canary.get("keyframes", 0) > 0
    return canary.get("frames", 0) > 0


def _futile_video_limit(env: Optional[dict] = None) -> int:
    """Consecutive failed DTLS sessions (short, or known to have had no video)
    before the loop stops re-opening and goes dormant.

    Noticing is only half the fix.  The camera that prompted this answers the
    same way on every fresh open, and a video-less session is otherwise a CLEAN
    open - so a loop that simply re-opened would wake the camera after every
    session-end wait (30-45 s, _dtls_serve_loop_session_end) indefinitely,
    which is not an improvement on staying quiet. A session that dies short
    every time is the same case, and counts on the same pacer.

    ``AIDOT_DTLS_FUTILE_VIDEO_LIMIT=0`` disables the abandon.  Mirrors
    AIDOT_FUTILE_KEEPALIVE_LIMIT on the SDES path, which exists for the same
    reason.
    """
    return settings.read("AIDOT_DTLS_FUTILE_VIDEO_LIMIT", env)


_FFMPEG_MISSING_MSG = (
    "ffmpeg not found on PATH; install ffmpeg to enable recording/transcoding.\n"
    "  Ubuntu/Debian:    sudo apt install ffmpeg\n"
    "  macOS (Homebrew): brew install ffmpeg\n"
    "  Windows:          https://ffmpeg.org/download.html"
)


def _ffmpeg_path(binary: str = "ffmpeg") -> Optional[str]:
    """Return the resolved path to the ffmpeg binary, or None if not on PATH."""
    import shutil

    return shutil.which(binary)


# Runtime import: device_client defines these classes BEFORE importing this
# module (the package __init__ loads aidot.device_client first), so the
# partially-initialized module already exposes them here.
try:
    from ..device_client import DeviceStatusData
except ImportError as _exc:  # pragma: no cover - ordering contract violation
    raise ImportError(
        "aidot.camera.client must be imported via aidot.device_client "
        "(import aidot first); keep the camera import block in "
        "device_client.py below the DeviceStatusData/DeviceInformation "
        "definitions"
    ) from _exc


# --------------------------------------------------------------------------- #
# JPEG snapshot helper
# --------------------------------------------------------------------------- #


# A snapshot taken while the camera already has a live session takes its still
# from that session (see CameraMixin._async_live_still) rather than opening a
# second one. A still is taken from a keyframe at most _LIVE_STILL_FRESH_S old;
# with none that recent the snapshot waits up to _LIVE_STILL_WAIT_S (and never
# past its own timeout) for the next. A DTLS camera (A000088) sends one every
# 3.0 s of its own accord, so it is normally seconds away, and a short wait
# costs far less than the second session it saves.
_LIVE_STILL_FRESH_S = 10.0
_LIVE_STILL_WAIT_S = 3.5
# A video path that has kept no keyframe this long is not producing stills
# (an ffmpeg-served H.264 session, or keyframes that never carry their
# parameter sets): the snapshot opens its own session at once, not after a wait.
_LIVE_STILL_FEEDING_S = 30.0


def _write_still(output_path: str, data: bytes) -> bool:
    """Write an encoded JPEG to ``output_path`` (blocking)."""
    import os

    try:
        os.makedirs(os.path.dirname(os.path.abspath(output_path)) or ".", exist_ok=True)
        with open(output_path, "wb") as fh:
            fh.write(data)
        return True
    except OSError as exc:
        _LOGGER.warning("async_snapshot: could not write %s: %s", output_path, exc)
        return False


def _save_frame_as_jpeg(image_data: Any, output_path: str) -> bool:
    """Write a PIL Image or RGB numpy array to a JPEG file.

    image_data must already be fully decoded from any PyAV buffer before this
    is called (PIL Image and ndarray are both independent copies).
    """
    import os

    os.makedirs(os.path.dirname(os.path.abspath(output_path)) or ".", exist_ok=True)

    # PIL Image path (fastest, no subprocess)
    if hasattr(image_data, "save"):
        try:
            image_data.save(output_path, "JPEG")
            return True
        except Exception as exc:
            _LOGGER.warning("async_snapshot: PIL save failed: %s", exc)
            return False

    # numpy ndarray path - try PIL then ffmpeg
    try:
        import numpy as _np

        if isinstance(image_data, _np.ndarray):
            try:
                from PIL import Image as _PILImage

                _PILImage.fromarray(image_data).save(output_path, "JPEG")
                return True
            except ImportError:
                pass
            # Pillow not available - pipe raw RGB to ffmpeg
            import subprocess as _sp

            if _ffmpeg_path() is None:
                _LOGGER.warning("async_snapshot: %s", _FFMPEG_MISSING_MSG)
                return False
            h, w = image_data.shape[:2]
            r = _sp.run(
                [
                    "ffmpeg",
                    "-y",
                    "-f",
                    "rawvideo",
                    "-pix_fmt",
                    "rgb24",
                    "-s",
                    f"{w}x{h}",
                    "-i",
                    "pipe:0",
                    "-vframes",
                    "1",
                    output_path,
                ],
                input=image_data.tobytes(),
                capture_output=True,
                timeout=15,  # bound the hang; a wedged ffmpeg must not block forever
            )
            return r.returncode == 0
    except Exception as exc:
        _LOGGER.warning("async_snapshot: encode failed: %s", exc)

    return False


def _is_self_referential_source(source: str, stream_name: str) -> bool:
    """True when registering ``source`` under ``stream_name`` would loop.

    A go2rtc stream whose source is its own RTSP address becomes its own
    producer: the stream lists a producer, nothing feeds it, and every consumer
    gets a connection with no media.  That is exactly the shape of a PUSH URL,
    ``rtsp://host:8554/<stream name>`` - the address the keepalive publishes to.
    """
    if not source or not stream_name:
        return False
    if not source.lower().startswith(("rtsp://", "rtsps://")):
        return False
    path = urlparse(source).path.strip("/")
    return path == stream_name


#: Packets the serve's demuxer may hold while it waits for a gap to fill.  A
#: keyframe on an A001064 is 146-190 KB - roughly 130 packets - so anything
#: smaller than a few hundred cannot ride out a burst that arrives out of order.
#: Env-overridable because the right value depends on the link, not on us.
_SERVE_REORDER_QUEUE = settings.read("AIDOT_SERVE_REORDER_QUEUE")

#: How long (microseconds) the demuxer waits for a missing packet before moving
#: on.  Bounded on purpose: waiting forever turns loss into a stall, which is the
#: failure this is meant to prevent.
_SERVE_MAX_DELAY_US = settings.read("AIDOT_SERVE_MAX_DELAY_US")

#: How long (seconds) the serve ffmpeg waits with NO packets on any RTP socket
#: before its SDP input errors out ("Error during demuxing: Operation timed
#: out") and the serve dies.  ffmpeg's own default is 10 s (READ_PACKET_TIMEOUT_S,
#: applied through the sdp demuxer's ``listen_timeout`` option).  Measured on an
#: A001064 (2026-08-24/25): the camera episodically stops transmitting for
#: >=10 s mid-session, and every reopen afterwards succeeds immediately, so the
#: link recovers on a 10-20 s scale.  A mains camera therefore gets 30 s to ride
#: the gap out; a battery camera keeps ffmpeg's 10 s default, because its stops
#: are real sleeps that only a reopen (with its wake) ends - waiting longer just
#: freezes the picture.  ``AIDOT_SERVE_INPUT_TIMEOUT_S`` overrides both.
_SERVE_INPUT_TIMEOUT_MAINS_S = 30
_SERVE_INPUT_TIMEOUT_BATTERY_S = 10


def _is_http_serve_url(url) -> bool:
    """True for a pull serve (``http://...``) - the only kind the direct TS
    server can stand in for. ``-`` (stdout) and ``rtsp://`` (push) are not."""
    return str(url or "").lower().startswith("http://")


def _dtls_serve_mode(url) -> str:
    """Where the DTLS serve sends a camera's media, by its serve URL.

    - ``rtsp://`` -> ``"publish"``: the direct publish (``dtls_rtp_publish_run``)
      pushes H.264 and A-law, plus AAC unless ``AIDOT_PUBLISH_AAC`` is off.
      Whatever ``AIDOT_DIRECT_PUBLISH`` says: the ffmpeg push it used to fall
      back to transcoded the mux's AAC back to A-law, which the publish
      already sends as the camera's own.
    - ``-`` -> ``"stdout"``: the mux's MPEG-TS on this process's stdout, for a
      go2rtc ``exec:`` source, which owns the process's lifecycle.
    - ``http://`` -> ``"pull"``: the mux's MPEG-TS served to whoever dials the
      URL's port (go2rtc).
    - anything else -> ``"none"``: nothing can serve it.
    """
    if is_publishable_url(url):
        return "publish"
    if url == "-":
        return "stdout"
    if _is_http_serve_url(url):
        return "pull"
    return "none"


def _resolve_serve_input_timeout_s(is_battery: bool) -> int:
    """Seconds the serve's SDP input tolerates total silence before erroring.

    Pure policy (unit-testable): the env override wins for every camera; else
    mains rides out a transmit gap and battery keeps the fast default.
    """
    _env = settings.read("AIDOT_SERVE_INPUT_TIMEOUT_S")
    if _env:
        try:
            return max(1, int(_env))
        except ValueError:
            pass
    return (
        _SERVE_INPUT_TIMEOUT_BATTERY_S if is_battery else _SERVE_INPUT_TIMEOUT_MAINS_S
    )


#: How long to wait after a camera answers -50002 / -50015 ("no free session").
#: Both loops used to wait _MAX_DELAY (300s) on the belief that the camera
#: "releases slowly". Measured 2026-08-07 on an A001064: reopening 2s after a
#: close is refused, 8s reopens cleanly, every time - and that was minting a
#: fresh peerid each attempt, the case the old comment warned about. A camera
#: that clears in seconds paired with a five-minute refusal to retry is
#: indistinguishable from one that needs a long rest, which is the likeliest
#: origin of this project's "battery cameras need 30-45 minutes" rule.
#: Still a real wait: retrying instantly would hammer a camera that genuinely
#: has none free, and on a battery model risks a wake-then-sleep loop.
_BUSY_BACKOFF_S = settings.read("AIDOT_BUSY_BACKOFF_S")

#: Consecutive background sessions that deliver NO media before the keepalive
#: stops reopening a battery camera. Observed 2026-08-07 on an A001513: 22 opens
#: across ~8 hours, none of them delivering media, because the loop escalated
#: its backoff but had no condition under which it ever stopped. On a mains
#: camera that is wasteful; on a battery one it spends charge, and a unit has
#: already been drained to 5% that way.
#: 0 disables the ceiling entirely.
_FUTILE_KEEPALIVE_LIMIT = settings.read("AIDOT_FUTILE_KEEPALIVE_LIMIT")


def _next_no_media_streak(no_media_streak: int, healthy: bool) -> int:
    """The streak after a keepalive session that was (or was not) healthy.

    The ceiling counts CONSECUTIVE failures, so a session that delivered media
    resets it to zero. Without that reset the count is cumulative and a camera
    that merely fails occasionally - five scattered no-media sessions spread
    across a day, each one separated by sessions that worked - eventually trips
    a limit meant for cameras that never deliver anything at all, and has its
    background keepalive stopped for good.
    """
    if healthy:
        return 0
    return no_media_streak + 1


def _should_abandon_keepalive(
    no_media_streak: int, *, is_battery: bool, limit: int = _FUTILE_KEEPALIVE_LIMIT
) -> bool:
    """Should the background keepalive stop reopening this camera?

    Only for battery cameras. A mains camera has no charge to protect, and the
    same persistence is what recovers a stream after a router reboot or a
    power-cycle - there the loop is the feature.

    Scoped to the BACKGROUND loop. A view still opens a session on demand: the
    user asking to see the camera is new information, and a retry ceiling should
    not decide on their behalf that it cannot work.
    """
    if not is_battery or limit <= 0:
        return False
    return no_media_streak >= limit


def _aac_silence_mix_args(audio_gain_db) -> list:
    """ffmpeg arguments that mix the camera's audio over silence and encode AAC.

    Shared by the http-listen serve and the RTSP push, which carried the same
    twenty arguments twice. A continuous ``anullsrc`` under
    ``amix(normalize=0)`` feeds the encoder from t=0 and is a no-op wherever
    real audio is present, so sparse battery PCMA cannot stall the output.
    """
    return [
        "-f",
        "lavfi",
        "-i",
        "anullsrc=r=8000:cl=mono",
        "-filter_complex",
        (
            "[0:a]aresample=async=1[a0];"
            "[a0][1:a]amix=inputs=2:duration=longest:normalize=0,"
            f"volume={audio_gain_db}dB[aout]"
        ),
        "-map",
        "0:v:0",
        "-map",
        "[aout]",
        "-c:v",
        "copy",
        "-c:a",
        "aac",
        "-ar",
        "48000",
        "-b:a",
        "128k",
    ]


def _build_sdes_serve_cmd(
    *,
    sdp_path: str,
    rtsp_push_url: Optional[str] = None,
    output_path: Optional[str] = None,
    max_seconds: Optional[float] = None,
    sdes_audio: bool = False,
    audio_gain_db: float = -8.0,
    push_video_only: bool = False,
    video_decoder: Optional[list] = None,
    input_timeout_s: Optional[int] = None,
    keep_probe_packets: bool = False,
    capture_audio_aac: bool = False,
    growing: bool = False,
) -> list:
    """Build the ffmpeg argv for the SDES bridge serve.

    Pure (no I/O - the caller creates any output directory and resolves
    ``sdes_audio`` / ``audio_gain_db`` from opts/env).  Four destinations:

    - ``rtsp_push_url`` is http(s)  -> PULL model: serve mpegts over an
      ``-listen`` socket so go2rtc / HA's stream integration pull it (no go2rtc
      pre-registration).
    - ``rtsp_push_url`` is anything else -> legacy PUSH model: publish to an RTSP
      server (``-f rtsp``), for callers running their own pre-registered go2rtc.
    - ``output_path`` -> record to file.
    - neither -> ``-f null`` (keep ffmpeg alive draining SRTP, write nothing).

    AUDIO (the http-listen serve and the RTSP push): the mpegts mux writes its PAT/PMT once
    every mapped stream has produced a packet.  Video is ``-c:v copy`` (parameters
    known from the SDP at once); the ``-c:a aac`` encoder needs PCM samples to emit
    a frame, and battery cameras send PCMA sparsely.  So we feed the encoder a
    continuous ``anullsrc`` silence base and ``amix`` the real PCMA over it
    (``normalize=0`` -> the 0-valued silence is a no-op whenever real audio is
    present): the encoder is fed from t=0 so the PMT writes promptly and any gaps
    are filled with silence.  go2rtc/HA pulls this mpegts the same way as the
    video-only serve, so the pull model is unchanged.
    ``volume`` is the stateless hot-mic trim (dynamic normalizers regressed the
    pipe in testing).  The RTSP push uses the SAME silence-base mix, for a second
    reason as well as the sparse-battery one: it publishes G.711 otherwise, and
    fMP4/MSE cannot carry G.711, so browsers on the MSE path heard nothing.
    File recording is -c copy, except a live recording that ends up in
    MPEG-TS (``capture_audio_aac``: a ``.ts`` target, or the capture of an MP4
    or QuickTime one), whose audio is encoded the same way: G.711 copied into
    MPEG-TS is not readable as audio."""
    # `int()` here truncated every sub-second bound to `-t 0`, which asks ffmpeg
    # for no output at all. Keep whole seconds whole so the common case stays
    # readable, and let a fractional bound through as itself.
    time_args = ["-t", "%g" % float(max_seconds)] if max_seconds else []

    if rtsp_push_url:
        _warn_lan_serve(_serve_host(rtsp_push_url), context="sdes-serve")

    if rtsp_push_url and rtsp_push_url.startswith("http"):
        if sdes_audio:
            dest_args = [
                # Silence-base mix: a continuous a-law-rate anullsrc keeps the AAC
                # encoder fed from t=0 so the mpegts PMT writes promptly on sparse
                # battery PCMA; real audio mixes over the 0-valued silence
                # (normalize=0 -> no-op when audio is present).
                *_aac_silence_mix_args(audio_gain_db),
                *time_args,
                "-f",
                "mpegts",
                "-listen",
                "1",
                rtsp_push_url,
            ]
        else:
            dest_args = [
                "-c:v",
                "copy",
                "-an",
                *time_args,
                "-f",
                "mpegts",
                "-listen",
                "1",
                rtsp_push_url,
            ]
    elif rtsp_push_url and sdes_audio and not push_video_only:
        # PUSH + audio: encode AAC rather than pass G.711 through.
        #
        # Passthrough was right for WebRTC, which carries PCMA natively - but
        # fMP4/MSE has no mapping for G.711, so every browser on the MSE path got
        # a silent stream. Measured on the live fleet 2026-08-21: producer
        # `audio, recvonly, PCMA/8000`, go2rtc sender `pcm_alaw`, and MSE
        # negotiated `avc1.*` alone with no audio codec at all. Encoding AAC here
        # makes one publish serve both consumers. Video stays `-c:v copy`; it is
        # never gated on audio.
        #
        # Battery cameras send PCMA sparsely, and an AAC encoder with no input
        # samples emits no frames - the same hazard the http-listen serve already
        # solves. Reuse its fix verbatim: a continuous anullsrc under
        # amix(normalize=0) feeds the encoder from t=0 and is a no-op wherever
        # real audio is present, so sparse audio cannot stall the publish.
        dest_args = [
            *_aac_silence_mix_args(audio_gain_db),
            *time_args,
            "-f",
            "rtsp",
            "-rtsp_transport",
            "tcp",
            rtsp_push_url,
        ]
    elif rtsp_push_url:
        # PUSH without usable audio: G.711 passthrough (-c copy) as always -
        # EXCEPT when the audio payload type was never observed
        # (push_video_only): announcing an un-narrowed audio line the server
        # cannot accept kills the whole publish with 400 Bad Request, so map
        # video only and announce clean. That guard outranks a request for
        # audio - a silent picture beats no picture.
        dest_args = [
            *(["-map", "0:v:0", "-c:v", "copy"] if push_video_only else ["-c", "copy"]),
            *time_args,
            "-f",
            "rtsp",
            "-rtsp_transport",
            "tcp",
            rtsp_push_url,
        ]
    elif output_path and growing:
        # A played SD recording that is watched while it is written
        # (sd_playback.RecordingFeed). Sound may come long after its picture
        # (whole_sound), and the muxer waits for it however long that is; what
        # it has goes to the file at once.
        # ffmpeg reads the first H.265 picture from RTP without a timestamp,
        # whatever is sent, and warned of it in every recording's log. Its place
        # is the start, where the feed's sound starts too: ffmpeg's own count.
        dest_args = [
            *["-map", "0:v:0", "-map", "0:a:0", "-c:v", "copy"],
            *["-bsf:v", "setts=pts='if(eq(PTS,NOPTS),max(DTS,0),PTS)'"],
            *["-af", "aresample=async=1:first_pts=0"],
            *["-c:a", "aac", "-ar", "48000", "-b:a", "64k"],
            *time_args,
            *["-max_interleave_delta", "0", "-flush_packets", "1"],
            *["-f", "mpegts", output_path],
        ]
    elif output_path and capture_audio_aac:
        # A live recording into MPEG-TS: a .ts target, or the capture of an
        # MP4/QuickTime one. The camera's audio is G.711, and stream-copied
        # into MPEG-TS that is a private data stream no reader takes for
        # audio ("is muxed as a private data stream and may not be recognized
        # upon reading"): the file played silent, and the copy into an MP4
        # target found no audio at all. So the audio is encoded, with the
        # serve's own silence-base mix - a battery camera's sparse audio must
        # not hold the file up.
        dest_args = [
            *_aac_silence_mix_args(audio_gain_db),
            *time_args,
            "-f",
            "mpegts",
            output_path,
        ]
    elif output_path:
        # Any other file recording (another container the caller named, a
        # played SD recording) is a plain copy of the narrowed SDP.
        dest_args = ["-c", "copy", *time_args, output_path]
    else:
        dest_args = [*time_args, "-f", "null", "/dev/null"]

    # Decoder selection applies to the ``-f null`` drain alone - it is the only
    # destination that decodes; every other one is ``-c copy``.  The caller
    # passes ready-made input arguments, either ``["-hwaccel", m]`` or
    # ``["-c:v", name]``, and they must sit BEFORE ``-i``: after ``-i`` ffmpeg
    # reads ``-c:v`` as an ENCODER, and ``-hwaccel`` is an input option that has
    # no meaning there at all.  Empty or None means ffmpeg chooses, as always.  Keep the decode: it is what proves frames are not merely
    # arriving but decodable, which is what catches a parameter-set mismatch
    # that otherwise presents as a permanently black picture.
    decode_args = (
        list(video_decoder)
        if video_decoder and not rtsp_push_url and not output_path
        else []
    )
    return [
        "ffmpeg",
        "-y",
        "-loglevel",
        "warning",
        "-protocol_whitelist",
        "file,rtp,udp,srtp",
        *decode_args,
        # 2 s analyzeduration: the camera sends SPS+PPS+IDR in the first burst;
        # 15 s consumed nearly all packets during analysis.  PLI re-arms an IDR
        # every 5 s so parameters always re-arrive.
        #
        # ``discardcorrupt`` is the loss half of this: both ends of this path are
        # wireless (the camera, and typically the host), so RTP arrives with real
        # gaps.  Measured on the reference install: `RTP: missed N packets` with
        # ZERO drops on every socket in the path, which means the packets were
        # lost before they ever reached the box.  Without this ffmpeg passes the
        # damaged frame downstream and then backs its input queue up behind the
        # reordering it thinks it needs - "max delay reached. need to consume
        # packet" - and the serve eventually dies, taking every viewer with it.
        # A brief artefact is a far better outcome than a dropped stream.
        # Stamp by ARRIVAL rather than by the camera's clock.
        #
        # Instrumented on an A001513 2026-09-12: the camera emits a packet that
        # is the NEXT IN SEQUENCE (seq_delta=1), that nobody asked to be resent
        # (repeat_age=None, pending=0), and whose RTP timestamp is ~1.7 s in the
        # PAST - on a 30-second period. Nothing is late, reordered or lost: the
        # timestamps themselves arrive broken, so there is no packet worth
        # dropping. ffmpeg absorbs it by clamping ("Non-monotonic DTS ...
        # changing to"), which is fine for the live view but is what makes Home
        # Assistant's recorder refuse a cold mux.
        #
        # For a live source, arrival IS the honest clock. Both media share one
        # input - one SDP, one BUNDLEd 5-tuple - so this applies to audio and
        # video alike and their relative timing is preserved.
        #
        # MEASURED ON THE BOX, not locally: four local harnesses could not
        # reproduce the warning at all, because it is a muxer complaint and only
        # the box runs `-c copy -f rtsp` into a live go2rtc consumer. The
        # baseline there is 6.1-6.8 warnings per streaming-minute on an A001513.
        #
        # Input option: after -i it would not reach the input at all.
        #
        # NEVER together with a `max_seconds` bound. Wallclock stamping rewrites
        # PTS to epoch values and `-t` then measures against a timeline that no
        # longer starts near zero; measured on ffmpeg 8.1.2 a 3 s bound produced
        # an unusable 262-byte file, and on 9.0.1 it overran to end-of-input
        # instead. Moving `-t` to the input side does not help - both placements
        # fail. Only a bounded run gives this up, and a bounded run is a
        # snapshot or the `-f null` drain, never the live stream.
        # Nor for SD playback (``keep_probe_packets``): a recording arrives
        # faster than it plays, and its timing is put right afterwards from
        # the camera's per-frame recording time (sd_playback.PlaybackClock),
        # which needs the camera's own RTP timestamps in the file.
        *(
            ["-use_wallclock_as_timestamps", "1"]
            if not max_seconds and not keep_probe_packets
            else []
        ),
        # ``nobuffer`` drops what ffmpeg reads while probing the input (up to
        # -analyzeduration / -probesize) - latency a live view does not want.
        # A recording's opening seconds are not latency, they are the clip:
        # at 2560x1440 H265 the probe took its first ~3 s (A001064,
        # 2026-10-27), so SD playback keeps them (``keep_probe_packets``).
        "-fflags",
        "+genpts+discardcorrupt"
        if keep_probe_packets
        else "+nobuffer+genpts+discardcorrupt",
        "-analyzeduration",
        "2000000",
        "-probesize",
        "500000",
        # Reordering headroom.  The default (-1) leaves the demuxer with almost
        # none, so a burst that arrives out of order reads as loss.  A keyframe
        # here is 146-190 KB - about 130 packets - so the queue has to be able to
        # hold more than one of them, and max_delay bounds how long it will wait
        # before giving up on a gap rather than stalling the pipeline.
        "-reorder_queue_size",
        str(_SERVE_REORDER_QUEUE),
        "-max_delay",
        str(_SERVE_MAX_DELAY_US),
        # Input silence tolerance: the sdp demuxer's ``listen_timeout`` doubles
        # as its packet-read timeout (READ_PACKET_TIMEOUT_S, ffmpeg default
        # 10 s).  See _resolve_serve_input_timeout_s for the mains/battery
        # policy.  Input option, so it must sit before -i; None keeps ffmpeg's
        # default (no behavior change for callers that do not opt in).
        *(
            ["-listen_timeout", str(int(input_timeout_s))]
            if input_timeout_s is not None
            else []
        ),
        "-i",
        sdp_path,
        *dest_args,
    ]


_WEBRTC_OPEN_GATE: "Optional[asyncio.Semaphore]" = None


def _get_webrtc_open_gate() -> "asyncio.Semaphore":
    """Global gate that serializes WebRTC handshakes across ALL cameras.

    HA prefetches every camera's stream at once; 7 simultaneous handshakes drown
    the shared MQTT signaling channel and the cameras never answer
    ('no webrtcResp'). Limiting how many open concurrently lets them connect
    reliably. Tunable via AIDOT_MAX_CONCURRENT_OPENS (default 2).
    """
    global _WEBRTC_OPEN_GATE
    if _WEBRTC_OPEN_GATE is None:
        _WEBRTC_OPEN_GATE = asyncio.Semaphore(
            settings.read("AIDOT_MAX_CONCURRENT_OPENS")
        )
    return _WEBRTC_OPEN_GATE


# How long a BATTERY camera's open may hold its place on the open gate.
#
# Most of a battery open is not signalling but waiting on the camera: up to
# 17 s for it to wake (12 s, a resend, 5 s more) and then up to 75 s for its
# first media (_FIRST_MEDIA_WAIT_S in sdes_open). Holding the gate through all
# of that let two stalled battery cameras - the default cap is 2 - hold every
# other camera's open for over a minute. Past this long a battery open gives
# its place back and carries on without it.
#
# 20 s covers the whole wake wait and the offer sent after it, so the burst
# the gate exists for is still spaced out; a healthy battery open has its first
# media 5-11 s in and never reaches it. A mains open keeps its place for the
# whole open, as before.
_BATTERY_OPEN_GATE_HOLD_S = 20.0


def _note_open_queue_wait(dev: Any, step: int, now: float) -> None:
    """One of ``dev``'s opens started (+1) or stopped (-1) waiting for its
    place on the open gate.

    What is counted is the time at least one of the camera's opens was
    waiting, so two that wait side by side - a snapshot's open beside the
    keepalive's - count the seconds once. Read back through
    ``open_queue_wait_s``.
    """
    if dev is None:
        return
    waiting = dev._open_queue_waiters + step
    if step > 0 and waiting == 1:
        dev._open_queue_since = now
    elif waiting <= 0:
        waiting = 0
        if dev._open_queue_since is not None:
            dev._open_queue_waited_s += max(0.0, now - dev._open_queue_since)
        dev._open_queue_since = None
    dev._open_queue_waiters = waiting


class _OpenGateSlot:
    """One open's place on the global open gate (_get_webrtc_open_gate).

    ``hold_s`` bounds how long the place is held: past it the place goes back
    to the gate and the open goes on without it. None holds it for the whole
    open. Given back exactly once, whichever comes first.
    """

    def __init__(
        self, hold_s: Optional[float], device_id: Any = None, waiter: Any = None
    ) -> None:
        self._hold_s = hold_s
        self._device_id = device_id
        # The device whose open this is: the time it waits for its place is
        # counted on it (see _note_open_queue_wait). None counts nothing.
        self._waiter = waiter
        self._gate: "Optional[asyncio.Semaphore]" = None
        self._timer: "Optional[asyncio.TimerHandle]" = None
        self._released = False

    async def __aenter__(self) -> "_OpenGateSlot":
        gate = _get_webrtc_open_gate()
        _note_open_queue_wait(self._waiter, +1, time.monotonic())
        try:
            await gate.acquire()
        finally:
            _note_open_queue_wait(self._waiter, -1, time.monotonic())
        self._gate = gate
        if self._hold_s is not None:
            self._timer = asyncio.get_running_loop().call_later(
                self._hold_s, self._hold_expired
            )
        return self

    def _hold_expired(self) -> None:
        if self._released:
            return
        _LOGGER.info(
            "camera %s: battery open still going after %.0fs - giving its"
            " open-gate place to the next camera",
            self._device_id,
            self._hold_s,
        )
        self._release()

    def _release(self) -> None:
        if not self._released and self._gate is not None:
            self._released = True
            self._gate.release()

    async def __aexit__(self, *_exc: Any) -> bool:
        if self._timer is not None:
            self._timer.cancel()
        self._release()
        return False


#: How long an open that failed or was cancelled waits for its teardown - the
#: peer connection's close, which is also what tells the camera the session
#: is over - before it lets its exception go. A Home Assistant stop cancels
#: opens and must not wait on a teardown that has stalled; past this the
#: teardown finishes in the background.
_OPEN_ABORT_WAIT_S = 3.0


def _open_end_word(exc: Optional[BaseException]) -> str:
    """How an open that did not complete ended, for the teardown line."""
    return "cancelled" if isinstance(exc, asyncio.CancelledError) else "failed"


async def _run_open_abort(
    abort: "Callable[[], Any]",
    device_id: Any,
    exc: Optional[BaseException],
    wait_s: float = _OPEN_ABORT_WAIT_S,
) -> None:
    """Run a failed or cancelled open's teardown, waiting at most ``wait_s``.

    The teardown runs as its own task, shielded, so neither the time bound
    nor a second cancellation of the open cuts it short: it carries on in the
    background. Never raises. ``abort`` returns whether it told the camera to
    close the session (an RTCP BYE and a DTLS close_notify, as a normal stop
    sends), which frees its viewer slot at once rather than when the camera
    times the session out; that is logged at INFO.
    """
    try:
        task = _spawn_bg(abort())
        told = await asyncio.wait_for(asyncio.shield(task), wait_s)
    except TimeoutError:
        _LOGGER.debug(
            "camera %s: open teardown still running after %.0fs; finishing it"
            " in the background",
            device_id,
            wait_s,
        )
        return
    except BaseException:
        _LOGGER.debug(
            "camera %s: swallowed exception in %s",
            device_id,
            "_run_open_abort",
            exc_info=True,
        )
        return
    if told:
        _LOGGER.info(
            "camera %s: open %s - told the camera to close the session",
            device_id,
            _open_end_word(exc),
        )


_STREAM_SLOTS: "Optional[asyncio.Semaphore]" = None
_STREAM_SLOTS_CAP: int = 0


def _stream_slots_default() -> int:
    """The configured cap: an explicit env override, else the built-in default."""
    return settings.read("AIDOT_MAX_CONCURRENT_STREAMS")


def configure_stream_limits(max_streams: int) -> int:
    """Raise the concurrent-serve cap to fit the fleet; return the cap in force.

    The default cap of 3 is a host-protection guard, but it silently STARVES an
    account with more cameras than that: a camera holds its slot for the life of
    its serve, so on a fleet of 4 DTLS cameras the fourth waits forever while the
    other three are kept alive - it simply never streams, with no error anywhere.
    Confirmed live on a 4-camera fleet, where the library logged "waiting for a
    stream slot (cap reached)" for the odd one out on every attempt.

    A consumer that knows how many cameras it is about to drive (the Home
    Assistant integration knows its camera count) should call this so the cap is
    never below the fleet size.

    ``AIDOT_MAX_CONCURRENT_STREAMS`` still wins when set: an operator who
    deliberately capped a small host means it, and would rather have cameras take
    turns than have the host fall over.  The cap only ever grows - shrinking it
    would strand a camera that already holds a slot.
    """
    global _STREAM_SLOTS, _STREAM_SLOTS_CAP
    if settings.is_set("AIDOT_MAX_CONCURRENT_STREAMS"):
        _get_stream_slots()  # ensure it exists so the cap is populated
        return _STREAM_SLOTS_CAP
    target = max(1, int(max_streams))
    slots = _get_stream_slots()
    if target > _STREAM_SLOTS_CAP:
        for _ in range(target - _STREAM_SLOTS_CAP):
            slots.release()  # grows the semaphore's permit count
        _LOGGER.info(
            "concurrent-serve cap raised from %d to %d to fit the camera fleet",
            _STREAM_SLOTS_CAP,
            target,
        )
        _STREAM_SLOTS_CAP = target
    return _STREAM_SLOTS_CAP


def _get_stream_slots() -> "asyncio.Semaphore":
    """Global cap on concurrently-ACTIVE camera serves (vs the open-gate, which
    only limits concurrent handshakes).  Each active DTLS serve runs an aiortc
    decode + a PyAV mux thread + an AAC encoder; on a small host (Raspberry Pi)
    too many at once overwhelm it.  A camera holds a slot for the lifetime of its
    serve and waits for one if the cap is reached.  Tunable via
    AIDOT_MAX_CONCURRENT_STREAMS (default 3).

    NOT an app-parity feature - the official app/web is single-live-view and has
    no concurrency cap of any kind (its only concurrency limit is the camera-side
    -50002 SESSION_EXCEED terminal error, which we mirror separately).  This cap
    is an HA-specific resource guard: HA dashboards can request N cameras at once,
    which a phone never does.  Deliberate divergence, kept for host protection."""
    global _STREAM_SLOTS, _STREAM_SLOTS_CAP
    if _STREAM_SLOTS is None:
        _STREAM_SLOTS_CAP = _stream_slots_default()
        _STREAM_SLOTS = asyncio.Semaphore(_STREAM_SLOTS_CAP)
    return _STREAM_SLOTS


# Where captured SPS/PPS are cached.  Override with AIDOT_SPROP_DIR so HA can
# point it at persistent storage (the core container's ~ is ephemeral; without a
# persistent dir the cache simply re-bootstraps from the first stream each boot).
# When AIDOT_SPROP_DIR is unset, honour the XDG base-directory spec: base the
# path on $XDG_CONFIG_HOME (falling back to ~/.config) so the cache lands in the
# user's configured config home rather than a hard-coded ~/.config.


# --------------------------------------------------------------------------- #
# DeviceClient
# --------------------------------------------------------------------------- #


# Battery cameras re-sleep on their own low-power timer ~25 s after the last
# keep-alive, even mid-view. Renew setKeepAliveTime INSIDE that window so there
# is no sleep gap. The official app renews every 10 s while its live view is
# open (DeviceWakeUpRepos.keepToAlive: Flowable.interval(10, SECONDS); an
# earlier reading here said 30 s, which was wrong), for every model; a mains
# camera never sleeps, so this library renews for battery cameras only, at the
# app's cadence since 1.2.0 (20 s before, which left 5 s of slack against the
# window). See CameraMixin._keepalive_renew_loop.
_KEEPALIVE_WINDOW_S = 25
_KEEPALIVE_RENEW_S = 10
# The setKeepAliveTime reply codes that mean the cloud accepted the renewal.
# Anything else, a reply with no code included, is no acceptance.
_KEEPALIVE_OK_CODES = (0, 200, "0", "200")

# An event notice pokes the motion poll at most this often (the cloud's live
# session heartbeat arrives every 5 s; a detection is rarer than that).
_EVENT_POKE_MIN_GAP_S = 10.0
_EVENT_DETECTION_WORDS = (
    "motion",
    "human",
    "person",
    "pet",
    "sound",
    "alarm",
    "detect",
    "vehicle",
    "ring",
    "doorbell",
    "pir",
    "cry",
)


#: A battery camera says this every 5 s for as long as it is awake.
_AWAKE_EVENT = "sleep_status_changed"
#: One after this long without is a camera that has just woken.
_AWAKE_AFTER_S = 15.0
#: Its recording is on the cloud's list some seconds after it woke: look then too.
_AWAKE_LOOK_AGAIN_S = 12.0


def _event_name_is_detection(name: str) -> bool:
    """Whether an event notice's name says a detection happened (the names
    the cloud uses are not documented; the periodic live heartbeat does not
    match any of these words)."""
    low = name.lower()
    return any(w in low for w in _EVENT_DETECTION_WORDS)


def _ack_matches_seq(msg, seq):
    """Is ``msg`` the device's answer to the command we sent as ``seq``?

    ``True`` for our own 200, the integer response code for our own non-200,
    and ``False`` for anything that is not attributable to us - another
    command's ack, the battery wake response, a message with no seq at all.

    Correlating matters because several messages are in flight on the same four
    wildcard subscriptions: battery cameras get a ``lowPowerActiveStateReq``
    published alongside the write, and Home Assistant writes attributes in
    bursts. Accepting a stranger's 200 reports that one control landed on the
    evidence of a different one landing.
    """
    if not isinstance(msg, dict) or seq is None:
        return False
    got = msg.get("seq")
    if got is None:
        return False
    # We send a string; nothing obliges the camera to echo the same type.
    if str(got) != str(seq):
        return False
    code = (msg.get("ack") or {}).get("code")
    if code is None:
        code = msg.get("code")
    if code is None:
        inner = msg.get("payload") or {}
        if isinstance(inner, dict):
            code = inner.get("code")
    if code == 200:
        return True
    return code if isinstance(code, int) else False


_TERMINAL_ID: "Optional[str]" = None
_INSTALL_IDENTITY_SET = False


def _stable_terminal_id(seed: "Optional[str]" = None, width: int = 6) -> str:
    """The six-hex terminal field of our peer ids.  Stable, not per-open random.

    The camera parses the peer id as ``<session>_<terminal_id>_%d_%d_%d`` and
    compares the terminal id against the sessions it already has -
    ``rtc_session_check_same_terminal_id`` / "rtc session terminal id is same",
    with paired ``new_terminal_id`` / ``old_terminal_id`` logs.  So the terminal
    id is how it recognises a client it has seen before.

    We were minting six fresh random hex digits per open: 329 distinct terminal
    ids across 836 opens in 19 hours, so every reconnect looked like a brand-new
    client and the camera's "same terminal" path could never fire for us.  A
    client that reconnects every couple of minutes should look like one client
    reconnecting.

    Stable for the life of the installation once the account client has said
    which one this is (_set_install_identity), and until then for the life of
    the process.  ``seed`` makes it deterministic for tests.
    """
    global _TERMINAL_ID
    if seed is not None:
        import hashlib

        return hashlib.sha256(seed.encode()).hexdigest()[:width]
    if _TERMINAL_ID is None:
        import os

        _TERMINAL_ID = os.urandom(16).hex()
    return _TERMINAL_ID[:width]


def _set_install_identity(install_id: str) -> None:
    """Derive the terminal id from an id this installation keeps.

    With one made afresh by each process, the session a crash or restart left
    behind belonged to a stranger: it kept one of the camera's viewer places
    (two on an A001513) until 20 s after its last heartbeat, and the next open
    could be refused as busy. A camera ends the old session of a terminal id it
    knows by itself (read in the firmware of all three models).

    Hashed, as the id goes to the camera in the clear and the one it comes from
    is part of the account's MQTT login. Two installations must not share it,
    since each would end the other's sessions; a copied token file does.

    The first one said stays: sessions may be open under it.
    """
    global _TERMINAL_ID, _INSTALL_IDENTITY_SET
    if _INSTALL_IDENTITY_SET or not install_id:
        return
    _INSTALL_IDENTITY_SET = True
    _TERMINAL_ID = _stable_terminal_id(seed=f"peer-id:{install_id}", width=32)


#: How long to leave between waking a battery camera and sending the command.
#: Measured 2026-09-08 on an A001513: a wake followed by a 5 s gap landed a
#: `lightBehavior` write that had failed for hours when both went out together.
#: This is the shortest gap that was shown to work, so do not shorten it
#: without a fresh measurement.
WAKE_SETTLE_S = 5.0

#: How long one wake is assumed to keep the camera up. Home Assistant writes
#: attributes in bursts, and waking once per attribute would cost a battery
#: camera dearly. Deliberately well under the ~80 s after which a write was
#: observed to stop landing, so a burst's tail does not arrive at a camera we
#: only think is still awake.
WAKE_WARM_S = 30.0


#: What ``async_set_device_attribute`` does not send a second time: the light
#: itself, except to switch it off. One that comes on half a minute after it was asked for surprises
#: more than one that stays off, and async_set_floodlight sends these in a row,
#: each waiting for the one before.
_NEVER_RESENT = frozenset({"LightOnOff", "autoLightEnable", "Dimming"})


class _WakePlan(NamedTuple):
    """Whether to wake before a command, and how long to wait after."""

    wake: bool
    settle: float


def _wake_plan(
    *, is_battery: bool, now: float, last_wake: "Optional[float]"
) -> _WakePlan:
    """Decide the wake for one command. Pure, so the decision is testable.

    A mains camera is always up and is never woken. A battery camera is woken
    unless one is still in flight from moments ago -- and a clock that has gone
    backwards wakes rather than silently disabling the wake for good.
    """
    if not is_battery:
        return _WakePlan(False, 0.0)
    if last_wake is not None and 0 <= (now - last_wake) < WAKE_WARM_S:
        return _WakePlan(False, 0.0)
    return _WakePlan(True, WAKE_SETTLE_S)


def _own_answer(messages, seq, ack_keyword: str) -> "Union[bool, int]":
    """The camera's answer to the command sent as ``seq`` among ``messages``:
    True for a 200, the code of a refusal, False when there is none
    (``_ack_matches_seq``)."""
    for topic, raw in messages:
        if ack_keyword and ack_keyword not in topic:
            continue
        try:
            msg = json.loads(raw)
        except Exception:
            continue
        mine = _ack_matches_seq(msg, seq)
        if mine is not False:
            return mine
    return False


def _until_answered(seq, ack_keyword: str) -> "Callable[[str, str], bool]":
    """An ``until`` of ``_persistent_request``: the camera's answer to ``seq``."""
    return lambda t, p: _own_answer([(t, p)], seq, ack_keyword) is not False


def _cb_takes_force_login(cb: Any) -> bool:
    """Can this token-refresh callback be asked for a full login?

    Ours can; a callback set by an external consumer of this library may take no
    argument at all, and calling it with one would raise where it used to work.
    """
    try:
        return "force_login" in inspect.signature(cb).parameters
    except (TypeError, ValueError):  # builtins and C callables have no signature
        return False


class _LoopContinue:
    """A region continuing the loop."""

    __slots__ = ()


class _LoopBreak:
    """A region breaking out of the loop.

    Not a subclass of ``_LoopContinue``: the loops test for a continue with
    ``isinstance``, and a break that matched it would continue instead.
    """

    __slots__ = ()


@dataclasses.dataclass(slots=True, eq=False, repr=False)
class _DtlsServeLoopState:
    """What the regions of one pass of ``_dtls_serve_loop_inner`` share.

    One field per name that crosses a phase boundary; each phase reads and
    writes them on ``ps`` instead of through the caller's ``locals()``.
    Every field starts unset: reading one before something writes it
    raises ``AttributeError``, as reading the unbound local did. The
    comment on a field names what writes it. Generated by
    ``scripts/codemods/explicit_phase_state.py``; see docs/CODEMODS.md.
    """

    serve_url: "Any" = dataclasses.field(init=False)  # the loop
    _open_gate: "Any" = dataclasses.field(init=False)  # the loop
    _pacer: "Any" = dataclasses.field(init=False)  # the loop
    _last_open_at: "Any" = dataclasses.field(init=False)  # the loop, open_attempt
    # the loop, open_attempt, prepare_session
    _not_ready_burst: "Any" = dataclasses.field(init=False)
    # prepare_session, serve_cycle; read by session_end
    _session_video_seen: "Any" = dataclasses.field(init=False)
    # prepare_session, serve_cycle; read by session_end
    _session_video_known: "Any" = dataclasses.field(init=False)
    # prepare_session; read by session_end
    _session_opened_at: "Any" = dataclasses.field(init=False)
    # prepare_session, serve_cycle; read by session_end
    _session_ended_at: "Any" = dataclasses.field(init=False)
    # Why the last serve cycle stopped, for the session-end log line.
    _session_end_reason: "Any" = dataclasses.field(init=False)
    # the loop, session_end: camera-closed sessions in a row (_CAMERA_CLOSE_RUN_MAX)
    _camera_close_run: "Any" = dataclasses.field(init=False)
    _session_pacer: "Any" = dataclasses.field(init=False)  # the loop
    loop: "Any" = dataclasses.field(init=False)  # the loop
    vq: "Any" = dataclasses.field(init=False)  # open_attempt
    aq: "Any" = dataclasses.field(init=False)  # open_attempt
    session: "Any" = dataclasses.field(init=False)  # open_attempt
    pc: "Any" = dataclasses.field(init=False)  # prepare_session
    _pc_dead: "Any" = dataclasses.field(init=False)  # prepare_session
    # prepare_session; read by serve_cycle's check and session_end
    _pc_bad_box: "Any" = dataclasses.field(init=False)
    idle_secs: "Any" = dataclasses.field(init=False)  # prepare_session
    wfile: "Any" = dataclasses.field(init=False)  # prepare_session, serve_cycle
    stop_flag: "Any" = dataclasses.field(init=False)  # prepare_session, serve_cycle
    mux_thread: "Any" = dataclasses.field(init=False)  # prepare_session, serve_cycle
    cancelled: "Any" = dataclasses.field(init=False)  # prepare_session, serve_cycle
    idle_release: "Any" = dataclasses.field(init=False)  # prepare_session, serve_cycle
    _pub_fail_n: "Any" = dataclasses.field(init=False)  # prepare_session, serve_cycle
    _grace_dtls: "Any" = dataclasses.field(init=False)  # prepare_session
    # the loop, open_attempt, prepare_session, serve_cycle: what this
    # keepalive knows about who is watching, across the sessions it reopens.
    _viewers: "_ViewerClock" = dataclasses.field(init=False)


def _open_failure_reason(exc: BaseException) -> str:
    """The stream-health end reason for an open that raised ``exc``."""
    if isinstance(exc, AidotCameraBusy):
        return _sh.END_BUSY
    if isinstance(exc, AidotCameraNotReady):
        return _sh.END_NOT_READY
    if isinstance(exc, AidotCameraWrongCodec):
        return _sh.END_WRONG_CODEC
    if isinstance(exc, AidotCameraNoMedia):
        return _sh.END_NO_MEDIA
    if isinstance(exc, AidotDtlsPinMismatch):
        return _sh.END_DTLS_PIN_MISMATCH
    return _sh.END_OPEN_FAILED


async def _busy_and_unwatched(
    self, serve_url: Any, last_known_viewer: float, ever_viewed: bool, now: float
) -> "tuple[bool, bool]":
    """Whether a busy refusal should end this keepalive (``_busy_yield_due``),
    and whether a viewer was found watching.

    Called when the camera refused an open as busy: its viewers are all taken
    by something else. Asks whether anyone here is watching only when a
    release window is set, so a camera kept warm for good (window <= 0)
    retries exactly as before with no extra queries, and a stdout serve
    (go2rtc owns its lifecycle, no serve port) is never asked.
    ``last_known_viewer`` is on the clock ``now`` is read from. A viewer found
    here counts for the keepalive as one found while serving does, so the
    caller records it.
    """
    idle = self._resolve_idle_secs()
    if idle <= 0:
        return False, False
    port = _sdes_serve_port(serve_url)
    if port is None:
        return False, False
    present = await self._viewer_present(port)
    if present:
        return False, True
    return (
        _busy_yield_due(
            present,
            last_known_viewer,
            now,
            idle,
            battery=bool(getattr(self, "is_battery_camera", False)),
            unknown_cap_s=_battery_unknown_release_s(),
            viewer_seen=ever_viewed,
            startup_grace_s=_stream_startup_grace_s(),
        ),
        False,
    )


def _backoff_wait_s(dev: Any, delay: float) -> float:
    """The longest ``_backoff_or_offline_pause(delay)`` will wait: ``delay``,
    or the offline probe interval when it will hold for the camera to come
    back. Asked just before that wait, for stream health's ``retry_delay_s``,
    which must not promise a reopen sooner than one will happen."""
    return _OFFLINE_PROBE_S if _cloud_says_unavailable(dev) else delay


def _dtls_end_reason(why: str, camera_closed: bool) -> str:
    """The stream-health end reason for a DTLS session whose last serve cycle
    ended for ``why`` (the serve cycle's own words)."""
    if camera_closed:
        return _sh.END_CAMERA_CLOSED
    if why.startswith("no video"):
        return _sh.END_NO_VIDEO
    if why.startswith("no media"):
        return _sh.END_NO_MEDIA
    if why.startswith("publish ended"):
        return _sh.END_SERVE_ENDED
    # "connection <state>", and a session whose connection was gone before a
    # serve cycle could start ("stopped before serving" on a loop still
    # active). A stop or an idle release never reaches the session end.
    return _sh.END_CONNECTION_LOST


async def _dtls_serve_loop_open_attempt(
    self, ps: _DtlsServeLoopState
) -> _PhaseReturn | _LoopContinue | None:
    """One open attempt of the DTLS serve loop: the gate, the open, its failures.

    Split out of ``_dtls_serve_loop_inner``; reads and writes the loop's state
    through ``ps`` (a ``_DtlsServeLoopState``) and returns a sentinel for a
    ``continue``, ``break`` or ``return`` of the loop, else None.
    """
    import queue as _queue

    ps.vq = _queue.Queue(maxsize=600)
    ps.aq = _queue.Queue(maxsize=600)
    self._serve_ready.clear()  # fresh (cold) session: not ready until bound
    # Hard inter-attempt gate (APK parity): never start an open within
    # _open_gate seconds of the previous one, regardless of the backoff.
    # After a session that lasted it has long elapsed, so a clean death
    # reopens immediately; a fast death owes at least the full gate, though
    # the loop has usually already waited longer than that in its
    # session-end pacing (_session_end_wait).
    _gate_wait = _open_gate_delay(ps._last_open_at, ps.loop.time(), ps._open_gate)
    if _gate_wait:
        try:
            await asyncio.sleep(_gate_wait)
        except asyncio.CancelledError:
            return _PhaseReturn(None)
    ps._last_open_at = ps.loop.time()
    _sh._tracker_of(self).opening(ps._last_open_at)
    try:
        ps.session = await self.async_open_webrtc_stream(
            on_frame=lambda _f: None,
            timeout=_DTLS_SERVE_OPEN_TIMEOUT_S,
            _ice_wait_timeout_s=_DTLS_SERVE_ICE_WAIT_S,
        )
    except asyncio.CancelledError:
        return _PhaseReturn(None)
    except Exception as exc:
        # A busy refusal with nobody here watching ends the keepalive instead
        # of a retry that would take the camera back from the viewer that
        # has it (the AiDot app, an Alexa screen) the moment it lets go.
        if isinstance(exc, AidotCameraBusy):
            _now = ps.loop.time()
            try:
                _yield, _watched = await _busy_and_unwatched(
                    self,
                    ps.serve_url,
                    ps._viewers.last_known_viewer,
                    ps._viewers.ever_viewed,
                    _now,
                )
            except asyncio.CancelledError:
                return _PhaseReturn(None)
            if _watched:
                ps._viewers.saw_viewer_while_refused(_now)
            if _yield:
                _LOGGER.info(
                    "DTLS serve: %s is busy (%s) and nobody here is watching"
                    " - letting it go until the next view",
                    self.device_id,
                    exc,
                )
                await self._go_dormant(
                    release_url=True, why="busy with no viewer", reason=_sh.END_BUSY
                )
                return _PhaseReturn(None)
        # Failed opens are paced on one pacer (see _DTLS_RETRY_BASE_S), with
        # two exceptions that leave it untouched. A busy refusal (another
        # viewer holds the camera's single slot) waits a flat
        # AIDOT_BUSY_RETRY_S, so the serve comes back within that of the slot
        # freeing. An encoder still cold (a DC-only answer) gets a short burst
        # of quick retries first (_not_ready_burst_delay).
        _offline = _cloud_says_unavailable(self)
        _busy_s = settings.read("AIDOT_BUSY_RETRY_S")
        _floor = 0.0
        _burst = None
        if isinstance(exc, AidotCameraNotReady):
            ps._not_ready_burst += 1
            _burst = _not_ready_burst_delay(ps._not_ready_burst)
        if isinstance(exc, AidotCameraBusy):
            _offline = False  # it answered
            _delay = _floor = _busy_s
            _level = logging.WARNING
        elif _burst is not None:
            _offline = False  # it answered
            _delay = _burst
            ps._last_open_at = 0.0  # the burst does not wait out the gate
            _level = logging.INFO  # an encoder warming up, not a fault
        else:
            if isinstance(exc, AidotIceNotEstablished):
                # Why: see _DTLS_RETRY_BASE_S. A floor, which the early end of
                # an offline wait does not cut short.
                _floor = _busy_s
            # At the cap the pacer draws between 0.9 x cap and cap.
            _delay = max(ps._pacer.fail_delay(), _floor)
            if _offline:
                # Gone, says the cloud: the cap at once, cut short (never
                # before the floor) if the cloud reports it back.
                _delay = max(_delay, _DTLS_RETRY_CAP_S)
            if _offline or ps._pacer.at_cap:
                _level = _repeat_log_level(
                    ps._pacer.attempt - 1, every=_PACER_LOG_EVERY
                )
            elif isinstance(exc, AidotCameraNotReady):
                _level = logging.INFO
            else:
                _level = logging.WARNING
        _n = ps._pacer.attempt
        _LOGGER.log(
            _level,
            "DTLS serve: open failed for %s (retry %s; %d in a row): %s",
            self.device_id,
            f"in up to {_delay:.0f}s, sooner once back"
            if _offline
            else f"{_delay:.0f}s",
            _n,
            exc,
        )
        # The camera is not straight back: its last picture's publish ends.
        self._drop_held_publish()
        # A quick retry of the not-ready burst is an encoder still warming up:
        # one connect, as the SDES loop reports the same answer.
        _sh._tracker_of(self).ended(
            _open_failure_reason(exc), _delay, still_connecting=_burst is not None
        )
        try:
            await self._chunked_wait(
                _delay,
                until=(lambda: not _cloud_says_unavailable(self)) if _offline else None,
                min_s=_floor,
            )
        except asyncio.CancelledError:
            return _PhaseReturn(None)
        return _LoopContinue()
    return None


async def _dtls_serve_loop_prepare_session(self, ps: _DtlsServeLoopState) -> None:
    """Prepare a freshly opened DTLS session for its serve cycle.

    Split out of ``_dtls_serve_loop_inner``; reads and writes the loop's state
    through ``ps`` (a ``_DtlsServeLoopState``) and returns a sentinel for a
    ``continue``, ``break`` or ``return`` of the loop, else None.
    """
    ps._pacer.reset()
    ps._not_ready_burst = 0  # clean open: the encoder is warm
    # When the session began, for _session_end_wait: from the open's success,
    # not its start, so a slow open cannot carry a dying session past the
    # short-session threshold.
    ps._session_opened_at = ps.loop.time()
    ps._session_ended_at = ps._session_opened_at  # serve_cycle moves it on
    ps._session_end_reason = "stopped before serving"
    self._stream_session = ps.session
    ps.pc = ps.session._pc
    # PC-dead test for the serve loop.  closed/failed are terminal at
    # once; a transient ICE "disconnected" is debounced - aiortc reports
    # it on a brief consent/path blip that often self-recovers, so we only
    # treat a SUSTAINED disconnect as dead and force a fresh session.  This
    # is our own deliberate divergence: the app does NOT reconnect here - on
    # ICE FAILED/CLOSED/DISCONNECTED it calls onError and release(false)
    # (KVSWebRTCChannel$8.smali:1017-1086) and NewLivePresenter$32.onError
    # shows a manual retry panel; its only automatic rebuild is a single one
    # gated at 15 s (anylizeAutoReconnectLogic, KVSWebRTCChannel.smali:3284).
    # Previously a stuck "disconnected" was only caught
    # ~120 s later by the idle-progress timer.
    _DISC_DEBOUNCE = settings.read("AIDOT_ICE_DISCONNECT_S")
    # When the PC went bad (disconnected, closed or failed), None while it is
    # up. The debounce runs from it, and it is the session's end when the
    # debounce declares the PC dead, AIDOT_ICE_DISCONNECT_S after the fact.
    # A one-slot holder the check closes over (not ``ps``, which holds the
    # check: no reference cycle); the serve cycle reads it through ``ps``.
    _bad_since: "list[Optional[float]]" = [None]
    ps._pc_bad_box = _bad_since

    def _pc_dead(
        pc=ps.pc, _bad_since=_bad_since, _clock=ps.loop, _DISC_DEBOUNCE=_DISC_DEBOUNCE
    ) -> bool:
        _st = getattr(pc, "connectionState", "closed")
        _t = _clock.time()
        if _st in ("closed", "failed"):
            if _bad_since[0] is None:
                _bad_since[0] = _t
            return True
        if _st == "disconnected":
            if _bad_since[0] is None:
                _bad_since[0] = _t
            elif _t - _bad_since[0] >= _DISC_DEBOUNCE:
                return True
        else:
            _bad_since[0] = None  # connected/connecting -> reset debounce
        return False

    ps._pc_dead = _pc_dead

    for _ in range(40):  # ~12s for the receiver/track(s) to exist
        if self._install_av_taps(ps.pc, ps.vq, ps.aq):
            break
        await asyncio.sleep(0.3)
        if ps._pc_dead():  # also stamps when the PC went bad
            break  # no session to tap; the serve cycle ends at once
    # Whether this session delivered video, for the session-end pacing: seen
    # once any cycle sees a keyframe, and known when there is a video canary
    # to read (from now, the taps being in) or a cycle's presence watchdog
    # declares no video. A session is video-less only when known and not
    # seen. Without a canary (the tap found no decoder queue to hang it on)
    # "no keyframe seen" means "cannot tell", which must not fail every
    # session: one that ends before the watchdog rules - inside its grace, at
    # any AIDOT_DTLS_VIDEO_GRACE_S, or with the watchdog off - is judged on
    # how long it lived alone. Unknown means do not back off.
    ps._session_video_seen = False
    ps._session_video_known = _current_video_canary(self, ps.pc) is not None

    # The release window. HA's stream worker waits 10, 20, 30 ... s
    # between retries (+10 s each, stream/__init__.py _run_worker), and
    # a window shorter than a wait releases the serve under a viewer
    # that is only between retries. The 120 s default survives several;
    # the HA integration passes 15 s for battery cameras, which covers
    # the first wait, because an HLS output with no segment fetches for
    # 30 s ends the view on HA's side anyway.
    # stream_idle_s / AIDOT_STREAM_IDLE_S override; <= 0 = never release
    # (keep warm for instant re-views; mains cameras only - see P1).
    ps.idle_secs = self._resolve_idle_secs()
    if ps.serve_url == "-":
        # Stdout mode: the parent (go2rtc) owns our lifecycle and kills
        # us when the last viewer leaves, so releasing ourselves is at
        # best redundant.  It is also unsafe here: there is no serve
        # port to ask about viewers, so _viewer_present can only answer
        # "unknown" and the pipe-staleness fallback decides.  A go2rtc
        # that pauses reading for longer than the window would push us
        # dormant while it still holds the process - a live producer
        # that has quietly stopped producing.
        ps.idle_secs = 0.0
    ps.wfile = ps.stop_flag = ps.mux_thread = None
    ps.cancelled = ps.idle_release = False
    ps._pub_fail_n = 0
    # Start-up grace (see the SDES loop): before the first viewer of
    # this session, every release comparison in the serve cycle uses at
    # least AIDOT_STREAM_STARTUP_GRACE_S instead of the idle window.
    # Once per PC session, not per serve cycle: a cycle restarted after
    # a viewer left must not get the full grace again. Nor a session
    # reopened after one: like the no-viewer clock, "viewer seen" is
    # restarted here only when the absence was not seen while the last
    # session was still delivering (_no_viewer_carries).
    ps._viewers.grace_restarts()
    ps._grace_dtls = _stream_startup_grace_s()


async def _dtls_serve_cycle_teardown(self, ps: _DtlsServeLoopState) -> None:
    """End a serve cycle: stop the mux, then stop the session, always.

    The wait for the mux thread is off the loop and can take two seconds. A
    second cancel landing in it (a stop that escalates, the integration
    unloading, the loop shutting down) used to leave this block there, with
    the session still recorded as the stream's and never stopped: the camera
    kept a viewer nobody had. It is noted like the first cancel and the
    session is stopped regardless.
    """
    if ps.stop_flag is not None:
        ps.stop_flag.set()
    if ps.wfile is not None:
        try:
            ps.wfile.close()
        except Exception:
            _LOGGER.debug(
                "camera %s: swallowed exception in %s",
                self.device_id,
                "_dtls_serve_cycle_teardown",
                exc_info=True,
            )
    if ps.mux_thread is not None and ps.mux_thread.is_alive():
        # is_alive() guards the never-started case: if Thread.start()
        # itself raised, join() raises "cannot join thread before it
        # is started", which would replace the real exception AND skip
        # the session stop below, leaking the camera's session.
        # Off the loop: a mux thread stuck in a write would otherwise hold
        # every coroutine in the process for up to two seconds.
        try:
            await asyncio.get_running_loop().run_in_executor(
                None, ps.mux_thread.join, 2.0
            )
        except asyncio.CancelledError:
            ps.cancelled = True
    self._stream_session = None
    try:
        await ps.session.stop()
    except Exception:
        _LOGGER.debug(
            "camera %s: swallowed exception in %s",
            self.device_id,
            "_dtls_serve_cycle_teardown",
            exc_info=True,
        )


async def _dtls_serve_loop_serve_cycle(
    self, ps: _DtlsServeLoopState
) -> _PhaseReturn | None:
    """Serve one DTLS session until it ends, is released or is abandoned.

    Split out of ``_dtls_serve_loop_inner``; reads and writes the loop's state
    through ``ps`` (a ``_DtlsServeLoopState``) and returns a sentinel for a
    ``continue``, ``break`` or ``return`` of the loop, else None.
    """
    import queue as _queue
    import threading as _threading

    try:
        # (Re)start the serve whenever go2rtc (re)connects, while the warm
        # WebRTC session keeps delivering encoded frames.
        while self._streaming_active and not ps._pc_dead():
            # Drain any backlog so a (re)connect starts on a fresh GOP.
            for _q2 in (ps.vq, ps.aq):
                try:
                    while True:
                        _q2.get_nowait()
                except _queue.Empty:
                    pass
            await self._send_video_pli(ps.pc)  # request a clean keyframe
            # Where this cycle's media goes (see _dtls_serve_mode): published
            # over RTSP, written to stdout, or served to a pulling consumer.
            # No mode runs ffmpeg: the mux's MPEG-TS is served as written.
            _mode = _dtls_serve_mode(ps.serve_url)
            _publishing = _mode == "publish"
            _mux_state: dict = {}
            if _publishing:
                ps.wfile = None
            elif _mode == "stdout":
                # The go2rtc exec: source reads this process's stdout. A
                # duplicate of fd 1, so closing it at the end of the cycle
                # leaves stdout open for the next one.
                ps.wfile = os.fdopen(os.dup(1), "wb", buffering=0)
            elif _mode == "pull":
                # The camera's TsServer, bound on the advertised port for the
                # whole serve loop (see _dtls_serve_loop); open() binds it if
                # that failed. Each cycle's mux writes through its own sink.
                if self._ts_serve is None:
                    self._ts_serve = TsServer(_serve_port(ps.serve_url) or 0)
                try:
                    ps.wfile = self._ts_serve.open()
                except OSError as exc:
                    raise _ServeUnavailable(
                        "serve port %s could not be bound (%s)"
                        % (self._ts_serve.port, exc)
                    ) from exc
                _LOGGER.info(
                    "camera %s: serving TS directly on port %d",
                    self.device_id,
                    self._ts_serve.port,
                )
            else:
                raise _ServeUnavailable(
                    "no DTLS serve for %r: use http://, rtsp:// or -"
                    % redact_url(str(ps.serve_url))
                )
            progress = [ps.loop.time()]
            ps.stop_flag = _threading.Event()
            _publish_result: dict = {}
            if _publishing:
                ps.mux_thread = _threading.Thread(
                    target=dtls_rtp_publish_run,
                    args=(ps.vq, ps.aq, ps.serve_url, progress, ps.stop_flag),
                    kwargs=self._dtls_publish_kwargs(_publish_result),
                    name="aidot-dtls-publish",
                    daemon=True,
                )
            else:
                ps.mux_thread = _threading.Thread(
                    target=_dtls_av_mux_run,
                    args=(ps.vq, ps.aq, ps.wfile, progress, ps.stop_flag),
                    kwargs={"state": _mux_state},
                    daemon=True,
                )
            ps.mux_thread.start()
            # Once the mux is feeding, signal "serve ready" so stream_source
            # can hand HA a working URL (no 40s connection-refused retry gap).
            _silent = False
            if not self._serve_ready.is_set():
                _p0 = progress[0]
                _dead = False
                for _ in range(round(_FIRST_MEDIA_WAIT_S / 0.2)):
                    await asyncio.sleep(0.2)
                    # Also stamps when the PC went bad, so a session that
                    # dies in here is not measured as lasting until a poll.
                    _dead = ps._pc_dead()
                    if _dead or progress[0] > _p0:
                        break
                else:
                    _silent = await _dtls_session_silent(self, ps)
                if not _dead and _video_has_started(_current_video_canary(self, ps.pc)):
                    # Video, by the test the no-video verdict below uses. Not
                    # progress: the mux writes audio too, and a session with
                    # audio alone is not streaming.
                    _sh._tracker_of(self).media_started(ps.loop.time())
                # The serve is bound before the mux starts, so once a frame
                # has been written (progress moved above) it is ready; the
                # short margin below is kept from the ffmpeg serve, whose
                # -listen socket needed it.
                if not _dead and not _silent:
                    # A dead session is not "serving": the cycle below ends
                    # on its first check instead, and before it if silent.
                    await asyncio.sleep(0.3)
                    self._serve_ready.set()
                    self._cold_phase("serving (dtls)")
            # No keyframe requests (PLI) while the session runs. The A000088
            # keeps a fixed 3.0 s keyframe interval whatever is sent, and
            # answers each one by replaying everything since its last
            # keyframe, which is_resent_video_frame drops: 2.1-2.6x the video
            # bitrate for a picture no sooner (measured 2026-12-11 on three
            # cameras). The official app sends none.
            # The no-viewer window runs on across cycles and reopens when
            # go2rtc said "no viewer" while the stream was flowing. It was
            # restarted here on every cycle, so an A000088 that closed its
            # own session every 20 s was released 120 s after its last
            # reopen, not after it was left (5 min instead of 2, measured
            # 2026-12-02). A viewer that may be re-attaching after the
            # stream dropped under it still gets the full window from here.
            ps._viewers.window_restarts(ps.loop.time())
            _serve_port_dtls = _sdes_serve_port(ps.serve_url) or 0
            _battery_dtls = bool(getattr(self, "is_battery_camera", False))
            _unknown_cap_dtls = _battery_unknown_release_s()
            # Video-presence check.  The only other liveness test here is
            # _pc_dead(), which reads the ICE/PC state - and a session
            # receiving audio and no video passes it forever (measured
            # 2026-08-17: hours of it, while HA retried every 10-40s).
            _vid_grace = settings.read("AIDOT_DTLS_VIDEO_GRACE_S")
            _connected_at = ps.loop.time()
            _first_video_at = None
            _no_video = _silent
            # One INFO line per AIDOT_HEALTH_LINE_S (camera/health.py):
            # aiortc's inbound packet and loss counts, the serve
            # canary's frames and keyframes, and this loop's viewer
            # answer. getStats() is awaited only on the ticks that
            # report, not every half second.
            _health_dtls = HealthReporter(self.device_id)
            _watching_dtls = None
            # Serve until the peer connection dies, the view is released,
            # or the mux or publish thread ends on its own.
            _why = "serve stopped"
            while self._streaming_active and not _silent:
                await asyncio.sleep(0.5)
                if ps._pc_dead():
                    _why = "connection " + str(
                        getattr(ps.pc, "connectionState", "closed")
                    )
                    break
                if not ps.mux_thread.is_alive():
                    _why = "publish ended"
                    # The publish ended (go2rtc gone, stream missing,
                    # connection dropped) or the mux could not write: end
                    # this cycle; the next one starts over after a short
                    # backoff.
                    break
                _now = ps.loop.time()
                if _health_dtls.due(_now):
                    try:
                        _get_stats = getattr(ps.session, "get_stats", None)
                        _health_dtls.tick(
                            _now,
                            _dtls_snapshot(
                                await _get_stats() if _get_stats else {},
                                _current_video_canary(self, ps.pc),
                                progress[0],
                                _watching_dtls,
                            ),
                        )
                    except Exception:  # a report must never end a session
                        _health_dtls.skip(_now)
                        _LOGGER.debug("health line failed", exc_info=True)
                # Its own read, after any await above: video that started
                # during it (on another receiver, at the grace boundary) must
                # count, not the stale zero-frame canary from before it.
                if _first_video_at is None and _note_video_started(
                    self, _current_video_canary(self, ps.pc)
                ):
                    _first_video_at = _now
                if _first_video_at is not None:
                    # Video seen: streaming. (A no-op once said; the
                    # serve-ready wait above usually says it.) Audio alone
                    # moves progress and is not enough.
                    _sh._tracker_of(self).media_started(_now)
                if (
                    _video_presence_verdict(
                        _first_video_at, _connected_at, _now, _vid_grace
                    )
                    == "give-up"
                ):
                    _no_video = True
                    _LOGGER.warning(
                        "camera %s: DTLS session connected but delivered "
                        "no video in %.0fs (audio may be flowing) - "
                        "re-opening",
                        self.device_id,
                        _vid_grace,
                    )
                    _why = "no video"
                    break
                # Whether anyone is WATCHING.  Pipe-progress staleness
                # cannot answer that: the pipe only backs up when nothing
                # drains the serve socket, and go2rtc drains it forever as
                # the stream's producer, viewer or not.  So progress never
                # goes stale, the release never fires, and every DTLS
                # camera streams for the life of the process - the same
                # defect fixed for the SDES loop, in the other loop.
                # Ask go2rtc, and only fall back to staleness when it
                # cannot answer.
                if ps.idle_secs > 0:
                    _watching = await self._viewer_present(_serve_port_dtls)
                    _watching_dtls = _watching
                    _window_dtls = (
                        ps.idle_secs
                        if ps._viewers.viewer_seen
                        else max(ps.idle_secs, ps._grace_dtls)
                    )
                    if _watching:
                        ps._viewers.saw_viewer(_now)
                    elif _watching is False:
                        ps._viewers.saw_no_viewer(_now)
                        if _now - ps._viewers.window_from > _window_dtls:
                            _watching = await self._viewer_asked_afresh(
                                _serve_port_dtls, ps._viewers, _now
                            )
                            _watching_dtls = _watching
                            if _watching is False:
                                ps.idle_release = True
                    elif _now - progress[0] > _window_dtls:
                        # Unknown: keep the old staleness heuristic rather
                        # than holding the stream open forever.
                        ps.idle_release = True
                    elif _battery_dtls and _idle_release_due(
                        None,
                        ps._viewers.window_from,
                        _now,
                        ps.idle_secs,
                        battery=True,
                        unknown_cap_s=_unknown_cap_dtls,
                        viewer_seen=ps._viewers.viewer_seen,
                        startup_grace_s=ps._grace_dtls,
                    ):
                        # Unknown on a battery camera, and go2rtc keeps
                        # draining the pipe so staleness never fires:
                        # release after the cap since the last known
                        # viewer rather than streaming until restart.
                        _LOGGER.info(
                            "DTLS serve: %s released - viewer state "
                            "unknown for %.0f s on a battery camera",
                            self.device_id,
                            _now - ps._viewers.window_from,
                        )
                        ps.idle_release = True
                    # Only an actual idle release ends this serve cycle.
                    # (This break was unconditional - any idle_secs > 0
                    # tore down a HEALTHY serve after one 0.5s tick,
                    # restarting it forever, and every DTLS camera served
                    # nothing. stream_idle_s=0 masked it, which is why
                    # never-release fleets still worked.)
                    if ps.idle_release:
                        _why = "idle release"
                        break
            # Read the canary once more however the cycle ended: a break on a
            # dead PC or an exited mux or publish thread comes
            # before the in-loop check, and a cycle that delivered video
            # would otherwise be recorded as video-less (then a long session
            # with video is paced as short). Not after a no-video verdict,
            # which stands.
            if (
                _first_video_at is None
                and not _no_video
                and _note_video_started(self, _current_video_canary(self, ps.pc))
            ):
                _first_video_at = ps.loop.time()
                # So the end of this session is not counted as a failure.
                _sh._tracker_of(self).media_started(_first_video_at)
            # When this cycle stopped serving, taken before the teardown
            # below (a mux join of up to 2 s, a backoff of up to 10 s, then
            # the session's stop), which would otherwise carry a
            # session that died at 25 s past the 30 s short-session
            # threshold. The session's end is worked out from it once, in
            # _dtls_serve_loop_session_end.
            ps._session_ended_at = ps.loop.time()
            # Whether the next cycle's no-viewer window carries on from this
            # one (_no_viewer_carries) depends on this cycle's last media.
            ps._viewers.session_ended(progress[0])
            # The last media is what tells a camera that stopped sending from
            # a connection that dropped under a flowing stream.
            ps._session_end_reason = "%s, last media %.1fs before" % (
                _why,
                max(0.0, ps._session_ended_at - progress[0]),
            )
            if _silent:
                ps._session_end_reason = "no media; " + _data_channel_state(ps.pc)
            # Tear down this cycle's serve and mux before the next.
            _mux_ended = not ps.mux_thread.is_alive()
            ps.stop_flag.set()
            try:
                if ps.wfile is not None:
                    ps.wfile.close()
            except Exception:
                _LOGGER.debug(
                    "camera %s: swallowed exception in %s",
                    self.device_id,
                    "_dtls_serve_loop_serve_cycle",
                    exc_info=True,
                )
            ps.wfile = None
            # Off the loop: a mux thread stuck in a write would otherwise hold
            # every coroutine in the process for up to two seconds.
            await asyncio.get_running_loop().run_in_executor(
                None, ps.mux_thread.join, 2.0
            )
            ps.mux_thread = ps.stop_flag = None
            if _mode == "stdout" and _mux_ended and _mux_state.get("failed"):
                # Whoever read our stdout has gone (go2rtc kills an exec
                # source it no longer reads, so this is rare): there is no
                # one to serve until the next view. Only when the mux ended
                # on its own: one still running when the cycle ended makes
                # its final flush into the pipe closed above, and that
                # failed write is this teardown, not the reader (2026-11-08:
                # every session end released a stdout serve that way).
                _LOGGER.info(
                    "camera %s: stdout is no longer read - releasing",
                    self.device_id,
                )
                ps.idle_release = True
            elif (_publishing and _publish_result.get("error")) or (
                not _publishing and _mux_ended
            ):
                # Do not spin on a go2rtc that is down or restarting, or on a
                # mux that cannot run.
                ps._pub_fail_n += 1
                await asyncio.sleep(min(10.0, 1.0 * (2 ** (ps._pub_fail_n - 1))))
            else:
                ps._pub_fail_n = 0
            if _first_video_at is not None:
                ps._session_video_seen = True
            if _no_video:
                # A verdict, not a presumption (see prepare_session). The
                # session is failed at its end (_session_end_wait) unless an
                # earlier cycle saw video: the camera answered this way on
                # every open measured 2026-08-17, so it must not reopen on the
                # bare gate. It does not also escalate the open-failure pacer
                # (it did until 2026-11-04): that paced it twice.
                ps._session_video_known = True
                break
            if ps.idle_release:
                break
    except asyncio.CancelledError:
        ps.cancelled = True
    finally:
        await _dtls_serve_cycle_teardown(self, ps)
    return None


def _dtls_session_lived_s(
    opened_at: float, ended_at: float, pc_bad_at: Optional[float]
) -> float:
    """How long a DTLS session lasted.

    Its end is the earlier of when its last serve cycle stopped serving
    (``ended_at``) and when its PC went bad (``pc_bad_at``; not when the
    disconnect debounce gave up on it). Not now: the teardown since is not
    its life.
    """
    if pc_bad_at is not None:
        ended_at = min(ended_at, pc_bad_at)
    return ended_at - opened_at


async def _dtls_serve_loop_session_end(
    self, ps: _DtlsServeLoopState
) -> _PhaseReturn | None:
    """Pace the next open after a DTLS session that ended on its own.

    Split out of ``_dtls_serve_loop_inner``; reads and writes the loop's state
    through ``ps`` (a ``_DtlsServeLoopState``) and returns a sentinel for a
    ``continue``, ``break`` or ``return`` of the loop, else None.

    Runs once per session, after it has been stopped - never per serve cycle,
    which would sleep with a live session held. An idle release returns from
    the loop before this, so it is never paced. A failed session (see
    _session_end_wait) waits 30-45 s here before the loop reopens (not the
    first in a row if it was silent), and after
    AIDOT_DTLS_FUTILE_VIDEO_LIMIT of them in a row the serve goes dormant.

    No idle check after the wait, by decision (2026-11-04 review): it released
    watched cameras whenever the idle window was shorter than the wait (the
    integration's 15 s battery window) or the viewer state was unknown (the
    pipe cannot move during a wait). What bounds a camera nobody watches whose
    sessions keep dying fast is the failure limit above; with it set to 0,
    nothing here does, and the caller stops the keepalive (its viewer policy,
    or the entity being unloaded).
    """
    _lived = _dtls_session_lived_s(
        ps._session_opened_at, ps._session_ended_at, ps._pc_bad_box[0]
    )
    _no_video = ps._session_video_known and not ps._session_video_seen
    _threshold = settings.read("AIDOT_DTLS_SHORT_SESSION_S")
    # Read here, once, after the session has been stopped, so every way a
    # serve cycle can end is covered (see _camera_closed_session).
    _camera_close = (
        _lived < _threshold and ps._session_video_seen and _camera_closed_session(ps.pc)
    )
    ps._camera_close_run = ps._camera_close_run + 1 if _camera_close else 0
    if _camera_close:
        ps._session_end_reason = "camera closed the session; " + str(
            ps._session_end_reason
        )
    _silent = str(ps._session_end_reason).startswith("no media")
    _wait = _session_end_wait(
        ps._session_pacer,
        _lived,
        no_video=_no_video,
        threshold_s=_threshold,
        limit=_futile_video_limit(),
        camera_closed=_camera_close and ps._camera_close_run <= _CAMERA_CLOSE_RUN_MAX,
        silent=_silent,
    )
    if not self._streaming_active:
        return None
    _n = ps._session_pacer.attempt
    _end_reason = _dtls_end_reason(str(ps._session_end_reason), _camera_close)
    if getattr(self, "_dtls_pin_refused", False):
        # The handshake was refused on the pin after the open returned, so
        # the connection failed rather than the open: say why.
        _end_reason = _sh.END_DTLS_PIN_MISMATCH
    if _wait is None:
        _sh._tracker_of(self).ending(_end_reason)
        _LOGGER.warning(
            "camera %s: %d DTLS sessions in a row ended within %.0fs or "
            "delivered no video (the last: %.0fs, %s, %s) - stopping the "
            "background serve. Re-opening keeps the camera busy without "
            "fixing that. A live view will still open a session; set "
            "AIDOT_DTLS_FUTILE_VIDEO_LIMIT=0 to keep retrying.",
            self.device_id,
            _n,
            settings.read("AIDOT_DTLS_SHORT_SESSION_S"),
            _lived,
            "no video" if _no_video else "with video",
            ps._session_end_reason,
        )
        # Same teardown the SDES abandon does. Leaving the keepalive marked
        # active and the go2rtc stream registered points a viewer at a serve
        # port with nothing listening - "connection refused" instead of a
        # clean miss - and stops the integration's stale-stream watchdog,
        # which keys on the keepalive having ended.
        await self._go_dormant(release_url=False, why="session abandon")
        return _PhaseReturn(None)
    _sh._tracker_of(self).ended(_end_reason, _wait)
    if not _wait:
        if _camera_close:
            _LOGGER.info(
                "DTLS serve: camera %s closed its session after %.0fs (%s)"
                " - reopening (%d in a row)",
                self.device_id,
                _lived,
                ps._session_end_reason,
                ps._camera_close_run,
            )
        elif _silent:
            _LOGGER.info(
                "DTLS serve: session for %s brought nothing in %.0fs (%s)"
                " - reopening once without a wait",
                self.device_id,
                _lived,
                ps._session_end_reason,
            )
        return None
    _LOGGER.log(
        _repeat_log_level(_n - 1, every=_PACER_LOG_EVERY),
        "DTLS serve: session for %s ended after %.0fs%s (%s) - waiting"
        " %.0fs before reopening (%d failed in a row)",
        self.device_id,
        _lived,
        " with no video" if _no_video else "",
        ps._session_end_reason,
        _wait,
        _n,
    )
    # The wait keeps the concurrent-stream slot, as a failed-open wait always
    # has. Letting go of it and queueing for it again (tried in review,
    # 2026-11-04) could park a camera in the queue indefinitely while it still
    # counted as streaming.
    #
    # Not serving while it waits, and say so: a consumer that asks now
    # (stream_source, async_wait_serve_ready) must not be told the serve is
    # ready; the next serve sets it again. The TsServer keeps holding a
    # pull, and the wait is short enough for the reopen to land inside its
    # 90 s (see _SHORT_SESSION_CAP_S). Battery keep-alive renewals carry on:
    # letting the camera's ~25 s low-power timer run out would turn the reopen
    # into a slow cold wake.
    self._serve_ready.clear()
    # Nor published: a reader must see the stream end, not wait on a camera that
    # will not be asked for half a minute.
    self._drop_held_publish()
    try:
        # Chunked, so it ends as soon as streaming stops. Not the offline-aware
        # pause: offline handling belongs to the open path, which has it.
        await self._chunked_wait(_wait)
    except asyncio.CancelledError:
        return _PhaseReturn(None)
    return None


@dataclasses.dataclass(slots=True, eq=False, repr=False)
class _SdesKeepaliveState:
    """What the regions of one pass of ``_sdes_keepalive_loop_inner`` share.

    One field per name that crosses a phase boundary; each phase reads and
    writes them on ``ps`` instead of through the caller's ``locals()``.
    Every field starts unset: reading one before something writes it
    raises ``AttributeError``, as reading the unbound local did. The
    comment on a field names what writes it. Generated by
    ``scripts/codemods/explicit_phase_state.py``; see docs/CODEMODS.md.
    """

    # the loop, open_attempt, after_session
    _no_media_streak: "Any" = dataclasses.field(init=False)
    _pacer: "Any" = dataclasses.field(init=False)  # the loop
    # the loop, open_attempt, after_session
    _not_ready_burst: "Any" = dataclasses.field(init=False)
    # the loop, open_attempt, prepare_session, watch_session, after_session:
    # what this keepalive knows about who is watching, across the sessions it
    # reopens.
    _viewers: "_ViewerClock" = dataclasses.field(init=False)
    session: "Any" = dataclasses.field(init=False)  # open_attempt
    _idle_secs: "Any" = dataclasses.field(init=False)  # prepare_session
    _started_at: "Any" = dataclasses.field(init=False)  # prepare_session
    _done: "Any" = dataclasses.field(init=False)  # prepare_session
    _stalled: "Any" = dataclasses.field(init=False)  # prepare_session, watch_session
    _ice_dead: "Any" = dataclasses.field(init=False)  # prepare_session, watch_session
    # prepare_session, watch_session, after_session
    _idle_release: "Any" = dataclasses.field(init=False)
    _idle_on: "Any" = dataclasses.field(init=False)  # prepare_session
    _serve_port: "Any" = dataclasses.field(init=False)  # prepare_session
    _battery: "Any" = dataclasses.field(init=False)  # prepare_session
    _unknown_cap: "Any" = dataclasses.field(init=False)  # prepare_session
    _startup_grace: "Any" = dataclasses.field(init=False)  # prepare_session
    _health: "Any" = dataclasses.field(init=False)  # prepare_session
    # prepare_session, watch_session
    _health_viewer: "Any" = dataclasses.field(init=False)


async def _sdes_keepalive_open_attempt(
    self, ps: _SdesKeepaliveState
) -> _PhaseReturn | _LoopContinue | None:
    """One open attempt of the SDES keepalive loop: the open and its failures.

    Split out of ``_sdes_keepalive_loop_inner``; reads and writes the loop's state
    through ``ps`` (a ``_SdesKeepaliveState``) and returns a sentinel for a
    ``continue``, ``break`` or ``return`` of the loop, else None.
    """
    # A new peer id for every attempt, as in the DTLS serve loop. This loop used to
    # keep one for a burst of retries, as a new one was taken to pile up sessions
    # in the camera. That was so while the terminal field was random: with a stable
    # one (_stable_terminal_id) the A001064 and A001513 firmware closes our session
    # before it when an offer comes under a new id, and drops an offer under an id
    # it still has a session for, without an answer.
    _peer_id = self.generate_webrtc_peer_id(
        stream_id=0,
        sdes=True,
        device_id=self.device_id,
        **live_peer_fields(self, has_viewer=bool(self._keepalive_rtsp_url)),
    )
    _sh._tracker_of(self).opening(time.monotonic())
    try:
        ps.session = await self.async_open_webrtc_stream(
            rtsp_push_url=self._keepalive_rtsp_url,
            timeout=120.0,
            reuse_peer_id=_peer_id,
            # Ask for talk so THIS session can carry it. async_speak
            # reuses _stream_session only when it is talk-capable, and
            # an SDES session that did not ask never gets a return audio
            # track - so without this every press-to-talk opened a
            # second camera session alongside the live view, and the
            # camera holds a viewer slot for about 120 s after one ends.
            #
            # This changes the SDP offer on the path every SDES live
            # view takes, which is the kind of change that has caused
            # fleet-wide blackouts here, so it rests on evidence rather
            # than reasoning: the release harness has opened all seven
            # cameras talk-capable across three fleet runs with no
            # streaming regression. The flag reaches only the offer
            # (audio sendrecv + a=ssrc) and the shared talk state; it
            # does not touch the rtsp_push branch this loop uses.
            talk=True,
        )
        note_live_open(self, _peer_id, media=_sdes_media_seen(ps.session))
    except asyncio.CancelledError:
        return _PhaseReturn(None)
    except AidotCameraBusy as busy:
        # The camera itself said it has no free session (-50002 max
        # concurrent streams / -50015). Each retry mints a NEW peerid and
        # so registers ANOTHER camera-side session, which the camera only
        # releases slowly - so retrying on the short backoff makes the
        # shortage worse and can wedge a battery camera into a
        # wake-then-sleep loop that serves nothing. Wait out the release
        # window instead. (The DTLS loops have always done this; the SDES
        # loop silently did not.)
        #
        # That release window is now measured rather than assumed: 8s is
        # enough, 2s is not. See _BUSY_BACKOFF_S.
        #
        # With nobody here watching, stop instead: a retry would take the
        # camera back from the viewer that has it the moment it lets go.
        _now = time.monotonic()
        try:
            _yield, _watched = await _busy_and_unwatched(
                self,
                self._keepalive_rtsp_url,
                ps._viewers.last_known_viewer,
                ps._viewers.ever_viewed,
                _now,
            )
        except asyncio.CancelledError:
            return _PhaseReturn(None)
        if _watched:
            ps._viewers.saw_viewer_while_refused(_now)
        if _yield:
            _LOGGER.info(
                "SDES keepalive: camera %s is busy (%s) and nobody here is"
                " watching - letting it go until the next view",
                self.device_id,
                busy,
            )
            await self._go_dormant(
                release_url=True, why="busy with no viewer", reason=_sh.END_BUSY
            )
            return _PhaseReturn(None)
        _LOGGER.warning(
            "SDES keepalive: camera %s refused the stream (%s) - "
            "backing off %.0fs so its sessions can be released",
            self.device_id,
            busy,
            _BUSY_BACKOFF_S,
        )
        _sh._tracker_of(self).ended(_sh.END_BUSY, _BUSY_BACKOFF_S)
        try:
            await asyncio.sleep(_BUSY_BACKOFF_S)
        except asyncio.CancelledError:
            return _PhaseReturn(None)
        return _LoopContinue()
    except AidotCameraWrongCodec as _wrong:
        # The camera sent media - the other codec than the pin asked
        # for, which the promised in-sync TS cannot carry - so the open
        # was abandoned for a fresh try (sdes_open bounds how many). A
        # camera that delivered is not one that delivered nothing: no
        # no-media accounting, no backoff, straight to the retry.
        _LOGGER.info("camera %s: re-opening after %s", self.device_id, _wrong)
        # One second and straight back in: still the same connect.
        # Nor a failure: the camera delivered.
        _sh._tracker_of(self).ended(
            _sh.END_WRONG_CODEC, 1.0, still_connecting=True, failure=False
        )
        try:
            await asyncio.sleep(1.0)
        except asyncio.CancelledError:
            return _PhaseReturn(None)
        return _LoopContinue()
    except AidotCameraNoMedia as _nomedia:
        # The camera answered and then sent nothing, so the open was
        # abandoned rather than serving a stream with no media on it.
        # This IS a session that ended without media - it just ended
        # before the serve rather than after - so it takes the same
        # pacing and, crucially, the same accounting.
        #
        # The accounting is not optional. Skipping straight to the next
        # attempt bypasses the futile-keepalive circuit breaker at the
        # bottom of the loop, and that guard exists because "a unit has
        # already been drained to 5% that way": without it a battery
        # camera that answers and never streams is woken forever.
        #
        # On pacing, said accurately: session_end_delay(healthy=False)
        # escalates the same shared attempt counter that fail_delay()
        # does - marginally sooner, in fact. That is deliberate here. A
        # camera that never delivers should back off, not hammer; the
        # fast not-ready burst below is what keeps a merely-slow camera
        # responsive.
        note_live_open(self, _peer_id, media=False)
        ps._no_media_streak = _next_no_media_streak(ps._no_media_streak, False)
        _abandon = _should_abandon_keepalive(
            ps._no_media_streak, is_battery=self.is_battery_camera
        )
        if _abandon:
            _sh._tracker_of(self).ending(_sh.END_NO_MEDIA)
            _LOGGER.warning(
                "camera %s: %d consecutive keepalive attempts delivered "
                "no media - stopping the background keepalive to stop "
                "waking it. A live view will still open a session; set "
                "AIDOT_FUTILE_KEEPALIVE_LIMIT=0 to keep retrying.",
                self.device_id,
                ps._no_media_streak,
            )
            await self._go_dormant(release_url=False, why="abandon")
            return _PhaseReturn(None)
        ps._not_ready_burst = self._next_not_ready_burst(False, ps._not_ready_burst)
        _delay, _fast_retry = self._not_ready_retry_delay(
            ps._not_ready_burst, burst_max=_SDES_RETRY_BURST_MAX
        )
        if not _fast_retry:
            _delay = ps._pacer.session_end_delay(healthy=False)
        _LOGGER.info(
            "SDES %s: %s - retrying in %.0fs%s",
            self.device_id,
            _nomedia,
            _delay,
            f" [{ps._not_ready_burst}/{_SDES_RETRY_BURST_MAX}]" if _fast_retry else "",
        )
        # A fast retry is a battery camera still waking: one connect - unless
        # the wait below turns into the offline hold, which is a real wait.
        _wait = _backoff_wait_s(self, _delay)
        _sh._tracker_of(self).ended(
            _sh.END_NOT_READY if _fast_retry else _sh.END_NO_MEDIA,
            _wait,
            still_connecting=_fast_retry and not _cloud_says_unavailable(self),
        )
        try:
            await self._backoff_or_offline_pause(_delay)
        except asyncio.CancelledError:
            return _PhaseReturn(None)
        return _LoopContinue()
    except Exception as exc:
        _delay = ps._pacer.fail_delay()
        self._open_fail_logger()(
            "SDES keepalive: stream open failed for %s (retry in %.0fs): %s",
            self.device_id,
            _delay,
            exc,
        )
        _sh._tracker_of(self).ended(
            _open_failure_reason(exc), _backoff_wait_s(self, _delay)
        )
        try:
            await self._backoff_or_offline_pause(_delay)
        except asyncio.CancelledError:
            return _PhaseReturn(None)
        return _LoopContinue()
    return None


def _sdes_last_media(session: Any) -> float:
    """When ``session`` last received media, on the monotonic clock.

    0.0 for a session that has had none, or that cannot say.
    """
    try:
        return float(getattr(session, "last_media_monotonic", 0.0) or 0.0)
    except (TypeError, ValueError):
        return 0.0


def _sdes_media_seen(session: Any) -> bool:
    """Has ``session`` received media? False for a session that cannot say."""
    return _sdes_last_media(session) > 0.0


async def _sdes_keepalive_prepare_session(self, ps: _SdesKeepaliveState) -> None:
    """Prepare a freshly opened SDES session for the watch.

    Split out of ``_sdes_keepalive_loop_inner``; reads and writes the loop's state
    through ``ps`` (a ``_SdesKeepaliveState``) and returns a sentinel for a
    ``continue``, ``break`` or ``return`` of the loop, else None.
    """
    self._stream_session = ps.session
    if _sdes_media_seen(ps.session):
        # The open returns on first media, so this is the connect time.
        _sh._tracker_of(self).media_started(time.monotonic())
    # A remembered resolution is only deliverable once a session exists.
    self._apply_pending_resolution()
    # Don't block solely on wait_done(): the SDES ffmpeg reads RTP over a
    # UDP socket with no input timeout, so when a battery camera tears the
    # session down (~49-72s) ffmpeg keeps waiting on dead sockets forever
    # and never exits.  Race wait_done() against a media-liveness watchdog
    # (mirrors the JPEG _streaming_loop) so a stalled session reconnects.
    ps._started_at = time.monotonic()
    ps._done = asyncio.ensure_future(ps.session.wait_done())
    ps._stalled = False
    ps._ice_dead = False
    ps._idle_release = False
    # No-viewer release.  Unlike the DTLS serve (which idle-releases when
    # its mux pipe goes stale), an SDES keepalive otherwise reconnects
    # FOREVER even with zero HA consumers - a battery-draining orphan that
    # also holds a stream slot and TURN-relay bandwidth.  SDES has no mux
    # pipe to watch, so detect "nobody is pulling" via an ESTABLISHED TCP
    # connection on the -listen serve port and release after the same idle
    # window as DTLS; the next view re-runs camera.stream_source().  Fail
    # safe: unknown (non-Linux /proc) never releases a mains camera; a
    # battery camera releases after AIDOT_BATTERY_UNKNOWN_VIEWER_RELEASE_S
    # without a known viewer.
    # stream_idle_s / AIDOT_STREAM_IDLE_S override; <= 0 = never release.
    ps._idle_secs = self._resolve_idle_secs()
    ps._idle_on = ps._idle_secs > 0
    ps._serve_port = _sdes_serve_port(self._keepalive_rtsp_url)
    # The no-viewer window counts from the session open (the start-up grace
    # with it) unless go2rtc said "no viewer" while the last session was
    # still delivering: then it runs on from before the reopen. Restarted at
    # every open, a session the camera ends on its own before the window
    # (a self-closing camera) was never released while it kept doing so.
    # A viewer that dropped with the stream may be re-attaching, and still
    # gets the full window from here.
    ps._viewers.window_restarts(ps._started_at)
    # Battery exception to "unknown never releases": a battery camera
    # whose viewers cannot be counted is released this long after the
    # last KNOWN viewer, so it cannot stream (and drain) until restart.
    ps._battery = bool(getattr(self, "is_battery_camera", False))
    ps._unknown_cap = _battery_unknown_release_s()
    # Start-up grace: until a viewer has been seen, the idle window is
    # at least AIDOT_STREAM_STARTUP_GRACE_S from the open, so a short
    # window cannot end a view whose first viewer is still connecting
    # (a stream worker or recording that retries late on a slow wake).
    ps._viewers.grace_restarts()
    ps._startup_grace = _stream_startup_grace_s()
    # One INFO line per AIDOT_HEALTH_LINE_S with this period's packets,
    # bytes, stall and media path (see camera/health.py). The bridge's
    # counters are what media_stats() already exposes; the viewer
    # answer is the one this loop computes below.
    ps._health = HealthReporter(self.device_id)
    ps._health_viewer = None


async def _sdes_keepalive_watch_session(
    self, ps: _SdesKeepaliveState
) -> _PhaseReturn | None:
    """Watch one SDES session until it ends, idles, stalls or is capped.

    Split out of ``_sdes_keepalive_loop_inner``; reads and writes the loop's state
    through ``ps`` (a ``_SdesKeepaliveState``) and returns a sentinel for a
    ``continue``, ``break`` or ``return`` of the loop, else None.
    """
    try:
        while True:
            _fin, _ = await asyncio.wait({ps._done}, timeout=5.0)
            _h_now = time.monotonic()
            if ps._health.due(_h_now):
                try:
                    ps._health.tick(
                        _h_now,
                        {**ps.session.media_stats(), "viewer": ps._health_viewer},
                    )
                except Exception:  # a report must never end a session
                    ps._health.skip(_h_now)
                    _LOGGER.debug("health line failed", exc_info=True)
            if _sdes_media_seen(ps.session):
                _sh._tracker_of(self).media_started(_h_now)  # a no-op once said
            if ps._done in _fin:
                break  # ffmpeg exited on its own (consumer gone, error)
            if ps.session.is_stalled(
                ps.session.last_media_monotonic,
                ps._started_at,
                time.monotonic(),
                grace=60.0,
            ):
                ps._stalled = True
                break
            if sdes_ice_teardown(
                ps.session.last_media_monotonic,
                ps.session.last_ice_answer_monotonic,
                time.monotonic(),
            ):
                # Media gone AND the camera's STUN answers gone: its ICE
                # agent has dropped the transport. Nudging cannot recover
                # that, so reopen now instead of serving ~25 s more of
                # nothing while the media watchdog runs down.
                ps._ice_dead = True
                ps._stalled = True
                break
            if ps._idle_on and ps._serve_port is not None:
                _present = await self._viewer_present(ps._serve_port)
                ps._health_viewer = _present
                if _present:  # True -> a viewer is pulling; stay alive
                    ps._viewers.saw_viewer(time.monotonic())
                elif _present is False:
                    ps._viewers.saw_no_viewer(time.monotonic())
                if _idle_release_due(
                    _present,
                    # Unknown counts across reopens; a known absence
                    # counts across them when it was seen while media
                    # flowed (see prepare_session), so a viewer
                    # re-attaching after a camera-side drop is not cut.
                    ps._viewers.last_known_viewer
                    if _present is None
                    else ps._viewers.window_from,
                    time.monotonic(),
                    ps._idle_secs,
                    battery=ps._battery,
                    unknown_cap_s=ps._unknown_cap,
                    viewer_seen=ps._viewers.viewer_seen,
                    startup_grace_s=ps._startup_grace,
                ):
                    if _present is None:
                        _LOGGER.info(
                            "SDES serve: %s released - viewer state "
                            "unknown for %.0f s on a battery camera",
                            self.device_id,
                            time.monotonic() - ps._viewers.last_known_viewer,
                        )
                    else:
                        _present = await self._viewer_asked_afresh(
                            ps._serve_port, ps._viewers, time.monotonic()
                        )
                        ps._health_viewer = _present
                        if _present is not False:
                            continue
                    ps._idle_release = True
                    break
                # _present is None (unknown) -> a mains camera never
                # releases; a battery camera releases after the cap.
    except asyncio.CancelledError:
        ps._done.cancel()
        self._stream_session = None
        await ps.session.stop()
        return _PhaseReturn(None)
    finally:
        self._stream_session = None
    return None


async def _sdes_keepalive_after_session(
    self, ps: _SdesKeepaliveState
) -> _PhaseReturn | None:
    """Decide what the end of an SDES session means for the loop.

    Split out of ``_sdes_keepalive_loop_inner``; reads and writes the loop's state
    through ``ps`` (a ``_SdesKeepaliveState``) and returns a sentinel for a
    ``continue``, ``break`` or ``return`` of the loop, else None.
    """
    # Whether the next session's no-viewer window carries on from this one.
    ps._viewers.session_ended(_sdes_last_media(ps.session))
    if not ps._idle_release and _battery_cap_spans_sessions_due(
        ps._battery, ps._unknown_cap, ps._viewers.last_known_viewer, time.monotonic()
    ):
        _LOGGER.info(
            "SDES serve: %s released - no viewer known for %.0f s across"
            " sessions that ended on their own, on a battery camera",
            self.device_id,
            time.monotonic() - ps._viewers.last_known_viewer,
        )
        ps._idle_release = True

    if ps._idle_release:
        # No HA consumer for the idle window: go dormant instead of
        # reconnecting forever.  camera.stream_source() restarts us (and
        # the camera.py stale-stream watchdog evicts HA's cached stream
        # once stream_rtsp_url is None) when someone opens the view again.
        ps._done.cancel()
        try:
            await ps.session.stop()
        except Exception:
            _LOGGER.debug(
                "camera %s: swallowed exception in %s",
                self.device_id,
                "_sdes_keepalive_after_session",
                exc_info=True,
            )
        await self._go_dormant(release_url=True, why="idle release")
        _LOGGER.debug(
            "SDES serve: %s idle (no viewer) - released until next view",
            self.device_id,
        )
        return _PhaseReturn(None)

    if ps._ice_dead:
        _LOGGER.info(
            "SDES %s: camera ICE transport gone (media and STUN answers"
            " both stopped) - reopening now rather than waiting out the"
            " media watchdog",
            self.device_id,
        )
    if ps._stalled:
        # Say whether this will repeat forever.  With idle-release off
        # (<=0 idle window) the loop never asks whether a viewer is
        # present, so a camera that stops sending when nobody is
        # watching is restarted every couple of minutes for the life of
        # the integration.  Measured on the reference A001064 with
        # mains_idle_s=0: a fresh session every ~2 min, round the clock,
        # with no consumer.  "Keep the warm session for instant
        # re-views" cannot work on a camera like that, and the repeated
        # restarts read as a defect when they are a setting.
        _LOGGER.info(
            "SDES %s: no media in watchdog window - restarting stream%s",
            self.device_id,
            ""
            if ps._idle_on
            else " (idle-release is OFF for this camera, so this will repeat"
            " indefinitely; a camera that stops sending when unwatched"
            " cannot be held warm - set a positive idle window to let"
            " it go dormant between views)",
        )
        ps._done.cancel()

    try:
        await ps.session.stop()
    except Exception:
        _LOGGER.debug(
            "camera %s: swallowed exception in %s",
            self.device_id,
            "_sdes_keepalive_after_session",
            exc_info=True,
        )

    # Adaptive bookkeeping: a fast attempt that never delivered media
    # latches the loop onto the full relay path for its remaining opens.
    _healthy = _sdes_media_seen(ps.session)
    if not _healthy:
        _end_reason = _sh.END_NO_MEDIA
    elif ps._ice_dead:
        _end_reason = _sh.END_ICE_LOST
    elif ps._stalled:
        _end_reason = _sh.END_MEDIA_STALLED
    else:
        _end_reason = _sh.END_SERVE_ENDED
    ps._no_media_streak = _next_no_media_streak(ps._no_media_streak, _healthy)
    if not _healthy:
        if _should_abandon_keepalive(
            ps._no_media_streak, is_battery=self.is_battery_camera
        ):
            # Every open so far has cost the camera a wake and returned
            # nothing. Continuing spends charge to learn the same thing
            # again; a view will still open a session on demand.
            _sh._tracker_of(self).ending(_end_reason)
            _LOGGER.warning(
                "camera %s: %d consecutive keepalive sessions delivered no "
                "media - stopping the background keepalive to stop waking "
                "it. A live view will still open a session; set "
                "AIDOT_FUTILE_KEEPALIVE_LIMIT=0 to keep retrying.",
                self.device_id,
                ps._no_media_streak,
            )
            await self._go_dormant(release_url=False, why="abandon")
            return _PhaseReturn(None)

    if self._streaming_active:
        # Escalate backoff only when the session never delivered media
        # (camera refused / degraded on a rapid reconnect); a session
        # that streamed fine and then ended (battery teardown, consumer
        # gone) is a normal lifecycle event and resets to the base interval.
        # Exception: a battery camera that answered -50019 and then sent
        # nothing is awake and hears us - retry it fast, before it sleeps.
        ps._not_ready_burst = self._next_not_ready_burst(_healthy, ps._not_ready_burst)
        _delay, _fast_retry = self._not_ready_retry_delay(
            ps._not_ready_burst, burst_max=_SDES_RETRY_BURST_MAX
        )
        if _fast_retry:
            _LOGGER.info(
                "SDES %s: camera is awake (livePlayResp %d) but "
                "sent no media - fast retry in %.0fs [%d/%d]",
                self.device_id,
                _LIVE_PLAY_NOT_READY,
                _delay,
                ps._not_ready_burst,
                _SDES_RETRY_BURST_MAX,
            )
        else:
            _delay = ps._pacer.session_end_delay(healthy=_healthy)
        _sh._tracker_of(self).ended(
            _sh.END_NOT_READY if _fast_retry else _end_reason,
            _delay,
            still_connecting=_fast_retry,
        )
        try:
            await asyncio.sleep(_delay)
        except asyncio.CancelledError:
            return _PhaseReturn(None)
    return None


def _call_guarded(callback) -> None:
    """Run a consumer's callback on the loop, keeping its failure out of the
    transport that scheduled it."""
    try:
        callback()
    except Exception:
        _LOGGER.debug("callback failed", exc_info=True)


class CameraMixin(
    _CameraControlsMixin,
    _CameraSdMixin,
    _CameraSdExtrasMixin,
    _CameraSdPlaybackMixin,
    _WebRTCOpenMixin,
    _SdesOpenMixin,
):
    """All camera/streaming methods, mixed into DeviceClient via inheritance."""

    # Devices without an aesKey never get this set by the core constructor;
    # default it so get_send_packet and friends see None instead of raising.
    aes_key = None

    # Optional LAN control client; when attached, attribute writes go local-first.
    _lan_client = None

    #: Set per instance by the device client constructor; this default only
    #: shows in log lines written before that has run.
    device_id = "?"

    #: The account client's ``settings.StreamSettings``, or None (environment
    #: and defaults only). Read through ``settings.stream_settings_of``.
    stream_settings = None

    #: Start the picture of a live view as the camera connects, rather than
    #: when it has been told LIVING on the data channel. True or False for this
    #: camera; None (the default) leaves it to ``AIDOT_LIVE_PLAY_AT_CONNECT``,
    #: which is off. Read as a session opens. LIVING and the heartbeat are sent
    #: either way. Never for a card playback, nor for a session whose picture
    #: goes nowhere (one opened only to talk).
    live_play_at_connect: Optional[bool] = None

    #: ``sdes_main_stream`` as set for this camera, and its bookkeeping
    #: (camera/live_view.py): the opens in a row that brought no video, and
    #: the refusal already logged.
    _sdes_main_stream_opt: Optional[bool] = None
    _main_stream_no_media = 0
    _main_stream_refusal_logged: Optional[str] = None

    #: The current run of transient broker-URL lookup failures: when it began
    #: and when it last failed (monotonic), and how many it holds. See
    #: ``_note_transient_mqtt_url_failure``.
    _mqtt_url_fail_since: Optional[float] = None
    _mqtt_url_fail_last: Optional[float] = None
    _mqtt_url_fail_count = 0

    #: The time this camera's opens have spent waiting for their place on the
    #: open gate: the seconds finished waits took, how many opens are waiting
    #: now, and when the wait in progress began (monotonic). See
    #: ``open_queue_wait_s``.
    _open_queue_waited_s = 0.0
    _open_queue_waiters = 0
    _open_queue_since: Optional[float] = None

    #: The account client's ``DtlsPinStore`` (``camera/dtls_pins.py``), or
    #: None: then this camera's DTLS certificate is not learned or pinned.
    dtls_pin_store = None

    #: Set when a DTLS handshake on the latest open was refused on a pin;
    #: cleared at the start of each open. Read to name the failure.
    _dtls_pin_refused = False

    # MQTT credential state, defaulted at class level so the credential path is
    # safe on any client whose __init__ did not run to completion.
    _mqtt_credential_refresh_cb = None
    _mqtt_refused_at = 0.0

    def attach_lan_client(self, lan_client) -> None:
        """Route camera attribute writes through ``lan_client`` (local-first,
        cloud-fallback).  Pass an ``aidot.camera.lan_control.CameraLanClient``."""
        self._lan_client = lan_client

    def detach_lan_client(self) -> None:
        self._lan_client = None

    def _init_camera_state(self, device: dict, user_info: dict) -> None:
        """Camera-side state init, called once at the end of DeviceClient.__init__.

        Everything camera-specific that the upstream constructor does not set
        lives here, so the core __init__ body stays aligned with upstream.
        """
        # Swap in the camera-aware status/info supersets created by the core,
        # carrying forward anything the core constructor seeded into the
        # originals so upstream-added seeding cannot be lost silently.
        _core_status, _core_info = self.status, self.info
        self.status = CameraStatusData()
        self.status.__dict__.update(_core_status.__dict__)
        self.info = CameraDeviceInformation(device)
        for _k, _v in _core_info.__dict__.items():
            self.info.__dict__.setdefault(_k, _v)
        self.status.has_power_switch = model_profile_of(self).power_switch
        if model_profile_of(self).loudest_over_range:
            self.status.volume_over_range = 4
        # livePlayReq dseq - app parity (Q0(): starts at 100, increments per
        # request).  Camera tracks the live-play sequence; 0 is not a valid seq.
        self._live_dseq = 100
        # Store full user_info for camera API calls
        self._user_info: dict[str, Any] = user_info
        # Region written to login_info by AidotClient.async_post_login()
        self._region: str = user_info.get("region", "us")
        # Cache slot for MQTT broker URL, fetched lazily on first playback call
        self._mqtt_url: Optional[str] = None
        # The scheme of a broker URL refused for having no TLS, else None.
        self._mqtt_url_refused_scheme: Optional[str] = None
        # Monotonic time of the last getServerUrlConfig attempt while its "ip"
        # is still owed (see _schedule_public_ip_retry), else None. A rebuilt
        # auth record owes it at once: a time _MQTT_IP_RETRY_S in the past.
        self._mqtt_ip_retry_last: Optional[float] = None
        # The background lookup for that "ip", while one is in flight.
        self._mqtt_ip_retry_task: Optional[asyncio.Task] = None
        # Cache slot for Leedarson smarthome auth (mqttUser, mqttPassword, userId)
        # Fetched lazily via _async_get_smarthome_auth()
        self._smarthome_auth: Optional[dict] = None
        # Cache for the HTTP ICE/TURN config.  Each TURN entry carries a server
        # ``ttl`` (Unix epoch), so caching until just before it is safe and saves
        # the ~2s fetch on repeat cold opens.  Reset on token refresh below
        # (credentials are bound to the access token).
        self._cached_ice_config: Optional[dict] = None
        self._ice_config_expiry: float = 0.0
        # Cache for batchGetDeviceUserInfo.  Unlike ICE config there is no server
        # ttl, so cap with a fixed TTL (see _DEVICE_USER_INFO_TTL): the extracted
        # numeric userId/uuid are account-static, and the LAN-IP field is vestigial
        # (a stale IP at worst skips one redundant user/connect).  On a warm reopen
        # this is the only otherwise-uncached HTTP round-trip.  Reset on token
        # refresh below (the request is access-token authenticated).
        self._cached_device_user_info: Optional[dict] = None
        self._device_user_info_expiry: float = 0.0
        # Async callback (set by AidotClient) that refreshes the access token and
        # updates the shared login_info in place, so camera HTTP calls can recover
        # from a 21026 "Please login again" instead of failing silently.
        self._token_refresh_cb: "Optional[Callable]" = None
        # attribute -> seq of the newest write of it (async_set_device_attribute)
        self._attr_write_seq: "dict[str, str]" = {}
        # Async callback (set by AidotClient) that fetches a fresh MQTT password
        # into the shared login_info.  The password is deliberately never
        # persisted (it rotates on every account login), so on a restart from a
        # stored token there is none until this runs - see
        # _async_get_smarthome_auth, which calls it before consulting login_info.
        self._mqtt_credential_refresh_cb: "Optional[Callable]" = None
        # Loop timestamp of the last broker credential refusal, for the refetch
        # floor in _async_refresh_mqtt_credential.
        self._mqtt_refused_at: float = 0.0
        # Raw device dict retained for transport-type detection (isDTLS field)
        self._raw_device: dict = device

        # Seed camera/diagnostic status from the cloud device "properties" payload
        # (Battery_remaining, Occupancy, SDcardStatus, MotionDetection_*, ...).  This
        # is the authoritative, always-current source the official app itself reads
        # - cameras do not push these reliably over MQTT - so sensors populate
        # immediately on load, before any poll.  No-op for devices without it.
        self.update_status_from_device(device)
        # Full list of device IDs for this account.  Used when calling
        # batchGetDeviceUserInfo so the server returns data for this device
        # (sending only one ID may yield an empty response).  Populated by
        # AidotClient after the full device list is fetched; falls back to
        # just this device's ID so standalone DeviceClient usage still works.
        self._all_device_ids: list = [self.device_id]
        # Pre-populate _ip_address from the device-list entry if it contains
        # an IP field.  Covers cameras (e.g. LK.IPC.A001064) whose
        # batchGetDeviceUserInfo response returns no IP and whose firmware
        # does not push setDevAttrNotif promptly after user/connect.
        _dev_ip_init = (
            device.get("localIp")
            or device.get("ipAddress")
            or device.get("ip")
            or device.get("localIPAddress")
            or device.get("wlanIp")
            or device.get("wifiIp")
            or device.get("lanIp")
            or device.get("addr")
            or (device.get("properties") or {}).get("ipAddress")
            or (device.get("properties") or {}).get("ip")
        )
        if _dev_ip_init:
            # Guard against ASCII-encoded IPs (cloud stores a LAN IP's raw bytes
            # as the octets, e.g. "49.57.50.46" == ASCII of "192.").
            _ip_str = str(_dev_ip_init)
            if _ip_looks_ascii_garbled(_ip_str):
                # Benign, handled cloud quirk (not actionable by the user): the
                # camera's LAN IP comes from WebRTC signaling, not this field.
                # Debug, not warning, so it does not read as a problem in the log.
                _LOGGER.debug(
                    "DeviceClient %s: ignoring ASCII-encoded IP %r from device dict "
                    "(cloud stored IP bytes as ASCII chars; real IP unknown)",
                    device.get("id") or device.get("devId"),
                    _ip_str,
                )
            else:
                self._ip_address = _ip_str
        # Persistent background streaming state
        self.latest_jpeg: Optional[bytes] = None
        self._streaming_active: bool = False
        self._stream_session: Optional[Any] = None
        # Last resolution asked for, re-sent when a session starts.
        self._desired_quality: Optional[str] = None
        self._stream_task: Optional["asyncio.Task[None]"] = None
        self._stream_mqtt_drain: Optional["asyncio.Future"] = None
        self._last_frame_time: float = 0.0
        self._keepalive_rtsp_url: Optional[str] = None  # local serve URL (go2rtc pulls)
        self._go2rtc_url: Optional[str] = None  # go2rtc API base (prefer-go2rtc)
        # Whether WE own this camera's go2rtc stream registration.  False when the
        # consumer registers the stream itself and passes the URL for viewer
        # queries only - in which case we must neither add nor REMOVE it.
        self._go2rtc_manages_stream: bool = True
        self._go2rtc_pull_url: Optional[str] = None  # go2rtc pull URL once registered
        self._go2rtc_task: "Optional[asyncio.Task[None]]" = None
        # Set by the DTLS serve loop once ffmpeg is bound + serving, so
        # camera.stream_source() can wait and hand HA a ready URL (avoids HA's
        # ~40s connection-refused retry gap on cold start).
        self._serve_ready: "asyncio.Event" = asyncio.Event()
        self._ts_serve: "Optional[TsServer]" = None
        # The DTLS serve loop's failed-session pacer (_session_end_wait). On
        # the device, not the serve: the failure count survives a dormant
        # serve that a live view restarts, so a camera still failing goes
        # dormant again after one more failed session, not five.
        self._dtls_session_pacer = ReconnectPacer(
            _SHORT_SESSION_BASE_S, _SHORT_SESSION_CAP_S
        )
        # Cold-start instrumentation: monotonic at the start of an open, so any
        # thread (signaling, bridge, serve) can log elapsed-ms phase markers.
        self._cold_open_t0: "Optional[float]" = None
        # What the serve loops are doing, for stream_health.
        self._stream_health_tracker = _sh._StreamHealthTracker()
        # Motion/event polling (cloud event list). NOTE: the camera does NOT push motion
        # to a passive MQTT subscriber - alarmType is only emitted during an active live
        # view (decompiled NewLiveFragment) - so real-time-ish motion for HA comes from
        # polling the cloud event list, mirroring how the app surfaces background events.
        self._motion_active: bool = False
        self._motion_cb: Optional[Callable] = None
        self._motion_task: Optional["asyncio.Task[None]"] = None
        # Insertion-ordered set (dict keys) so the memory-bound trim can evict
        # the OLDEST uids deterministically rather than arbitrary ones.
        self._motion_seen: dict = {}
        self._motion_interval: float = 30.0

    # -- Pre-0.6 core API, kept for existing consumers ----------------------- #

    def set_status_fresh_cb(self, callback) -> None:
        self.on_status_update = callback

    async def read_status(self):
        return self.status

    # What the library does differently per model (data channel, fast-liveplay,
    # TUTK framing, battery) is one table: model_profiles.MODEL_PROFILES.

    @property
    def _offer_should_include_datachannel(self) -> bool:
        return model_profile_of(self).offer_datachannel

    @property
    def is_sdes_camera(self) -> bool:
        """True when ``properties.enableSdes == '1'`` in the device API response."""
        props = getattr(self, "_raw_device", {}).get("properties") or {}
        return str(props.get("enableSdes", "0")) == "1"

    @property
    def sdes_main_stream_supported(self) -> bool:
        """Whether ``sdes_main_stream`` can do anything on this camera (SDES
        cameras A001064 and A001513)."""
        return main_stream_supported(self)

    @property
    def sdes_main_stream(self) -> Optional[bool]:
        """Full-resolution live view of an SDES camera: the main stream the
        card records (H.265, 2560x1440 on an A001064 and 2560x1920 on an
        A001513) instead of the H.264 sub stream.

        True or False for this camera; None (the default) leaves it to
        ``AIDOT_SDES_MAIN_STREAM``, which is off. Read as a session opens, so
        set it before ``start_keepalive``; a running view keeps its stream
        until it reopens. While it is on:

        - ffmpeg publishes the H.265 to go2rtc, or serves or records it; the
          library's own publisher is H.264 only;
        - ``hls_ts_url()`` is None, since the in-sync TS is H.264 only: read
          go2rtc's RTSP. Ask for the URL again after changing this;
        - many browsers cannot play H.265, so a consumer may have to transcode.

        On a camera that cannot have it (``sdes_main_stream_supported``), or
        without ffmpeg, it is ignored with one warning. After three opens in a
        row without video the view goes back to the normal stream, and says so,
        until this is switched off and on again.
        """
        return self._sdes_main_stream_opt

    @sdes_main_stream.setter
    def sdes_main_stream(self, enabled: Optional[bool]) -> None:
        if enabled is not None and not isinstance(enabled, bool):
            raise TypeError("sdes_main_stream must be a bool or None")
        if enabled != self._sdes_main_stream_opt:
            self._main_stream_no_media = 0
            self._main_stream_refusal_logged = None
        self._sdes_main_stream_opt = enabled

    def _battery_evidence(self) -> "Optional[bool]":
        """Does this camera's OWN cloud data say it runs on a battery?

        True when the cloud reports a battery for it, else None ("no evidence" -
        NOT "mains", since the device-list payload may simply not carry the field
        yet).  Same signal ``lan_control.is_mains_powered`` inverts: a camera that
        reports a battery level has a battery.  Never raises - it is read from
        hot paths - and never returns False, so it can only ever ADD a camera to
        the battery set, never take a known model out of it.
        """
        _raw = getattr(self, "_raw_device", None)
        _props = _raw.get("properties") if isinstance(_raw, dict) else None
        if not isinstance(_props, dict):
            _props = {}
        # A reported battery level means there is a battery to report.
        for _key in ("Battery_remaining", "batteryRemaining", "batteryLevel"):
            if _as_int(_props.get(_key)) is not None:
                return True
        # The low-power flag, but ONLY when corroborated.  ``batteryMode=2`` on
        # its own is not evidence: measured against the live cloud payload, every
        # MAINS A000088 on this fleet reports ``batteryMode: '2'`` and nothing
        # else battery-related, while a real battery model reports it alongside
        # actual telemetry (``Battery_remaining``, ``lowPowerStatus``,
        # ``charging``).  Trusting it alone classified four mains cameras as
        # battery, which put powerType=2 on their wire payload and gave them the
        # battery idle window instead of the mains warm-hold.
        #
        # This is the same trap the paragraph below describes for ``powerType`` /
        # ``p2pCache`` - a field that reads 2 on every camera - so it gets the
        # same treatment rather than being taken at face value.  Corroboration is
        # kept (instead of dropping the flag) so a future battery model that
        # names its level differently is still caught by the flag plus any one
        # battery-only field.
        _BATTERY_TELEMETRY = (
            "Battery_remaining",
            "batteryRemaining",
            "batteryLevel",
            "lowPowerStatus",
            "charging",
        )
        if _as_int(_props.get("batteryMode")) == 2 and any(
            _props.get(k) is not None for k in _BATTERY_TELEMETRY
        ):
            return True
        # Already-parsed status, for a camera refreshed from an attribute push
        # rather than from a device-list dict.
        _status = getattr(self, "status", None)
        if _as_int(getattr(_status, "battery_remaining", None)) is not None:
            return True
        return None

    @property
    def is_battery_camera(self) -> bool:
        """True for battery/low-power cameras (powerType=2 in the app's B()).

        Resolved from the camera's own cloud data FIRST (see
        [[_battery_evidence]]), then from the known-model table
        (``ModelProfile.battery``).  Evidence leads because a hardcoded list can
        only ever name the revisions we have already seen, and a battery camera that
        is not recognized as one loses every battery protection at once: the SDES
        TURN relay pre-allocation (its ONLY return path - a camera woken through
        the cloud has no LAN host candidate), the cloud keep-alive renew, the
        HTTP wake, and the powerType=2 the camera is told to expect.

        That misdetection presents as "streams from a standalone run but never
        under Home Assistant", because HA is where the LAN-direct options that
        strip the relay actually get set - a one-off script leaves them at their
        (relay-keeping) defaults, so it never trips the guard it is missing.
        """
        if self._battery_evidence():
            return True
        return model_profile_of(self).battery

    @property
    def live_power_type(self) -> int:
        """The ``powerType`` field for livePlayReq / webrtcReq: 2 battery, 1 wired.

        Source: IpcServiceImpl.java B().  Derived from [[is_battery_camera]] so
        the value on the wire and the battery guards can never disagree.
        """
        return 2 if self.is_battery_camera else 1

    def _note_live_play_resp(self, payload) -> None:
        """Record the camera's livePlayResp code for this open (loop thread).

        Called from the signaling dispatcher for every livePlayResp matched to
        this open, whether or not anything is waiting on the future - which
        matters because ``sdes_fast_liveplay`` is on by default and skips that
        wait, so this is the only place the code is seen on the SDES path.
        Best-effort: a malformed payload leaves the record untouched rather than
        raising into the dispatcher.
        """
        try:
            self._last_live_play_code = _as_int(payload.get("code"))
        except (AttributeError, TypeError):
            _LOGGER.debug(
                "camera %s: unparseable livePlayResp payload",
                self.device_id,
                exc_info=True,
            )

    def _live_play_not_ready(self) -> bool:
        """Did this open's livePlayResp carry ``-50019``?

        It means "no session under that peer id", which is so whenever the
        request goes ahead of the offer, as ours does (``_LIVE_PLAY_NOT_READY``).
        It is no refusal, and nothing here aborts an open on it. What it says is
        that the camera is awake and hears us. With "the session then delivered
        no media" that makes an open worth repeating soon, as distinct from one
        nobody answered. Only the retry delay keys on it (see the SDES keepalive
        loop) - never the decision to proceed.
        """
        return getattr(self, "_last_live_play_code", None) == _LIVE_PLAY_NOT_READY

    def _next_dseq(self) -> int:
        """Next livePlayReq dseq (app parity: Q0() starts at 100, increments).

        Taken from the SDES bridge thread (SESSION_MODE, control commands) as
        well as the event loop (livePlayReq), so read-and-increment is one
        locked step: a repeated seq is a SESSION_MODE the camera ignores.

        Starting again at 100 in every new client is safe: the camera keeps
        the last accepted seq per session, not per camera. Back-to-back
        playbacks from fresh clients, each counting from 100 where the one
        before had already gone past it, had SD mode echoed every time on all
        three models (2026-10-27), as the app's own restarts rely on.
        """
        with _DSEQ_LOCK:
            d = self._live_dseq
            self._live_dseq += 1
        return d

    def update_status_from_device(self, device: dict) -> "DeviceStatusData":
        """Refresh camera/diagnostic status from a cloud device dict.

        The device-list payload carries every camera attribute under
        ``properties`` (battery, SD-card, occupancy, motion/night-vision
        settings, ...) plus a top-level ``online`` flag.  This is the reliable,
        always-current source the official app reads, so HA populates camera
        sensors and control-entity states from it instead of an MQTT push the
        camera never sends.  Returns the updated status.
        """
        if not isinstance(device, dict):
            return self.status
        self._raw_device = device
        props = device.get("properties")
        if isinstance(props, dict):
            self.status.update_from_camera_attributes(props)
        if device.get("online") is not None:
            self.status.online = bool(device.get("online"))
            # The cloud explicitly reported reachability - only then may the
            # keepalive loops trust an offline flag (see
            # _backoff_or_offline_pause; DeviceStatusData.online defaults to
            # False, which must not read as "offline").
            self._cloud_online_explicit = True
        return self.status

    @property
    def cloud_reports_offline(self) -> bool:
        """True only when the cloud has explicitly reported this camera offline.

        Not the same as ``not status.online``: that reads False before the
        cloud has said anything, and only an explicit report means the camera
        is gone. The serve loops' offline pause, the open-failure log level
        and the reboot guard ask this same question."""
        return _cloud_reports_offline(self)

    @property
    def dtls_pin(self) -> "Optional[dict]":
        """This camera's learned DTLS pin record, or None.

        A copy of what the pin store holds: ``fingerprint`` (lowercase hex),
        ``seen`` (handshakes in a row that presented it), ``enforced`` (True
        once a different certificate fails the handshake) and ``changes``
        (how often the certificate changed before it was pinned). Reading it
        sends nothing. ``AIDOT_DTLS_PINNED_FP``, when set, wins over it.
        """
        store = self.dtls_pin_store
        if store is None:
            return None
        record = store.get(str(self.device_id))
        return dict(record) if isinstance(record, dict) else None

    def forget_dtls_pin(self) -> None:
        """Drop this camera's learned DTLS pin.

        For a camera that was reset or replaced and now presents a new
        certificate: its next open records the new one and pins it again
        after a few handshakes. Does nothing without a pin store, and does
        not touch ``AIDOT_DTLS_PINNED_FP``.
        """
        store = self.dtls_pin_store
        if store is not None:
            store.delete(str(self.device_id))
        self._dtls_pin_refused = False

    @property
    def stream_health(self) -> _sh.StreamHealth:
        """What this camera's background stream is doing right now.

        A ``StreamHealth`` snapshot (see ``aidot_cameras.camera.stream_health``):
        ``state`` (one of ``STREAM_STATES``: idle, connecting, waking,
        streaming, retrying, dormant, off), ``last_connect_s`` (seconds from
        the start of the open that succeeded to first media),
        ``last_end_reason`` (one of ``STREAM_END_REASONS``), ``retry_delay_s``
        and ``failures``. It describes the stream ``start_keepalive`` (or
        ``async_start_streaming``) runs; one-off opens such as a snapshot or an
        SD playback are not in it. Reading it sends nothing.
        """
        return _sh._stream_health_of(
            self,
            powered_off=_camera_powered_off(self),
            battery=bool(getattr(self, "is_battery_camera", False)),
        )

    @property
    def open_queue_wait_s(self) -> float:
        """Seconds this camera's opens have waited for their turn to open.

        Opens are let through a few at a time across all cameras
        (``AIDOT_MAX_CONCURRENT_OPENS``), so when several are asked for at
        once the later ones wait on the earlier. This is the running total of
        that waiting for this camera since the client was created, a wait
        still in progress included; it only ever grows. Read it twice and
        subtract to learn how much of an interval the camera spent queued
        rather than opening - time that says nothing about the camera or its
        network. Reading it sends nothing.
        """
        waited = self._open_queue_waited_s
        if self._open_queue_since is not None:
            waited += max(0.0, time.monotonic() - self._open_queue_since)
        return waited

    def add_stream_health_listener(
        self, callback: Callable[[], None]
    ) -> Callable[[], None]:
        """Call ``callback()`` whenever ``stream_health`` changes.

        The callback takes no arguments, runs on the event loop and must not
        block; read ``stream_health`` in it. An exception it raises is logged
        at DEBUG and dropped. Returns a function that removes the listener.
        A change of the power switch made through ``async_set_power`` is
        announced; one that arrives in a status update is not, so a consumer
        that polls status should re-read ``stream_health`` when it does.
        """
        return _sh._tracker_of(self).add_listener(callback)

    def _open_fail_logger(self):
        """Pick the log level for a stream-open failure in the serve/keepalive
        loops: WARNING for a genuine failure, but DEBUG when the cloud has
        explicitly reported the device offline.  A dead/unpowered camera is
        already throttled to ~probe cadence by _backoff_or_offline_pause, so its
        expected open failures should not drip WARNINGs into the log every probe.
        """
        return _LOGGER.debug if _cloud_says_unavailable(self) else _LOGGER.warning

    async def _backoff_or_offline_pause(self, delay: float) -> None:
        """Sleep a reconnect backoff, extended while the device is cloud-offline.

        For the SDES and JPEG loops; the DTLS serve loop folds the offline case
        into its own pacer (see _DTLS_RETRY_BASE_S).

        Normal case (device online, or the cloud never reported an online
        flag): plain ``asyncio.sleep(delay)``.

        When an open just failed AND the cloud has explicitly reported the
        device offline (``update_status_from_device`` saw ``online: false``),
        hold here instead of retrying on the pacer cadence: re-check the flag
        every ``AIDOT_OFFLINE_RECHECK_S`` (default 30 s) and resume the moment
        it flips back on, or fall through after ``AIDOT_OFFLINE_PROBE_S``
        (default 600 s) so one probe open still runs in case the cloud flag is
        stale.  This keeps a dead/unpowered camera from consuming an open-gate
        slot every backoff cycle and starving live cameras' cold opens
        (observed live: two unpowered A000088s cycling 30 s open attempts
        pushed a healthy camera's cold open past two minutes).
        """
        # _backoff_wait_s answers how long this waits; keep the two in step.
        if not _cloud_says_unavailable(self):
            await asyncio.sleep(delay)
            return
        _LOGGER.info(
            "keepalive[%s]: device is %s - pausing open retries "
            "(recheck %.0fs, probe %.0fs)",
            self.device_id,
            "switched off"
            if _camera_powered_off(self)
            else "out of battery"
            if _battery_is_flat(self)
            else "cloud-offline",
            _OFFLINE_RECHECK_S,
            _OFFLINE_PROBE_S,
        )
        await self._chunked_wait(
            _OFFLINE_PROBE_S,
            until=lambda: not _cloud_says_unavailable(self),
            chunk_s=_OFFLINE_RECHECK_S,
        )
        if not getattr(self, "_streaming_active", False):
            return
        if not _cloud_says_unavailable(self):
            _LOGGER.info(
                "keepalive[%s]: device back online - resuming opens",
                self.device_id,
            )
        else:
            _LOGGER.debug(
                "keepalive[%s]: offline probe interval elapsed - probing one open",
                self.device_id,
            )

    async def _chunked_wait(
        self,
        interval: float,
        *,
        until: "Optional[Callable[[], bool]]" = None,
        min_s: float = 0.0,
        chunk_s: "Optional[float]" = None,
    ) -> None:
        """Sleep `interval` seconds for one of the loops' long waits, in
        `chunk_s` (default `_WAIT_CHUNK_S`) increments rather than one
        blocking `asyncio.sleep(interval)` call, re-checking
        `_streaming_active` each increment.  `interval` can be ten minutes;
        without chunking, `stop()` would have to wait out the whole thing
        before the loop next checks whether it should keep running.

        `until`, when given, ends the wait early once it returns true - but
        never before `min_s` (a floor only a stop cuts short). The serve loop
        passes the cloud's online flag for a camera it saw offline.
        """
        _chunk = _WAIT_CHUNK_S if chunk_s is None else chunk_s
        _t0 = time.monotonic()
        while True:
            if not getattr(self, "_streaming_active", False):
                return
            _elapsed = time.monotonic() - _t0
            _remaining = interval - _elapsed
            if _remaining <= 0:
                return
            if until is not None and _elapsed >= min_s and until():
                return
            await asyncio.sleep(min(_chunk, _remaining))

    # -- Camera helpers ------------------------------------------------------ #

    @property
    def _smarthome_base(self) -> str:
        return smarthome_base(self._region)

    def set_token_refresh_cb(self, cb: "Callable") -> None:
        """Register the AidotClient coroutine that refreshes the access token."""
        self._token_refresh_cb = cb

    def set_mqtt_credential_refresh_cb(self, cb: "Callable") -> None:
        """Register the AidotClient coroutine that re-fetches the MQTT password."""
        self._mqtt_credential_refresh_cb = cb

    def _shared_mqtt_password(self) -> Optional[str]:
        """The account's current MQTT password, or None if it holds none.

        Read from the shared ``login_info`` dict, which is the single source of
        truth: it is what the fetch writes and what a broker refusal clears.
        """
        li = self._user_info if isinstance(self._user_info, dict) else {}
        for key in LOGIN_INFO_MQTT_PASSWORD_KEYS:
            val = li.get(key)
            if val:
                return val
        return None

    async def _async_refresh_mqtt_credential(self) -> None:
        """Ask the account client for a fresh MQTT password, if it can supply one.

        Never raises: every caller has fallback strategies, so a failed fetch
        should degrade rather than break a stream open.
        """
        cb = self._mqtt_credential_refresh_cb
        if cb is None:
            return
        # Floor between attempts.  If the freshly fetched password is refused too
        # - another login rotated again, or the endpoint hands back the same value
        # - every stream open would otherwise cost another credential request and
        # another refused connection.  Better to fail this open and let the next
        # one try than to hammer the vendor's endpoint.
        since = asyncio.get_running_loop().time() - self._mqtt_refused_at
        if self._mqtt_refused_at and since < _MQTT_CREDENTIAL_REFETCH_FLOOR:
            _LOGGER.debug(
                "skipping MQTT credential refetch: only %.1fs since the last "
                "refusal (floor %ss)",
                since,
                _MQTT_CREDENTIAL_REFETCH_FLOOR,
            )
            return
        try:
            await cb()
        except Exception as exc:
            _LOGGER.debug("MQTT credential refresh failed: %s", exc)

    @staticmethod
    def _is_auth_error(data: Any) -> bool:
        """True if a smarthome response means the token is stale (re-login)."""
        if not isinstance(data, dict):
            return False
        code = data.get("code")
        if code in _AUTH_REFRESH_CODES or code in _AUTH_LOGIN_CODES:
            return True
        return "login again" in str(data.get("desc", "")).lower()

    @staticmethod
    def _auth_error_needs_full_login(data: Any) -> bool:
        """True if the SESSION is void, not merely the access token.

        21026 and 630009 are an expired access token and the refresh token
        fixes it. 21025 and 21027 mean the session is finished and the refresh
        token with it (the app's LDSAutoRetryHttpRequest refreshes on the first
        pair and sends the user back to login on 21025); 21041 is upstream's
        addition, not the app's, and is kept because upstream voids the token on
        it. A `/users/refreshToken` round trip on those is spent for nothing -
        and if the endpoint hands back a token the server then refuses, the
        retry-once call sites never reach the full re-login that would recover.

        The desc-only "login again" match is deliberately NOT fatal: it carries
        no code, so it cannot claim which of the two this is.
        """
        if not isinstance(data, dict):
            return False
        return data.get("code") in _AUTH_LOGIN_CODES

    async def _async_refresh_auth_token(self, data: Any = None) -> bool:
        """Refresh the access token via the AidotClient callback (in place).

        ``data`` is the response body that triggered this, so the recovery can
        match the code: a void session asks for a full login instead of a
        refresh. Callers that pass nothing keep the refresh-first behaviour.
        """
        cb = self._token_refresh_cb
        if cb is None:
            return False
        # A fresh token invalidates the cached smarthome auth / MQTT URL and
        # any cached ICE/TURN config (credentials are bound to the access token).
        self._smarthome_auth = None
        self._mqtt_url = None
        self._cached_ice_config = None
        self._ice_config_expiry = 0.0
        self._cached_device_user_info = None
        self._device_user_info_expiry = 0.0
        # External consumers set their own callback and it may take no argument,
        # so ask for the full login only when the callback can hear the request.
        full_login = self._auth_error_needs_full_login(data)
        try:
            if full_login and _cb_takes_force_login(cb):
                return bool(await cb(force_login=True))
            return bool(await cb())
        except Exception as exc:
            _LOGGER.debug("token refresh failed for %s: %s", self.device_id, exc)
            return False

    def _leedarson_headers(self) -> dict:
        # Headers from OkHttp interceptor (b.java): token, appId, terminal auto-injected.
        # NOTE: "owner" is intentionally omitted - the recording/playback endpoints
        # return 560073 "Share head error" when owner is present; token alone identifies
        # the user on us-smarthome.arnoo.com.  Add owner only if a specific endpoint
        # requires it (none currently do).
        token = (
            self._user_info.get("accessToken")
            or self._user_info.get("access_token")
            or ""
        )
        return {
            "terminal": "app",
            "token": token,
            "appId": _LEEDARSON_APP_ID,
            "active-language": "en_US",
            "Content-Type": "application/json",
        }

    def _owner_id(self) -> str:
        """The Leedarson ``owner`` (userId) header value some IPC endpoints require.

        ``_leedarson_headers`` deliberately omits ``owner`` (it breaks
        recording/playback); the wake and liveStreamParam endpoints need it.
        """
        return (
            self._user_info.get("owner")
            or self._user_info.get("id")
            or self._user_info.get("userId")
            or str(self.user_id)
        )

    async def _async_post_ok(
        self,
        url: str,
        headers: "Callable[[], dict]",
        body: str,
        *,
        timeout: float = 10.0,
        label: str = "ipc post",
        refresh: bool = True,
    ) -> bool:
        """POST a JSON ``body`` string to a Leedarson IPC endpoint; True on success.

        Success = HTTP 200 with a ``code`` of 0/200/absent. Best-effort: any
        network/parse error returns False, never raises. Shared by the wake and
        liveStreamParam provisioning calls. An expired token is refreshed and
        the request sent once more, unless ``refresh`` is off; ``headers`` is
        called for each attempt so that it carries the new one.
        """
        try:
            status, data = await _cloud_request(
                self,
                "post",
                url,
                headers=headers,
                data=body,
                timeout=timeout,
                with_status=True,
                refresh_timeout=_OPEN_REFRESH_MAX_S if refresh else 0,
            )
            code = data.get("code") if isinstance(data, dict) else None
            ok = status == 200 and (code in (None, 0, 200, "0", "200"))
            _LOGGER.debug(
                "%s %s: status=%s code=%s ok=%s",
                label,
                self.device_id,
                status,
                code,
                ok,
            )
            return bool(ok)
        except Exception as exc:
            _LOGGER.debug("%s failed for %s: %s", label, self.device_id, exc)
            return False

    def _owner_headers(self) -> dict:
        """The smarthome headers plus ``owner``, which the wake and
        liveStreamParam endpoints require (n.java:71)."""
        return {**self._leedarson_headers(), "owner": self._owner_id()}

    async def _async_http_low_power(self, status: str, *, refresh: bool = True) -> bool:
        """POST the low-power endpoint with ``status`` ``"wakeup"`` or
        ``"sleep"``: the app's ``wakeUpOrSleep``, both directions.

        Mirrors DeviceWakeUpRepos.j() in the official app (n.java): POST
        ``{smarthome}/api/ipc/devices/{id}/lowPowerActiveState`` with body
        ``{"deviceId": id, "status": status}`` and owner+token headers.  The
        cloud forwards a wake to the camera's always-on low-power channel, so it
        reaches a deeply-sleeping camera that has dropped its MQTT session - unlike
        the MQTT ``lowPowerActiveStateReq``, which only lands if the camera is
        already connected.  Returns True if the request was accepted (HTTP 200).
        """
        url = (
            f"{self._smarthome_base}/api/ipc/devices/"
            f"{self.device_id}/lowPowerActiveState"
        )
        body = json.dumps({"deviceId": self.device_id, "status": status})
        return await self._async_post_ok(
            url,
            self._owner_headers,
            body,
            label=f"http {status}",
            refresh=refresh,
        )

    async def _async_platform_wake(self) -> None:
        """The wake of an open's signalling, over the platform API (v32).

        Fire-and-forget beside the MQTT wake: never raises, and nothing waits
        for it. An expired token is refreshed and the wake sent once more.
        """
        try:
            status, _ = await _cloud_request(
                self,
                "post",
                f"{self._aidot_v32_base}/devices/{self.device_id}/lowPowerActiveState",
                headers=self._aidot_headers,
                json_body={"deviceId": self.device_id, "status": "wakeup"},
                timeout=8,
                with_status=True,
                refresh_timeout=_OPEN_REFRESH_MAX_S,
            )
            _LOGGER.debug("lowPowerActiveState HTTP %d for %s", status, self.device_id)
        except Exception as exc:
            _LOGGER.debug(
                "lowPowerActiveState HTTP failed for %s: %s", self.device_id, exc
            )

    def _live_stream_param_request(self):
        """Build ``(url, headers, body)`` for the liveStreamParam provision call.

        Pure/deterministic - unit-tested in tests/test_live_stream_param.py.  The
        body MUST be a JSON array of device ids (object body -> HTTP 500) and the
        ``owner`` header is required (as on the wake endpoint).
        """
        url = f"{self._smarthome_base}/api/ipc/liveStream/liveStreamParam"
        return url, self._owner_headers(), json.dumps([self.device_id])

    async def _async_fetch_live_stream_param(self) -> bool:
        """Provision the camera's live-stream session via the cloud (app parity).

        **Not called** - [[_resolve_live_stream_param]] gates this and always says
        no; see there for why.  Kept, with its request shape locked down by
        tests/test_live_stream_param.py, so re-enabling it for a camera that
        demonstrably needs it is a one-line change rather than a rediscovery.

        The official app (``KVSPreConnectStrategy.fetchKvsParams``) POSTs the
        device id to ``/api/ipc/liveStream/liveStreamParam``; the cloud provisions
        the session (and brings the camera online) and returns AWS KVS
        credentials.  Only the provisioning side effect was ever wanted here - the
        library streams over the proprietary MQTT/SDES path, not AWS KVS - but
        that side effect is precisely the problem: the camera then sends its media
        toward KVS and our bridge receives no video RTP.  Best-effort: returns True
        on HTTP 200.
        """
        url, _, body = self._live_stream_param_request()
        return await self._async_post_ok(
            url, self._owner_headers, body, label="liveStreamParam"
        )

    async def async_wake_camera(self, retries: int = 2) -> bool:
        """Wake a battery camera on demand via the cloud HTTP low-power endpoint.

        Mirrors the official app's wake (DeviceWakeUpRepos.k()), which fires the
        HTTP wake so a sleeping camera (no live MQTT session) still gets the signal
        through the cloud, and retries on failure (n.java onError "retrying").  The
        MQTT ``lowPowerActiveStateReq`` is also published by the streaming /
        attribute paths; this adds the reliable cloud-side channel.  Non-battery
        cameras are always reachable, so this is a no-op for them.
        """
        return await self._async_low_power("wakeup", retries)

    async def _async_low_power(self, status: str, retries: int) -> bool:
        """The wake-or-sleep request with the app's retry: ``retries`` attempts
        a second apart, True on the first the cloud accepts. A refusal is
        said at WARNING once, with the status, so the caller's error has a
        reason behind it in the log. Only the first attempt renews an expired
        token, so that a wake cannot wait for two logins. A no-op (True) on
        mains cameras, which never sleep."""
        if not self.is_battery_camera:
            return True
        attempts = max(1, retries)
        for attempt in range(attempts):
            if await self._async_http_low_power(status, refresh=attempt == 0):
                return True
            if attempt < attempts - 1:
                await asyncio.sleep(1.0)
        _LOGGER.warning(
            "camera %s: the cloud refused the %s request %d time(s) (details at DEBUG)",
            self.device_id,
            status,
            attempts,
        )
        return False

    async def async_keep_awake(self, seconds: float) -> None:
        """Keep a battery camera awake for ``seconds`` after a wake, the way
        the app does between its wake and its live view: renew the camera's
        keep-alive (``setKeepAliveTime``, a 25 s window) every 10 s. Ends
        early once a stream of ours is active, whose own renewals take over,
        and never runs on a mains camera. Best-effort: a renewal that fails is
        retried at the next tick."""
        if not self.is_battery_camera or seconds <= 0:
            return
        loop = asyncio.get_running_loop()
        end = loop.time() + seconds
        while loop.time() < end and not getattr(self, "_streaming_active", False):
            await self._async_set_keep_alive()
            await asyncio.sleep(
                min(float(_KEEPALIVE_RENEW_S), max(0.0, end - loop.time()))
            )

    async def async_sleep_camera(self, retries: int = 2) -> bool:
        """Ask the cloud to put a battery camera to sleep - which, as measured,
        does not make it sleep any sooner.

        The same cloud endpoint as :meth:`async_wake_camera` with
        ``status: "sleep"``, the request the app sends when the user leaves a
        battery camera's live view. The cloud accepts it (HTTP 200), but on an
        A001513 the camera still sleeps when its keep-alive window runs out,
        exactly as if nothing had been sent. Measured 2026-11-20 on three
        A001513 cameras against the camera's own ``sleepStatus`` report: about
        28 s after the last ``setKeepAliveTime`` renewal whether this was sent
        or not. Nor did the variants: the web app's body (``{"status"}`` only),
        the same request on the v32 API host, the MQTT
        ``lowPowerActiveStateReq`` in either envelope (its
        ``lowPowerActiveStateResp`` comes from the cloud, not the camera), all
        of them at once, or ``setKeepAliveTime`` with 0.

        Kept for app parity and in case another model or firmware honours it.
        To spend less battery, wake a battery camera less often; nothing sent
        here shortens a wake. Returns True if the cloud accepted the request.
        A no-op (True) on non-battery cameras, which never sleep.
        """
        return await self._async_low_power("sleep", retries)

    async def _async_get_mqtt_url(self) -> Optional[str]:
        # Fetch and cache the WSS MQTT broker URL (and MQTT credentials) from
        # getServerUrlConfig.  The full response is stored in self._smarthome_auth
        # so mqttUser / mqttPassword are captured in the same call.
        if self._mqtt_url:
            # A getServerUrlConfig "ip" still owed after a fallback is asked
            # for in the background: never on this call's time.
            self._schedule_public_ip_retry()
            return self._mqtt_url

        # Test seam: point the whole client at a local broker without any cloud
        # call (paho derives ws-vs-wss and the port from the scheme, so a plain
        # "ws://127.0.0.1:PORT/mqtt" needs nothing else).  Unset in production.
        _env_mqtt = settings.read("AIDOT_MQTT_URL")
        if _env_mqtt:
            _LOGGER.debug("AIDOT_MQTT_URL override in effect: %s", _env_mqtt)
            self._mqtt_url = _env_mqtt
            return self._mqtt_url

        # AIDOT_MQTT_CONFIG2: the broker that endpoint named with the password.
        # getServerUrlConfig is still called, alongside, for its "ip" (the
        # srflx candidate), and is the URL whenever that endpoint named none.
        _cfg2_url, body = await asyncio.gather(
            self._async_mqtt_config2_url(),
            self._async_server_url_config(),
            return_exceptions=True,
        )
        # return_exceptions hands back a lookup's CancelledError as its result.
        # It is a BaseException, which the "except Exception" below would let
        # escape as a bare cancellation to callers that expect None. A real
        # cancellation of this task still propagates; a lookup cancelled on
        # its own is that lookup failing, not a transient blip.
        _cfg2_url = _cancelled_lookup_as_failure(_cfg2_url, "mqttConfig2")
        body = _cancelled_lookup_as_failure(body, "getServerUrlConfig")
        try:
            # Either failure is this function's failure: logged, and None to
            # the caller, which raises AidotMqttUnavailable in its own words.
            if isinstance(_cfg2_url, BaseException):
                raise _cfg2_url
            if isinstance(body, BaseException):
                raise body

            data = body.get("data") or {}
            _LOGGER.debug(
                "getServerUrlConfig: mqtt=%s ip=%s",
                data.get("mqttServerUrl"),
                data.get("ip"),
            )

            mqtt_host = _cfg2_url or data.get("mqttServerUrl") or ""
            if not mqtt_host:
                # Fall back to the regional MQTT broker URL known to work from
                # the AiDot web client: wss://{region}-mqtt.arnoo.com:8443/mqtt
                # Redacted: `data`/`body` carries mqttPassword; log only the
                # non-sensitive key names present, mirroring the hasPwd-style
                # redaction of the debug log below.
                _LOGGER.warning(
                    "getServerUrlConfig returned no mqttServerUrl; "
                    "using regional fallback. keys=%s",
                    sorted(data),
                )
                mqtt_host = mqtt_fallback_url(self._region)

            if not self._accept_mqtt_url(
                mqtt_host, "mqttConfig2" if _cfg2_url else "getServerUrlConfig"
            ):
                return None

            # Capture mqttUser + mqttPassword from this same response if present.
            # iOS SDK binary strings confirm these fields cluster with mqttServerUrl.
            if not self._smarthome_auth:
                self._smarthome_auth = {
                    "mqttUrl": self._mqtt_url,
                    "mqttUser": (
                        data.get("mqttUser") or data.get("userId") or str(self.user_id)
                    ),
                    "mqttPassword": (
                        data.get("mqttPassword") or data.get("mqqtPwd") or ""
                    ),
                    "raw": data,
                }
                _LOGGER.debug(
                    "getServerUrlConfig cached: url=%s user=%s hasPwd=%s",
                    self._mqtt_url,
                    self._smarthome_auth["mqttUser"],
                    bool(self._smarthome_auth["mqttPassword"]),
                )

            # Always forward the broker-observed public IP into _smarthome_auth.raw
            # so _open_sdes_stream can build srflx candidates for WAN cameras.
            # When Strategy 1 auth (mqttPassword in login_info) fires first it sets
            # raw={"source": ...} with no "ip" key; without this patch _public_ip
            # stays None, no srflx candidate is advertised, and cameras on WAN
            # (or a different subnet) can never reach our reservation sockets.
            _raw_ref = (self._smarthome_auth or {}).get("raw")
            if data.get("ip") and isinstance(_raw_ref, dict) and "ip" not in _raw_ref:
                _raw_ref["ip"] = data["ip"]

            self._reset_mqtt_url_failures()
            self._mqtt_ip_retry_last = None
            return self._mqtt_url

        except Exception as exc:
            transient = _is_transient_cloud_error(exc)
            # The mqttConfig2 broker stands on its own when only
            # getServerUrlConfig failed (when that lookup is what failed,
            # _cfg2_url is its exception, not a URL).
            accepted = None
            if isinstance(_cfg2_url, str) and _cfg2_url:
                accepted = self._accept_mqtt_url(_cfg2_url, "mqttConfig2")
                if accepted:
                    self._reset_mqtt_url_failures()
                    # The "ip" that lookup carries is still owed; later
                    # calls ask for it (see _schedule_public_ip_retry).
                    self._mqtt_ip_retry_last = time.monotonic()
                    # The call succeeds. A transient lookup failure is then
                    # worth a WARNING; anything unexpected stays an ERROR,
                    # fallback or not. Its own prefix: this is not a failure
                    # of the call.
                    (_LOGGER.warning if transient else _LOGGER.error)(
                        "getServerUrlConfig failed: %r; using the mqttConfig2 broker",
                        exc,
                    )
                    return accepted
                # Refused (a non-TLS broker): that, not the network, is why
                # this returns None - an ERROR on every call, as before.
                _LOGGER.error(
                    "_async_get_mqtt_url failed: %r (and the mqttConfig2 broker"
                    " was refused)",
                    exc,
                )
                return None
            # A DNS or connect blip on the box fails this one call, and its
            # caller retries on its own pacing; that is a WARNING. Only a run
            # of transient failures - _MQTT_URL_RUN_MIN_FAILURES or more, over
            # at least _MQTT_URL_TRANSIENT_GRACE_S - or any failure not known
            # to be transient is an ERROR. Measured 2026-11-26: four cameras
            # opened inside 8 s while the box briefly could not resolve the
            # cloud host, and four ERROR lines paged the soak watcher. Same
            # prefix at either level, so one grep finds every occurrence.
            if not transient:
                # Not part of a run of transient failures, and never quiet.
                _LOGGER.error("_async_get_mqtt_url failed: %r", exc)
                return None
            self._note_transient_mqtt_url_failure(exc)
            return None

    def _reset_mqtt_url_failures(self) -> None:
        """The broker URL resolved: the run of failures, if any, is over."""
        self._mqtt_url_fail_since = self._mqtt_url_fail_last = None
        self._mqtt_url_fail_count = 0

    def _note_transient_mqtt_url_failure(self, exc: BaseException) -> None:
        """Count a transient failure of the broker-URL lookup into its run,
        and log it: a WARNING, or an ERROR once the run is an outage."""
        now = time.monotonic()
        since, last = self._mqtt_url_fail_since, self._mqtt_url_fail_last
        count = self._mqtt_url_fail_count
        if since is None or last is None or now - last > _mqtt_url_run_gap_s():
            since, count = now, 0
            self._mqtt_url_fail_since = since
        count += 1
        self._mqtt_url_fail_last, self._mqtt_url_fail_count = now, count
        outage = (
            count >= _MQTT_URL_RUN_MIN_FAILURES
            and now - since >= _MQTT_URL_TRANSIENT_GRACE_S
        )
        (_LOGGER.error if outage else _LOGGER.warning)(
            "_async_get_mqtt_url failed: %r (transient, failure %d,"
            " failing for %.0f s)",
            exc,
            count,
            now - since,
        )

    async def _async_server_url_config(self) -> Any:
        """The decoded getServerUrlConfig reply: broker URL, MQTT credentials
        and the broker-observed public "ip"."""

        def _hdrs():
            return {
                k: v
                for k, v in self._leedarson_headers().items()
                if k != "Content-Type"
            }

        return await _cloud_request(
            self,
            "get",
            f"{self._smarthome_base}/commonController/getServerUrlConfig",
            headers=_hdrs,
            params={"version": "1.0.1", "clientId": f"app-{self.user_id}"},
            timeout=10,
        )

    def _schedule_public_ip_retry(self) -> None:
        """Start a background lookup of the "ip" a failed getServerUrlConfig
        left owed, if one is due.

        When that lookup failed and the mqttConfig2 broker stood in, the URL
        was cached and every later _async_get_mqtt_url returned it at once, so
        the broker-observed public IP was never asked for again until a token
        refresh, and SDES offers carried no srflx candidate for a camera on
        another subnet or across the WAN. A cached-URL call now starts one
        lookup, at most every _MQTT_IP_RETRY_S, until a reply names the ip.
        The ip is owed the same way when the credentials are rebuilt while
        the URL stays cached (see _async_get_smarthome_auth).

        Never awaited by the caller: an open does not wait on a lookup that is
        only for a later offer. One at a time, and cancelled by
        _cancel_public_ip_retry when the client closes.
        """
        last = getattr(self, "_mqtt_ip_retry_last", None)
        if last is None or getattr(self, "_is_close", False):
            return
        task = getattr(self, "_mqtt_ip_retry_task", None)
        if task is not None and not task.done():
            return
        raw = (self._smarthome_auth or {}).get("raw")
        if not isinstance(raw, dict):
            # Nowhere to put it yet; the credentials are fetched later.
            return
        if raw.get("ip"):
            self._mqtt_ip_retry_last = None
            return
        now = time.monotonic()
        if now - last < _MQTT_IP_RETRY_S:
            return
        # Spaced from the start of each try, as a failure leaves it owed.
        self._mqtt_ip_retry_last = now
        self._mqtt_ip_retry_task = _spawn_bg(self._async_retry_public_ip())

    def _cancel_public_ip_retry(self) -> None:
        """Cancel the background "ip" lookup, if one is in flight."""
        task = getattr(self, "_mqtt_ip_retry_task", None)
        self._mqtt_ip_retry_task = None
        if task is not None and not task.done():
            task.cancel()

    async def _async_retry_public_ip(self) -> None:
        """One getServerUrlConfig lookup for its "ip", copied into
        _smarthome_auth["raw"] as the success path does. Run in the background
        by _schedule_public_ip_retry; a failure is a DEBUG line, and the ip
        stays owed for the next try."""
        try:
            body = await self._async_server_url_config()
            ip = ((body or {}).get("data") or {}).get("ip")
        except Exception as exc:
            _LOGGER.debug("getServerUrlConfig (for its ip) failed: %r", exc)
            return
        if not ip:
            _LOGGER.debug("getServerUrlConfig (for its ip) named no ip")
            return
        # Read again: a token refresh inside the lookup replaces the auth.
        raw = (self._smarthome_auth or {}).get("raw")
        if isinstance(raw, dict):
            if not raw.get("ip"):
                raw["ip"] = ip
            self._mqtt_ip_retry_last = None
        _LOGGER.debug("getServerUrlConfig (for its ip): ip=%s", ip)

    def _accept_mqtt_url(self, url: str, source: str) -> Optional[str]:
        """Cache and return ``url`` as the broker URL, or None if it is refused.

        The connection carries the account's MQTT password: a non-TLS broker
        URL is refused unless the operator opted in. Nothing is cached then, so
        every caller sees None (and the open path raises
        AidotPlaintextMqttRefused from the scheme recorded here). A bare host
        gets the one rule ``mqtt_config2.broker_url`` applies.
        """
        _plain = plaintext_mqtt_scheme(url)
        if _plain and not settings.read("AIDOT_ALLOW_PLAINTEXT_MQTT"):
            # Every poll refetches (nothing is cached), so say it loudly
            # once per change and quietly after that.
            _level = (
                logging.DEBUG
                if self._mqtt_url_refused_scheme == _plain
                else logging.ERROR
            )
            self._mqtt_url_refused_scheme = _plain
            _LOGGER.log(
                _level,
                "%s named a non-TLS MQTT broker (%s://); refusing to send the "
                "MQTT password over it. Set AIDOT_ALLOW_PLAINTEXT_MQTT=1 to allow it.",
                source,
                _plain,
            )
            return None
        self._mqtt_url_refused_scheme = None
        self._mqtt_url = _mqtt_broker_url(url)
        return self._mqtt_url

    def _mqtt_credential_record(self) -> dict:
        """The record of the fetch that issued the account's current MQTT
        password (``LOGIN_INFO_MQTT_CREDENTIALS_KEY``), or {} when the password
        is gone or came from elsewhere."""
        rec = self._user_info.get(LOGIN_INFO_MQTT_CREDENTIALS_KEY)
        pwd = self._shared_mqtt_password()
        if isinstance(rec, dict) and pwd and rec.get("password") == pwd:
            return rec
        return {}

    def _mqtt_client_id(self) -> Optional[str]:
        """The clientId issued with the current password, else the account's
        registered ``mqttClientId``, else None."""
        return (
            self._mqtt_credential_record().get("clientId")
            or self._user_info.get("mqttClientId")
            or None
        )

    async def _async_mqtt_config2_url(self) -> Optional[str]:
        """The broker URL mqttConfig2 issued with the current password, or None.

        None unless AIDOT_MQTT_CONFIG2 is on and the account's password came
        from that endpoint (the host is recorded only alongside it). Fetches
        the credential first when there is none, since the host arrives with it.
        """
        if not settings.read("AIDOT_MQTT_CONFIG2"):
            return None
        if self._shared_mqtt_password() is None:
            await self._async_refresh_mqtt_credential()
        rec = self._mqtt_credential_record()
        host = rec.get("host")
        if rec.get("source") != "mqttConfig2" or not isinstance(host, str) or not host:
            return None
        return _mqtt_broker_url(host)

    async def _mqtt_credentials(self) -> tuple:
        """``(mqttUser, mqttPassword, client id)`` for the account's broker.

        The user falls back to the account id and the password to empty when
        the smarthome auth carries neither; the client id is
        ``_mqtt_client_id()``, else ``app-<user>``. Four MQTT sessions
        (control commands, device actions, attribute reads and the shared
        persistent connection) built this the same way.
        """
        smarthome_auth = await self._async_get_smarthome_auth()
        mqtt_user = (smarthome_auth or {}).get("mqttUser") or str(self.user_id)
        mqtt_pwd = (smarthome_auth or {}).get("mqttPassword") or ""
        client_id = self._mqtt_client_id() or f"app-{mqtt_user}"
        return mqtt_user, mqtt_pwd, client_id

    async def _persistent_request(
        self,
        publish_items: list,
        sub_topics: list,
        timeout: float,
        *,
        until: "Optional[Callable[[str, str], bool]]" = None,
    ) -> tuple:
        """Publish ``publish_items`` and collect what arrives on ``sub_topics``
        for ``timeout`` seconds, on the account's one persistent connection.
        ``until(topic, payload)`` ends the collection early at the first
        message it accepts (``_PersistentMqtt.request``).

        ``(messages, status)``, as ``_PersistentMqtt.request``. With no
        connection to be had, ``([], {"error": _NO_PERSISTENT_MQTT})``: there
        is no per-op fallback, because a second connect with the account's
        clientId evicts the persistent one.
        """
        try:
            pm = await self._get_persistent_mqtt()
        except Exception:
            _LOGGER.debug(
                "camera %s: persistent MQTT unavailable",
                self.device_id,
                exc_info=True,
            )
            pm = None
        if pm is None:
            return [], {"error": _NO_PERSISTENT_MQTT}
        return await pm.request(
            publish_items=publish_items,
            subscribe_topics=sub_topics,
            timeout=timeout,
            until=until,
        )

    async def _async_get_smarthome_auth(self) -> Optional[dict]:
        """The account's MQTT credentials (``_async_fetch_smarthome_auth``),
        with the broker-observed public "ip" owed again when they were rebuilt.

        getServerUrlConfig's "ip" reaches ``_smarthome_auth["raw"]`` only on a
        lookup of the broker URL, and the URL is cached. A record rebuilt
        while it stays cached - the shared MQTT password changed, a broker
        refusal dropped the record - has no "ip", and nothing asked for it
        again until a token refresh, so SDES offers carried no srflx
        candidate. Such a record now leaves the ip owed, and the next
        cached-URL call starts the background lookup that
        ``_schedule_public_ip_retry`` runs for the mqttConfig2 fallback: its
        spacing, one at a time, cancelled by close().
        """
        prev, url = self._smarthome_auth, self._mqtt_url
        auth = await self._async_fetch_smarthome_auth()
        if auth is not None and auth is not prev and url and self._mqtt_url == url:
            self._owe_public_ip(auth)
        return auth

    def _owe_public_ip(self, auth: dict) -> None:
        """Mark getServerUrlConfig's "ip" owed for ``auth``, a record built
        while the broker URL was cached, if it has none. Due at once unless a
        lookup is already owed, whose spacing then stands. Not with
        ``AIDOT_MQTT_URL``, whose URL never came from that lookup."""
        raw = auth.get("raw")
        if not isinstance(raw, dict) or raw.get("ip"):
            return
        if settings.read("AIDOT_MQTT_URL"):
            return
        if getattr(self, "_mqtt_ip_retry_last", None) is None:
            self._mqtt_ip_retry_last = time.monotonic() - _MQTT_IP_RETRY_S

    async def _async_fetch_smarthome_auth(self) -> Optional[dict]:
        """Fetch MQTT credentials (mqttUser + mqttPassword) for the Arnoo broker.

        Strategy order - stops at first success:
          0. Already cached, and still agreeing with the account-shared login_info
          1. mqttPassword in AiDot login_info, fetching it first if absent
          2. GET /user/getUser  <- documented SDK step (reqUserAuthInfoWithCallback)
             Returns LDSAuthInfo {userId, mqttUser, mqttPassword, ...}
          3. getServerUrlConfig response side-effect (if MQTT URL not yet fetched)
          4. accessToken as MQTT password (Arnoo broker fallback)
        """
        # Strategy 0.  This cache is per device client but the credential is per
        # account, so the shared login_info wins any disagreement: when a broker
        # refusal cleared or replaced the account's password, a sibling camera's
        # cache still holds the dead one, and trusting it would refuse again on
        # every camera in turn.  Treating the cache as cold whenever it disagrees
        # makes login_info the single source of truth.
        _cached_pwd = (self._smarthome_auth or {}).get("mqttPassword")
        if _cached_pwd and _cached_pwd == self._shared_mqtt_password():
            return self._smarthome_auth
        # An empty login_info is not automatically "nothing to disagree with": it
        # is exactly the post-invalidation state, since a refusal pops the shared
        # password but can only null the cache on the ONE client whose connection
        # was refused.  So a cache that CAME from login_info is stale here, while
        # one from /user/getUser or the accessToken fallback is per client and has
        # no shared counterpart to compare against.  Strategy 1 stamps its source
        # precisely so the two can be told apart.
        _cached_src = ((self._smarthome_auth or {}).get("raw") or {}).get(
            "source"
        ) or ""
        _from_shared = _cached_src.startswith("login_info.")
        if _cached_pwd and self._shared_mqtt_password() is None and not _from_shared:
            return self._smarthome_auth
        if _cached_pwd:
            self._smarthome_auth = None

        import aiohttp

        # Smarthome userId - 'id' in AiDot login_info is the Leedarson userId
        _mqtt_id = (
            self._user_info.get("id")
            or self._user_info.get("userId")
            or str(self.user_id)
        )

        # --- Strategy 1: mqttPassword in AiDot login_info, fetched if absent ---
        # The password is never persisted (it rotates on every account login), so
        # login_info has none after a restart from a stored token, and a broker
        # refusal clears it deliberately.  Fetch before reading, or the strategies
        # below shadow the absence: strategy 4 always "succeeds" with the access
        # token, which the broker then refuses, and the retry loops forever.
        if self._shared_mqtt_password() is None:
            await self._async_refresh_mqtt_credential()
        for key in LOGIN_INFO_MQTT_PASSWORD_KEYS:
            val = self._user_info.get(key)
            if val:
                self._smarthome_auth = {
                    "mqttUser": _mqtt_id,
                    "mqttPassword": val,
                    "userId": _mqtt_id,
                    "raw": {"source": f"login_info.{key}"},
                }
                return self._smarthome_auth

        # --- Strategy 2: GET /user/getUser  (reqUserAuthInfoWithCallback in SDK) ---
        # CocoaPods README documents the 3-step auth flow:
        #   1. loginWithUserName -> accessToken
        #   2. setHeader (set token on SDK)
        #   3. reqUserAuthInfoWithCallback -> LDSAuthInfo {mqttUser, mqttPassword}
        token = (
            self._user_info.get("accessToken")
            or self._user_info.get("access_token")
            or ""
        )
        if token:
            headers = self._leedarson_headers()
            try:
                async with aiohttp.ClientSession() as _s2:
                    async with _s2.post(
                        f"{self._smarthome_base}/user/getUser",
                        headers=headers,
                        json={"desc": _mqtt_id},
                        timeout=aiohttp.ClientTimeout(total=10),
                    ) as resp:
                        body = await resp.json(content_type=None)

                code = body.get("code")
                data = body.get("data") or {}
                _LOGGER.debug(
                    "_async_get_smarthome_auth /user/getUser -> code=%s  data_keys=%s",
                    code,
                    list(data.keys()) if isinstance(data, dict) else data,
                )
                if isinstance(data, dict):
                    auth = data.get("authInfo") or data
                    mqtt_user = (
                        auth.get("mqttUser")
                        or auth.get("userId")
                        or auth.get("associatedAccount")
                        or _mqtt_id
                    )
                    mqtt_pwd = (
                        auth.get("mqttPassword")
                        or auth.get("mqqtPwd")
                        or auth.get("mqttPwd")
                        or ""
                    )
                    if mqtt_pwd:
                        self._smarthome_auth = {
                            "mqttUser": mqtt_user,
                            "mqttPassword": mqtt_pwd,
                            "userId": auth.get("userId") or mqtt_user,
                            "raw": auth,
                        }
                        _LOGGER.debug(
                            "_async_get_smarthome_auth OK via /user/getUser: mqttUser=%s",
                            mqtt_user,
                        )
                        return self._smarthome_auth
            except Exception as exc:
                _LOGGER.debug("_async_get_smarthome_auth /user/getUser exc: %s", exc)

        # --- Strategy 3: getServerUrlConfig ---
        if not self._mqtt_url:
            await self._async_get_mqtt_url()
        if self._smarthome_auth and self._smarthome_auth.get("mqttPassword"):
            _LOGGER.warning(
                "_async_get_smarthome_auth: mqttPassword from getServerUrlConfig"
            )
            return self._smarthome_auth

        # --- Strategy 4: accessToken as MQTT password (common Arnoo pattern) ---
        # The Arnoo broker accepts (userId, accessToken) as credentials when the
        # /user/getUser call fails.  Always available after AiDot login.
        access_token = (
            self._user_info.get("accessToken")
            or self._user_info.get("access_token")
            or ""
        )
        if access_token:
            _LOGGER.warning(
                "_async_get_smarthome_auth: /user/getUser gave no mqttPassword; "
                "falling back to userId+accessToken for MQTT."
            )
            self._smarthome_auth = {
                "mqttUser": _mqtt_id,
                "mqttPassword": access_token,
                "userId": _mqtt_id,
                "raw": {"source": "accessToken_fallback"},
            }
            return self._smarthome_auth

        _LOGGER.error(
            "_async_get_smarthome_auth: all strategies failed. login_info_keys=%s",
            list(self._user_info.keys()),
        )
        return None

    # -- Camera public methods ----------------------------------------------- #

    @property
    def _aidot_v21_base(self) -> str:
        return f"{aidot_api_base(self._region)}/v21"

    @property
    def _aidot_v32_base(self) -> str:
        return f"{aidot_api_base(self._region)}/v32/api/ipc"

    def _aidot_headers(self) -> dict:
        # Auth headers for the AiDot platform API (prod-{region}-api.arnoo.com).
        # Matches AidotClient.async_session_get(): CONF_APP_ID="Appid", APP_ID,
        # CONF_TOKEN="Token", CONF_TERMINAL="Terminal" (see login_const.py/const.py).
        token = (
            self._user_info.get("accessToken")
            or self._user_info.get("access_token")
            or ""
        )
        return {
            "Appid": _AIDOT_APP_ID,
            "Token": token,
            "Terminal": "app",
            "Content-Type": "application/json",
        }

    _DEVICE_USER_INFO_TTL = 300.0  # seconds; no server ttl, so a fixed cap

    def _store_device_user_info(self, item: "Optional[dict]") -> "Optional[dict]":
        """Cache the extracted per-device user info and return it (pass-through).

        Used at every success return of [[async_get_device_user_info]] so caching
        happens at one site.  A falsy/None item is NOT cached (fail-safe to a
        re-fetch next open).  TTL-bounded by `_DEVICE_USER_INFO_TTL` since there
        is no server-provided ttl."""
        if item:
            self._cached_device_user_info = item
            self._device_user_info_expiry = time.time() + self._DEVICE_USER_INFO_TTL
        return item

    async def async_get_device_user_info(
        self,
        all_device_ids: Optional[List[str]] = None,
    ) -> Optional[dict]:
        """Fetch per-device user info from the AiDot v21 API.

        POST /v21/devices/batchGetDeviceUserInfo
        Returns the raw data dict for this device, or None on failure.
        This is the same call the AiDot widget/app makes; the response includes
        the TUTK p2pId and any per-device streaming credentials.

        Args:
            all_device_ids: All device IDs to include in the batch request.
                The app sends all device IDs in a single call (~260 bytes for
                7 devices). Sending only one ID may cause the server to return
                an empty result. Pass the full list from the account's device
                listing if available.
        """
        if (
            self._cached_device_user_info is not None
            and time.time() < self._device_user_info_expiry
        ):
            _LOGGER.debug(
                "device_user_info: cache hit (%.0fs left)",
                self._device_user_info_expiry - time.time(),
            )
            return self._cached_device_user_info
        import aiohttp

        ids = all_device_ids or [self.device_id]
        try:
            status, body = await _cloud_request(
                self,
                "post",
                f"{self._aidot_v21_base}/devices/batchGetDeviceUserInfo",
                json_body={"deviceIds": ids},
                headers=self._aidot_headers,
                timeout=10,
                with_status=True,
                refresh_timeout=_OPEN_REFRESH_MAX_S,
            )
            self._device_user_info_unreachable_logged = False

            # Server may return a bare JSON array OR {"data": [...]} / {"data": {}}
            if isinstance(body, list):
                data = body
                _LOGGER.debug(
                    "batchGetDeviceUserInfo bare-list response for %s: %d items",
                    self.device_id,
                    len(data),
                )
            elif isinstance(body, dict):
                data = body.get("data") or {}
                # Keys, never values: this response can carry the per-device
                # streaming credentials (tutkAccount / tutkPassword), and the
                # warning below is logged at default level, so a whole-body
                # dump lands in every user's home-assistant.log.  The
                # matched-device log further down already prints keys only;
                # these two did not.
                if data:
                    _LOGGER.debug(
                        "batchGetDeviceUserInfo response for %s (status=%d):"
                        " keys=%s, %d item(s)",
                        self.device_id,
                        status,
                        sorted(body.keys()),
                        len(data),
                    )
                else:
                    _LOGGER.warning(
                        "batchGetDeviceUserInfo no data for %s (status=%d): keys=%s",
                        self.device_id,
                        status,
                        sorted(body.keys()),
                    )
            else:
                data = {}
                _LOGGER.warning(
                    "batchGetDeviceUserInfo reply for %s is not JSON (status=%s)",
                    self.device_id,
                    status,
                )

            # Find the entry for this device
            if isinstance(data, dict):
                item = data.get(self.device_id) or next(iter(data.values()), None)
                return self._store_device_user_info(item)
            if isinstance(data, list):
                for item in data:
                    # Server may use "deviceId", "devId", or "id" as the device
                    # identifier field.  Try all variants so that the correct
                    # camera's entry is returned even when the field name differs
                    # from the most-common "deviceId".  Without this, the code
                    # falls back to data[0] (the first camera in the batch),
                    # producing the wrong numeric userId and broken MQTT topics.
                    if isinstance(item, dict) and (
                        item.get("deviceId") == self.device_id
                        or item.get("devId") == self.device_id
                        or item.get("id") == self.device_id
                    ):
                        _LOGGER.debug(
                            "batchGetDeviceUserInfo matched device %s: keys=%s",
                            self.device_id,
                            sorted(item.keys()),
                        )
                        return self._store_device_user_info(item)
                # No exact match found - log which device IDs were present so
                # the caller can diagnose why the lookup failed.  Falling back
                # to data[0] will return the wrong camera's userId, which
                # produces incorrect MQTT subscription topics and prevents
                # getIceConfigResp (TURN credentials) from being received.
                _found_ids = [
                    item.get("deviceId") or item.get("devId") or item.get("id")
                    for item in data[:10]
                    if isinstance(item, dict)
                ]
                _LOGGER.warning(
                    "batchGetDeviceUserInfo: no item matched device_id=%r"
                    " - falling back to data[0].  Device IDs in response: %s"
                    "  (wrong userId will cause broken MQTT topics and missing"
                    " TURN credentials)",
                    self.device_id,
                    _found_ids,
                )
                return self._store_device_user_info(data[0] if data else None)
        except (aiohttp.ClientError, TimeoutError, OSError) as exc:
            # The cloud could not be reached - routine while the network comes
            # up after a restart (three of these at ERROR on every start). The
            # next use fetches again, so say it once and then at DEBUG until a
            # fetch gets through.
            if not getattr(self, "_device_user_info_unreachable_logged", False):
                self._device_user_info_unreachable_logged = True
                _LOGGER.warning(
                    "device user info for %s: cloud unreachable (%r) - retried on "
                    "the next use",
                    self.device_id,
                    exc,
                )
            else:
                _LOGGER.debug(
                    "device user info for %s: cloud still unreachable (%r)",
                    self.device_id,
                    exc,
                )
        except Exception as exc:
            _LOGGER.error("device user info for %s failed: %r", self.device_id, exc)
        return None

    async def _mqtt_device_cmd(
        self,
        pub_topic: str,
        payload_str: str,
        *,
        timeout: float = 8.0,
        ack_keyword: str = "setDevAttr",
        seq: "Optional[str]" = None,
        expect_ack: bool = True,
        resend: "Optional[Callable[[], bool]]" = None,
    ) -> bool:
        """Connect MQTT, optionally wake battery camera, publish command, wait for ack.

        ``resend`` allows a battery camera's command that got no answer to be
        sent once more after another wake (``_resend_after_wake``). It is asked
        right before that whether the command is still wanted. Only for a
        command that may arrive twice.

        ``expect_ack=False`` reports whether the command was PUBLISHED, not
        whether the camera answered. That is the honest result for an action
        whose success removes the camera from the network -- a reboot acks by
        going away, so waiting for one turns a working command into a False.

        All setDevAttrReq callers in the APK (b6.java, LiveCameraView, etc.)
        are in live-view screens where the camera is already awake and MQTT-
        connected.  For battery cameras we send lowPowerActiveStateReq first so
        the camera wakes and processes our command.
        """
        import json as _json

        user_id = self.user_id
        device_id = self.device_id
        sub_topics = [
            f"iot/v1/c/{user_id}/#",
            f"iot/v1/cb/{user_id}/#",
            f"iot/v1/cb/{device_id}/#",
            f"iot/v1/c/{device_id}/#",
        ]

        # Wake battery cameras before sending the control command.
        # Battery cameras (batteryMode=2) sleep between sessions and disconnect
        # from MQTT.  Without the wake call they miss our setDevAttrReq.
        # Payload from DeviceWakeUpRepos.java - no srcAddr/seq/tst.
        #
        # The wake goes out as its OWN publish, and the command only follows
        # after a gap.  Both used to leave in a single batch, back to back,
        # which a deeply asleep camera cannot act on in time: it is still
        # waking when the command arrives behind the wake, so the command is
        # dropped while the broker's own response still scans as an ack.
        # Measured 2026-09-08 on an A001513 - `lightBehavior` writes failed for
        # hours, and a wake plus a 5 s gap landed one first try.  `Dimming` and
        # `LingerDuration` hid this for months because the cloud shadows them
        # and they land on a sleeping camera anyway.
        _wake_items = self._wake_items()
        # Still carried with the command too: it is what reaches a camera
        # that has kept its MQTT session, and it costs one small publish.
        publish_items: list = [*_wake_items, (pub_topic, payload_str)]

        if await self._wake_and_settle(_wake_items):
            # The answer to this command ends the wait: _own_answer takes the
            # first one, so nothing that comes later changes the result.
            messages, _st = await self._persistent_request(
                publish_items,
                sub_topics,
                timeout,
                until=_until_answered(seq, ack_keyword) if expect_ack else None,
            )
        else:
            messages, _st = [], {"error": _NO_PERSISTENT_MQTT}
        if _st.get("error"):
            # No per-op fallback: it connected with the same clientId, which
            # evicts the persistent connection. The command is reported as not
            # sent rather than falsely as sent on an empty result.
            _LOGGER.debug(
                "_mqtt_device_cmd: MQTT unavailable for %s (%s)",
                device_id,
                _st.get("error"),
            )

        # A fire-and-forget caller only needs to know the publish left the host.
        # `_st` separates that from "no ack came back", which the ack scan below
        # cannot: it returns False for a failed publish and for a camera that
        # rebooted before answering.
        if not expect_ack:
            _published = not _st.get("error")
            _LOGGER.info(
                "_mqtt_device_cmd: published without waiting for an ack "
                "(topic=%s published=%s)",
                pub_topic,
                _published,
            )
            return _published

        if (
            resend is not None
            and _wake_items
            and _mqtt_publish_delivered(_st)
            and _own_answer(messages, seq, ack_keyword) is False
        ):
            messages = messages + await self._resend_after_wake(
                _wake_items,
                publish_items,
                sub_topics,
                timeout,
                seq=seq,
                ack_keyword=ack_keyword,
                resend=resend,
            )

        # Two passes, because being sure is worth more than being quick. A
        # response carrying OUR seq is proof; anything else on these topics is
        # only evidence that SOMETHING was acked - and several things are in
        # flight here (the battery wake goes out alongside the write, and Home
        # Assistant writes attributes in bursts).
        mine = _own_answer(messages, seq, ack_keyword)
        if mine is True:
            _LOGGER.debug("device cmd ack 200 for seq=%s", seq)
            return True
        if mine is not False:
            # The camera answered OUR command with a non-200: it refused.
            # The firmware answers 200 only when the setter returned 0 and
            # its error otherwise (A001513 V3.01.03).
            _LOGGER.warning(
                "camera %s refused a command: code %s (topic=%s)",
                device_id,
                mine,
                pub_topic,
            )
            return False

        for topic, raw in messages:
            if ack_keyword and ack_keyword not in topic:
                continue
            try:
                msg = _json.loads(raw)
            except Exception:
                continue
            if _ack_matches_seq(msg, seq) is not False:
                continue  # already considered above
            code = (msg.get("ack") or {}).get("code") or msg.get("code")
            if code == 200:
                _LOGGER.debug("device cmd ack 200 (unattributed): topic=%s", topic)
                return True
            # Some firmware ACKs with code in payload.payload
            inner = msg.get("payload") or {}
            if isinstance(inner, dict) and inner.get("code") == 200:
                _LOGGER.debug(
                    "device cmd ack 200 (inner, unattributed): topic=%s", topic
                )
                return True

        # Fire-and-forget fallback: the official app uses a delivery callback,
        # not a device response, so a published command with no 200-ack is
        # normal. But only treat it as success if the broker connection actually
        # succeeded - a refused/failed connection returns an empty message list
        # too, and reporting that as "sent" makes HA show a state change that
        # never reached the camera.
        if messages is not None and _mqtt_publish_delivered(_st):
            _LOGGER.debug(
                "device cmd: sent (no explicit 200-ack on %s, %d msgs total) "
                "- treating as sent-ok (official app is fire-and-forget)",
                device_id,
                len(messages),
            )
            return True

        return False

    def _wake_items(self) -> list:
        """The MQTT wake of a battery camera, to publish; none for the others."""
        if not self.is_battery_camera:
            return []
        payload = json.dumps(
            {
                "method": "lowPowerActiveStateReq",
                "service": "IPC",
                "devId": self.device_id,
                "userId": str(self.user_id),
                "payload": {"devId": self.device_id, "status": "wakeup"},
            }
        )
        return [(f"iot/v1/s/{self.user_id}/IPCAM/lowPowerActiveStateReq", payload)]

    async def _wake_and_settle(self, wake_items: list) -> bool:
        """Wake a camera that may be asleep and give it time to come up
        (``_wake_plan``). False only when there is no broker connection."""
        plan = _wake_plan(
            is_battery=bool(wake_items),
            now=time.monotonic(),
            last_wake=getattr(self, "_last_wake_mono", None),
        )
        if not plan.wake:
            return True
        connected = await self._publish_wake(wake_items)
        if connected:
            await asyncio.sleep(plan.settle)
        return connected

    async def _wake_to_answer(self, *, again: bool = False) -> None:
        """Have a battery camera awake for the read a change starts with. A
        query alone wakes nothing, and unanswered it stops the change.
        ``again`` wakes it although it was woken a moment ago."""
        if again:
            self._last_wake_mono = None
        await self._wake_and_settle(self._wake_items())

    async def _publish_wake(self, wake_items: list) -> bool:
        """Publish the MQTT wake on its own. False only when there is no
        broker connection to publish anything on."""
        connected = True
        try:
            _, st = await self._persistent_request(wake_items, [], 2.0)
            connected = st.get("error") != _NO_PERSISTENT_MQTT
            if _mqtt_publish_delivered(st):
                # Only a wake the broker took counts as the camera woken;
                # a connect timeout or a failed publish must not stop the
                # next command from waking it again.
                self._last_wake_mono = time.monotonic()
        except Exception:
            # A failed wake must not stop the command: on a camera that is
            # already up the command works without it.
            _LOGGER.debug(
                "camera %s: wake publish failed", self.device_id, exc_info=True
            )
        return connected

    async def _resend_after_wake(
        self,
        wake_items: list,
        publish_items: list,
        sub_topics: list,
        timeout: float,
        *,
        seq: "Optional[str]",
        ack_keyword: str,
        resend: "Callable[[], bool]",
    ) -> list:
        """Wake a battery camera again and send its unanswered command once
        more; the messages that brought.

        No answer means the command did not arrive: the A001513 (V3.01.03)
        answers every setDevAttrReq with the request's seq, and stores the
        value before it does. What makes it miss one it was woken for is a
        view that ends in between. The wake grants 30 s under the same "busy"
        mark as a live stream, the end of the stream clears that mark, and with
        no mark left the camera sleeps in 0.1 s (0x4899c0), 2 to 7 s after the
        close with the delays around it. A command leaves about 7 s after its
        wake.

        The same payload goes out again, so an answer to either counts. Both
        wakes are sent, MQTT and HTTP: a camera that has gone to sleep has
        left the broker.
        """
        if not resend():
            return []
        _LOGGER.info(
            "camera %s did not answer a command: waking it and sending it once more",
            self.device_id,
        )
        _spawn_bg(self.async_wake_camera(retries=1))
        if not await self._publish_wake(wake_items):
            return []
        await asyncio.sleep(WAKE_SETTLE_S)
        if not resend():
            return []
        messages, _ = await self._persistent_request(
            publish_items,
            sub_topics,
            timeout,
            until=_until_answered(seq, ack_keyword),
        )
        if _own_answer(messages, seq, ack_keyword) is False:
            _LOGGER.info(
                "camera %s did not answer the second time either; the command "
                "may not have reached it",
                self.device_id,
            )
        return messages

    async def async_set_device_attribute(
        self,
        attr: str,
        value,
        *,
        timeout: float = 8.0,
    ) -> bool:
        """Set one camera attribute via MQTT setDevAttrReq.

        Exact format from b6.java (NewLivePresenter.j0()):
          Topic:   iot/v1/c/{deviceId}/device/setDevAttrReq
          Payload: {"id": deviceId, "method": "setDevAttrReq",
                    "service": "device", "seq": "<generated>",
                    "payload": {"attr": {key: value}}}
        The H5 DeviceControl MQTT builder (assets/build.zip, main chunk) sends
        ``{devId, parentId: directId || parentId, userId, password, attr}`` on
        ``iot/v1/c/{directId || id}/device/setDevAttrReq``; we follow it.

        LDSBaseMqttServiceImpl auto-injects seq in the official app;
        we add it ourselves.  onlyPubAck=false means camera sends
        setDevAttrResp matched by seq.  _mqtt_device_cmd sends a
        lowPowerActiveStateReq wake signal before this command.

        A battery camera that does not answer is woken again and the write sent
        once more, unless the same attribute has been written anew meanwhile
        or it is the light (``_NEVER_RESENT``).
        That call can take twice as long. Still no answer is reported as
        before: True, as sent.

        Local-first: if a LAN control client is attached (see
        :meth:`attach_lan_client`) and reachable, the attribute is set over the
        LAN and the cloud round-trip is skipped; any LAN failure falls through to
        the MQTT path below.
        """
        import json as _json
        import time as _time

        lan = self._lan_client
        if lan is not None:
            _lan_ok = False
            try:
                _lan_ok = bool(await lan.async_set_attributes({attr: value}))
            except Exception as _exc:
                _LOGGER.debug(
                    "LAN set %s failed (%s); falling back to cloud", attr, _exc
                )
            if _lan_ok:
                # Outside the try: the write has landed, so a failure to
                # record it must not send it a second time over the cloud.
                self._attr_write_seq[attr] = "lan"  # the newest write, see _newest
                self._note_attribute_written(attr, value)
                return True

        device_id = self.device_id
        user_id = self.user_id
        # camera's local password (from device API dict 'password' field)
        cam_pwd = getattr(getattr(self, "info", None), "device_password", "") or ""
        seq = _ap_seq()
        # Web app JS (app-beautified.js:26551) includes userId + password in payload;
        # b6.java does not - camera accepts both, but web format is more complete.
        # directId/parentId are top-level fields of the cloud device record.
        # Only a non-empty directId moves the topic; without one it stays on
        # the device id, the shape every model is proven on.
        raw = getattr(self, "_raw_device", None)
        raw = raw if isinstance(raw, dict) else {}
        direct_id = str(raw.get("directId") or "")
        parent_id = direct_id or str(raw.get("parentId") or "")
        inner: dict = {"devId": device_id, "attr": {attr: value}}
        if parent_id:
            inner["parentId"] = parent_id
        if user_id:
            inner["userId"] = str(user_id)
        if cam_pwd:
            inner["password"] = cam_pwd
        # `tst` matches the app, which stamps every setDevAttrReq and
        # devActionReq it builds. The camera accepts the message without it --
        # this path is proven and reads back within one poll -- so this is
        # parity rather than a fix; it costs nothing and removes one more way
        # our traffic differs from the vendor's.
        payload = _json.dumps(
            {
                "id": device_id,
                "method": "setDevAttrReq",
                "service": "device",
                "seq": seq,
                "tst": int(_time.time() * 1000),
                "payload": inner,
            }
        )
        pub_topic = f"iot/v1/c/{direct_id or device_id}/device/setDevAttrReq"
        _LOGGER.info("setDevAttrReq: %s=%s -> %s  seq=%s", attr, value, device_id, seq)
        self._attr_write_seq[attr] = seq
        lamp_off = attr == "LightOnOff" and not value

        def _newest() -> bool:
            return self._attr_write_seq.get(attr) == seq

        ok = await self._mqtt_device_cmd(
            pub_topic,
            payload,
            timeout=timeout,
            ack_keyword="setDevAttr",
            seq=seq,
            resend=None if attr in _NEVER_RESENT and not lamp_off else _newest,
        )
        if ok and _newest():
            self._note_attribute_written(attr, value)
        return ok

    def _note_attribute_written(self, attr: str, value: Any) -> None:
        """Reflect a written attribute in local status right away (optimistic).

        HA control entities then show the new value at once instead of
        waiting for the next 5-min cloud-properties poll, which re-validates
        this on its next run; a consumer of ``async_watch_attributes`` has the
        camera's own confirmation at once. Uses the same parser as the poll, so only known
        attributes update (others are no-ops). Never raises.
        """
        try:
            self.status.update_from_camera_attributes({attr: value})
        except Exception:
            _LOGGER.debug(
                "camera %s: swallowed exception in %s",
                self.device_id,
                "_note_attribute_written",
                exc_info=True,
            )

    def _dev_action_request(self, action: str, params) -> "tuple[str, str]":
        """``(seq, payload)`` of one ``devActionReq``: the app's envelope.

        ``parentId`` follows the chain every device command uses: the record's
        ``directId``, then ``parentId``, then the device itself. ``params`` goes
        on the wire as given.
        """
        device_id = self.device_id
        _dev = self._camera_properties() or {}
        parent_id = (
            getattr(getattr(self, "info", None), "direct_id", None)
            or _dev.get("directId")
            or _dev.get("parentId")
            or device_id
        )
        seq = _ap_seq()
        payload = json.dumps(
            {
                "method": "devActionReq",
                "service": "device",
                "seq": seq,
                "tst": int(time.time() * 1000),
                "payload": {
                    "devId": device_id,
                    "parentId": parent_id,
                    "action": action,
                    "in": params,
                },
            }
        )
        return seq, payload

    def _action_answer(self, topic: str, raw: Any, action: str) -> tuple:
        """``(out, seq)`` of this camera's answer to ``action``.

        ``(None, "...")`` for an answer that carries nothing, ``(None, None)``
        for any other message. The device is part of the match: the persistent
        connection is subscribed to the whole account, and matching on the
        action alone lets one camera read another's answer (observed live as
        four cameras reporting the same SD figures).
        """
        if "devAction" not in topic:
            return None, None
        try:
            msg = json.loads(raw)
        except Exception:
            return None, None
        body = msg.get("payload") if isinstance(msg, dict) else None
        if not isinstance(body, dict) or body.get("action") != action:
            return None, None
        its_id = body.get("devId") or msg.get("id")
        if its_id and its_id != self.device_id:
            return None, None
        return body.get("out"), str(msg.get("seq") or "")

    async def async_query_device_action(
        self,
        action: str,
        params=None,
        *,
        timeout: float = 8.0,
        first_answer: bool = False,
    ):
        """Send a read-only devActionReq and return the camera's ``out`` payload.

        :meth:`async_trigger_device_action` answers "did it go", which is all a
        control needs. But the camera *answers* its ``get`` actions with real
        data -- wifi details, SD capacity, which sound algorithms are armed --
        and none of that was reachable while the only helper returned a bool.

        Returns the decoded ``out`` exactly as the camera sent it (list or
        dict), or ``None`` when nothing came back. ``None`` means UNKNOWN, not
        "off": several of these actions answer with ``out: null`` on models that
        do not implement them, and a caller that reads that as a disabled
        feature will report a camera as having something switched off when it
        simply cannot say.

        A payload that names our question ends the wait. ``first_answer`` takes
        any payload for this action as such, also one that does not name it.

        Deliberately built on the module-level session helper rather than on
        :meth:`_mqtt_device_cmd`: that method reduces a reply to a bool and is
        the proven control path, so it is left alone.
        """

        user_id = self.user_id
        device_id = self.device_id
        seq, payload = self._dev_action_request(
            action, params if params is not None else []
        )
        publish_items = [
            (f"iot/v1/s/{user_id}/device/devActionReq", payload),
        ]
        sub_topics = [f"iot/v1/c/{user_id}/#", f"iot/v1/cb/{user_id}/#"]

        # The PERSISTENT connection only, exactly as `_mqtt_device_cmd`. A fresh
        # session here connects with the same `mqttClientId` the long-lived
        # connection is already using, and a broker evicts the older session
        # on a duplicate client id: inside Home Assistant the query and the
        # integration's own connection knock each other off and the reply
        # never arrives.
        def _answered(topic, raw) -> bool:
            out, its_seq = self._action_answer(topic, raw, action)
            return bool((out is not None and its_seq == seq) or (first_answer and out))

        messages, _st = await self._persistent_request(
            publish_items, sub_topics, timeout, until=_answered
        )
        if _st.get("error"):
            _LOGGER.debug(
                "async_query_device_action: MQTT failed for %s (%s)",
                device_id,
                _st.get("error"),
            )
        # Several devAction messages can be in flight on a shared connection,
        # and some carry no `out` at all (a bare acknowledgement). Taking the
        # first match therefore loses data: a camera reporting six sound
        # detectors surfaced only the two from whichever reply arrived first.
        # So prefer a reply that actually carries a payload, and only fall back
        # to an empty one when nothing better arrived.
        # Two passes' worth of preference, resolved in one:
        #   best  - right device, right action, our seq, and a payload
        #   good  - right device, right action, a payload
        # `seq` is a PREFERENCE, never a filter. Requiring it looked tidy and
        # was wrong: a camera that does not echo our seq has every one of its
        # replies discarded, and the call then reports "no reply" for a camera
        # that answered. Observed live as `no reply from <device> (4 messages
        # seen)` -- four candidates rejected on the seq alone.
        best = good = None
        _empty_seen = False
        for topic, raw in messages:
            out, its_seq = self._action_answer(topic, raw, action)
            if out is None:
                _empty_seen = _empty_seen or its_seq is not None
                continue
            if its_seq == seq:
                best = out
                break
            if good is None:
                good = out
        if best is not None:
            return best
        if good is not None:
            _LOGGER.debug(
                "devActionReq %s: accepted a reply for %s without a seq match",
                action,
                device_id,
            )
            return good
        if _empty_seen:
            _LOGGER.debug(
                "devActionReq %s: only empty replies from %s", action, device_id
            )
            return None
        # Never return None silently: a caller cannot tell "unsupported" from
        # "the reply never came back", and a silent None is what made this
        # failure invisible for an entire debugging session.
        _LOGGER.info(
            "devActionReq %s: no reply from %s (%d messages seen)",
            action,
            device_id,
            len(messages),
        )
        return None

    async def async_trigger_device_action(
        self,
        action: str,
        params,
        *,
        timeout: float = 4.0,
        expect_ack: bool = True,
    ) -> bool:
        """Send a devActionReq (e.g. siren/alarm trigger).

        Correct format from decompiled APK (b6.java h0()):
          Topic:   iot/v1/s/{userId}/device/devActionReq
          Payload: {"method": "devActionReq", "service": "device",
                    "payload": {"devId": deviceId, "action": action, "in": params}}
        """

        user_id = self.user_id
        device_id = self.device_id

        # The app's own builder (main chunk, DeviceControl) sends five things we
        # did not: `seq`, `tst`, and a `parentId` alongside `devId`. The camera
        # answers nothing at all to a devActionReq without them -- a RebootFunc
        # sent in the short form drew zero replies and did not reboot, while the
        # same action with these fields is what the settings page uses.
        #
        # `password` is deliberately NOT sent: the H5 passes it to its wrapper,
        # but the wrapper does not put it on the wire, and a read-only
        # `WifiBaseInfo` acks without it.
        seq, payload = self._dev_action_request(action, params)
        pub_topic = f"iot/v1/s/{user_id}/device/devActionReq"
        _LOGGER.info("devActionReq: %s %s -> %s", action, params, device_id)
        return await self._mqtt_device_cmd(
            pub_topic,
            payload,
            timeout=timeout,
            ack_keyword="devAction",
            seq=seq,
            expect_ack=expect_ack,
        )

    async def async_confirm_device_action(
        self, action: str, params, *, timeout: float = 8.0
    ) -> "Optional[bool]":
        """Send a devActionReq and say what the camera itself answered: True
        when it did it, False when it refused, None when it did not answer.

        For a command that must not be taken as done because it was sent, as
        :meth:`async_trigger_device_action` does. Only this camera's answer to
        this action counts: by our seq, or by its id and the action for a
        camera that does not send the seq back.
        """
        seq, payload = self._dev_action_request(action, params)
        _LOGGER.info("devActionReq: %s %s -> %s", action, params, self.device_id)

        def _answer(topic: str, raw: Any) -> "Optional[bool]":
            mine = _own_answer([(topic, raw)], seq, "devAction")
            if mine is True:
                return True
            if mine is False:
                if self._action_answer(topic, raw, action)[1] is None:
                    return None
                msg = json.loads(raw)
                ack = msg.get("ack")
                code = ack.get("code") if isinstance(ack, dict) else None
                mine = msg.get("code") if code is None else code
            # No code at all is an answer too, and 0 is what the firmware's
            # own handler returns for a success.
            if mine is None or mine in (0, 200):
                return True
            _LOGGER.warning(
                "camera %s refused %s: code %s", self.device_id, action, mine
            )
            return False

        found: "list[bool]" = []

        def _heard(topic: str, raw: str) -> bool:
            said = _answer(topic, raw)
            if said is not None:
                found.append(said)
            return said is not None

        user_id, device_id = self.user_id, self.device_id
        messages, status = await self._persistent_request(
            [
                *self._wake_items(),
                (f"iot/v1/s/{user_id}/device/devActionReq", payload),
            ],
            [
                f"iot/v1/c/{user_id}/#",
                f"iot/v1/cb/{user_id}/#",
                f"iot/v1/cb/{device_id}/#",
                f"iot/v1/c/{device_id}/#",
            ],
            timeout,
            until=_heard,
        )
        if status.get("error"):
            _LOGGER.debug(
                "%s: MQTT failed for %s (%s)", action, device_id, status["error"]
            )
        for topic, raw in messages:
            if found:
                break
            _heard(topic, raw)
        return found[0] if found else None

    # Convenience wrappers - confirmed attribute names/types from APK source

    def _camera_properties(self) -> "Optional[dict]":
        """This camera's `properties` dict from the cloud device list.

        The same source the reference integration reads to populate every
        entity, and the one path proven to reflect writes on every model - a
        control set through it reads back within one poll on an A000088, an
        A001064 and an A001513. Used as the fallback when a camera does not
        answer the presence announce.
        """
        # The device client holds its own raw device dict; it does NOT have the
        # account-wide async_get_all_device, which is on AidotClient. Reading
        # the local copy also avoids a cloud round-trip on a path that has
        # already spent its timeout waiting for a push.
        raw = getattr(self, "_raw_device", None)
        if isinstance(raw, dict):
            return raw.get("properties") or None
        return None

    async def async_get_camera_attributes(
        self,
        *,
        timeout: float = 8.0,
    ) -> Optional[dict]:
        """Read camera attributes via the camera's own push (setDevAttrNotif).

        **Returns attributes on every model.** A battery camera answers the
        presence announce and its push is returned as-is - that is what the
        wake-then-read sequence below exists for, so a sleeping camera reports
        battery, SD-card and occupancy. Mains cameras answer with nothing at
        all (measured on an A000088 and an A001064), so rather than report
        failure for a reason that has nothing to do with the caller, this falls
        back to the device's own ``properties`` dict - the same source that
        populates every entity in the reference integration, and the one path
        proven to reflect writes on all three model families.

        Note the two sources differ in shape: a push carries only what changed
        (often a single key), while the fallback carries the device's full
        property set (99 keys on an A000088, 87 on an A001064). Treat the
        result as "what this camera reports", not as a fixed schema.

        This did not work at all until 2026-08-15. It appended ``-cmd`` to the
        registered ``mqttClientId``, and the broker binds the credential to
        that exact string: the connect was refused outright with CONNACK rc=4,
        "Bad user name or password", so there was no session, no subscription
        and nothing to receive. Three separate readings blamed the camera
        before anyone asked the transport, because the helper in use returns
        messages and drops the status behind a suppressed warning.

        The suffix was presumably there to avoid evicting whoever legitimately
        holds that id, since a duplicate connect displaces it. The answer to
        that is the shared persistent connection, the only one used - same
        identity, no second connect.

        **Caveat worth knowing:** there is one authorized client id per
        account, so a second process (a script beside a running Home Assistant)
        builds its own persistent connection and the two displace each other.

        Mirrors the official app flow (l.java + IpcServiceImpl.java):
          1. Subscribe iot/v1/c/{userId}/# and iot/v1/cb/{deviceId}/#
          2. Publish iot/v1/cb/{userId}/user/connect  (triggers camera to push state)
          3. For battery cameras: publish lowPowerActiveStateReq to wake from deep sleep
          4. Wait for camera-pushed setDevAttrNotif

        Returns the ``attr`` dict on success, else None.
        """
        import json as _json
        import time as _time

        # Wake battery cameras via the cloud HTTP low-power endpoint first, so a
        # deeply-sleeping camera (no live MQTT session) actually pushes its
        # setDevAttrNotif (battery / SD-card / occupancy) - otherwise those sensors
        # stay "unknown".  The MQTT lowPowerActiveStateReq below is the second
        # channel.  No-op for non-battery / already-awake cameras.
        if self.is_battery_camera:
            try:
                await self.async_wake_camera()
            except Exception:
                _LOGGER.debug(
                    "camera %s: swallowed exception in %s",
                    self.device_id,
                    "async_get_camera_attributes",
                    exc_info=True,
                )

        # The broker binds the credential to the EXACT registered mqttClientId
        # (a suffixed connect is refused with CONNACK rc=4, measured
        # 2026-08-14), and a duplicate connect evicts whoever holds it - so the
        # read rides the shared persistent connection below, never its own.
        user_id = self.user_id
        device_id = self.device_id

        sub_topics = [
            f"iot/v1/c/{user_id}/#",
            f"iot/v1/cb/{user_id}/#",
            f"iot/v1/cb/{device_id}/#",
            f"iot/v1/c/{device_id}/#",
        ]

        # Announce user presence - triggers online cameras to push setDevAttrNotif.
        # Exact format from l.java P():
        #   topic:   iot/v1/cb/{userId}/user/connect
        #   payload: {service:"user", method:"connect", srcAddr:"0.{userId}",
        #             payload:{timestamp:"yyyy-MM-dd HH:mm:ss.SSS"}}
        _ts = (
            _time.strftime("%Y-%m-%d %H:%M:%S.")
            + f"{int(_time.time() * 1000) % 1000:03d}"
        )
        _connect_topic = f"iot/v1/cb/{user_id}/user/connect"
        _connect_payload = _json.dumps(
            {
                "service": "user",
                "method": "connect",
                "srcAddr": f"0.{user_id}",
                "payload": {"timestamp": _ts},
            }
        )

        publish_items = [(_connect_topic, _connect_payload)]

        # For battery cameras (lowPowerActiveState): send wake signal so the camera
        # exits deep sleep and responds.  Payload from DeviceWakeUpRepos.java -
        # keys are method/devId/userId/service/payload; no srcAddr/seq/tst.
        if self.is_battery_camera:
            _wake_topic = f"iot/v1/s/{user_id}/IPCAM/lowPowerActiveStateReq"
            _wake_payload = _json.dumps(
                {
                    "method": "lowPowerActiveStateReq",
                    "service": "IPC",
                    "devId": device_id,
                    "userId": str(user_id),
                    "payload": {"devId": device_id, "status": "wakeup"},
                }
            )
            publish_items.append((_wake_topic, _wake_payload))

        messages, _st = await self._persistent_request(
            publish_items, sub_topics, timeout
        )
        if _st.get("error"):
            # Said as a transport failure, so "the broker would not have us"
            # and "the camera stayed quiet" do not both read as an empty push.
            _LOGGER.warning(
                "async_get_camera_attributes: no MQTT session for %s (%s) - "
                "this is a transport failure, not the camera staying quiet.",
                device_id,
                _st["error"],
            )

        for topic, raw in messages:
            if "setDevAttrNotif" not in topic:
                continue
            try:
                msg = _json.loads(raw)
            except Exception:
                continue
            inner = msg.get("payload") or msg
            attr = inner.get("attr") if isinstance(inner, dict) else None
            if attr and isinstance(attr, dict):
                _LOGGER.debug("async_get_camera_attributes %s: %s", device_id, attr)
                return attr

        # No push. Mains cameras never answer the announce - measured on an
        # A000088, while an A001513 answers - so returning None would make this
        # useless on half the fleet for a reason that has nothing to do with
        # the caller. The cloud device list carries the same attributes and is
        # what populates every entity in the reference integration, so fall
        # back to it rather than reporting failure.
        try:
            _props = self._camera_properties()
        except Exception:
            _props = None
            _LOGGER.debug(
                "camera %s: property fallback failed", device_id, exc_info=True
            )
        if _props:
            _LOGGER.debug(
                "async_get_camera_attributes: %s pushed nothing; returning %d "
                "attributes from the device list instead.",
                device_id,
                len(_props),
            )
            return _props
        _LOGGER.info(
            "async_get_camera_attributes: %s pushed no setDevAttrNotif and the "
            "device list carried no properties either.",
            device_id,
        )
        return None

    async def async_get_recent_recordings(self, total: int = 10) -> "List[dict]":
        """The camera's most recent cloud event recordings.

        A second listing API, and the one the vendor app actually uses on its
        event page. Captured 2026-04-05:

            POST /api/ipc/playback/getRecentEventRecordingList
                 {"deviceIds": [...], "total": 3}

        **Both listings work; the zeros were the account** (measured
        2026-08-11). Every fleet run had reported zero events from every camera
        through this call AND through `async_get_cloud_recordings`, which read
        as two broken listings. On the OWNER account, on the same fleet, ninety
        minutes after a run that reported zero: this call returns the full count
        it asks for on six of seven cameras, and the range query returns a full
        first page against server totals of 121-1517 over thirty days. The
        seventh camera has no events by any method.

        The fleet runs use a shared-home member. The same runs report no cloud
        thumbnail either, and the owner/member thumbnail split was measured
        separately on 2026-08-09 - so an account seeing neither is behaving as
        the member, not meeting a defect. Read a zero from this method as a
        question about the account before reading it as a fault.

        Two shape differences from every other call in this class, and both
        would break the usual handling:

        * the response is a BARE JSON ARRAY, not the ``{"code": ..., "data":
          ...}`` envelope, so there is no code to check and no ``data`` to
          unwrap;
        * there is no pagination - ``total`` is "how many do you want", not a
          page size.

        Each item carries ``eventUuid``, ``eventTime`` (epoch ms), ``deviceId``,
        ``deviceName``, ``eventCodeList``, ``eventDescList`` and ``picUrl``.
        Filtered to THIS camera, because the app asks for a whole house at once
        and the reply is not per-device.
        """
        body = {"deviceIds": [self.device_id], "total": max(1, int(total))}

        try:
            # The auth check reads a dict; a list is already a success here.
            data = await _cloud_request(
                self,
                "post",
                f"{self._aidot_v32_base}/playback/getRecentEventRecordingList",
                json_body=body,
                headers=self._aidot_headers,
                timeout=30,
                read_only=True,
            )
            if isinstance(data, dict):
                # An envelope means an error, since success is a bare array.
                _LOGGER.warning(
                    "getRecentEventRecordingList code=%s msg=%s for %s",
                    data.get("code"),
                    data.get("desc") or data.get("msg"),
                    self.device_id,
                )
                return []
            if not isinstance(data, list):
                return []
            mine = [
                e
                for e in data
                if isinstance(e, dict) and e.get("deviceId") in (None, self.device_id)
            ]
            _LOGGER.info(
                "getRecentEventRecordingList for %s: %d of %d event(s)",
                self.device_id,
                len(mine),
                len(data),
            )
            return mine
        except Exception as exc:
            _LOGGER.warning(
                "getRecentEventRecordingList failed for %s: %r", self.device_id, exc
            )
            return []

    async def async_get_cloud_recordings(
        self,
        start_ts: int,
        end_ts: int,
        *,
        page: int = 1,
        page_size: int = 10,
        device_ids: Optional[List[str]] = None,
        event_codes: Optional[List[str]] = None,
    ) -> List[dict]:
        """List cloud-recorded event clips for this camera, newest first.

        start_ts / end_ts: Unix timestamps in milliseconds.
        page: 1-indexed page number (the server uses 1-based pagination).
        The server caps a page at 10 items whatever ``page_size`` says -
        measured 2026-08-11 across seven cameras, and the vendor's own client
        hard-overwrites the field to 10 (5 for a multi-device request), so it
        is the server's rule rather than a quirk of one account. A caller that
        asks for 30 gets 10 and no indication that it was truncated, which is
        how the Home Assistant browser came to show 10 events out of 1517.
        Page; do not raise ``page_size``. ``data.total`` in the reply is the
        true count for the window, and is correct even on a one-item page.
        device_ids: cameras of the same account to list instead of this one, as
        one list, newest first, each item with its ``deviceId``. Measured
        2026-12-28 on six cameras: complete, and ten items a page here too.
        event_codes: only events that carry one of these kinds: "1" motion, "4"
        person, "14" pet, "15" vehicle, "18" package, "26" animal. The server
        looks through all of an event's kinds, not only its ``eventCode``.
        Returns list of dicts from the server (each has eventUuid, eventDesc, picUrl, etc.).

        Uses /api/ipc/playback/eventRecordingList (confirmed from EventListRepos.java).
        Body format from EventListRequestParamsBean: deviceIds (list), recordSta, recordEnd,
        eventCodes (list), areaIds (list), pageNum, pageSize.
        """
        _body = _event_recording_list_body(
            device_ids or [self.device_id], start_ts, end_ts, page, page_size
        )
        if event_codes:
            _body["eventCodes"] = event_codes
        _LOGGER.debug("eventRecordingList request for %s: %s", self.device_id, _body)

        try:
            body = await _event_recording_list_raw(self, _body, timeout=30)

            _LOGGER.debug(
                "eventRecordingList raw response for %s: %s", self.device_id, body
            )
            # The streak counts CONNECTIVITY failures, and a response - whatever
            # it says - proves connectivity. A server-level code has its own
            # warning below and should not feed an escalation about reaching the
            # cloud at all.
            self._cloud_recordings_fail_streak = 0
            if body.get("code") != 200:
                _LOGGER.warning(
                    "eventRecordingList code=%s msg=%s for %s",
                    body.get("code"),
                    body.get("desc") or body.get("msg"),
                    self.device_id,
                )
                return []

            data = body.get("data") or {}
            items = data.get("list") or []
            # One line per motion poll - _motion_poll_loop calls this every
            # 30 s per camera, so on a 7-camera account it is 14 lines a minute
            # forever.  That cadence is deliberate (the app gets motion by FCM
            # push, which a server-side integration cannot receive); only the
            # severity was wrong.
            _LOGGER.debug(
                "eventRecordingList for %s: total=%s returned=%d",
                self.device_id,
                data.get("total"),
                len(items),
            )
            self._cloud_recordings_fail_streak = 0
            return items

        except Exception as exc:
            streak = getattr(self, "_cloud_recordings_fail_streak", 0) + 1
            self._cloud_recordings_fail_streak = streak
            # A failed poll is not a lost event: the next one re-reads the same
            # lookback window and dedupes by event id, so nothing is missed
            # until a RUN of failures has outlasted that window. Escalate at
            # exactly that point rather than on the first blip - this log has
            # twice been read as a fault (2026-09-17, 2026-09-21) when the
            # vendor cloud was merely slow, and a severity that cannot tell
            # "slow" from "broken" is what buys that.
            interval = float(getattr(self, "_motion_interval", 30.0) or 30.0)
            lookback = float(getattr(self, "_motion_lookback_s", 600) or 600)
            if _is_transient_cloud_error(exc) and streak * interval < lookback:
                # Same prefix as the escalated line on purpose: one grep finds
                # every occurrence whichever level it landed at.
                _LOGGER.debug(
                    "async_get_cloud_recordings failed for %s: %r"
                    " (transient, failure %d; the next poll re-reads the same"
                    " window)",
                    self.device_id,
                    exc,
                    streak,
                )
            else:
                _LOGGER.error(
                    "async_get_cloud_recordings failed for %s: %r (failure %d)",
                    self.device_id,
                    exc,
                    streak,
                )
            return []

    async def async_count_cloud_recordings(
        self, start_ts: int, end_ts: int
    ) -> Optional[int]:
        """How many cloud events a window holds, in one request.

        The listing endpoint reports the window's true ``total`` alongside
        whatever page it serves, and that total is correct even on a one-item
        page - measured 2026-08-11 across seven cameras. So a count costs one
        request, where counting by paging costs one per ten events: a day
        holding 1517 events is 152 requests, and a seven-day view that counts
        by paging fires hundreds every time it is opened.

        Returns None when the call fails. A caller must not read that as zero -
        "the server did not answer" and "the window is empty" lead to opposite
        conclusions in a UI, and collapsing them is a defect this project has
        had to fix before.
        """
        _body = _event_recording_list_body([self.device_id], start_ts, end_ts, 1, 1)

        try:
            body = await _event_recording_list_raw(self, _body, timeout=30)
            if not isinstance(body, dict) or body.get("code") != 200:
                _LOGGER.debug(
                    "eventRecordingList count for %s: %s", self.device_id, body
                )
                return None
            total = (body.get("data") or {}).get("total")
            return int(total) if isinstance(total, int) else None
        except Exception as exc:
            _LOGGER.debug(
                "eventRecordingList count failed for %s: %r", self.device_id, exc
            )
            return None

    async def async_get_cloud_plan(self) -> Optional[dict]:
        """The camera's cloud recording subscription, or None.

        Answers the question an empty event list cannot: whether there are no
        events, or no longer a plan under which events would be kept. Measured
        2026-08-11 on seven cameras - an active plan reads

            {"packageName": "AI Protection ", "packageType": 1,
             "subscribeStatus": 1, "startTime": <ms>, "endTime": <ms>,
             "expiredDays": 15, "videoLength": 60}

        Times are epoch milliseconds. ``videoLength`` is the clip length in
        seconds.

        Returns None on any failure rather than an empty dict: the caller's
        question is "is there a plan", and {} answers it wrong.

        Source: the vendor app's own JS bundle -
        GET /api/ipc/recordPlanController/getPackageInfoByDevId?deviceId=
        """
        try:
            body = await _cloud_request(
                self,
                "get",
                f"{self._aidot_v32_base}/recordPlanController/getPackageInfoByDevId",
                params={"deviceId": self.device_id},
                headers=self._aidot_headers,
                timeout=15,
                read_only=True,
            )
            if not isinstance(body, dict) or body.get("code") != 200:
                _LOGGER.debug("getPackageInfoByDevId for %s: %s", self.device_id, body)
                return None
            data = body.get("data")
            return data if isinstance(data, dict) and data else None
        except Exception as exc:
            _LOGGER.debug(
                "getPackageInfoByDevId failed for %s: %r", self.device_id, exc
            )
            return None

    async def async_get_event_video_media(
        self, event_uuid: str
    ) -> Optional[tuple[str, str]]:
        """Return (url, mime_type) for a specific cloud recording.

        Prefers MP4 (type=1) over M3U8 (type=2) because HA's media player and
        most browsers handle direct MP4 more reliably than HLS with signed CDN
        segments.  Falls back to whatever is available.

        **That preference has never once been exercised.** Measured 2026-08-11
        on the owner account, three cameras across three model families
        (A001064, A001513, A000088): every reply carried exactly ONE entry, and
        it was type 2. So playback here is HLS in practice, and anything built
        on it should be designed for HLS rather than for the MP4 this docstring
        would lead a reader to expect. The branch is kept because it costs
        nothing and the field exists in the app's own decoder.

        From CloudPlaybackFragment.java / EventListRepos.java:
          POST /api/ipc/playback/getEventVideoUrl
          body: {deviceId, eventList: [{eventUuid}]}
          response: data.eventUrlList[0].videoUrlList[]
          each item: {url, type}  (type 1=MP4, type 2=M3U8)
        """
        _MIME = {1: "video/mp4", 2: "application/x-mpegURL"}

        try:
            body = await _cloud_request(
                self,
                "post",
                f"{self._aidot_v32_base}/playback/getEventVideoUrl",
                json_body={
                    "deviceId": self.device_id,
                    "eventList": [{"eventUuid": event_uuid}],
                },
                headers=self._aidot_headers,
                timeout=15,
                read_only=True,
            )

            if body.get("code") != 200:
                _LOGGER.warning(
                    "getEventVideoUrl code=%s for %s uuid=%s: %s",
                    body.get("code"),
                    self.device_id,
                    event_uuid,
                    body,
                )
                return None

            # Counted only once the reply is known to be a success: an error
            # reply's "data" need not be an object, and reading it as one
            # here hid the warning above behind an AttributeError.
            event_url_list = (body.get("data") or {}).get("eventUrlList") or []
            _LOGGER.debug(
                "getEventVideoUrl code=200 for %s uuid=%s: %d url(s)",
                self.device_id,
                event_uuid,
                len(event_url_list),
            )
            if not event_url_list:
                return None
            video_url_list = (event_url_list[0] or {}).get("videoUrlList") or []
            if not video_url_list:
                return None

            # Prefer MP4 (type=1), fall back to first available entry
            mp4 = next((v for v in video_url_list if v.get("type") == 1), None)
            entry = mp4 or video_url_list[0]
            url = entry.get("url")
            if not url:
                return None
            mime = _MIME.get(entry.get("type"), "video/mp4")
            _LOGGER.debug(
                "getEventVideoUrl resolved for %s: type=%s mime=%s url=%.100s",
                self.device_id,
                entry.get("type"),
                mime,
                url,
            )
            return url, mime

        except Exception as exc:
            _LOGGER.error(
                "async_get_event_video_media failed for %s uuid=%s: %s",
                self.device_id,
                event_uuid,
                exc,
            )
            return None

    async def async_get_event_video_url(self, event_uuid: str) -> Optional[str]:
        """Return the video URL for a cloud recording (URL only, no MIME type).

        Prefer async_get_event_video_media() when you also need the MIME type.
        """
        result = await self.async_get_event_video_media(event_uuid)
        return result[0] if result else None

    async def async_get_latest_thumbnail(self) -> Optional[str]:
        """Return the URL of the most recent event/motion thumbnail for this camera.

        Uses /api/ipc/playback/eventRecordingList (pageNum=1, pageSize=1) and extracts
        the picUrl CDN field from the first result.  This endpoint works without an
        "owner" header (unlike the videoController paths which return 560073 with owner).

        Returns the CDN URL string, or None if no events exist.
        """
        end_ts = int(time.time() * 1000)
        start_ts = end_ts - 30 * 86_400_000  # look back 30 days

        try:
            _body = _event_recording_list_body([self.device_id], start_ts, end_ts, 1, 1)
            body = await _event_recording_list_raw(self, _body, timeout=15)

            _LOGGER.debug(
                "thumbnail eventRecordingList for %s: %s", self.device_id, body
            )
            if body.get("code") != 200:
                _LOGGER.debug(
                    "async_get_latest_thumbnail: code=%s for %s (no cloud plan or no events)",
                    body.get("code"),
                    self.device_id,
                )
                return None

            items = (body.get("data") or {}).get("list") or []
            if not items:
                _LOGGER.debug("No event photos available for %s", self.device_id)
                return None

            url = items[0].get("picUrl")
            _LOGGER.debug("Latest thumbnail for %s: %.100s", self.device_id, url)
            return url or None

        except Exception as exc:
            _LOGGER.error(
                "async_get_latest_thumbnail failed for %s: %r", self.device_id, exc
            )
            return None

    async def async_snapshot(
        self,
        output_path: str,
        timeout: float = 30.0,
        status_callback: Optional[Callable[[str], None]] = None,
    ) -> bool:
        """Capture a JPEG still from the camera's live WebRTC stream.

        When the camera already has a live session running (the serve loop
        behind a live view, ``async_start_streaming``, or a session the caller
        opened), the still is taken from that session: its latest keyframe,
        decoded. Opening a second session would freeze the live view on an
        SDES camera, which moves its media to the newer session, and take one
        of a DTLS camera's few viewer slots. Only when there is no live
        session, or it has no keyframe to give within a few seconds, does the
        snapshot open its own:

        DTLS cameras (A000088): waits for the first keyframe via on_frame callback.
        SDES cameras (A001064/A001513): streams ~5s to a temp TS file, then extracts
        one JPEG with ffmpeg (on_frame is never called for SDES).

        Args:
            output_path: Destination file path (e.g. ``/tmp/snap.jpg``).
            timeout:     Seconds to wait for the first frame / stream start.
            status_callback: Optional callback for connection status messages.

        Returns:
            True if the snapshot was saved successfully, False otherwise.
        """
        import asyncio as _asyncio

        # -- A live session is already running: take the still from it ------ #
        _live = await self._async_live_still(timeout)
        if _live is not None:
            return await _asyncio.get_running_loop().run_in_executor(
                None, _write_still, output_path, _live
            )

        # -- SDES path: stream briefly to a temp TS file, extract one JPEG ---- #
        if self.is_sdes_camera:
            import os as _os
            import tempfile as _tf

            with _tf.NamedTemporaryFile(suffix=".ts", delete=False) as _tmpf:
                _tmp_ts = _tmpf.name
            try:
                # SDES cameras require a full SCTP/DCEP handshake before streaming.
                # The bridge thread (STUN+SCTP+DCEP) takes 25-35s; LIVING is sent
                # only after DCEP_OPEN + 300ms.  PLI forces an IDR every 5s once
                # streaming starts, so 10s of recording is always enough for a still.
                # Battery cameras (A001513) can take up to 17s to wake and send their
                # SDP answer - use a 45s cap so answer_fut does not expire first.
                _sdes_snap_seconds = 10
                _session = await self.async_open_webrtc_stream(
                    on_frame=lambda _f: None,
                    output_path=_tmp_ts,
                    max_seconds=_sdes_snap_seconds,
                    timeout=timeout,
                    status_callback=status_callback,
                    _sdes_answer_timeout=45.0,
                )
                try:
                    await _asyncio.wait_for(
                        _session.wait_done(),
                        timeout=_sdes_snap_seconds + 80,
                    )
                except _asyncio.CancelledError:
                    # Not the same event as a timeout.  A timeout means the
                    # camera was slow and whatever landed in the temp file is
                    # worth salvaging; a cancellation means the caller is gone,
                    # so salvaging it (another ffmpeg, up to 15s) is work nobody
                    # is waiting for and it stops shutdown from completing.
                    raise
                except TimeoutError:
                    pass
                finally:
                    await _session.stop()

                if _os.path.getsize(_tmp_ts) == 0:
                    _LOGGER.warning(
                        "async_snapshot SDES: stream produced no data for %s",
                        self.device_id,
                    )
                    return False

                if _ffmpeg_path() is None:
                    _LOGGER.error("async_snapshot SDES: %s", _FFMPEG_MISSING_MSG)
                    return False
                # Async subprocess (not subprocess.run): a synchronous ffmpeg
                # here blocks the whole event loop - every camera, keepalive and
                # MQTT drain - for up to the timeout.
                _snap_proc = await _asyncio.create_subprocess_exec(
                    "ffmpeg",
                    "-y",
                    "-i",
                    _tmp_ts,
                    "-frames:v",
                    "1",
                    "-f",
                    "image2",
                    output_path,
                    stdout=_asyncio.subprocess.DEVNULL,
                    stderr=_asyncio.subprocess.PIPE,
                )
                try:
                    _, _snap_err = await _asyncio.wait_for(
                        _snap_proc.communicate(), timeout=15
                    )
                except TimeoutError:
                    try:
                        _snap_proc.kill()
                    except ProcessLookupError:
                        pass  # it ended this very moment
                    await _snap_proc.communicate()
                    _LOGGER.warning(
                        "async_snapshot SDES: ffmpeg frame extract timed out for %s",
                        self.device_id,
                    )
                    return False
                if _snap_proc.returncode == 0 and _os.path.exists(output_path):
                    return True
                _LOGGER.warning(
                    "async_snapshot SDES: ffmpeg frame extract failed for %s: %s",
                    self.device_id,
                    (_snap_err or b"").decode(errors="replace")[-200:],
                )
                return False
            except Exception as _snap_exc:
                _LOGGER.error(
                    "async_snapshot SDES failed for %s: %s", self.device_id, _snap_exc
                )
                return False
            finally:
                try:
                    _os.unlink(_tmp_ts)
                except Exception:
                    _LOGGER.debug(
                        "camera %s: swallowed exception in %s",
                        self.device_id,
                        "async_snapshot",
                        exc_info=True,
                    )

        # -- DTLS path: on_frame callback delivers frames from aiortc ------- #
        frame_event = _asyncio.Event()
        captured: list = [None]  # stores PIL Image or ndarray once decoded

        def _on_frame(frame) -> None:
            if frame_event.is_set():
                return
            # Skip non-keyframes to avoid reference-frame artifacts on first delivery.
            if not getattr(frame, "key_frame", True):
                return
            # Decode the frame NOW while PyAV's decoder buffer is still valid.
            try:
                captured[0] = frame.to_image()  # PIL Image
            except Exception:
                try:
                    captured[0] = frame.to_ndarray(format="rgb24")  # numpy
                except Exception:
                    return
            frame_event.set()

        try:
            session = await self.async_open_webrtc_stream(
                on_frame=_on_frame,
                timeout=timeout,
                status_callback=status_callback,
            )
        except Exception as _snap_exc:
            _LOGGER.error(
                "async_snapshot DTLS failed for %s: %s", self.device_id, _snap_exc
            )
            return False
        try:
            try:
                await _asyncio.wait_for(frame_event.wait(), timeout=timeout)
            except TimeoutError:
                _LOGGER.warning(
                    "async_snapshot: no keyframe received within %.0fs for %s",
                    timeout,
                    self.device_id,
                )
                return False
        finally:
            await session.stop()

        if captured[0] is None:
            return False
        # _save_frame_as_jpeg does a blocking PIL encode (or a blocking ffmpeg
        # fallback); run it off the event loop so it can't stall other cameras.
        return await _asyncio.get_running_loop().run_in_executor(
            None, _save_frame_as_jpeg, captured[0], output_path
        )

    async def _async_live_still(self, timeout: float) -> Optional[bytes]:
        """A JPEG of what this camera's running live session is showing, or
        None when there is no such session or it gave no keyframe in time.

        The session is the one controls ride (control_session). Its still is
        ``latest_jpeg`` when ``async_start_streaming`` keeps one, else the
        latest keyframe its video path noted (live_still), decoded off the
        event loop. With neither fresh, waits up to _LIVE_STILL_WAIT_S, never
        past ``timeout``, polling for the next one.
        """
        session = control_session(self)
        if session is None or not _session_is_live(session):
            return None
        loop = asyncio.get_running_loop()
        holder = live_still_of(self)
        deadline = time.monotonic() + max(0.0, min(timeout, _LIVE_STILL_WAIT_S))
        while True:
            jpeg = getattr(self, "latest_jpeg", None)
            frame_at = getattr(self, "_last_frame_time", 0.0)
            if (
                jpeg is not None
                and getattr(self, "_streaming_active", False)
                and frame_at > 0
                and loop.time() - frame_at <= _LIVE_STILL_FRESH_S
            ):
                return jpeg
            au = holder.fresh(_LIVE_STILL_FRESH_S)
            if au is not None:
                jpeg = await loop.run_in_executor(None, jpeg_from_keyframe, au)
                if jpeg is not None:
                    _LOGGER.debug(
                        "async_snapshot: still taken from the live session of %s",
                        self.device_id,
                    )
                    return jpeg
                holder.discard(au)
            if not holder.kept_within(_LIVE_STILL_FEEDING_S):
                _LOGGER.debug(
                    "async_snapshot: the live session of %s keeps no stills;"
                    " opening a session for the still",
                    self.device_id,
                )
                return None
            if time.monotonic() >= deadline:
                _LOGGER.info(
                    "async_snapshot: the live session of %s gave no keyframe;"
                    " opening a session for the still",
                    self.device_id,
                )
                return None
            await asyncio.sleep(0.25)

    async def async_start_streaming(self) -> None:
        """Start a persistent background WebRTC stream that updates latest_jpeg.

        DTLS cameras (A000088): frames delivered via on_frame callback, latest_jpeg updated.
        SDES cameras (A001064/A001513): on_frame not available (ffmpeg writes TS directly),
        so latest_jpeg stays None. HA camera entity falls back to cloud thumbnail in that case.
        Safe to call multiple times - does nothing if already running.
        """
        if self.is_sdes_camera:
            _LOGGER.debug(
                "SDES camera %s: latest_jpeg not updated by streaming"
                " (HA will use cloud thumbnail fallback)",
                self.device_id,
            )
            return
        if self._stream_task is not None and not self._stream_task.done():
            return
        self._streaming_active = True
        _sh._tracker_of(self).starting()
        self._start_keepalive_renew()  # battery: renew keep-alive on this path too
        self._stream_task = asyncio.ensure_future(self._streaming_loop())

    async def async_stop_streaming(self) -> None:
        """Stop the persistent background WebRTC stream."""
        self._streaming_active = False
        _sh._tracker_of(self).stopped()
        self._serve_ready.clear()
        g_task, self._go2rtc_task = self._go2rtc_task, None
        if g_task is not None and not g_task.done():
            g_task.cancel()
            try:
                await g_task
            except (asyncio.CancelledError, Exception):
                _LOGGER.debug(
                    "camera %s: swallowed exception in %s",
                    self.device_id,
                    "async_stop_streaming",
                    exc_info=True,
                )
        await self._deregister_go2rtc()
        session, self._stream_session = self._stream_session, None
        if session is not None:
            try:
                await session.stop()
            except Exception:
                _LOGGER.debug(
                    "camera %s: swallowed exception in %s",
                    self.device_id,
                    "async_stop_streaming",
                    exc_info=True,
                )
        task, self._stream_task = self._stream_task, None
        if task is not None and not task.done():
            task.cancel()
            try:
                await task
            except (asyncio.CancelledError, Exception):
                _LOGGER.debug(
                    "camera %s: swallowed exception in %s",
                    self.device_id,
                    "async_stop_streaming",
                    exc_info=True,
                )
        ka_task, self._keepalive_task = getattr(self, "_keepalive_task", None), None
        if ka_task is not None and not ka_task.done():
            ka_task.cancel()
            try:
                await ka_task
            except (asyncio.CancelledError, Exception):
                _LOGGER.debug(
                    "camera %s: swallowed exception in %s",
                    self.device_id,
                    "async_stop_streaming",
                    exc_info=True,
                )
        # Reap a persistent-MQTT stream drain that no session stopped (e.g. an
        # open cancelled mid-handshake) so its handler is removed from the shared
        # connection and its blocked executor thread is released.
        await self._reap_stream_drain()

    async def _reap_stream_drain(self):
        """Stop and reap the persistent-MQTT stream drain task, if any.

        The drain awaits ``outgoing_q`` on the loop until a ``None`` sentinel
        arrives. A normal stop pushes that sentinel from the
        WebRTCSession/SdesSession; but if no session took ownership (open
        cancelled mid-handshake) or a new open replaced this one, nothing would,
        and the drain and its handler on the shared connection would stay
        forever. So push the sentinel and cancel the drain here."""
        drain = getattr(self, "_stream_mqtt_drain", None)
        outq = getattr(self, "_stream_mqtt_outq", None)
        self._stream_mqtt_drain = None
        self._stream_mqtt_outq = None
        if drain is None:
            return
        if outq is not None:
            try:
                outq.put_nowait(None)  # release the executor thread in outgoing_q.get
            except Exception:
                _LOGGER.debug(
                    "camera %s: swallowed exception in %s",
                    self.device_id,
                    "_reap_stream_drain",
                    exc_info=True,
                )
        if not drain.done():
            drain.cancel()
        try:
            await drain
        except (asyncio.CancelledError, Exception):
            _LOGGER.debug(
                "camera %s: swallowed exception in %s",
                self.device_id,
                "_reap_stream_drain",
                exc_info=True,
            )

    def _release_stream_drain_to_session(self):
        """Hand ownership of the persistent-MQTT signaling drain to the session
        that just opened successfully.

        The returned WebRTCSession/SdesSession reaps its own outgoing_q + mqtt_fut
        on stop(); ``_stream_mqtt_drain``/``_stream_mqtt_outq`` are only a backstop
        for a drain whose open was cancelled *before* a session took ownership.
        Clearing the slot on hand-off means a concurrent open on this same camera
        (e.g. a snapshot taken during a live view) no longer reaps - and so no
        longer kills - the live session's drain; the slot from then on only ever
        holds a genuinely orphaned (cancelled mid-handshake) drain."""
        self._stream_mqtt_drain = None
        self._stream_mqtt_outq = None

    async def async_start_motion_polling(
        self,
        callback: Callable,
        interval: float = 30.0,
        lookback_s: int = 600,
    ) -> None:
        """Start polling the cloud event list and invoke ``callback(event)`` for each NEW
        motion/event clip the camera records.

        This is the working motion path for HA. The official app does NOT poll the event
        list on a timer (it's pull-to-refresh) - it gets background motion via FCM push and
        live ``alarmType`` only during an active view (both unavailable to a server-side
        integration). So polling is HA-necessary, and ``interval`` is OUR latency/load
        tradeoff, NOT an app value (there is none to match). 30 s is a sensible default
        (typical for HA cloud cameras). NOTE: depends on the camera recording events to the
        cloud - if there's no cloud event history, the list stays empty.
        ``event`` is the raw server item (``eventUuid``, ``eventCode``, ``eventTime``,
        ``picUrl``, ``eventDesc``, ...). The callback may be sync or a coroutine.

        ``interval`` = seconds between polls; ``lookback_s`` = how far back each poll
        queries. The first poll PRIMES (marks the existing backlog as seen without firing)
        so the callback only fires on events recorded after start. Idempotent.
        """
        self._motion_cb = callback
        self._motion_interval = max(5.0, float(interval))
        # Remembered so a run of cloud failures can be judged against the window
        # it would have to outlast before an event is actually missed.
        self._motion_lookback_s = lookback_s
        if self._motion_task is not None and not self._motion_task.done():
            return
        self._motion_active = True
        self._motion_seen = {}
        # The poke the event watch sets (poke_motion_poll): made here so a
        # notice that lands before the first wait is not lost, cleared at the
        # start of each poll so one that lands during a poll runs the next.
        self._motion_poke = asyncio.Event()
        self._motion_last_poll = 0.0
        self._motion_task = asyncio.ensure_future(self._motion_poll_loop(lookback_s))

    async def async_watch_unbind(self, callback: "Callable[[], None]") -> bool:
        """Call ``callback()`` when the cloud announces this device removed
        from the account (a ``devUnbindNotif`` on the account's topics).

        The app reacts to that notice at once (its device-delete strategy);
        a consumer polling the device list only notices at its next refresh.
        Rides the account's persistent MQTT connection, subscribed to the
        account wildcard, so it costs no extra connection. Returns False when
        there is no MQTT session to listen on yet: the watch is kept and starts
        by itself when there is one, and it moves to a rebuilt connection.
        A notice without a device id is passed on too: a refresh is cheap and
        the shape of that message is not pinned down.
        """
        device_id = self.device_id
        loop = asyncio.get_running_loop()

        def _handler(topic, payload) -> None:
            # Runs on the MQTT thread; the callback is handed to the loop the
            # watch was started on, so a consumer may touch loop state in it.
            notice = _parse_account_notice(
                payload, ("devUnbindNotif",), device_id, window=400
            )
            if notice is None:
                return
            _msg, inner, dev = notice
            if not dev:
                # The notice's shape is not pinned down; say what came so it
                # can be. Every watcher on the account acts on such a notice.
                _LOGGER.info(
                    "devUnbindNotif without a device id (keys %s); refreshing",
                    sorted(inner.keys()),
                )
            _LOGGER.info(
                "camera %s: the cloud reports it removed from the account", device_id
            )
            loop.call_soon_threadsafe(_call_guarded, callback)

        return await self._install_account_watch("_unbind_watch", _handler)

    async def async_watch_events(self, callback: "Callable[[], None]") -> bool:
        """Call ``callback()`` on the loop when the cloud announces an event
        for this camera on the account's topics (``devEventNotif`` or
        ``eventNotify``), so a consumer can poll the event list at once
        instead of at its next interval. Whether these cameras announce their
        events there is not yet measured; the watch costs nothing if they do
        not. Kept over a lost connection, and False when there is none yet, as
        for ``async_watch_unbind``.
        """
        device_id = self.device_id
        loop = asyncio.get_running_loop()
        seen_names: set[str] = set()
        last_poke = [float("-inf")]
        last_awake = [float("-inf")]

        def _woke() -> None:
            _call_guarded(callback)
            loop.call_later(_AWAKE_LOOK_AGAIN_S, _call_guarded, callback)

        def _handler(topic, payload) -> None:
            notice = _parse_account_notice(
                payload, ("devEventNotif", "eventNotify"), device_id, window=600
            )
            if notice is None:
                return
            msg, inner, _dev = notice
            name = str(
                inner.get("event") or inner.get("eventType") or inner.get("type") or ""
            )[:40]
            # Measured 2026-11-11: during a live view a devEventNotif comes for
            # the camera every 5 s, and the app itself reads devEventNotif only
            # for a lights feature. It is the A001513 saying that it is awake
            # (_AWAKE_EVENT; its firmware, V3.01.03), viewed or not. So the
            # first after a silence is a camera that has just been woken, by its
            # motion sensor if not by us, and any other notice pokes the poll only when its
            # name says detection, and each new name is logged once so the
            # vocabulary can be read off an INFO log.
            if name not in seen_names:
                seen_names.add(name)
                _LOGGER.info(
                    "camera %s: event notice %s event=%r (keys %s)",
                    device_id,
                    msg.get("method"),
                    name,
                    sorted(inner.keys())[:8],
                )
            now = time.monotonic()
            if name == _AWAKE_EVENT:
                silent_for = now - last_awake[0]
                last_awake[0] = now
                if silent_for > _AWAKE_AFTER_S:
                    loop.call_soon_threadsafe(_woke)
                return
            if not _event_name_is_detection(name):
                return
            if now - last_poke[0] < _EVENT_POKE_MIN_GAP_S:
                return
            last_poke[0] = now
            loop.call_soon_threadsafe(_call_guarded, callback)

        # The camera speaks on its own topic, the cloud on the account's.
        return await self._install_account_watch(
            "_event_watch",
            _handler,
            topics=[f"iot/v1/c/{self.user_id}/#", f"iot/v1/cb/{device_id}/#"],
        )

    async def async_watch_attributes(self, callback: "Callable[[], None]") -> bool:
        """Read the camera's own reports of its settings and state as it sends
        them, and call ``callback()`` on the loop after each.

        The firmware publishes ``setDevAttrNotif`` on the camera's topic after
        every accepted write, whoever made it, all its properties after each
        connect to the broker (every wake of a battery camera), and by itself
        when the siren starts and stops, the floodlight or the SD card changes
        and the charger is unplugged (read in the A001064 V3.05.25 and A001513
        V3.01.03 firmware; the A000088 has the message, its occasions are not
        traced). ``status`` is updated before the callback. Without a watch the
        same values arrive with the next cloud poll, the siren's not at all.
        Kept over a lost connection, and False when there is none yet, as for
        ``async_watch_unbind``.
        """
        device_id = self.device_id
        prefix = f"iot/v1/cb/{device_id}/"
        loop = asyncio.get_running_loop()

        def _apply(attrs: dict) -> None:
            self.status.update_from_camera_attributes(attrs)
            if "TurnOnOff" in attrs and getattr(self, "_power_write", None):
                # The camera's own word: our write need not outrank it, as it
                # does the cloud's copy, which can be behind.
                self._power_write = None
                _sh._tracker_of(self).notify()
            if (ringing := _as_bool(attrs.get("sirenRing"))) is not None:
                # Read here and not with the cloud's copy of the properties:
                # one that is behind would hold a siren on that has stopped.
                self.status.siren = ringing
            callback()

        def _handler(topic, payload) -> None:
            if not str(topic).startswith(prefix):
                return
            notice = _parse_account_notice(
                payload, ("setDevAttrNotif",), device_id, window=1 << 16
            )
            if notice is None:
                return
            attrs = notice[1].get("attr")
            if isinstance(attrs, dict) and attrs:
                loop.call_soon_threadsafe(_call_guarded, lambda: _apply(attrs))

        return await self._install_account_watch(
            "_attribute_watch", _handler, topics=[f"{prefix}#"]
        )

    async def async_stop_watching_attributes(self) -> None:
        """Stop the ``async_watch_attributes`` listener, if any."""
        self._remove_account_watch("_attribute_watch")

    def _account_watches(self) -> AccountWatches:
        """The account's watches, kept beside its MQTT connection."""
        home = getattr(self, "_user_info", None)
        if not isinstance(home, dict):
            home = self.__dict__
        return home.setdefault(LOGIN_INFO_ACCOUNT_WATCHES_KEY, AccountWatches())

    async def _install_account_watch(
        self, name: str, handler: Any, topics: "Optional[list]" = None
    ) -> bool:
        """Listen on the account's topics (or ``topics``) with ``handler``, in
        place of any watch already kept under ``name``."""
        return await self._account_watches().add(
            self, name, handler, topics or [f"iot/v1/c/{self.user_id}/#"]
        )

    def _remove_account_watch(self, name: str) -> None:
        """Forget the watch kept under ``name``, if there is one."""
        self._account_watches().remove(self, name)

    async def async_stop_watching_events(self) -> None:
        """Stop the ``async_watch_events`` listener, if any."""
        self._remove_account_watch("_event_watch")

    def poke_motion_poll(self) -> None:
        """Ask the motion poll loop to poll now rather than at its next
        interval; a no-op when it is not running."""
        ev = getattr(self, "_motion_poke", None)
        if ev is not None:
            ev.set()

    async def async_stop_watching_unbind(self) -> None:
        """Stop the ``async_watch_unbind`` listener, if any."""
        self._remove_account_watch("_unbind_watch")

    async def async_stop_motion_polling(self) -> None:
        """Stop the motion-event polling started by ``async_start_motion_polling``."""
        self._motion_active = False
        self._motion_cb = None
        task, self._motion_task = self._motion_task, None
        if task is not None:
            task.cancel()
            try:
                await task
            except (asyncio.CancelledError, Exception):
                _LOGGER.debug(
                    "camera %s: swallowed exception in %s",
                    self.device_id,
                    "async_stop_motion_polling",
                    exc_info=True,
                )

    async def _motion_poll_loop(self, lookback_s: int) -> None:
        """Background: poll the cloud event list; fire callback on newly-recorded events."""
        import time as _time

        primed = False
        while self._motion_active:
            poke = getattr(self, "_motion_poke", None)
            if poke is not None:
                poke.clear()
            self._motion_last_poll = asyncio.get_running_loop().time()
            try:
                now = int(_time.time() * 1000)
                items = await self.async_get_cloud_recordings(
                    now - lookback_s * 1000, now, page=1, page_size=20
                )
                fresh = []
                for it in items:
                    uid = it.get("eventUuid") or it.get("eventId") or it.get("recordId")
                    if not uid or uid in self._motion_seen:
                        continue
                    self._motion_seen[uid] = None
                    fresh.append(it)
                if primed and fresh and self._motion_cb is not None:
                    for it in sorted(fresh, key=lambda x: x.get("eventTime") or 0):
                        try:
                            res = self._motion_cb(it)
                            if asyncio.iscoroutine(res):
                                _spawn_bg(res)
                        except Exception:
                            _LOGGER.debug("motion callback raised", exc_info=True)
                primed = True
                if len(self._motion_seen) > 1000:  # bound memory
                    # Keep the 400 most-recent uids (insertion order), evicting
                    # the oldest so still-in-window events stay deduplicated.
                    self._motion_seen = dict.fromkeys(list(self._motion_seen)[-400:])
            except asyncio.CancelledError:
                return
            except Exception as exc:
                _LOGGER.debug("motion poll error for %s: %s", self.device_id, exc)
            try:
                # Interruptible: an event notice (poke_motion_poll) ends the
                # wait early so the poll runs now. Not cleared here: a poke
                # that landed during the poll above must end this wait at
                # once; the clear is at the top of the loop, before a poll.
                if poke is None:
                    await asyncio.sleep(self._motion_interval)
                else:
                    try:
                        await asyncio.wait_for(poke.wait(), self._motion_interval)
                    except TimeoutError:
                        pass
            except asyncio.CancelledError:
                return

    async def _async_set_keep_alive(
        self, keep_alive_s: int = _KEEPALIVE_WINDOW_S
    ) -> bool:
        """POST setKeepAliveTime so a battery camera stays awake for keep_alive_s
        seconds. Best-effort (errors swallowed). Wire format matches the app
        (n.java: keepAliveTime=25).

        True only when the cloud said it accepted it: a 2xx reply whose
        ``code`` is a success code. The cloud reports a refusal in the
        ``code``, not the HTTP status, but an error status, a body that is not
        a JSON object, and one with no ``code`` are no acceptance either. A
        stale token is refreshed and the call retried once
        (``_cloud_request``); any other failed reply is a WARNING, since the
        camera may then sleep mid-view. The renewal runs every few seconds
        while a battery camera is viewed, so only the first failed reply of a
        run is a WARNING (repeats are DEBUG), and the renewal that is accepted
        again after it says so at INFO. A request that got no reply at all (a
        network error, a timeout) is a DEBUG line.
        """
        try:
            status, body = await _cloud_request(
                self,
                "post",
                f"{self._aidot_v32_base}/devices/{self.device_id}/setKeepAliveTime",
                json_body={"keepAliveTime": keep_alive_s},
                headers=self._aidot_headers,
                timeout=8,
                with_status=True,
            )
        except Exception as _exc:
            _LOGGER.debug(
                "setKeepAliveTime HTTP failed for %s: %s", self.device_id, _exc
            )
            return False
        if not isinstance(body, dict):
            body = {}
        code = body.get("code")
        refusing = getattr(self, "_keepalive_refusing", False)
        if (
            isinstance(status, int)
            and 200 <= status < 300
            and not isinstance(code, bool)  # False == 0
            and code in _KEEPALIVE_OK_CODES
        ):
            if refusing:
                self._keepalive_refusing = False
                _LOGGER.info("setKeepAliveTime accepted again for %s", self.device_id)
            else:
                _LOGGER.debug("setKeepAliveTime code=%s for %s", code, self.device_id)
            return True
        self._keepalive_refusing = True
        _LOGGER.log(
            logging.DEBUG if refusing else logging.WARNING,
            "setKeepAliveTime refused for %s: status=%s code=%s msg=%s",
            self.device_id,
            status,
            code,
            body.get("desc") or body.get("msg"),
        )
        return False

    def _start_keepalive_renew(self) -> None:
        """Start the battery keep-alive renew loop - battery-only and
        single-instance: cancel any prior loop first so a re-view within the
        renew sleep window can't orphan one (an orphan keeps POSTing
        setKeepAliveTime until _streaming_active next clears). No-op for mains
        cameras, which never sleep."""
        if not self.is_battery_camera:
            return
        prev = getattr(self, "_keepalive_task", None)
        if prev is not None and not prev.done():
            prev.cancel()
        self._keepalive_task = asyncio.ensure_future(self._keepalive_renew_loop())

    async def _go_dormant(
        self, *, release_url: bool, why: str, reason: str = _sh.END_IDLE_RELEASE
    ) -> None:
        """Mark the camera not streaming and take its stream out of go2rtc.

        Leaving the stream registered would point go2rtc at a source that no
        longer exists, so a viewer attaching while the camera is dormant gets
        "connection refused" on the serve port instead of a clean "no such
        stream" (in push mode that source was never dialable at all), and it
        would stop the integration's stale-stream watchdog, which keys on the
        keepalive having ended. ``stream_source()`` re-registers on the next
        view. ``release_url`` also forgets the keepalive's push URL and clears
        the serve-ready event, which the idle release does and an abandon
        after futile sessions does not. Five exits of the two loops did this
        by hand. ``reason`` is what stream health records for a release: the
        idle release unless the caller let the camera go for another cause.
        """
        self._streaming_active = False
        if release_url:
            _sh._tracker_of(self).released(reason)
        else:
            _sh._tracker_of(self).gave_up()
        self._cancel_keepalive_renew()
        self._drop_held_publish()  # before its stream goes from go2rtc below
        if release_url:
            self._keepalive_rtsp_url = None
            self._serve_ready.clear()
        try:
            await self._deregister_go2rtc()
        except Exception:
            _LOGGER.debug(
                "camera %s: go2rtc deregister after %s failed",
                self.device_id,
                why,
                exc_info=True,
            )

    def _cancel_keepalive_renew(self) -> None:
        """Cancel the battery keep-alive renew loop if running (fire-and-forget)."""
        task, self._keepalive_task = getattr(self, "_keepalive_task", None), None
        if task is not None and not task.done():
            task.cancel()

    async def _keepalive_renew_loop(self) -> None:
        """Renew setKeepAliveTime while a BATTERY camera is streaming (app parity).

        The camera's own low-power timer returns it to sleep ~25 s after the last
        keep-alive even mid-view, so a one-shot keep-alive at open lets the stream
        drop partway through. The official app renews it throughout a live view;
        we renew every _KEEPALIVE_RENEW_S seconds (inside the 25 s window, so no
        sleep gap). Mains cameras never sleep, so this is battery-only."""
        if not self.is_battery_camera:
            return
        try:
            while self._streaming_active:
                await asyncio.sleep(_KEEPALIVE_RENEW_S)
                if not self._streaming_active:
                    break
                await self._async_set_keep_alive()
        except asyncio.CancelledError:
            pass

    async def start_keepalive(
        self,
        rtsp_push_url: Optional[str] = None,
        fast_connect: Optional[bool] = None,
        sdes_audio: Optional[bool] = None,
        go2rtc_url: Optional[str] = None,
        go2rtc_register: bool = True,
        live_stream_param: Optional[bool] = None,
        serve_relay: Optional[bool] = None,
        stream_idle_s: Optional[float] = None,
        sdes_fast_liveplay: Optional[bool] = None,
        sdes_connection_mode: Optional[str] = None,
        sdes_audio_gain_db: Optional[float] = None,
        sdes_skip_turn: Optional[bool] = None,
        sdes_adaptive: Optional[bool] = None,
    ) -> None:
        """Start a persistent stream that keeps the camera session alive.

        ``sdes_skip_turn``, ``sdes_adaptive`` and ``serve_relay`` are accepted
        and ignored: a caller built against an older release must not break on
        upgrade. The first two drove experiments removed in 1.0.0rc44
        (connection mode ``lan`` is the TURN pre-allocation skip now); the
        third switched a relay removed in 1.6.0, which held an SDES camera's
        ``http://`` serve port open until the camera's first media. ffmpeg now
        always serves that port itself, so a pull that comes sooner is refused
        and has to be tried again.

        For SDES cameras (A001064/A001513): opens an indefinite ffmpeg stream and
        optionally pushes it to an RTSP server (e.g. go2rtc at rtsp://127.0.0.1:8554).
        This avoids the 25-70s cold-start SCTP handshake on every viewer connection.

        For DTLS cameras (A000088) with an http(s) serve URL: taps aiortc's
        encoded H.264 and -c copy's it to an mpegts HTTP-listen socket go2rtc
        pulls (real play/pause video, no decode/re-encode). Without a serve URL
        it falls back to the on_frame keepalive loop (latest_jpeg / MJPEG).

        ``fast_connect`` enables LAN-direct mode (skip the ~2.5s livePlay/ICE-config
        waits + TURN relay; see _async_open_webrtc_stream_impl).  ``None`` leaves it
        to the ``AIDOT_FAST_CONNECT`` env var; ``True``/``False`` override it (e.g.
        from a Home Assistant config-entry option, since HA OS can't set env vars).

        ``live_stream_param`` is **accepted but ignored** (a no-op kept so an
        existing caller doesn't break; it logs one warning if set).  It used to
        request the battery-camera cloud pre-connect, which provisions the camera
        toward AWS KVS so its media goes there instead of to the SDES bridge - the
        session negotiates and then serves no video at all.  Battery cameras were
        the only ones it applied to, i.e. exactly the ones it breaks, so the
        decision is now made once in ``_resolve_live_stream_param`` and is "no".
        Stop passing it; live video does not depend on it.

        ``go2rtc_url`` points at a go2rtc API base.  It does two things: register
        the local serve with go2rtc (exposing its low-latency pull URL), and let
        the idle-release logic ask go2rtc **who is watching**.

        ``go2rtc_register=False`` keeps the second and drops the first, for a
        consumer that registers the stream itself - registering it twice
        re-points the source mid-stream and was observed leaving DTLS cameras
        producing nothing at all.  Such a consumer must still pass ``go2rtc_url``:
        withholding it does not merely lose a nicety, it silently disables viewer
        detection, and in SDES **push** mode that is the only viewer signal there
        is (the serve port is go2rtc's shared RTSP port, where every camera's own
        publisher is connected, so a socket check would report a viewer for every
        camera forever).  With no signal ``_viewer_present`` answers "unknown",
        and ``_idle_release_due`` never releases a mains camera on unknown; a
        battery camera is released only after
        ``AIDOT_BATTERY_UNKNOWN_VIEWER_RELEASE_S`` (300 s) without a known
        viewer, so every view of it ends at that cap.

        ``stream_idle_s`` sets the no-viewer idle-release window in seconds,
        overriding the ``AIDOT_STREAM_IDLE_S`` env default (120).  ``0`` (or
        negative) keeps the warm WebRTC session forever so re-views are instant
        (app-like) - sensible for mains cameras (no battery cost), but it holds a
        concurrent-stream slot for the camera's lifetime, so don't pin more
        cameras than ``AIDOT_MAX_CONCURRENT_STREAMS`` allows.  Leave None for
        battery cameras (motion-prewarm + idle-release preserves battery).

        Safe to call multiple times - does nothing if already running.
        """
        if fast_connect is not None:
            self._fast_connect_opt = fast_connect
        if sdes_audio is not None:
            self._sdes_audio_opt = sdes_audio
        if sdes_audio_gain_db is not None:
            self._sdes_audio_gain_opt = sdes_audio_gain_db
        if live_stream_param is not None:
            self._live_stream_param_opt = live_stream_param
        if stream_idle_s is not None:
            self._stream_idle_opt = stream_idle_s
        if sdes_skip_turn is not None or sdes_adaptive is not None:
            _LOGGER.debug(
                "camera %s: sdes_skip_turn/sdes_adaptive are ignored since 1.0.0rc44",
                self.device_id,
            )
        if serve_relay is not None:
            _LOGGER.debug(
                "camera %s: serve_relay is ignored since 1.6.0", self.device_id
            )
        if sdes_fast_liveplay is not None:
            self._sdes_fast_liveplay_opt = sdes_fast_liveplay
        if sdes_connection_mode is not None:
            self._sdes_connection_mode_opt = sdes_connection_mode
        if self._stream_task is not None and not self._stream_task.done():
            if self._streaming_active:
                return
            # The previous loop went dormant and is still finishing (its
            # go2rtc deregister). Returning here used to drop this view on
            # the floor until the next one; wait for it instead, briefly.
            try:
                await asyncio.wait_for(asyncio.shield(self._stream_task), 10.0)
            except asyncio.CancelledError:
                task = asyncio.current_task()
                if task is not None and task.cancelling():
                    # The viewer gave up, and not the old loop: opening the
                    # camera now would be for nobody.
                    raise
                self._stream_task.cancel()
            except Exception:
                self._stream_task.cancel()
        self._keepalive_rtsp_url = rtsp_push_url
        self._go2rtc_url = go2rtc_url
        self._go2rtc_manages_stream = bool(go2rtc_register)
        self._streaming_active = True
        _sh._tracker_of(self).starting()
        # App parity: keep a battery camera awake for the whole view (mains cams
        # never sleep, so this is a no-op there). Single-instance; cancelled in
        # stop / idle-release.
        self._start_keepalive_renew()
        if self.is_sdes_camera:
            self._stream_task = asyncio.ensure_future(self._sdes_keepalive_loop())
        elif rtsp_push_url and (
            rtsp_push_url.startswith("http")
            or rtsp_push_url.startswith("rtsp")
            or rtsp_push_url == "-"
        ):
            # "-" is the stdout producer (go2rtc exec: source).  It belongs to
            # the serve loop exactly as an http listen URL does; leaving it out
            # of this gate sent it to the JPEG keepalive loop instead, which
            # opens a healthy WebRTC session and writes nothing to stdout.  The
            # spawn helper had supported "-" the whole time - nothing ever
            # called it with "-".
            self._stream_task = asyncio.ensure_future(self._dtls_serve_loop())
        else:
            self._stream_task = asyncio.ensure_future(self._streaming_loop())
        # Prefer-go2rtc: if a go2rtc server is configured, register the local
        # serve with it once ready and expose its pull URL (ffmpeg fallback
        # otherwise). Opt-in: with no go2rtc_url, behaviour is unchanged.
        #
        # ``go2rtc_register=False`` stores the URL for QUERIES ONLY and skips
        # registration.  That exists for a consumer that registers the stream
        # itself: registering it twice re-points the source while a stream is
        # mid-flight, which was observed leaving DTLS cameras producing nothing
        # at all.  Such a consumer previously had to withhold go2rtc_url
        # entirely, which silently disabled viewer detection - and in SDES push
        # mode that means ``_viewer_present`` answers "unknown", on which
        # ``_idle_release_due`` never releases a mains camera and releases a
        # battery camera only after AIDOT_BATTERY_UNKNOWN_VIEWER_RELEASE_S
        # without a known viewer - cutting every view of it short at that cap.
        if go2rtc_url and go2rtc_register:
            self._go2rtc_task = asyncio.ensure_future(self._register_with_go2rtc())

    @property
    def stream_rtsp_url(self) -> Optional[str]:
        """RTSP pull URL for the live keepalive stream, or None if not running.

        When keepalive is active with an RTSP push URL of the form
        ``rtsp://HOST:PORT/NAME``, go2rtc makes the stream available at the same
        address for HA's stream integration to pull.
        """
        if self._streaming_active:
            # Prefer the go2rtc pull URL (low-latency WebRTC / native codec)
            # when registered; else the direct local serve URL (ffmpeg fallback,
            # e.g. HA built-in HLS).
            if self._go2rtc_pull_url:
                return self._go2rtc_pull_url
            if self._keepalive_rtsp_url:
                return self._keepalive_rtsp_url
        return None

    async def _register_with_go2rtc(self) -> None:
        """Prefer go2rtc: once the local serve is ready, register it with the
        configured go2rtc server and expose its low-latency pull URL via
        ``stream_rtsp_url``.  Best-effort - on any failure the direct serve URL
        remains the fallback (ffmpeg / HA HLS).  The write goes through
        ``go2rtc.async_ensure_stream`` (via ``prefer_go2rtc``), the same locked
        call the Home Assistant integration makes.
        """
        import aiohttp
        from .go2rtc import prefer_go2rtc

        try:
            await self.async_wait_serve_ready(timeout=40.0)
        except Exception:
            _LOGGER.debug(
                "camera %s: swallowed exception in %s",
                self.device_id,
                "_register_with_go2rtc",
                exc_info=True,
            )
        if not (
            self._streaming_active and self._go2rtc_url and self._keepalive_rtsp_url
        ):
            return
        name = self._go2rtc_stream_name()
        if _is_self_referential_source(self._keepalive_rtsp_url, name):
            # PUSH mode: the keepalive publishes INTO go2rtc, so this URL is
            # go2rtc's own address for this very stream.  Registering it as the
            # stream's source makes go2rtc its own producer - a loop that yields
            # a stream with a producer attached and no media coming out of it.
            # In push mode the publisher already feeds the stream; there is
            # nothing to register.
            _LOGGER.debug(
                "camera %s: not registering %s with go2rtc - the push URL is that "
                "stream's own address",
                self.device_id,
                name,
            )
            return
        try:
            async with aiohttp.ClientSession() as _s2:
                url = await prefer_go2rtc(
                    _s2, name, self._keepalive_rtsp_url, base_url=self._go2rtc_url
                )
            if url:
                self._go2rtc_pull_url = url
                _LOGGER.info(
                    "camera %s: preferring go2rtc stream -> %s", self.device_id, url
                )
        except Exception:
            _LOGGER.debug(
                "camera %s: swallowed exception in %s",
                self.device_id,
                "_register_with_go2rtc",
                exc_info=True,
            )

    async def _deregister_go2rtc(self) -> None:
        """Remove this camera's stream from go2rtc (best-effort).

        Only ever removes a registration this client created.  With
        ``go2rtc_register=False`` the consumer owns the stream and merely lent us
        the URL to ask who is watching; deleting its stream on stop or
        idle-release would tear down the very thing it is serving from.
        """
        base = self._go2rtc_url
        self._go2rtc_pull_url = None
        if not self._go2rtc_manages_stream:
            return
        # Deliberately NOT gated on `pull`: go2rtc answers the register call with
        # 400 when it cannot immediately validate the source (a camera that has
        # not started producing yet), yet it still keeps the stream registered.
        # ensure_stream reports that as failure, so pull stays None - and gating
        # on it here leaked one dead stream per attempt, which then sat in go2rtc
        # with a producer nothing was feeding.
        if not base:
            return
        import aiohttp
        from .go2rtc import Go2rtcClient, async_remove_stream

        name = self._go2rtc_stream_name()
        try:
            async with aiohttp.ClientSession() as _s2:
                await async_remove_stream(Go2rtcClient(_s2, base), name)
        except Exception:
            _LOGGER.debug(
                "camera %s: swallowed exception in %s",
                self.device_id,
                "_deregister_go2rtc",
                exc_info=True,
            )

    async def async_wait_serve_ready(self, timeout: float = 20.0) -> bool:
        """Wait until the DTLS serve is bound + serving (or ``timeout``).

        Lets camera.stream_source() hand HA a URL only once the serve actually
        exists, so HA connects on its first try instead of getting
        "Connection refused" and waiting out its ~40s reconnect interval.
        Returns immediately if a warm session is already serving.  No-op (False)
        for paths that don't signal readiness (e.g. SDES - its ffmpeg serve has
        its own cold-start and never sets this event, so don't block on it).
        """
        if self.is_sdes_camera:
            return False
        ev = self._serve_ready
        if ev is None:
            return False
        try:
            await asyncio.wait_for(ev.wait(), timeout=timeout)
            return True
        except TimeoutError:
            return False

    async def async_speak(
        self,
        pcm_provider: "Callable[[], Optional[bytes]]",
        *,
        max_seconds: float = 30.0,
        open_timeout: float = 30.0,
        retries: int = 3,
    ) -> bool:
        """Play viewer->camera (push-to-talk / announce) audio through the speaker.

        ``pcm_provider()`` is polled every 20 ms and must return 320 bytes of s16le
        PCM @ 8 kHz mono (a short/empty frame is padded to silence) and ``None``
        once the clip is finished. Reuses the warm keepalive session if one is open
        and talk-capable, otherwise opens a temporary session (with retries) and
        closes it afterwards. Returns True if talk ran end-to-end, False if no
        session could carry talk, the camera did not open its speaker (another
        viewer is talking, say) or the one carrying it closed first (an idle
        release, the camera hanging up). Works for both DTLS and SDES cameras
        (same WebRTC audio path).
        """
        session = control_session(self)
        own_session = False
        if session is None or not getattr(session, "talk_supported", False):
            session = None
            for attempt in range(max(1, retries)):
                try:
                    # talk=True so the SDES offer advertises sendrecv + a=ssrc and
                    # the camera builds a receive path for our audio (no-op for the
                    # DTLS path, which already negotiates a sendrecv audio sender).
                    session = await self.async_open_webrtc_stream(
                        timeout=open_timeout, talk=True
                    )
                    own_session = True
                    break
                except Exception as exc:
                    _LOGGER.debug(
                        "async_speak: connect attempt %d/%d failed: %s",
                        attempt + 1,
                        retries,
                        exc,
                    )
                    session = None
                    await asyncio.sleep(3)
            if session is None or not getattr(session, "talk_supported", False):
                if own_session and session is not None:
                    await session.stop()
                return False

        # Signal completion when the provider is exhausted (returns None).
        done = asyncio.Event()
        loop = asyncio.get_running_loop()

        def _provider():
            frame = pcm_provider()
            if frame is None:
                loop.call_soon_threadsafe(done.set)
                return None
            return frame

        # None until the start has answered: one cancelled or raised part-way
        # has set the talk going and not taken it back, as a refused one has.
        started = None
        try:
            started = bool(await session.async_start_talk(_provider))
            if not started:
                return False
            # Until the provider is exhausted, the time is up, or the session
            # is gone: a closed session stops polling the provider, so nothing
            # would say the talk was over before ``max_seconds``.
            deadline = loop.time() + max_seconds
            while not done.is_set():
                remaining = deadline - loop.time()
                if remaining <= 0:
                    break
                if not (
                    _session_is_live(session)
                    and getattr(session, "talk_supported", False)
                ):
                    _LOGGER.info(
                        "async_speak: %s: the session closed under the talk",
                        getattr(self, "device_id", "?"),
                    )
                    return False
                try:
                    await asyncio.wait_for(
                        done.wait(), timeout=min(remaining, _TALK_SESSION_CHECK_S)
                    )
                except TimeoutError:
                    pass
            return True
        finally:
            # Whatever happened above - a start that raised, a cancelled wait -
            # the talk is stopped and a session this call opened is closed.
            try:
                if started is not False:
                    await session.async_stop_talk()
            finally:
                if own_session:
                    await session.stop()

    def _sdes_serve_consumer_present(self, port: int) -> "Optional[bool]":
        """True if a TCP client is connected to the SDES serve ``port`` (a viewer
        is pulling), False if none, None if the TCP table can't be read (non-Linux
        / sandboxed host).  None is 'unknown': a mains camera is not released on
        it, and since 1.0.0rc45 a battery camera is, once
        AIDOT_BATTERY_UNKNOWN_VIEWER_RELEASE_S has passed without a known viewer
        (protocol._idle_release_due)."""
        read_any = False
        found = False
        for _path in ("/proc/net/tcp", "/proc/net/tcp6"):
            try:
                with open(_path) as _fh:
                    _txt = _fh.read()
            except OSError:
                continue
            read_any = True
            if _tcp_table_has_established_on_port(_txt, port):
                found = True
        return found if read_any else None

    def _go2rtc_stream_name(self) -> str:
        """The go2rtc stream name for this camera - one definition, so the
        register, deregister and viewer-count paths cannot drift apart."""
        return f"aidot_{self.device_id[:12]}"

    def hls_ts_url(self) -> Optional[str]:
        """The camera's in-sync MPEG-TS URL for Home Assistant's HLS, or None.

        Set when in-sync HLS (with direct publish and the AAC track) is on -
        ``stream_settings``, else ``AIDOT_HLS_DIRECT_TS`` - for cameras whose
        session is sure to feed it (``_hls_ts_eligible``; never a battery
        camera).
        Unlike go2rtc's RTSP, a consumer joining this
        stream at any moment gets sound and picture in step. The URL exists
        before the camera's session does and stays the same while the listener
        runs (until ``hls_ts.shutdown``), so it can be handed to Home Assistant
        once; a consumer that connects early waits for the first keyframe. It
        carries the listener's secret as ``?auth=``, which Home Assistant masks
        when it logs the URL. See ``hls_ts``.
        """
        from . import hls_ts

        if (
            not hls_ts.enabled(settings.stream_settings_of(self))
            or not self._hls_ts_eligible()
        ):
            return None
        # Only a camera that publishes to go2rtc feeds the TS: one pulled from
        # its local serve (go2rtc unreachable) never runs the direct publisher,
        # and a URL for it would be a stream that nothing writes.
        if not is_publishable_url(getattr(self, "_keepalive_rtsp_url", None)):
            return None
        try:
            name = self._go2rtc_stream_name()
            hls_ts.tee_for(name, str(self.device_id))
            return hls_ts.url_for(name)
        except Exception:
            _LOGGER.warning(
                "camera %s: in-sync HLS unavailable - using go2rtc",
                self.device_id,
                exc_info=True,
            )
            return None

    def _hls_ts_eligible(self) -> bool:
        """Whether every session of this camera feeds the in-sync TS.

        Decided from what is known before any session exists, because Home
        Assistant keeps the URL it is given and a TS that nothing writes is no
        video at all. A DTLS camera always direct-publishes when the option is
        on. An SDES camera does only on a model whose media the bridge decrypts
        (``ModelProfile.plain_rtp``) and with its offer pinned to H.264
        (``sdes_video_pt`` / ``AIDOT_SDES_VIDEO_PT`` 96): an H.265 session
        keeps the ffmpeg serve, so a camera asked for its full resolution
        (``sdes_main_stream``) has none.

        A battery camera never gets it. Its link loses 15-25% of packets, and
        the TS starts a reader only on a complete keyframe (SPS and IDR in one
        loss-free access unit), so under that loss it can write nothing for
        longer than Home Assistant waits to open a stream, while go2rtc passes
        the frames it has straight through. Its HLS view and recordings read
        go2rtc's RTSP instead.
        """
        if self.is_battery_camera:
            return False
        if not self.is_sdes_camera:
            return True
        if not model_profile_of(self).plain_rtp or main_stream_on(self):
            return False
        from .sdes_open import _DIRECT_PUBLISH_VIDEO_PT, _resolve_sdes_video_pt

        pinned = _resolve_sdes_video_pt(settings.stream_settings_of(self))
        return pinned == _DIRECT_PUBLISH_VIDEO_PT

    def _hls_ts_expected(self) -> bool:
        """Was this camera handed an in-sync TS URL that a session must feed?

        True when the option is on and the camera is eligible: Home Assistant
        then holds the URL, and a session that does not feed the TS is a
        session with no video for it.
        """
        from . import hls_ts

        return (
            hls_ts.enabled(settings.stream_settings_of(self))
            and self._hls_ts_eligible()
        )

    def _hls_ts_session(self):
        """A fresh in-sync TS session for one serve cycle, or None.

        Each cycle is a new origin, which the camera's tee places after the
        last timestamp it wrote (or starts over when nobody is reading).
        """
        from . import hls_ts

        if (
            not hls_ts.enabled(settings.stream_settings_of(self))
            or not self._hls_ts_eligible()
        ):
            return None
        device_id = str(self.device_id)
        try:
            return hls_ts.session_for(self._go2rtc_stream_name(), device_id)
        except Exception:
            _LOGGER.warning(
                "camera %s: in-sync HLS unavailable for this session",
                device_id,
                exc_info=True,
            )
            return None

    #: What keeps the direct publish connected between two sessions of the
    #: running DTLS serve loop; None when it is not running.
    _publish_hold: "Optional[PublishHold]" = None

    def _drop_held_publish(self) -> None:
        """End the direct publish kept for the camera's next session, if any."""
        if self._publish_hold is not None:
            self._publish_hold.drop()

    def _dtls_publish_kwargs(self, result: dict) -> dict:
        """Keyword arguments for this camera's ``dtls_rtp_publish_run`` thread."""
        kwargs = {
            "device_id": str(self.device_id),
            "result": result,
            "stream_settings": settings.stream_settings_of(self),
        }
        if self._publish_hold is not None:
            kwargs["hold"] = self._publish_hold
        session = self._hls_ts_session()
        if session is not None:
            kwargs["ts_session"] = session
        return kwargs

    # Cached answer to "is anyone watching", so the watchdog loops can ask on
    # every tick without hammering go2rtc.
    _viewer_cache: "tuple[float, Optional[bool]]" = (0.0, None)

    async def _viewer_asked_afresh(
        self, port: int, viewers: "_ViewerClock", now: float
    ) -> "Optional[bool]":
        """Ask who is watching once more, now, before an idle release.

        For both serve loops, when the idle window has run out on a
        remembered "nobody" (see ``fresh`` below). A viewer found restarts
        the window; the caller releases only on False.
        """
        present = await self._viewer_present(port, fresh=True)
        if present:
            viewers.saw_viewer(now)
        return present

    async def _viewer_present(
        self, port: int, *, fresh: bool = False
    ) -> "Optional[bool]":
        """Is anyone ACTUALLY watching?  True / False / None (unknown).

        ``fresh`` asks now instead of returning the remembered answer. The
        serve loops pass it once, when a remembered "nobody" is about to end
        the session: that answer can be ``_VIEWER_CHECK_INTERVAL_S`` old, and
        a viewer who arrived since would have the camera released under them
        (measured 2026-12-14: a view opened 8 s before the 120 s window ran
        out lost its picture 8 s in).

        Ask go2rtc first when the stream is registered with it, because the serve
        socket cannot answer this question: go2rtc attaches to the serve as its
        producer and stays attached for as long as the stream exists, viewer or
        no viewer.  A TCP peer is therefore always present, idle-release never
        fires, and every camera keeps streaming indefinitely after a single view -
        which is what "why are all my cameras streaming?" looks like from outside.
        Confirmed live: five cameras, no viewers, still producing after 7 minutes
        against a 5 minute idle window.

        Falls back to the TCP-table check when go2rtc is not in use, and returns
        None (unknown: never releases a mains camera; a battery camera after
        AIDOT_BATTERY_UNKNOWN_VIEWER_RELEASE_S) if neither can answer.
        """
        # A consumer of the camera's in-sync HLS TS is a viewer that go2rtc
        # never sees (it reads from the library, not from go2rtc). Local and
        # cheap, so asked before the throttle.
        from . import hls_ts

        if (
            hls_ts.enabled(settings.stream_settings_of(self))
            and hls_ts.consumers(self._go2rtc_stream_name()) > 0
        ):
            self._viewer_cache = (time.monotonic(), True)
            return True

        # THROTTLE FIRST.  The DTLS watchdog calls this every 0.5s and the SDES
        # one on a similar cadence, and the go2rtc query below opens a fresh HTTP
        # session each time - so an unthrottled check is two requests per second
        # per camera, forever, against the very service that has to serve the
        # video.  On a small fleet that is enough load to stop go2rtc answering
        # at all, which looks exactly like "no video anywhere".
        _now_mono = time.monotonic()
        _last, _cached = self._viewer_cache
        if not fresh and _now_mono - _last < _VIEWER_CHECK_INTERVAL_S:
            return _cached

        name = self._go2rtc_stream_name()
        base = self._go2rtc_url

        # In PUSH mode the "serve port" is go2rtc's SHARED RTSP port (8554),
        # where every camera's own publisher is connected - so the socket
        # fallback below is not merely unavailable, it is WRONG: it would report
        # a viewer for every camera forever and nothing would ever release.
        # Tracked separately from `base` because it must gate the fallback even
        # when go2rtc IS configured but the query fails.
        push_mode = bool(self._keepalive_rtsp_url) and not str(
            self._keepalive_rtsp_url
        ).startswith("http")

        # Ask go2rtc when we can. This is the only viewer signal that works in
        # push mode, which is why a consumer that registers its own stream
        # should still pass go2rtc_url with go2rtc_register=False rather than
        # withholding it (withholding it silently pins push-mode cameras to
        # "unknown", and unknown never releases a mains camera and cuts a
        # battery camera's views short at AIDOT_BATTERY_UNKNOWN_VIEWER_RELEASE_S).
        if base and name:
            try:
                import aiohttp

                from .go2rtc import Go2rtcClient

                async with aiohttp.ClientSession() as _s:
                    viewers = await Go2rtcClient(_s, base).viewer_count(name)
                if viewers is not None:
                    _answer = viewers > 0
                    self._viewer_cache = (_now_mono, _answer)
                    return _answer
            except Exception as exc:
                _LOGGER.debug("go2rtc viewer check failed: %s", exc)

        if push_mode:
            # Answer "unknown" instead of a confident lie - the caller then holds
            # the stream rather than tearing down a live view.
            _LOGGER.debug(
                "cannot tell whether anyone is watching: the serve is an RTSP "
                "push to a shared port and go2rtc %s",
                "did not answer" if base else "was not configured",
            )
            self._viewer_cache = (_now_mono, None)
            return None

        _answer = self._sdes_serve_consumer_present(port)
        self._viewer_cache = (_now_mono, _answer)
        return _answer

    async def _release_after_loop_error(self, which: str, exc: BaseException) -> None:
        """Release the camera when a serve loop ends by an exception.

        The loops' bodies are long and some of what they call can raise
        outside the paths they guard (a malformed environment value, an
        exhausted port range, a dead ffmpeg). Before this, such an exception
        ended the task while ``_streaming_active`` stayed True: the stream
        URL kept answering, ``start_keepalive`` saw a live task and did
        nothing, and on a battery camera the keepalive renew loop kept
        posting every 20 s with nothing behind it. This puts the camera in
        the same state the idle release does, so the next view starts afresh.
        """
        if isinstance(exc, _ServeUnavailable):
            _LOGGER.error(
                "camera %s: %s: %s - the camera is released until the next view",
                self.device_id,
                which,
                exc,
            )
        else:
            _LOGGER.error(
                "camera %s: %s loop ended by an unexpected error - the camera is"
                " released until the next view",
                self.device_id,
                which,
                exc_info=exc,
            )
        self._streaming_active = False
        _sh._tracker_of(self).released(_sh.END_ERROR)
        self._cancel_keepalive_renew()
        self._keepalive_rtsp_url = None
        self._serve_ready.clear()
        session, self._stream_session = self._stream_session, None
        if session is not None:
            try:
                await session.stop()
            except Exception:
                _LOGGER.debug(
                    "camera %s: swallowed exception in %s",
                    self.device_id,
                    "_release_after_loop_error",
                    exc_info=True,
                )
        try:
            await self._deregister_go2rtc()
        except Exception:
            _LOGGER.debug(
                "camera %s: swallowed exception in %s",
                self.device_id,
                "_release_after_loop_error",
                exc_info=True,
            )

    async def _sdes_keepalive_loop(self) -> None:
        """Run the SDES keepalive loop; an error in it releases the camera."""
        try:
            await self._sdes_keepalive_loop_inner()
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            await self._release_after_loop_error("SDES keepalive", exc)

    async def _sdes_keepalive_loop_inner(self) -> None:
        """Background task: keep SDES stream alive; push to go2rtc via RTSP."""
        ps = _SdesKeepaliveState()
        _MIN_DELAY = 10.0
        _MAX_DELAY = 300.0
        # Jittered-backoff pacer: escalates on failed/no-media opens so a degraded
        # camera (or a fleet reconnecting at once) isn't hammered into further
        # degradation / cloud rate-limiting; resets after a session that delivered
        # media (see end of loop).
        ps._no_media_streak = 0
        ps._pacer = ReconnectPacer(_MIN_DELAY, _MAX_DELAY)

        # Quick retries.  A battery camera that answers livePlayResp with
        # -50019 and then sends no media was not refusing: it is awake and has
        # heard us (_LIVE_PLAY_NOT_READY).  The pacer cannot tell that apart from a
        # degraded camera, so it escalated the backoff (10s -> 300s) on a camera
        # that a second open seconds later would have reached; under a consumer that re-opens per view, that is the
        # difference between a slow first frame and a live view that never fills
        # in.  Give it a bounded fast burst (_not_ready_retry_delay), then fall
        # back to the pacer so a persistently-cold camera is still not hammered.  Bounded to
        # _SDES_RETRY_BURST_MAX.
        ps._not_ready_burst = 0
        # The battery unknown-viewer cap counts from the last viewer KNOWN
        # present in any session of this keepalive, not from each session's
        # open: a loop of sessions that end on their own (a refused publish
        # ends the serve in seconds) re-anchored every 35-60 s and never
        # reached it, re-waking a battery camera for as long as the cause
        # lasted. See _battery_cap_spans_sessions_due.
        # The no-viewer window: the first session starts it, and it runs on
        # across reopens while nobody watches (_no_viewer_carries).
        ps._viewers = _ViewerClock.starting(time.monotonic())

        while self._streaming_active:
            _o = await _sdes_keepalive_open_attempt(self, ps)
            if isinstance(_o, _PhaseReturn):
                return _o.value
            if isinstance(_o, _LoopBreak):
                break
            if isinstance(_o, _LoopContinue):
                continue

            await _sdes_keepalive_prepare_session(self, ps)
            _o = await _sdes_keepalive_watch_session(self, ps)
            if isinstance(_o, _PhaseReturn):
                return _o.value

            _o = await _sdes_keepalive_after_session(self, ps)
            if isinstance(_o, _PhaseReturn):
                return _o.value
        return None

    async def _streaming_loop(self) -> None:
        """Background task: open WebRTC stream and update latest_jpeg; reconnect on drop."""
        import io as _io

        _WATCHDOG = 30.0
        # Reconnect backoff starts at 5 s (exponential ->300 s).  This is an
        # INTENTIONAL divergence from the app, which makes a single automatic
        # rebuild gated at 15 s since the last attempt (autoRetryConnectTimeOutMs
        # = 15000, KVSWebRTCChannel.smali:862-864, read in
        # anylizeAutoReconnectLogic at :3284) and otherwise leaves retry to the
        # user.  We favour faster HA recovery; an A/B
        # of 15 s showed no measurable benefit and only slowed reconnects.  Raise
        # to 15 s here (+ the SDES/serve loops) if strict app parity is wanted.
        _MIN_DELAY = 5.0
        _MAX_DELAY = 300.0
        # Jittered-backoff pacer: escalates on failed/frameless opens, resets after
        # a session that produced frames.
        _pacer = ReconnectPacer(_MIN_DELAY, _MAX_DELAY)

        def _on_frame(frame) -> None:
            # Accept keyframes always; accept P-frames only after first keyframe.
            if not getattr(frame, "key_frame", True) and self.latest_jpeg is not None:
                return
            try:
                pil_img = frame.to_image()
            except Exception:
                try:
                    from PIL import Image as _PILImage

                    pil_img = _PILImage.fromarray(frame.to_ndarray(format="rgb24"))
                except Exception:
                    return
            try:
                buf = _io.BytesIO()
                pil_img.save(buf, "JPEG")
                self.latest_jpeg = buf.getvalue()
                self._last_frame_time = asyncio.get_running_loop().time()
                _sh._tracker_of(self).media_started(self._last_frame_time)
            except Exception as enc_exc:
                _LOGGER.debug(
                    "Streaming encode failed for %s: %s", self.device_id, enc_exc
                )

        while self._streaming_active:
            # A fresh clock for the watchdog below: the last frame of the
            # previous session must not be held against this one.
            self._last_frame_time = 0.0
            _open_time = asyncio.get_running_loop().time()
            _sh._tracker_of(self).opening(_open_time)
            try:
                session = await self.async_open_webrtc_stream(on_frame=_on_frame)
            except asyncio.CancelledError:
                return
            except AidotCameraBusy as busy:
                # GAP D: the camera refused (e.g. another viewer holds the single
                # stream slot). Retrying fast cannot help; wait out a long backoff
                # before trying again rather than hammering it.
                _LOGGER.warning(
                    "Stream refused for %s (%s) - backing off %.0fs before retry",
                    self.device_id,
                    busy,
                    _BUSY_BACKOFF_S,
                )
                _sh._tracker_of(self).ended(_sh.END_BUSY, _BUSY_BACKOFF_S)
                try:
                    await asyncio.sleep(_BUSY_BACKOFF_S)
                except asyncio.CancelledError:
                    return
                continue
            except Exception as exc:
                _delay = _pacer.fail_delay()
                self._open_fail_logger()(
                    "Stream open failed for %s (retry in %.0fs): %s",
                    self.device_id,
                    _delay,
                    exc,
                )
                _sh._tracker_of(self).ended(
                    _open_failure_reason(exc), _backoff_wait_s(self, _delay)
                )
                try:
                    await self._backoff_or_offline_pause(_delay)
                except asyncio.CancelledError:
                    return
                continue

            self._stream_session = session
            self._apply_pending_resolution()
            try:
                while self._streaming_active:
                    await asyncio.sleep(5.0)
                    elapsed = asyncio.get_running_loop().time() - self._last_frame_time
                    if self._last_frame_time > 0 and elapsed > _WATCHDOG:
                        _LOGGER.warning(
                            "No frames from %s in %.0fs - restarting stream",
                            self.device_id,
                            elapsed,
                        )
                        break
            except asyncio.CancelledError:
                self._stream_session = None
                await session.stop()
                return
            finally:
                self._stream_session = None

            try:
                await session.stop()
            except Exception:
                _LOGGER.debug(
                    "camera %s: swallowed exception in %s",
                    self.device_id,
                    "_streaming_loop",
                    exc_info=True,
                )

            if self._streaming_active:
                # Reset backoff if this session produced frames (a normal drop
                # after good streaming); escalate with jitter if it never did
                # (the camera-degradation case).
                _produced = self._last_frame_time > _open_time
                _end_delay = _pacer.session_end_delay(healthy=_produced)
                _sh._tracker_of(self).ended(
                    _sh.END_MEDIA_STALLED if _produced else _sh.END_NO_MEDIA,
                    _end_delay,
                )
                try:
                    await asyncio.sleep(_end_delay)
                except asyncio.CancelledError:
                    return

    @staticmethod
    async def _send_video_pli(pc) -> None:
        """Ask the camera for an IDR keyframe (RTCP PLI) on the video receiver."""
        try:
            for _r in pc.getReceivers():
                _tr = getattr(_r, "track", None)
                if _tr is not None and _tr.kind == "video":
                    _ssrcs = [s.source for s in _r.getSynchronizationSources()]
                    for _ssrc in _ssrcs:
                        await _r._send_rtcp_pli(_ssrc)
                    return
        except Exception as _pli_exc:
            _LOGGER.debug("PLI request failed: %s", _pli_exc)

    @staticmethod
    def _install_encoded_tap(
        receiver,
        out_q,
        is_video: bool,
        serve: bool = False,
        device_id: Optional[str] = None,
        on_keyframe: "Optional[Callable[[bytes], None]]" = None,
    ) -> bool:
        """Tee aiortc's depacketized encoded frames (+ RTP timestamp) into a
        thread-safe queue before decode.  Video frames go as
        ``(bytes, timestamp, is_keyframe)``, audio as ``(bytes, timestamp)``.
        ``out_q`` is a ``queue.Queue`` (the mux runs in a worker thread).

        When ``serve`` is set, the served H.264 is muxed as ``-c copy`` straight
        from this tap, so the vendored decoder's output is discarded (the serve
        loop uses a no-op on_frame).  In that mode we STOP feeding the decoder
        queue for video DATA frames: decoding them is pure wasted CPU and the
        sole source of the per-packet decode-failure warning flood.  The None
        terminator is STILL forwarded so the decoder thread exits cleanly, and
        audio is left untouched (drained separately).  We must not instead pass
        ``on_frame=None`` at the receiver level - the decoder thread would keep
        running and fill the unbounded track queue with nothing draining it.

        Because decode was the only signal that the served H.264 was corrupt, a
        cheap keyframe-based canary (no decoding) is kept: it counts frames and
        keyframes, tracks the longest run with no keyframe, and emits a periodic
        DEBUG summary.  It is O(1) per frame and stays at DEBUG so a corrupt
        camera can't recreate the very flood this removes.

        ``on_keyframe``, when given, is handed each video keyframe as it goes
        to the queue, so a snapshot can take its still from this session
        (see live_still)."""
        _qd = getattr(receiver, "_RTCRtpReceiver__decoder_queue", None)
        if _qd is None:
            return False
        # Idempotent: _install_av_taps is retried until the video tap lands, so a
        # receiver that's already tapped must not be wrapped again (that would
        # layer the tap N times and flood the queue).
        if getattr(_qd, "_aidot_tapped", False):
            if getattr(_qd, "_aidot_tap_out_q", out_q) is not out_q:
                # One receiver feeds one mux. A second consumer (a recording
                # and a serve on the same session) would silently get nothing.
                _LOGGER.warning(
                    "camera %s: receiver already tapped for another consumer;"
                    " this one will get no frames",
                    device_id or "?",
                )
            return True
        _orig_put = _qd.put
        _skip_decode = bool(serve and is_video)
        # Served-stream health canary (video-only): observed without decoding.
        _canary = _new_serve_canary() if _skip_decode else None
        if _canary is not None:
            _qd._aidot_serve_canary = _canary
        # Every video tap feeds a copy mux (the serve, or a file recording),
        # which writes these timestamps straight into the container, so every
        # one must undo aiortc's false unwraps. Only the copy sent to the mux is
        # corrected; the decoder still receives the frame untouched.
        _unwrap = _unwrap_state() if is_video else None
        _CANARY_LOG_EVERY = 300  # frames (~10-20s of H.264); DEBUG summary cadence
        _fix_sps = is_video

        def _tap_put(task, *a, **k):
            try:
                if task is not None:
                    _enc = task[1]
                    _d = getattr(_enc, "data", None)
                    _ts = getattr(_enc, "timestamp", None)
                    if _d and _ts is not None:
                        if _unwrap is not None:
                            # Count ARTIFACTS, not frames carrying the running
                            # offset - once the offset is non-zero every frame
                            # differs from its raw value, which made the first
                            # reading say 6853 of 6900 and told me nothing.
                            _before = _unwrap["offset"]
                            _ts = _correct_ts(_unwrap, int(_ts))
                            if _canary is not None and _unwrap["offset"] != _before:
                                _canary["unwrapped"] = _canary.get("unwrapped", 0) + 1
                        _b = bytes(_d)
                        _kf = _h264_has_keyframe(_b) if is_video else False
                        if _kf and _fix_sps:
                            # Copy consumers only: state that the stream never
                            # reorders, or libav derives DTS from jittery frame
                            # times (h264_sps). The decoder keeps the original.
                            _b = _h264_sps.fix_access_unit(_b)
                        _item = (_b, int(_ts), _kf) if is_video else (_b, int(_ts))
                        try:
                            out_q.put_nowait(_item)
                        except Exception:
                            pass  # full -> drop (PLI re-arms a GOP)
                        if _kf and on_keyframe is not None:
                            try:
                                on_keyframe(_b)
                            except Exception:
                                _LOGGER.debug(
                                    "swallowed exception in %s",
                                    "_tap_put",
                                    exc_info=True,
                                )
                        if _canary is not None:
                            _observe_video_frame(_canary, int(_ts), _kf)
                            if _canary["frames"] % _CANARY_LOG_EVERY == 0:
                                _log_serve_canary(device_id, _canary)
                    if _skip_decode:
                        # Discarded decode: don't feed the decoder for served
                        # video data frames (see docstring).  Terminator (task
                        # is None) still falls through to _orig_put below.
                        return None
            except Exception:
                _LOGGER.debug("swallowed exception in %s", "_tap_put", exc_info=True)
            return _orig_put(task, *a, **k)

        _qd.put = _tap_put
        _qd._aidot_tapped = True
        _qd._aidot_tap_out_q = out_q
        return True

    def _install_av_taps(self, pc, vq, aq) -> bool:
        """Install the video tap (required) and audio tap (best-effort).

        Called repeatedly until the video tap lands; _install_encoded_tap is
        idempotent per receiver, so audio isn't re-wrapped across retries.

        This runs only from the DTLS serve loop, whose on_frame is a no-op and
        whose output is muxed as H.264 copy from the video tap - so the video
        tap is installed with serve=True to skip the discarded decode (see
        _install_encoded_tap).  Audio keeps feeding its decoder (drained
        separately).
        """
        got_v = False
        got_a = False
        # Drop the previous session's canary before looking for this session's
        # tap. It is read by the serve loop as "has this session delivered
        # video", and a stale dict with a non-zero frame count would answer yes
        # for a session that has produced nothing.
        self._serve_video_canary = None
        for _r in pc.getReceivers():
            _tr = getattr(_r, "track", None)
            if _tr is None:
                continue
            if _tr.kind == "video" and not got_v:
                got_v = self._install_encoded_tap(
                    _r,
                    vq,
                    True,
                    serve=True,
                    device_id=self.device_id,
                    on_keyframe=live_still_of(self).note,
                )
                if got_v:
                    # Keep the canary reachable from the serve loop: it counts
                    # frames at the tap, which is the only place that knows
                    # whether the camera is delivering video at all.  Read off
                    # the queue rather than set here, so the idempotent
                    # already-tapped path finds the same dict.
                    _qd_v = getattr(_r, "_RTCRtpReceiver__decoder_queue", None)
                    self._serve_video_canary = getattr(
                        _qd_v, "_aidot_serve_canary", None
                    )
            elif _tr.kind == "audio" and not got_a:
                got_a = self._install_encoded_tap(
                    _r, aq, False, device_id=self.device_id
                )
        return got_v

    def _cold_phase(self, label: str) -> None:
        """Log elapsed-ms since the open began (cold-start instrumentation).

        Defensive + best-effort: never raises, no-op if no open is in flight.
        Emits a single greppable INFO line per phase so a cold connect's timeline
        (open -> webrtcReq -> first-media -> serving) can be measured without a
        debugger or ad-hoc log scraping.  Grep ``cold-start[``."""
        try:
            t0 = self._cold_open_t0
            if t0 is None:
                return
            _LOGGER.info(
                "cold-start[%s] %s +%dms",
                self.device_id,
                label,
                int((time.monotonic() - t0) * 1000),
            )
        except Exception:
            pass

    def _resolve_idle_secs(self) -> float:
        """Serve idle-release window (seconds). A per-camera ``stream_idle_s``
        (set via start_keepalive) overrides the ``AIDOT_STREAM_IDLE_S`` env
        default of 120 s.  <= 0 means *never* idle-release (keep the warm session
        for instant re-views - sensible for mains cameras, which have no battery
        cost; note it holds a concurrent-stream slot for the camera's lifetime)."""
        opt = getattr(self, "_stream_idle_opt", None)
        if opt is not None:
            return float(opt)
        return settings.read("AIDOT_STREAM_IDLE_S")

    def _resolve_sdes_fast_liveplay(self) -> bool:
        """Whether to use SDES fast-liveplay: don't block on the always-timing-out
        echo/livePlayResp signaling, go straight to webrtcReq/ICE.

        **Default ON** - this is exactly what the official app does (it never waits
        for/parses livePlayResp; fire-and-forget). ``sdes_fast_liveplay=False``
        to ``start_keepalive`` turns it off for one camera.

        Models whose profile says no (``ModelProfile.sdes_fast_liveplay``, e.g.
        A001064) are ALWAYS excluded regardless of the flag - they need the camera
        armed before our
        webrtcReq, so the early webrtcReq degrades their media (a correctness
        exclusion, not a default choice). Only consulted for SDES
        cameras (the caller gates on is_sdes_camera)."""
        if not model_profile_of(self).sdes_fast_liveplay:
            return False
        opt = getattr(self, "_sdes_fast_liveplay_opt", None)
        if opt is not None:
            return bool(opt)
        ov = getattr(self, "_fast_attempt_override", None)
        if ov is not None:
            return bool(ov)
        return True

    def _resolve_sdes_serve_audio(self) -> bool:
        """Whether to include audio in the SDES camera serve.

        **Default ON** for app-parity (the official app plays camera audio).

        This was briefly defaulted off, because mapping audio used to serve no
        video at all: the SDP advertises two payload types per media line and
        ffmpeg binds the first, so the synthesised PCMA (pt 8) was discarded in
        favour of the advertised PCMU (pt 0) - and since the mpegts mux withholds
        its PAT/PMT until every mapped stream has produced a packet, the consumer
        got zero bytes and lost the picture too.  The audio line is now narrowed to
        the payload type actually in use, the same way the video line already was,
        and the serve falls back to video-only if the audio payload type cannot be
        characterised in time.  So audio can no longer cost the video.

        Per-camera ``sdes_audio`` (via ``start_keepalive``) wins; else the
        ``AIDOT_SDES_SERVE_AUDIO`` env (falsy = 0/false/no/off disables)."""
        opt = getattr(self, "_sdes_audio_opt", None)
        if opt is not None:
            return bool(opt)
        return settings.read("AIDOT_SDES_SERVE_AUDIO")

    def _resolve_sdes_audio_gain_db(self, default: float = -8.0) -> float:
        """Gain (dB) applied to the served SDES audio.

        Per-camera ``sdes_audio_gain_db`` (via ``start_keepalive``) wins; else the
        ``AIDOT_SDES_AUDIO_GAIN_DB`` env; else ``default``.  A bad value falls
        back to the default rather than raising.

        The default differs by serve path. The ffmpeg serve applies the gain to
        the camera's raw A-law and keeps ``-8``, sized in 0.7.34 for a hot
        microphone. The direct publisher runs the same level normalizer as the
        DTLS publisher first and applies this as an offset after it, so its
        default is ``0``: the same loudness an A000088 is served at. A caller
        that sets the value explicitly gets it on either path."""
        opt = getattr(self, "_sdes_audio_gain_opt", None)
        if opt is None:
            # The default is the caller's: it differs by serve path (see
            # above), so the registry's parser runs with it.
            return settings.read_knob(
                settings.Knob("AIDOT_SDES_AUDIO_GAIN_DB", float(default), "float")
            )
        try:
            return float(opt)
        except (ValueError, TypeError):
            return float(default)

    def _resolve_live_stream_param(self) -> bool:
        """Whether to make the cloud ``liveStreamParam`` KVS pre-connect before
        signaling.  **Always False** - see below; the flag survives only so an
        existing caller doesn't break.

        The call provisions the camera's live session toward AWS KVS, and the
        camera then sends its media THERE instead of to our SDES bridge: the
        session negotiates, the bridge binds, and no video RTP ever arrives.  It
        is also made for battery cameras ONLY, so the set of cameras it can
        affect is exactly the set it is known to break.  It was added to cure a
        ``-50019`` livePlayResp, which is what every awake SDES camera
        answers to a request ahead of the offer and needs no cure.

        0.12.15 turned it off by default but left the option/env able to turn it
        back on, which is a foot-gun aimed at one foot: a consumer that surfaces
        it as a setting (the Home Assistant integration surfaces these options
        because HA OS cannot set env vars) can re-break every battery camera on
        the account, and the symptom - a live view that negotiates and then shows
        nothing, forever - looks nothing like a settings problem.  A standalone
        run never passes the option, which is exactly why the same library
        streams an L2 from the CLI and not under HA.

        So the decision now lives here, in one place, and is "no".  Re-enabling
        it needs a code change plus fresh on-hardware evidence that some camera
        actually requires it - not a flag flip.  A caller that still asks gets
        one warning naming the camera, so a stuck install says why in the log
        instead of silently serving nothing.
        """
        if not self.is_battery_camera:
            # The pre-connect was never made for a mains camera in the first
            # place; nothing to decide.
            return False
        asked = bool(getattr(self, "_live_stream_param_opt", None))
        if asked and not getattr(self, "_live_stream_param_warned", False):
            self._live_stream_param_warned = True
            _LOGGER.warning(
                "camera %s: ignoring the liveStreamParam pre-connect request "
                "(live_stream_param).  On a battery "
                "camera it provisions the session toward AWS KVS and the camera "
                "sends its media there instead of to this library, so the live "
                "view negotiates and then serves no video at all.  The setting "
                "is a no-op - remove it; live video does not depend on it.",
                self.device_id,
            )
        return False

    def _resolve_sdes_connection_mode(self) -> str:
        """Which media path the session should offer: auto, lan, or relay.

        ``auto`` (default) offers every reachable candidate and lets ICE
        priority prefer the LAN, with the relay as last resort - the shipped
        behaviour, verified on the full fleet (six of seven direct, only the
        unreachable unit relayed).  ``lan`` drops the relay entirely (routed
        through _resolve_sdes_skip_turn so the battery force-keep applies).
        ``relay`` offers only the relay candidate and force-keeps the
        pre-allocation.

        Per-open ``sdes_connection_mode`` wins; else AIDOT_SDES_CONNECTION_MODE;
        else auto.  Anything unrecognised is auto - this is read while opening
        a stream, and a typo must not stop video.
        """
        for raw in (
            getattr(self, "_sdes_connection_mode_opt", None),
            settings.read("AIDOT_SDES_CONNECTION_MODE"),
        ):
            if raw is None:
                continue
            mode = str(raw).strip().lower()
            if mode in ("auto", "lan", "relay"):
                return mode
            _LOGGER.warning(
                "camera %s: unknown sdes_connection_mode %r; using auto",
                self.device_id,
                raw,
            )
        return "auto"

    def _resolve_sdes_skip_turn(self) -> bool:
        """Skip the SDES TURN relay pre-allocation? Decided by the connection
        mode alone (``lan`` skips it, ``relay`` and ``auto`` keep it).

        Before building the offer the SDES path does two synchronous RFC-5766
        Allocate round-trips (audio + video) to the cloud TURN server so the
        offer's c=/m= can carry a relay address - ~2-3 s of cold-start latency
        a LAN-direct camera never uses.

        NEVER skipped for a battery camera, whatever the mode says: a battery
        camera sleeps and is woken through the cloud, so it is reached over the
        TURN relay rather than a host-direct LAN path. Skipping the relay
        pre-allocation there means the camera has no reachable path back and
        sends no media at all (validated live on an A001513: with the relay it
        streams h264 1280x960, with the skip it serves nothing)."""
        if getattr(self, "is_battery_camera", False):
            return False
        # The connection mode composes here rather than in a parallel path, so
        # everything hanging off this resolver (instrumentation included) sees
        # one answer.  relay force-keeps the pre-allocation -
        # forcing the relay while skipping its allocation would offer nothing.
        return self._resolve_sdes_connection_mode() == "lan"

    async def _get_persistent_mqtt(self):
        """Get-or-create the account-shared ``_PersistentMqtt`` (one per account,
        keyed on the shared ``login_info``).  The broker binds auth to the single
        authorized client_id, so there must be exactly one.  Returns None if it
        can't be built; there is no per-op fallback, because a second connect
        with that client_id evicts this one.

        It is the only MQTT transport, as the app's LDSBaseMqttServiceImpl is.
        ``AIDOT_PERSISTENT_MQTT`` used to switch it off and is now ignored."""
        settings.warn_deprecated_once()
        # _user_info is the shared account dict (same object across the account's
        # DeviceClients, and the same object as AidotClient.login_info) - the right
        # place to cache one connection per account.
        li = (
            self._user_info
            if isinstance(getattr(self, "_user_info", None), dict)
            else None
        )
        if li is None:
            return None
        # These two keys are deliberately live runtime objects (a connection,
        # its guarding lock), NOT persistable state - see
        # RUNTIME_ONLY_LOGIN_INFO_KEYS and AidotClient.serializable_login_info(),
        # which strips them before this shared dict is ever written to
        # disk/config storage.
        pm = li.get(LOGIN_INFO_PERSISTENT_MQTT_KEY)
        if pm is not None:
            return pm
        # Serialize get-or-create. Without this, two concurrent first-callers
        # (e.g. a command publish racing a stream open) both pass the None-check
        # above, both await below, and both build a _PersistentMqtt - the second
        # clobbering the first and orphaning a connection on the single-client_id
        # broker. dict.setdefault is atomic (no await between create and insert),
        # so every caller for this account shares the one lock.
        lock = li.setdefault(LOGIN_INFO_PERSISTENT_MQTT_LOCK_KEY, asyncio.Lock())
        async with lock:
            pm = li.get(LOGIN_INFO_PERSISTENT_MQTT_KEY)  # re-check under the lock
            if pm is not None:
                return pm
            mqtt_user, mqtt_pwd, client_id = await self._mqtt_credentials()
            mqtt_url = await self._async_get_mqtt_url()
            if not mqtt_url:
                return None
            from .protocol import _PersistentMqtt

            # paho fires on_connect on its own network thread; every mutation
            # below has to be ordered against the get-or-create above, so it is
            # hopped onto this loop and taken under the same account lock.
            _loop = asyncio.get_running_loop()

            def _invalidate_mqtt_credentials(rc) -> None:
                """Retire the refused client and drop the credential it used.

                The broker rotates this password on every account login and
                allows one connection at a time, so any other login (the phone
                app, a second Home Assistant, a script) invalidates ours.  The
                cached copy lives in login_info, where it short-circuits the
                credential fetch, so it has to be cleared or every retry reuses
                the dead password.

                Runs on paho's network thread, so it only schedules the work: the
                mutations must be ordered against a concurrent get-or-create, and
                ``retire()`` calls ``loop_stop()``, which raises if called from
                the very thread it would join.
                """
                _loop.call_soon_threadsafe(_spawn_bg, _retire_and_invalidate(rc))

            async def _retire_and_invalidate(rc) -> None:
                # Deliberately outside the lock.  These are plain dict writes with
                # no ordering requirement, and a sibling can be holding the lock
                # across an HTTP credential fetch - taking it here would stall the
                # invalidation behind that request's timeout for no benefit.
                for key in LOGIN_INFO_MQTT_PASSWORD_KEYS:
                    if li.pop(key, None) is not None:
                        _LOGGER.warning(
                            "cleared the cached MQTT password after the broker "
                            "rejected it (rc=%s); it will be re-fetched",
                            rc,
                        )
                self._smarthome_auth = None
                # The URL response is the one that can carry a server-issued
                # password (strategy 3); leaving it cached would skip that
                # fallback entirely on the recovery path.
                self._mqtt_url = None
                # Note the refusal so a second failure in quick succession backs
                # off instead of hammering the credential endpoint.
                self._mqtt_refused_at = _loop.time()
                # This one DOES need the lock: it is a compare-and-pop against the
                # get-or-create above, and without it a rebuild that already read
                # the slot could have its replacement removed instead of ours.
                async with lock:
                    if li.get(LOGIN_INFO_PERSISTENT_MQTT_KEY) is pm:
                        li.pop(LOGIN_INFO_PERSISTENT_MQTT_KEY, None)
                if (watches := li.get(LOGIN_INFO_ACCOUNT_WATCHES_KEY)) is not None:
                    watches.lost(pm)
                # Outside the lock: retire() blocks briefly joining paho's thread.
                await _loop.run_in_executor(None, pm.retire)

            pm = _PersistentMqtt(
                mqtt_url,
                mqtt_user,
                mqtt_pwd,
                client_id,
                on_auth_failure=_invalidate_mqtt_credentials,
            )
            li[LOGIN_INFO_PERSISTENT_MQTT_KEY] = pm
            return pm

    def _next_not_ready_burst(self, healthy: bool, burst: int) -> int:
        """Updated wake-readiness burst counter after a session ended.

        Counts up only while a BATTERY camera keeps answering ``-50019`` and then
        delivering no media; any other outcome resets it to 0.  Scoped to battery
        cameras, which go back to sleep if the next open waits. A mains camera
        answers ``-50019`` on every open, so there it says nothing, and the
        pacer's judgement (something is degraded) is the right one.
        """
        if healthy or not self.is_battery_camera:
            return 0
        return burst + 1 if self._live_play_not_ready() else 0

    @staticmethod
    def _not_ready_retry_delay(
        burst: int, *, burst_max: int = 3
    ) -> "tuple[float, bool]":
        """``(delay, is_fast_retry)`` for a wake-readiness retry.

        The DTLS serve loop's quick retry (_not_ready_burst_delay) for the first
        ``burst_max`` failures.  Returns
        ``(0.0, False)`` when the counter is 0 (not a wake-readiness failure) and
        ``(15.0, False)`` once the burst is spent, in both cases handing the
        decision back to the caller's normal pacer.
        """
        if burst <= 0:
            return (0.0, False)
        delay = _not_ready_burst_delay(burst, burst_max)
        return (delay, True) if delay is not None else (15.0, False)

    def _start_ts_serve(self, serve_url: Optional[str]) -> "TsServer":
        """Bind a DTLS camera's pull serve on the port its URL advertises.

        Bound for the whole serve loop, from before the camera's handshake, so
        an eager go2rtc pull connects and waits through it rather than being
        refused. A port that cannot be bound is logged, and the first cycle's
        ``open()`` tries again.
        """
        port = _serve_port(serve_url) or 0
        srv = TsServer(port)
        try:
            srv.start()
        except OSError as exc:
            _LOGGER.warning(
                "camera %s: serve port %s could not be bound (%s) - retrying when"
                " the camera's session is up",
                self.device_id,
                port,
                exc,
            )
            return srv
        _LOGGER.debug(
            "camera %s: holding serve port :%s",
            self.device_id,
            srv.port,
        )
        return srv

    async def _dtls_serve_loop(self) -> None:
        """Acquire a concurrent-stream slot, then run the serve loop.

        Caps how many cameras stream at once (AIDOT_MAX_CONCURRENT_STREAMS) so a
        small host isn't overwhelmed by N decodes + mux threads at once.  Holds
        the slot for the serve's lifetime; waits for one if the cap is reached.
        """
        slots = _get_stream_slots()
        if slots.locked():
            _LOGGER.info(
                "DTLS serve: %s waiting for a stream slot (cap reached)",
                self.device_id,
            )
        await slots.acquire()
        hold = self._publish_hold = PublishHold(str(self.device_id))
        try:
            # Inside the try on purpose: _start_ts_serve catches OSError but
            # Thread.start() raises RuntimeError when the host is out of
            # threads, and escaping here would skip slots.release() and burn a
            # permit for the life of the process - the cap would silently shrink
            # until nothing could stream at all.
            #
            # And inside the inner try too: a serve that cannot start ends the
            # loop like any other error in it, so the camera is released and
            # stream health reads idle ("error") instead of connecting forever.
            try:
                if _dtls_serve_mode(self._keepalive_rtsp_url) == "pull":
                    self._ts_serve = self._start_ts_serve(self._keepalive_rtsp_url)
                await self._dtls_serve_loop_inner()
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                await self._release_after_loop_error("DTLS serve", exc)
        finally:
            # Whatever ended the loop - an idle release, a stop, a camera given
            # up on - nothing stays published behind it.
            hold.drop()
            if self._publish_hold is hold:  # not a newer loop's
                self._publish_hold = None
            _srv = self._ts_serve
            self._ts_serve = None
            if _srv is not None:
                _srv.close()
            slots.release()

    async def _dtls_serve_loop_inner(self) -> None:
        """Serve a DTLS camera's live H.264 and audio to go2rtc.

        Powered (A000088) cameras have no local API and aiortc owns the
        DTLS/SRTP keys, so we can't point ffmpeg at the socket like the SDES
        path.  Instead aiortc does ICE/DTLS/SRTP-decrypt/depacketize and we tap
        the *encoded* H.264 frames: published over RTSP, or muxed to MPEG-TS
        for a pull or stdout serve (see ``_dtls_serve_mode``) - no decode, no
        re-encode (viable on a Raspberry Pi).  The WebRTC session is held warm;
        only the local serve is restarted when go2rtc disconnects/reconnects,
        so reconnects need no camera re-handshake.
        """

        ps = _DtlsServeLoopState()
        ps.serve_url = self._keepalive_rtsp_url
        # The official app gates its one automatic rebuild at 15 s
        # (autoRetryConnectTimeOutMs, KVSWebRTCChannel.smali:862-864) and never
        # hammers; we borrow that 15 s as our floor. Opening a flaky A000088
        # faster than that can wedge its DTLS stack (ICE completes but DTLS
        # never fires until a power-cycle). The backoff floors at the 15 s
        # gate and, independently, OPEN attempts keep a hard minimum
        # wall-clock spacing so no code path (fast PC-death) can pound the
        # camera. The cap is 600 s (see _DTLS_RETRY_BASE_S).
        ps._open_gate = settings.read("AIDOT_DTLS_RETRY_GATE_S")
        # Two pacers, one per outcome. Failed opens: reset on any successful
        # open (the _open_gate spacing below guards a fast death) rather than
        # escalating on no-media - hence reset() not session_end_delay().
        # Sessions that connect and then fail: their own pacer, which also
        # decides when to stop reopening (_session_end_wait).
        ps._pacer = ReconnectPacer(
            _DTLS_RETRY_BASE_S, _DTLS_RETRY_CAP_S, floor_frac=0.9
        )
        ps._session_pacer = self._dtls_session_pacer
        ps._camera_close_run = 0
        ps._last_open_at = 0.0  # monotonic of the previous open attempt (0 = none yet)
        ps._not_ready_burst = 0  # not-ready answers in a row (encoder cold)
        ps.loop = asyncio.get_running_loop()
        # No viewer yet. The no-viewer window: the first serve cycle starts
        # it, and it runs on across reopens while nobody watches
        # (_no_viewer_carries).
        ps._viewers = _ViewerClock.starting(ps.loop.time())
        settings.warn_deprecated_once()
        while self._streaming_active:
            # Thread-safe queues: taps run on the loop, the A/V mux in a thread.
            _o = await _dtls_serve_loop_open_attempt(self, ps)
            if isinstance(_o, _PhaseReturn):
                return _o.value
            if isinstance(_o, _LoopBreak):
                break
            if isinstance(_o, _LoopContinue):
                continue

            await _dtls_serve_loop_prepare_session(self, ps)
            _o = await _dtls_serve_loop_serve_cycle(self, ps)
            if isinstance(_o, _PhaseReturn):
                return _o.value

            if ps.cancelled:
                return None
            if ps.idle_release:
                # A session the viewer left after it had lasted with video is
                # a good one, and starts the failure count again as a session
                # that ended on its own would (_session_end_wait). An idle
                # release is never paced, but four short sessions must not
                # stay counted against the next across a day of good ones.
                if (
                    ps._session_video_seen or not ps._session_video_known
                ) and _dtls_session_lived_s(
                    ps._session_opened_at, ps._session_ended_at, ps._pc_bad_box[0]
                ) >= settings.read("AIDOT_DTLS_SHORT_SESSION_S"):
                    ps._session_pacer.reset()
                # No viewer - go dormant; camera.stream_source() restarts us when
                # someone opens the live view again.
                await self._go_dormant(release_url=True, why="idle release")
                _LOGGER.debug(
                    "DTLS serve: %s idle (no viewer) - released until next view",
                    self.device_id,
                )
                return None
            _o = await _dtls_serve_loop_session_end(self, ps)
            if isinstance(_o, _PhaseReturn):
                return _o.value
        return None

    # -- PTZ physical pan/tilt (A001064) ----------------------------------- #
    # Uses IOCtrl cmd=4097 (IOTYPE_USER_IPCAM_PTZ_COMMAND) - NOT MQTT.
    # DTLS path: sent via WebRTC DataChannel. SDES path: sent via encrypted
    # SCTP cmd_chan. Requires an active stream session (_stream_session).

    async def async_get_ice_config_http(self) -> Optional[dict]:
        """Fetch ICE config via HTTP (primary path used by official app).

        Calls ``/v29/api/webrtc/iceConfig?forceRefresh=0`` using the same
        Appid/Token headers used by all other AiDot platform API calls.
        Returns a dict with ``app`` / ``dev`` keys on success, or ``None``.

        Cached between cold opens until just before the server-provided ttl, so
        a re-open (after the warm-hold lapses) skips this ~2s fetch.
        """
        if (
            self._cached_ice_config is not None
            and time.time() < self._ice_config_expiry
        ):
            _LOGGER.debug(
                "async_get_ice_config_http: cached config (%.0fs left)",
                self._ice_config_expiry - time.time(),
            )
            return self._cached_ice_config

        token = self._user_info.get("accessToken") or self._user_info.get(
            "access_token"
        )

        if not self._region or not token:
            _LOGGER.warning("async_get_ice_config_http: missing region or access token")
            return None

        url = f"{aidot_api_base(self._region)}/v29/api/webrtc/iceConfig?forceRefresh=0"

        try:
            status, cfg = await _cloud_request(
                self,
                "get",
                url,
                headers=self._aidot_headers,
                timeout=10,
                with_status=True,
                refresh_timeout=_OPEN_REFRESH_MAX_S,
            )
            # A refused token comes back as a code in an HTTP 200. Handed on as
            # a config it took the place of the servers the camera's own
            # getIceConfigResp would have brought.
            if status != 200 or not isinstance(cfg, dict) or self._is_auth_error(cfg):
                _LOGGER.warning(
                    "async_get_ice_config_http: HTTP %s code %s from %s",
                    status,
                    cfg.get("code") if isinstance(cfg, dict) else None,
                    url,
                )
                return None
            self._cache_ice_config(cfg)
            return cfg
        except Exception as exc:
            _LOGGER.warning("async_get_ice_config_http failed: %r", exc)
            return None

    def _cache_ice_config(self, cfg: "Any") -> None:
        """Cache the ICE config until just before the soonest TURN ``ttl``.

        Each entry carries a ``ttl`` Unix epoch; cache until ``min(ttl) - 60s``,
        capped at +1h so any mid-life server-side credential rotation is still
        picked up promptly.  No usable ttl -> don't cache (fail safe to the prior
        always-fetch behaviour).  Never caches an already-expired config."""
        ttls: "list[float]" = []

        def _walk(o: "Any") -> None:
            if isinstance(o, dict):
                v = o.get("ttl")
                if (
                    isinstance(v, (int, float))
                    and not isinstance(v, bool)
                    and v > 1_000_000_000
                ):
                    ttls.append(float(v))
                for x in o.values():
                    _walk(x)
            elif isinstance(o, list):
                for x in o:
                    _walk(x)

        _walk(cfg)
        if not ttls:
            return
        now = time.time()
        expiry = min(min(ttls) - 60.0, now + 3600.0)
        if expiry <= now:
            return
        self._cached_ice_config = cfg
        self._ice_config_expiry = expiry
        _LOGGER.debug("async_get_ice_config_http: cached for %.0fs", expiry - now)

    @staticmethod
    def generate_webrtc_peer_id(
        live_type: int = 2,
        stream_id: int = 0,
        *,
        sdes: bool = False,
        device_id: "Optional[str]" = None,
        client_class: int = 2,
        stream: "Optional[int]" = None,
    ) -> str:
        """Generate a peerId for a WebRTC connection.

        Format observed in iOS app telemetry:
        ``{32-hex-session}_{6-hex-random}_{liveType}_{streamId}_{version}``

        The firmware reads the fields as terminal id, user id, playCmd, channel
        and StreamID:

        - field 3, ``live_type``, is the app's playCmd: 0 LIVE (play as soon as
          connected), 1 SDCARD, 2 PRE_LINK (connect, and wait for SESSION_MODE
          LIVING on the data channel). Live views send 2, or 0 when asked to
          (``live_play_at_connect``).
        - field 5, ``stream``, is the quality: 0 HD, 1 SD, 2 automatic. It is
          not the transport, which it was long taken for. A camera looks at it
          only for client class 0 and 1; for the class live views announce it
          makes no difference. Left at None it is what every live open has
          always sent: ``1`` on an SDES camera, ``2`` on a DTLS one.
        - ``client_class``, the first character of field 2, picks the stream
          and with it the codec and the size: see the body and
          ``camera/live_view.py``.
        """
        import os

        # Field 1 is the install identity - the vendor app puts
        # DeviceIdUtils.getDeviceId(app) here and it is stable for the life of
        # the install. Field 2 is per-open random ("0" + 5 random chars in the
        # app), so it must NOT be pinned.
        session = _stable_terminal_id(width=32)
        # Field 2's first character is the client class, `field2[0] - '0'`:
        # 0 Android app, 1 iOS app, 2 web, 3 Alexa, 4 Google Home (the vendor's
        # Android app sends '0', its web app '2'). In the firmware of all three
        # owned models `rtc_chn_start` stores it and `rtc_chn_init_video_index`
        # gives a class of 2 or more the sub stream, always, and class 0 or 1
        # the main stream; `webrtc_set_codec` adds the H.265 video transceiver
        # for class 0 and 1 only. So the class decides codec and resolution.
        #
        # It was a random digit until 2026-09-07: see camera/live_view.py.
        #
        # Live views announce 2. Class 0 for every camera was tried on
        # 2026-08-31 and gave the A000088 media in 0 of 9 opens: it got the
        # main stream, H.265 on a video section of its own, which the aiortc
        # path cannot receive. Class 2 took 9 of 9 on the same cameras.
        # Class 0 is for SD playback, and for a full-resolution live view of an
        # SDES camera (``sdes_main_stream``). Classes 3 and 4 skip the camera's
        # keepalive watchdog; nothing here sends them.
        #
        # Field 2 = client class + 5 random. The tail stays random: pinning all
        # six would make every peer id identical across opens, which is the
        # cross-session reuse the camera dedups on.
        if not 0 <= client_class <= 9:
            raise ValueError(f"client_class must be one digit, got {client_class}")
        rand6 = str(client_class) + os.urandom(3).hex()[1:]
        version = (1 if sdes else 2) if stream is None else stream
        return f"{session}_{rand6}_{live_type}_{stream_id}_{version}"

    async def async_open_webrtc_stream(
        self,
        on_frame: "Optional[Callable[[AvVideoFrame], None]]" = None,
        *,
        stream_id: int = 0,
        timeout: float = 30.0,
        output_path: Optional[str] = None,
        max_seconds: Optional[float] = None,
        status_callback: Optional[Callable[[str], None]] = None,
        force_sdes: Optional[bool] = None,
        rtsp_push_url: Optional[str] = None,
        talk_pcm_provider: "Optional[Callable[[], Optional[bytes]]]" = None,
        talk: bool = False,
        reuse_peer_id: Optional[str] = None,
        **kwargs: Any,
    ) -> "Union[WebRTCSession, SdesSession]":
        """Serialized entry point for opening a WebRTC stream.

        Holds the global open-gate during the handshake so concurrent camera
        opens don't drown the shared MQTT signaling channel (see
        _get_webrtc_open_gate); the gate is released as soon as the session is
        established (or fails), so established streams run concurrently. A
        battery camera's open holds it for at most _BATTERY_OPEN_GATE_HOLD_S,
        so one that is slow to wake or stalls waiting for media cannot hold up
        other cameras' opens.

        The parameters are spelled out rather than forwarded as ``*args,
        **kwargs`` because this package ships ``py.typed``: an untyped wrapper
        made ``help()``, IDE completion and downstream type checkers see a
        function that accepts anything. ``**kwargs`` remains only to carry the
        underscore-prefixed internals the impl accepts, which are not part of
        the public surface and are deliberately not named here.

        Returns an ``SdesSession`` on SDES cameras and a ``WebRTCSession`` on
        DTLS ones. They are not interchangeable - see docs/API-STABILITY.md for
        the four methods both are promised to have.
        """
        # The DTLS open registers its abort here once it holds a peer
        # connection, so an open that ends by any exception - a cancellation
        # during the signalling or ICE wait included - releases the peer
        # connection, the track tasks and the recorder's file.
        abort_holder: list = []
        _hold_s = (
            _BATTERY_OPEN_GATE_HOLD_S
            if getattr(self, "is_battery_camera", False)
            else None
        )
        async with _OpenGateSlot(_hold_s, getattr(self, "device_id", None), self):
            self._dtls_pin_refused = False
            try:
                session = await self._async_open_webrtc_stream_impl(
                    on_frame,
                    stream_id=stream_id,
                    timeout=timeout,
                    output_path=output_path,
                    max_seconds=max_seconds,
                    status_callback=status_callback,
                    force_sdes=force_sdes,
                    rtsp_push_url=rtsp_push_url,
                    talk_pcm_provider=talk_pcm_provider,
                    talk=talk,
                    reuse_peer_id=reuse_peer_id,
                    _abort_holder=abort_holder,
                    **kwargs,
                )
                if kwargs.get("_sd_playback") is None:
                    # A live view. A played SD recording is not the session
                    # controls ride: noted as one, a snapshot taken while it
                    # played was a frame of the old recording, and the
                    # remembered resolution was sent into the playback.
                    self._note_direct_session(session)
                return session
            except BaseException as _open_exc:
                _task = asyncio.current_task()
                _cancels = _task.cancelling() if _task is not None else 0
                if abort_holder:
                    # Bounded, and never raises. The SDES open tells the
                    # camera itself, in its own cleanup, before its sockets
                    # close (see _open_sdes_stream).
                    await _run_open_abort(abort_holder[-1], self.device_id, _open_exc)
                # A failed open handed its signalling drain to no session, so
                # its message handler is still on the shared MQTT connection.
                # Nothing else would take it off before the next open on this
                # camera: _go_dormant does not, and a camera that went dormant
                # may never open again.
                try:
                    await self._reap_stream_drain()
                except BaseException:
                    _LOGGER.debug(
                        "camera %s: swallowed exception in %s",
                        self.device_id,
                        "async_open_webrtc_stream",
                        exc_info=True,
                    )
                if _task is not None and _task.cancelling() > _cancels:
                    # Cancelled while cleaning up after an open that had
                    # already failed. Both waits above absorb a cancellation
                    # so the cleanup finishes; re-raising the open's own error
                    # would then lose it, and a serve loop being stopped would
                    # take the failure for an ordinary one and sleep out its
                    # backoff with the stop waiting on it.
                    raise asyncio.CancelledError() from _open_exc
                if self._dtls_pin_refused and not isinstance(
                    _open_exc, (AidotDtlsPinMismatch, asyncio.CancelledError)
                ):
                    # The handshake failed on the pin; whatever the open saw
                    # next (ICE or connection failure, a timeout) is a symptom.
                    raise AidotDtlsPinMismatch(
                        "camera %s: its DTLS certificate does not match the pinned one"
                        % self.device_id
                    ) from _open_exc
                raise

"""Minimal async client for a go2rtc server's REST API.

Lets the camera integration **prefer go2rtc** when it's reachable - register a
camera's local serve URL as a go2rtc stream so go2rtc handles low-latency
WebRTC delivery and native H.264/H.265 depacketization - and **fall back** to
the plain ffmpeg serve (e.g. Home Assistant's built-in HLS) when go2rtc is
absent.

go2rtc REST API (v1.x), verified against go2rtc 1.9.9:

==========================  ============================================
``GET /api``                availability probe (200 + JSON info)
``GET /api/streams``        list -> ``{name: {producers, consumers}}``
``PUT /api/streams?name=&src=``   add / replace a stream (200)
``DELETE /api/streams?src=<name>``  remove a stream (200)
==========================  ============================================

Every write a caller makes should go through :func:`async_ensure_stream` and
:func:`async_remove_stream`: they hold the one per-server write lock and, for
a registration, settle what a rejected PUT means.
"""

import asyncio
import base64
import enum
import logging
import weakref
from dataclasses import dataclass
from typing import Dict, Optional
from urllib.parse import unquote, urlsplit

import aiohttp

_LOGGER = logging.getLogger(__name__)

#: One write lock per go2rtc server, per event loop (a lock belongs to the
#: loop that first waits on it). See ``Go2rtcClient._write_lock``.
_WRITE_LOCKS: "weakref.WeakKeyDictionary[asyncio.AbstractEventLoop, Dict[str, asyncio.Lock]]" = weakref.WeakKeyDictionary()

# go2rtc is co-located with Home Assistant by default; HA exposes its API here.
DEFAULT_BASE_URL = "http://127.0.0.1:1984"
DEFAULT_RTSP_PORT = 8554

#: The source a stream is defined with when its media will be PUBLISHED into
#: go2rtc rather than pulled by it. go2rtc will not hold a stream with no
#: source and refuses a publish into a name it does not know, so the definition
#: needs SOMETHING before the ANNOUNCE. Port 1 cannot be bound without root and
#: refuses instantly, so go2rtc dialling it while no publisher is attached gives
#: the viewer an error at once, never another process's media.
PLACEHOLDER_SOURCE = "rtsp://127.0.0.1:1/aidot-placeholder"


def _server_lock(base_url: str) -> asyncio.Lock:
    locks = _WRITE_LOCKS.setdefault(asyncio.get_running_loop(), {})
    lock = locks.get(base_url)
    if lock is None:
        lock = locks[base_url] = asyncio.Lock()
    return lock


def _split_credentials(base_url: str) -> "tuple[str, Optional[Dict[str, str]]]":
    """``base_url`` without its ``user:password@`` part, and the request
    headers that carry that part (None when there is none).

    A go2rtc whose API asks for a user name and password is given as
    ``http://user:password@host:port``. The address alone is what is logged,
    what names the server's write lock and what the RTSP host is read from,
    so the credentials are taken off it here, once.
    """
    if "@" not in base_url:
        return base_url, None
    try:
        parts = urlsplit(base_url)
        user, password = parts.username, parts.password
    except ValueError:
        return base_url, None
    if user is None:
        return base_url, None
    pair = f"{unquote(user)}:{unquote(password or '')}"
    headers = {"Authorization": "Basic " + base64.b64encode(pair.encode()).decode()}
    bare = parts._replace(netloc=parts.netloc.rpartition("@")[2])
    return bare.geturl().rstrip("/"), headers


class Go2rtcClient:
    """Thin async wrapper over the go2rtc REST API (best-effort, never raises).

    ``base_url`` may carry credentials (``http://user:password@host:port``)
    for a go2rtc that asks for them; they are sent with every request and
    kept out of ``base_url`` and the log.
    """

    def __init__(
        self,
        session: aiohttp.ClientSession,
        base_url: str = DEFAULT_BASE_URL,
        timeout: float = 5.0,
    ) -> None:
        self._session = session
        self._base, self._headers = _split_credentials(base_url.rstrip("/"))
        self._timeout = aiohttp.ClientTimeout(total=timeout)

    @property
    def base_url(self) -> str:
        return self._base

    def _write_lock(self) -> asyncio.Lock:
        """The lock every PUT and DELETE to this server holds.

        go2rtc 1.9.9 saves each PUT and DELETE by reading its config file,
        patching the stream and writing the file back (truncate, then write),
        with nothing guarding that cycle. Two overlapping writes - for any two
        streams - can read an empty or half-written file and write back what
        they made of it: sections gone, a key lost, or a key duplicated, after
        which go2rtc rejects every later write with 400 until the file is fixed
        by hand (18 of 40 bursts of 15 PUTs over 5 names corrupted the file,
        2026-10-08). So writes to one server are queued, across client objects.

        Not re-entrant: the public writers take it once around one unlocked
        primitive (``_put``, ``_delete``), and :func:`async_ensure_stream`
        takes it once around several. Reads (``_get``) never take it.
        """
        return _server_lock(self._base)

    async def available(self) -> bool:
        """True if the go2rtc API answers ``GET /api`` with 200."""
        try:
            async with self._session.get(
                f"{self._base}/api", timeout=self._timeout, headers=self._headers
            ) as resp:
                return resp.status == 200
        except Exception as exc:
            _LOGGER.debug("go2rtc: not available at %s (%s)", self._base, exc)
            return False

    async def _get(self) -> dict:
        """``GET /api/streams``: the current streams dict (empty on error)."""
        try:
            async with self._session.get(
                f"{self._base}/api/streams",
                timeout=self._timeout,
                headers=self._headers,
            ) as resp:
                if resp.status == 200:
                    return await resp.json()
                _LOGGER.debug("go2rtc: list_streams http=%s", resp.status)
        except Exception as exc:
            _LOGGER.debug("go2rtc: list_streams error: %s", exc)
        return {}

    async def list_streams(self) -> dict:
        """Return the current streams dict (empty on error)."""
        return await self._get()

    async def has_stream(self, name: str) -> bool:
        return name in (await self.list_streams())

    async def viewer_count(self, name: str) -> "Optional[int]":
        """How many CONSUMERS go2rtc has for ``name``; None if it cannot be read.

        This is the only trustworthy answer to "is anyone actually watching?".
        The serve socket cannot answer it: go2rtc attaches to the serve as its
        producer and stays attached, so a TCP peer is always present whether or
        not a viewer exists.  Idle-release keyed on the socket therefore never
        fires and every camera streams forever after a single view.

        None means unknown (go2rtc unreachable or the stream absent). A mains
        camera is not released on it; since 1.0.0rc45 a battery camera is, after
        AIDOT_BATTERY_UNKNOWN_VIEWER_RELEASE_S without a known viewer
        (protocol._idle_release_due).
        """
        streams = await self.list_streams()
        entry = streams.get(name)
        if not isinstance(entry, dict):
            return None
        consumers = entry.get("consumers")
        if consumers is None:
            return 0  # go2rtc reports null rather than [] when there are none
        if isinstance(consumers, list):
            return len(consumers)
        return None

    async def ensure_stream(self, name: str, source, *, extra_sources=()) -> bool:
        """Register (or replace) ``name`` -> ``source``. Returns True on 200.

        ``extra_sources`` adds further sources to the same stream. go2rtc tries
        a stream's sources in order and serves a consumer from the first whose
        codecs match, so a transcoding source listed before the live one is
        used only by consumers the live one cannot satisfy.

        **Do not add ``ffmpeg:<name>#audio=aac`` to feed an AAC-only consumer**
        such as Home Assistant's HLS player, which this docstring used to
        recommend. Some go2rtc builds stamp that transcode on a 90 kHz clock
        while advertising ``MPEG4-GENERIC/8000``, so the audio arrives stretched
        about elevenfold and any player that syncs to audio crawls: measured on
        the same stream over one 15 s wall-clock window, the passthrough came
        back as a 15.0 s container and the transcode as 163.1 s. Nothing logs an
        error - the only symptom is playback in slow motion.

        Offering the source is enough to cause it, because a *downstream* go2rtc
        prefers it too (first source whose codecs match) and relays the bad
        timestamps unchanged. If an AAC consumer must be served, transcode
        somewhere you control the timestamps, or confirm on your own build that
        the RTP timestamps advance by the frame's sample count.
        """
        async with self._write_lock():
            return await self._put(name, [source, *extra_sources])

    async def remove_stream(self, name: str) -> bool:
        """Remove ``name`` from go2rtc. Returns True on 200."""
        async with self._write_lock():
            return await self._delete(name)

    async def _put(self, name: str, sources: "list[str]") -> bool:
        """``PUT /api/streams``, unlocked: the caller holds ``_write_lock``."""
        try:
            async with self._session.put(
                f"{self._base}/api/streams",
                params=[("name", name), *(("src", s) for s in sources)],
                timeout=self._timeout,
                headers=self._headers,
            ) as resp:
                if resp.status == 200:
                    _LOGGER.info("go2rtc: registered stream %r -> %s", name, sources)
                    return True
                # The body is the one line that explains a wall of these: a
                # duplicate key in go2rtc's own config names itself here.
                _LOGGER.warning(
                    "go2rtc: add stream %r failed http=%s%s",
                    name,
                    resp.status,
                    await _said(resp),
                )
        except Exception as exc:
            _LOGGER.warning("go2rtc: add stream %r error: %s", name, exc)
        return False

    async def _delete(self, name: str) -> bool:
        """``DELETE /api/streams``, unlocked: the caller holds ``_write_lock``."""
        try:
            async with self._session.delete(
                f"{self._base}/api/streams",
                params={"src": name},
                timeout=self._timeout,
                headers=self._headers,
            ) as resp:
                return resp.status == 200
        except Exception as exc:
            _LOGGER.debug("go2rtc: remove stream %r error: %s", name, exc)
        return False

    def rtsp_url(self, name: str, rtsp_port: int = DEFAULT_RTSP_PORT) -> str:
        """The RTSP pull URL go2rtc serves a registered stream at."""
        host = self._base.split("://", 1)[-1].split("/", 1)[0].split(":", 1)[0]
        return f"rtsp://{host}:{rtsp_port}/{name}"


async def _said(resp) -> str:
    """go2rtc's answer to a rejected write, as one short line (or nothing)."""
    try:
        text = " ".join((await resp.text()).split())
    except Exception:
        return ""
    return ": " + text[:160] if text else ""


class EnsureOutcome(enum.StrEnum):
    """What :func:`async_ensure_stream` did."""

    #: go2rtc accepted the PUT: the stream is defined with the given source.
    REGISTERED = "registered"
    #: go2rtc rejected the PUT but already holds the stream, which it keeps
    #: serving from its existing definition. A duplicate key in go2rtc's own
    #: config file makes it answer every PUT this way until fixed by hand.
    UNCHANGED = "unchanged"
    #: Rejected or unreachable, and the stream is not there.
    FAILED = "failed"


@dataclass(frozen=True)
class EnsureResult:
    """The answer of :func:`async_ensure_stream`."""

    outcome: EnsureOutcome

    @property
    def ok(self) -> bool:
        """True when go2rtc holds the stream (registered or unchanged)."""
        return self.outcome is not EnsureOutcome.FAILED


async def async_ensure_stream(
    client: Go2rtcClient,
    name: str,
    source: Optional[str] = None,
    *,
    recreate: bool = False,
    extra_sources=(),
) -> EnsureResult:
    """Define ``name`` on the go2rtc ``client`` talks to, as one locked call.

    ``source`` is what go2rtc pulls; ``None`` defines the stream with
    :data:`PLACEHOLDER_SOURCE`, for a stream whose media is published into it.
    ``extra_sources`` follow it in the definition, as with
    :meth:`Go2rtcClient.ensure_stream` (a source that only takes audio, say).

    ``recreate`` removes the definition first. A PUT alone does not rebuild
    the track, so a camera whose H.264 parameter sets change between sessions
    (``protocol.sprop_is_unstable``) needs this, or go2rtc keeps handing
    players the decoder configuration from the first session and they decode
    only keyframes. Do it before the publisher attaches: removing a definition
    a publisher is attached to leaves it nowhere to publish.

    The writes, under the server's write lock (see
    ``Go2rtcClient._write_lock``) so no other write lands between them:
    ``DELETE`` (only with ``recreate``), then ``PUT``. Only if the PUT was
    rejected, ``GET /api/streams``, after the lock is released, to see whether
    go2rtc holds the stream anyway. Never raises.
    """
    src = PLACEHOLDER_SOURCE if source is None else source
    async with client._write_lock():
        if recreate:
            await client._delete(name)
        if await client._put(name, [src, *extra_sources]):
            return EnsureResult(EnsureOutcome.REGISTERED)
    # A rejected register call does not mean go2rtc cannot serve the stream: a
    # duplicate key in its own config makes it answer every PUT with 400 while
    # the streams stay registered. Ask.
    if await client.has_stream(name):
        return EnsureResult(EnsureOutcome.UNCHANGED)
    return EnsureResult(EnsureOutcome.FAILED)


async def async_remove_stream(client: Go2rtcClient, name: str) -> bool:
    """Remove ``name`` under the server's write lock. True on 200; never raises."""
    return await client.remove_stream(name)


async def prefer_go2rtc(
    session: aiohttp.ClientSession,
    name: str,
    source: str,
    base_url: str = DEFAULT_BASE_URL,
    rtsp_port: int = DEFAULT_RTSP_PORT,
) -> Optional[str]:
    """Prefer-go2rtc-with-ffmpeg-fallback decision.

    If go2rtc is reachable at ``base_url``, register ``source`` under ``name``
    (through :func:`async_ensure_stream`) and return the go2rtc RTSP pull URL
    (low-latency / native codec path). If go2rtc is unavailable, or the stream
    is neither registered nor already present, return ``None`` so the caller
    falls back to serving ``source`` directly (e.g. HA HLS).
    """
    client = Go2rtcClient(session, base_url)
    if not await client.available():
        _LOGGER.debug("go2rtc unavailable - falling back to direct serve for %r", name)
        return None
    result = await async_ensure_stream(client, name, source)
    if not result.ok:
        return None
    if result.outcome is EnsureOutcome.UNCHANGED:
        _LOGGER.info(
            "go2rtc: register call for %r failed but the stream is present - "
            "using go2rtc rather than falling back",
            name,
        )
    return client.rtsp_url(name, rtsp_port)

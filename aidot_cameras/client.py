"""Account client for AiDot accounts that include cameras.

``CameraClient`` extends upstream's ``aidot.client.AidotClient``.  The design
rule is that our code must not be in the path for a device we did not add
support for: a light, plug or switch goes through ``super().get_device_client``
and ends up holding a plain upstream ``DeviceClient``, so no camera code RUNS
in its path.  (The camera package is still imported - importing this module
imports it unconditionally - so the guarantee is about execution, not imports.)

``get_device_client`` is the single dispatch seam - upstream constructs device
clients nowhere else - so it is the only place that decides between a camera
client and upstream's.  Everything else here is account-level behavior the
camera layer and the CLI depend on and upstream does not provide:

* a stable, mutable ``login_info`` dict (see the property below);
* ``serializable_login_info()`` for persisting it;
* ``async_ensure_mqtt_credential()``, which fetches the MQTT password cameras
  need (never persisted - it rotates on every account login);
* ``async_ensure_token()``, the refresh hook camera HTTP calls invoke on a
  21026 "Please login again" (or 630009), or a full login on a void session;
* ``async_get_all_device()`` returning cameras (upstream filters them out);
* discovery and persistent-MQTT teardown.
"""

import asyncio
import json
import logging
import random
from collections.abc import Awaitable, Callable
from typing import Any, Optional

import aiohttp
from aiohttp import ClientSession

from aidot.client import AidotClient as _UpstreamAidotClient
from aidot.device_client import DeviceClient
from aidot.device_client import DeviceStatusData as _UpstreamDeviceStatusData

# Upstream changes this private API inside patch releases; every difference is
# resolved in _upstream, never inline here.  See that module.
from ._upstream import (
    DeviceModel,
    account_record,
    account_refresh_token,
    account_region,
    account_token_ttl,
    api_get_devices,
    api_get_houses,
    api_get_products,
    api_refresh_token,
    cancel_pending_reconnect,
    light_device_client_args,
)

from .const import (
    CONF_ACCESS_TOKEN,
    CONF_COUNTRY,
    CONF_DEVICE_LIST,
    CONF_ID,
    CONF_IPADDRESS,
    CONF_IS_OWNER,
    CONF_LOGIN_INFO,
    CONF_MODEL_ID,
    CONF_PASSWORD,
    CONF_PRODUCT,
    CONF_PRODUCT_ID,
    CONF_REGION,
    CONF_USERNAME,
    DEFAULT_COUNTRY_NAME,
    DEFAULT_REGION,
    LOGIN_INFO_MQTT_CREDENTIALS_KEY,
    LOGIN_INFO_PERSISTENT_MQTT_KEY,
    LOGIN_INFO_PERSISTENT_MQTT_LOCK_KEY,
    LOGIN_INFO_ACCOUNT_WATCHES_KEY,
    RUNTIME_ONLY_LOGIN_INFO_KEYS,
    is_camera_model,
)
from .device_client import CameraDeviceClient, LightDeviceClient

# CARRIED: drop when python-aidot#6 merges - this is upstream's DeviceStatusData
# plus the active_color_mode tracker (see aidot_cameras/device_client.py).
from .device_client import DeviceStatusData as _CarriedStatusData
from .discover import CameraDiscover
from . import mqtt_config2
from ._bg_tasks import _BG_TASKS, spawn_bg_for  # noqa: F401 - re-exported
from ._log_redaction import mask_identifier
from . import settings
from .settings import StreamSettings
from .camera.dtls_pins import DtlsPinStore, MemoryDtlsPinStore
from .exceptions import AidotAuthFailed

_LOGGER = logging.getLogger(__name__)

# App ID used by the AiDot web/mobile client for /commons/userConfig and
# other cloud API calls that use owner+token headers.
_CLOUD_APP_ID = "68"

# Every key /commons/userConfig has been seen to return the MQTT password under.
# The typo'd "mqqtPwd" is the vendor's, not ours - see the read below.
_MQTT_PASSWORD_RESPONSE_KEYS = ("mqttPassword", "mqqtPwd", "mqttPwd")

# The mqttConfig2 sessionId, kept in login_info so it persists wherever
# login_info does (a Home Assistant config entry).  A token file's sibling
# file takes precedence when AIDOT_TOKEN_FILE is set.
_MQTT_SESSION_ID_KEY = "mqttSessionId"


def _store_mqtt_credentials(
    login_info: dict,
    source: str,
    password: str,
    client_id: str = "",
    host: Optional[str] = None,
) -> None:
    """Make ``password`` the account's MQTT password, with the record of the
    fetch that issued it (see ``LOGIN_INFO_MQTT_CREDENTIALS_KEY``).

    The clientId goes in the record only: the persisted ``mqttClientId`` is
    userConfig's, so nothing mqttConfig2 issued outlives its password."""
    login_info["mqttPassword"] = password
    login_info[LOGIN_INFO_MQTT_CREDENTIALS_KEY] = {
        "source": source,
        "password": password,
        "clientId": client_id,
        "host": host,
    }


# Fire-and-forget tasks, held by a strong ref until done (see _bg_tasks.py).
_spawn_bg = spawn_bg_for(__name__)


def _is_camera_device(device: dict[str, Any]) -> bool:
    """Camera test against a raw cloud device dict (before any client exists)."""
    return is_camera_model(device.get(CONF_MODEL_ID))


def _is_camera(device_client: "DeviceClient") -> bool:
    """Camera test against a live device client.

    Cameras get their LAN IP from WebRTC signaling, never from the UDP sweep;
    pushing a discovered IP would trigger light-protocol logins on TCP:10000
    (which can hang - the camera accepts but never answers).
    """
    return is_camera_model(
        getattr(getattr(device_client, "info", None), "model_id", "")
    )


def _aes_key_is_null(device: Any) -> bool:
    """True when the record carries an aesKey list whose first entry is null.

    ``[None]`` is a real value for a device that was never provisioned with a
    key.  Upstream's own ``async_get_all_device`` drops such records, and its
    LAN protocol cannot talk to a device without a key; upstream 0.3.54-0.3.55
    went further and raised AttributeError constructing one.
    """
    aes_key = (
        getattr(device, "aesKey", None)
        if not isinstance(device, dict)
        else (device.get("aesKey"))
    )
    return isinstance(aes_key, list) and bool(aes_key) and aes_key[0] is None


def _upstream_can_build(device: dict[str, Any]) -> bool:
    """True when upstream's DeviceClient constructor accepts this record.

    Upstream never meets a null-aesKey record because its own
    ``async_get_all_device`` filters those out; ours must keep cameras, so the
    one precondition upstream relies on is re-checked here for everything else.
    """
    return not _aes_key_is_null(device)


def _include_shared_houses() -> bool:
    """Whether to enumerate houses this account does not own.

    Off by default, matching upstream: a home shared *to* this account is
    someone else's, and listing its devices would change what every Home
    Assistant user with a shared home sees.  Read at call time, never cached
    at import - unset means byte-identical behavior.

    The live-validation harness sets it because the CI account is deliberately
    a secondary one with the cameras shared to it; without this the cloud
    returns the shared house and every camera in it, and the filter below
    throws all of them away.
    """
    from . import settings

    return settings.read("AIDOT_INCLUDE_SHARED_HOUSES")


def _without_mqtt_password(data: Any) -> Any:
    """A copy of a userConfig response with every MQTT password removed.

    The password is runtime-only by design (it rotates on every account login),
    so it must not survive inside a nested blob that IS persisted.
    """
    if not isinstance(data, dict):
        return data
    out = {k: v for k, v in data.items() if k not in _MQTT_PASSWORD_RESPONSE_KEYS}
    mqtt_block = out.get("mqtt")
    if isinstance(mqtt_block, dict):
        out["mqtt"] = {
            k: v for k, v in mqtt_block.items() if k not in ("password", "pwd")
        }
    elif isinstance(mqtt_block, str):
        # An opaque JSON string that may embed the password; nothing reads it.
        out.pop("mqtt", None)
    return out


def _survivable_token(
    token: "Optional[dict]",
    username: "Optional[str]",
    password: "Optional[str]",
) -> "Optional[dict]":
    """A stored token upstream's constructor can read without raising.

    Upstream's constructor indexes four keys directly -
    ``token[CONF_USERNAME]``, ``[CONF_PASSWORD]``, ``[CONF_REGION]``,
    ``[CONF_COUNTRY]`` - so a stored entry missing any of them raises KeyError
    inside ``super().__init__`` and the account never loads at all.  (Upstream
    0.3.54-0.3.55 used ``update_from_json``, which tolerates a partial dict, so
    entries written while one of those was installed are not guaranteed to
    carry all four - and such entries are still on disk.)
    Fill only what is missing, from the explicit arguments where available, and
    leave everything else untouched - a KeyError here is unrecoverable for the
    user, whereas a placeholder region is corrected by the next successful
    login.
    """
    if not isinstance(token, dict):
        return token
    stored = token
    if stored.get(CONF_ID) is None and stored.get(CONF_LOGIN_INFO) is not None:
        stored = stored.get(CONF_LOGIN_INFO) or {}
        if not isinstance(stored, dict):
            return token
    required = {
        CONF_USERNAME: username,
        CONF_PASSWORD: password,
        CONF_REGION: DEFAULT_REGION,
        CONF_COUNTRY: DEFAULT_COUNTRY_NAME,
    }
    missing = {k: v for k, v in required.items() if k not in stored}
    if not missing:
        return token
    _LOGGER.warning(
        "stored account entry is missing %s; filling defaults so the entry "
        "still loads (corrected on next login)",
        ", ".join(sorted(missing)),
    )
    patched = dict(stored)
    patched.update({k: v for k, v in missing.items() if v is not None})
    # Any key still absent would raise; a placeholder is survivable.
    for key in required:
        patched.setdefault(key, "")
    return patched


async def _join_flight(fut: "asyncio.Future") -> "tuple[bool, Any]":
    """Wait on another caller's in-flight attempt without being able to end it.

    ``(True, result)`` when the attempt finished (its exception is re-raised).
    ``(False, None)`` when its leader was cancelled: this caller was not, it
    still needs the outcome, so it must start an attempt of its own.

    The shield is what keeps a cancelled joiner from cancelling the shared
    future, which would leave the leader's ``set_result`` raising
    ``InvalidStateError`` and the other joiners cancelled with it.
    """
    try:
        return True, await asyncio.shield(fut)
    except asyncio.CancelledError:
        task = asyncio.current_task()
        if not fut.cancelled() or (task is not None and task.cancelling()):
            raise  # this caller was cancelled, not the leader
        return False, None


async def _prefetch_ice_config(dc: "CameraDeviceClient") -> None:
    """Background task: warm the HTTP ICE config cache for a camera."""
    try:
        await dc.async_get_ice_config_http()
    except Exception:
        pass  # best-effort; errors are logged inside async_get_ice_config_http


class CameraClient(_UpstreamAidotClient):
    """AiDot cloud account client with camera support."""

    _discover: "Optional[CameraDiscover]" = None

    def __init__(
        self,
        session: Optional[ClientSession],
        country_code: str | None = None,
        username: str | None = None,
        password: str | None = None,
        token: dict | None = None,
        stream_settings: Optional[StreamSettings] = None,
        dtls_pin_store: Optional[DtlsPinStore] = None,
    ) -> None:
        # Given to every camera this client creates, so two clients in one
        # process never share these knobs (see settings.StreamSettings).
        if stream_settings is not None and not isinstance(
            stream_settings, StreamSettings
        ):
            raise TypeError("stream_settings must be a StreamSettings")
        self.stream_settings: Optional[StreamSettings] = stream_settings
        # Where each DTLS camera's learned certificate pin is kept (see
        # camera/dtls_pins.py). A host passes its own to keep pins across
        # restarts; without one they last as long as this client.
        if dtls_pin_store is None:
            dtls_pin_store = MemoryDtlsPinStore()
        elif not isinstance(dtls_pin_store, DtlsPinStore):
            raise TypeError("dtls_pin_store must have get, set and delete methods")
        self.dtls_pin_store: DtlsPinStore = dtls_pin_store
        # These must exist BEFORE super().__init__: upstream's constructor ends
        # with self.setup_discover(), and our override reads self.login_info.
        self._login_info: dict[str, Any] = {}
        self._discover = None
        self._refresh_task: "Optional[asyncio.Task]" = None
        # Single-flight guard so a burst of camera 21026s (all pollers at once)
        # coalesces into ONE token refresh / re-login instead of many.
        self._ensure_token_inflight: "Optional[asyncio.Future]" = None
        # Same single-flight idiom for the MQTT credential fetch - see
        # async_ensure_mqtt_credential().
        self._user_config_inflight: "Optional[asyncio.Future]" = None
        # AIDOT_MQTT_CONFIG2: why that endpoint last failed (None after a
        # success), which endpoint last supplied the credentials (logged once
        # per change), and this install's sessionId once read or made.
        self._mqtt_config2_failure: Optional[str] = None
        self._mqtt_credential_source: Optional[str] = None
        self._mqtt_session_id: Optional[str] = None
        # Upstream keeps the session inside CloudApi only; the camera-side
        # /commons/userConfig fetch needs it directly.
        self.session = session

        super().__init__(
            session,
            country_code=country_code,
            username=username,
            password=password,
            token=_survivable_token(token, username, password),
        )

        if token is not None and not isinstance(token, dict):
            _LOGGER.warning(
                "ignoring a stored token that is not an object (%s)",
                type(token).__name__,
            )
            token = None
        if token is not None:
            stored = token
            if stored.get(CONF_ID) is None and stored.get(CONF_LOGIN_INFO) is not None:
                stored = stored.get(CONF_LOGIN_INFO) or {}
            # Carry every stored key, including the camera-only ones
            # (mqttClientId, _userConfigRaw), across a restart on our own
            # login_info dict - upstream's constructor keeps only what it
            # copies into its own state.  The MQTT password is deliberately
            # NOT among them - it is runtime-only, so it is neither written nor
            # read back, and a camera fetches a fresh one on first use.
            self._login_info.update(
                {
                    k: v
                    for k, v in stored.items()
                    if k not in RUNTIME_ONLY_LOGIN_INFO_KEYS
                }
            )
            # Stored token: schedule a proactive refresh shortly after startup.
            # Exact remaining TTL is unknown, so pass a short synthetic TTL
            # (120s -> 78-138s delay) to catch tokens already near expiry.
            _LOGGER.info(
                "CameraClient: stored token loaded, scheduling startup "
                "proactive refresh"
            )
            self._schedule_proactive_refresh(120)

    # ---------------------------------------------------------------- #
    # login_info: a stable, mutable, camera-aware account dict
    # ---------------------------------------------------------------- #

    @property
    def login_info(self) -> dict[str, Any]:
        """The account's login info as ONE dict object, stable for this client.

        The camera layer stores camera-only keys here (mqttClientId, and the
        rotating mqttPassword, which never leaves memory - see
        ``serializable_login_info``) and shares ONE dict across every device
        client on the account so a single persistent-MQTT connection and its
        guarding lock can be cached on it (see ``camera/client.py``'s
        ``_get_persistent_mqtt``).  Upstream breaks that: ``login_info`` is a
        real dict, but upstream **rebinds** it wholesale -
        ``self.login_info = token.copy()`` in ``__init__`` and
        ``self.login_info = response_data`` in ``async_post_login`` - which
        would swap the shared object out from under every device client
        mid-session and strand the live MQTT connection on an orphaned dict.

        So keep our own dict and fold upstream's fields into it in place (see
        the setter).  The object identity never changes for the life of the
        client, and rotated tokens still show up.
        """
        login_info = getattr(self, "_login_info", None)
        if login_info is None:
            login_info = {}
            object.__setattr__(self, "_login_info", login_info)
        return login_info

    @login_info.setter
    def login_info(self, value: dict[str, Any]) -> None:
        """Absorb an upstream assignment WITHOUT changing the dict's identity.

        Upstream assigns to ``login_info`` twice in the normal
        lifecycle, and the second one (``async_post_login``) lands mid-session
        with cameras already holding a reference to the shared dict.  Rebinding
        ``self._login_info`` there would leave the persistent-MQTT connection,
        its ``asyncio.Lock`` and ``mqttClientId`` attached to a dict nothing
        reads any more, and the next camera command would open a SECOND broker
        connection - which the broker answers by dropping the first (it allows
        one per account).

        Updating in place instead keeps one object forever.  The live MQTT
        objects are carried across explicitly because they are, by design,
        absent from anything upstream assigns.

        The MQTT *password* is deliberately NOT carried across.  It is a cache,
        not state: the broker issues a new one on every account login, so a copy
        that survives a re-login is stale by definition, and the one place this
        setter fires mid-session (``async_post_login``) is exactly a re-login.
        Keeping it would recreate the confirmed-live failure where a stale
        credential is preferred over fetching a fresh one and the broker refuses
        every connection forever (rc=134).  Dropping it means the next camera
        that needs the broker calls ``async_ensure_mqtt_credential``, which is
        one HTTP request.
        """
        # The backing dict may not exist yet: upstream's constructor assigns to
        # login_info, and a caller (or a test) may set it on an instance built
        # without going through __init__.  Establish it rather than raising -
        # this setter is the first thing to touch it in that case.
        current = getattr(self, "_login_info", None)
        if current is None:
            current = {}
            object.__setattr__(self, "_login_info", current)

        if value is None:
            current.clear()
            return
        if value is current:
            return
        preserved = {
            k: current[k]
            for k in (
                LOGIN_INFO_PERSISTENT_MQTT_KEY,
                LOGIN_INFO_PERSISTENT_MQTT_LOCK_KEY,
                LOGIN_INFO_ACCOUNT_WATCHES_KEY,
                # Per install, not per login: a re-login must not mint a new one.
                _MQTT_SESSION_ID_KEY,
            )
            if k in current
        }
        current.clear()
        current.update(value)
        current.update(preserved)

    def serializable_login_info(self) -> dict[str, Any]:
        """A JSON-safe copy of ``login_info`` for persisting to disk/config storage.

        ``login_info`` doubles as the account-shared cache for the
        persistent-MQTT connection and its guarding ``asyncio.Lock`` - live
        runtime objects that raise ``TypeError: Object of type Lock is not JSON
        serializable`` if ever handed to ``json.dump`` directly.  Confirmed
        live: a token-refresh callback that persisted the raw ``login_info``
        dict hit exactly this once a persistent MQTT connection was active.

        Anything that persists ``login_info`` - this library's own standalone
        CLI, or an integration's config-entry storage - should call this instead
        of serializing ``login_info`` directly.

        The MQTT password is stripped here rather than only where it is fetched.
        Confirmed live on a real account: an entry written by an earlier version
        still had the credential nested inside ``_userConfigRaw``, and that blob
        is loaded back verbatim from the stored token, so sanitizing only on the
        way in would carry an already-leaked password forward for the life of the
        install.  Stripping on the way out is the one choke point every persist
        goes through.
        """
        out = {
            k: v
            for k, v in self.login_info.items()
            if k not in RUNTIME_ONLY_LOGIN_INFO_KEYS
        }
        if "_userConfigRaw" in out:
            out["_userConfigRaw"] = _without_mqtt_password(out["_userConfigRaw"])
        return out

    # ---------------------------------------------------------------- #
    # token lifecycle
    # ---------------------------------------------------------------- #

    def _reschedule_after_refresh(self) -> None:
        """Re-arm the proactive refresh timer after a token rotation.

        Upstream's ``async_refresh_token`` writes the new token straight into
        ``self.login_info`` - our shared dict, via the property - and calls
        ``_token_fresh_cb`` itself, so the token sync needs no hook.  But it has
        no refresh hook to hang the rescheduling on either, so this is the only
        thing that keeps the proactive cycle running past the first rotation
        (``_schedule_proactive_refresh`` cancels any pending task first, so
        re-arming is idempotent) - without it a
        long-running account would refresh once and then only ever discover
        expiry reactively, as a 21026 mid-stream.
        """
        self._schedule_proactive_refresh(self._token_ttl())

    def _token_ttl(self) -> int:
        """Access-token lifetime in seconds, defaulting to the server's 7200."""
        return account_token_ttl(self, 7200)

    def _schedule_proactive_refresh(self, expires_in_secs: int) -> None:
        """Schedule a proactive token refresh at 90% of the token's TTL.

        Upstream refreshes only reactively, when a cloud GET comes back
        TOKEN_EXPIRED.  A camera session can hold a stream open for hours
        without issuing such a GET, so it would only discover the expiry as a
        21026 mid-stream; refreshing ahead of time avoids that stall.
        """
        if self._refresh_task and not self._refresh_task.done():
            self._refresh_task.cancel()
        delay = max(60.0, expires_in_secs * 0.9 + random.uniform(-30, 30))
        _LOGGER.debug(
            "Proactive token refresh scheduled in %.0f s (TTL=%d s)",
            delay,
            expires_in_secs,
        )

        async def _refresh_after_delay():
            try:
                await asyncio.sleep(delay)
                await self.async_ensure_token()
                _LOGGER.debug("Proactive token refresh complete")
            except asyncio.CancelledError:
                pass
            except Exception as exc:
                _LOGGER.warning("Proactive token refresh failed: %s", exc)

        try:
            loop = asyncio.get_running_loop()
            self._refresh_task = loop.create_task(_refresh_after_delay())
        except RuntimeError:
            pass  # no running loop (e.g. called from sync test context)

    async def async_ensure_token(self, force_login: bool = False) -> bool:
        """Force a fresh access token for camera/smarthome HTTP calls.

        Single-flight: concurrent callers (a burst of camera 21026s) share one
        in-flight refresh instead of each starting their own re-login.

        ``force_login`` skips the refresh token and re-logs in outright, for the
        codes that mean the session itself is void (21025/21027, and upstream's
        21041; see ``_AUTH_LOGIN_CODES`` in camera.client). Such a caller
        does NOT join an in-flight refresh-only attempt: that attempt can only
        deliver the token its own session already invalidated.
        """
        return await self._single_flight(
            "_ensure_token_inflight",
            lambda: self._do_ensure_token(force_login),
            join=not force_login,
        )

    async def _single_flight(
        self, attr: str, run: Callable[[], Awaitable[Any]], *, join: bool = True
    ) -> Any:
        """Run ``run()`` as the one flight kept under ``attr``, or wait for
        the one already there.

        With ``join`` off the caller always starts its own flight, which then
        takes the slot.
        """
        while join:
            inflight = getattr(self, attr)
            if inflight is None or inflight.done():
                break
            joined, result = await _join_flight(inflight)
            if joined:
                return result
        fut = asyncio.get_running_loop().create_future()
        setattr(self, attr, fut)
        try:
            result = await run()
        except asyncio.CancelledError:
            # The joiners were not cancelled; cancelling the future tells
            # them to take the flight over (see _join_flight). Not
            # set_exception: that handed every joiner a CancelledError of its
            # own, ending its task as if it had been cancelled.
            fut.cancel()
            raise
        except BaseException as exc:
            if not fut.done():
                fut.set_exception(exc)
            raise
        else:
            if not fut.done():
                fut.set_result(result)
            return result
        finally:
            if getattr(self, attr) is fut:
                setattr(self, attr, None)
            # When nobody else joined this flight, the future's exception is
            # never consumed and asyncio logs "exception was never retrieved"
            # at GC time.  The caller already got it re-raised above; retrieve
            # it here so the future dies clean.
            if fut.done() and not fut.cancelled():
                fut.exception()

    async def _do_ensure_token(self, force_login: bool = False) -> bool:
        """Refresh the token (refresh-token first, then headless full re-login).

        ``force_login`` skips straight to the re-login, for a session the server
        has declared void - the refresh token died with it.

        Upstream writes both paths' results straight into ``login_info`` - the
        dict every device client holds - so this method only picks which path
        to run and reports whether a token is now in hand.
        """
        try:
            if not force_login and account_refresh_token(self):
                if await api_refresh_token(self) is not None:
                    self._reschedule_after_refresh()
                    return True
        except AidotAuthFailed:
            pass
        except Exception as exc:
            _LOGGER.debug("async_ensure_token: refresh failed: %s", exc)
        try:
            await self.async_post_login()
            if self._token_fresh_cb:
                self._token_fresh_cb()
            return True
        except Exception as exc:
            _LOGGER.warning("async_ensure_token: re-login failed: %s", exc)
            return False

    async def async_post_login(self) -> dict[str, Any]:
        """Upstream login, plus the camera-only MQTT credential fetch."""
        await super().async_post_login()
        # The MQTT password is NOT in the login response; it needs a second
        # call.  Cameras cannot reach the broker without it.
        await self._async_fetch_user_config()
        self._schedule_proactive_refresh(self._token_ttl())
        return self.login_info

    async def async_ensure_mqtt_credential(self) -> None:
        """Fetch a fresh MQTT password, coalescing concurrent callers into one call.

        Camera clients call this whenever the shared ``login_info`` holds no MQTT
        password, which is the normal state after a restart from a stored token
        (the password is never persisted) and after the broker refused the one we
        had.  Several cameras can hit that at once - a stream open racing a
        command publish - and only the ``_get_persistent_mqtt`` path holds a lock,
        so without coalescing they would each fire their own ``userConfig``
        request and each rotate the credential out from under the others.
        """
        await self._single_flight(
            "_user_config_inflight", self._async_fetch_user_config
        )

    async def _async_fetch_user_config(self) -> None:
        """Fetch /commons/userConfig and store mqttPassword in login_info.

        The MQTT password for wss://{region}-mqtt.arnoo.com:8443/mqtt is
        returned by this endpoint (it changes on each login; only one MQTT
        connection is allowed at a time).
        """
        login_info = self.login_info
        user_id = login_info.get(CONF_ID) or ""
        token = login_info.get(CONF_ACCESS_TOKEN) or ""
        if not user_id or not token:
            _LOGGER.warning("_async_fetch_user_config: missing id or accessToken")
            return
        if self.session is None:
            _LOGGER.warning("_async_fetch_user_config: no HTTP session")
            return

        # Imported here, not at module scope: aidot_cameras.camera.__init__
        # re-exports camera.client, which imports back through device_client -
        # a top-level import would close that cycle during package init.
        from .camera.constants import aidot_api_base

        region = account_region(self)
        url = f"{aidot_api_base(region)}/commons/userConfig"
        headers = {
            "appid": _CLOUD_APP_ID,
            "owner": user_id,
            "token": token,
            "terminal": "app",
            "locale": "en-US",
            "accept": "application/json, text/plain, */*",
        }
        # Every install, whichever endpoint supplies the password: no camera is
        # opened before this has run, and the id is what tells a camera that the
        # session a crash left behind was ours.
        try:
            await self._mqtt_config2_session_id()
        except Exception:
            _LOGGER.debug("no install id; the cameras get a new one", exc_info=True)
        # Opt-in: the app's own endpoint first, today's chain if it fails.
        if settings.read("AIDOT_MQTT_CONFIG2"):
            if await self._async_fetch_mqtt_config2(region, headers):
                return
        try:
            async with self.session.get(
                url, headers=headers, timeout=aiohttp.ClientTimeout(total=10)
            ) as resp:
                body = await resp.json(content_type=None)
            _LOGGER.debug(
                "userConfig response keys=%s",
                list(body.keys()) if isinstance(body, dict) else type(body).__name__,
            )
            data = body if isinstance(body, dict) else {}
            if isinstance(data.get("data"), dict):
                data = data["data"]
            # Always store the raw response for the camera clients to inspect -
            # minus the credential.  Only mqttClientId is ever read back out of
            # it, and this dict IS persisted (it is not a runtime-only key), so
            # keeping the password here would write it to storage one level below
            # the key that was deliberately stripped.
            login_info["_userConfigRaw"] = _without_mqtt_password(data)
            # Password may be at top level OR nested under an 'mqtt' subkey.
            mqtt_block = data.get("mqtt") or {}
            if isinstance(mqtt_block, str):
                try:
                    mqtt_block = json.loads(mqtt_block)
                except Exception:
                    mqtt_block = {}
            pwd = (
                data.get("mqttPassword")
                or data.get("mqqtPwd")
                or data.get("mqttPwd")
                or mqtt_block.get("password")
                or ""
            )
            client_id = data.get("mqttClientId") or mqtt_block.get("clientId") or ""
            if client_id:
                login_info["mqttClientId"] = client_id
                _LOGGER.info(
                    "_async_fetch_user_config: mqttClientId stored: %s",
                    mask_identifier(client_id),
                )
            if pwd:
                # Replaces an mqttConfig2 record whole, so neither its
                # clientId nor its host is paired with this password.
                _store_mqtt_credentials(login_info, "userConfig", pwd, client_id)
                _LOGGER.info(
                    "_async_fetch_user_config: mqttPassword stored (len=%d)", len(pwd)
                )
                if settings.read("AIDOT_MQTT_CONFIG2"):
                    _why = self._mqtt_config2_failure
                    self._note_mqtt_credential_source(
                        "userConfig", f"mqttConfig2 failed: {_why}" if _why else ""
                    )
            else:
                # Do NOT log `body`: the userConfig response often still carries
                # the live mqttPassword under an unexpected key, which is exactly
                # when this branch fires. Log the key names only.
                _LOGGER.warning(
                    "_async_fetch_user_config: mqttPassword not found in response. "
                    "keys=%s",
                    list(data.keys()),
                )
        except Exception as exc:
            _LOGGER.warning("_async_fetch_user_config failed: %s", exc)

    def _note_mqtt_credential_source(self, source: str, detail: str = "") -> None:
        """Say at INFO which endpoint supplied the MQTT credentials, once per change."""
        if self._mqtt_credential_source == source:
            return
        self._mqtt_credential_source = source
        _LOGGER.info(
            "MQTT credentials from %s%s", source, f" ({detail})" if detail else ""
        )

    async def _mqtt_config2_session_id(self) -> str:
        """The id this install keeps: mqttConfig2's sessionId, and what the
        cameras know us by (``_set_install_identity``). Generated once.

        Kept next to AIDOT_TOKEN_FILE when one is configured, as the app keeps
        its own in shared preferences; otherwise in login_info, which an
        integration persists through ``serializable_login_info``.
        """
        sid = self._mqtt_session_id
        if sid:
            return sid
        token_file = settings.read("AIDOT_TOKEN_FILE")
        if token_file:
            sid = await asyncio.get_running_loop().run_in_executor(
                None,
                mqtt_config2.load_or_create_session_id,
                f"{token_file}{mqtt_config2.SESSION_ID_FILE_SUFFIX}",
            )
        else:
            stored = self.login_info.get(_MQTT_SESSION_ID_KEY)
            if mqtt_config2.is_valid_session_id(stored):
                sid = stored
            else:
                sid = mqtt_config2.new_session_id()
                self.login_info[_MQTT_SESSION_ID_KEY] = sid
                # Stored now, not with the next token refresh: a restart before
                # that would make another one.
                if self._token_fresh_cb:
                    try:
                        self._token_fresh_cb()
                    except Exception:
                        _LOGGER.debug("storing the install id failed", exc_info=True)
        self._mqtt_session_id = sid
        # Here and not at the top: this module does not load the camera stack.
        from .camera.client import _set_install_identity

        _set_install_identity(sid)
        return sid

    async def _async_fetch_mqtt_config2(self, region: str, headers: dict) -> bool:
        """GET /v25/commons/mqttConfig2 as the app does; True if it supplied creds.

        Stores the password, and the record pairing the clientId and broker
        host with it, in login_info on success. Never raises: on any failure
        the caller falls back to userConfig.
        """
        from .camera.constants import aidot_api_base

        login_info = self.login_info
        url = f"{aidot_api_base(region)}{mqtt_config2.MQTT_CONFIG2_PATH}"
        try:
            sid = await self._mqtt_config2_session_id()
            async with self.session.get(
                url,
                headers=headers,
                params={"sessionType": mqtt_config2.SESSION_TYPE, "sessionId": sid},
                timeout=aiohttp.ClientTimeout(total=10),
            ) as resp:
                body = await resp.json(content_type=None)
        except Exception as exc:
            self._mqtt_config2_failure = type(exc).__name__
            # The type only: an aiohttp error's text carries the URL, and with
            # it the sessionId.
            _LOGGER.debug("mqttConfig2 request failed: %s", type(exc).__name__)
            return False
        reply = mqtt_config2.parse_reply(body)
        if reply is None:
            # Key names and the status code only: a partial reply can still
            # carry the password.
            _LOGGER.debug(
                "mqttConfig2 reply unusable: code=%s keys=%s",
                body.get("code") if isinstance(body, dict) else None,
                sorted(body) if isinstance(body, dict) else type(body).__name__,
            )
            self._mqtt_config2_failure = "no host, clientId or password in the reply"
            return False
        _store_mqtt_credentials(
            login_info,
            "mqttConfig2",
            reply["password"],
            reply["clientId"],
            reply["host"],
        )
        self._mqtt_config2_failure = None
        self._note_mqtt_credential_source(
            "mqttConfig2",
            f"sessionId {mask_identifier(sid)}, "
            f"clientId {mask_identifier(reply['clientId'])}, "
            f"host {reply['host']}",
        )
        return True

    # ---------------------------------------------------------------- #
    # device listing
    # ---------------------------------------------------------------- #

    async def async_get_all_device(self) -> dict[str, Any]:
        """Return every owned device, with its product metadata merged in.

        Overridden because upstream's version keeps only ``type == "light"``
        devices that carry an aesKey - which drops every camera on the account -
        and returns a dict keyed by device id rather than the
        ``{CONF_DEVICE_LIST: [...]}`` shape the CLI and integrations consume.
        The HTTP calls themselves are still upstream's ``CloudApi``.

        Houses this account does not own are skipped unless
        ``AIDOT_INCLUDE_SHARED_HOUSES`` is set - see
        [[_include_shared_houses]].
        """
        final_device_list: list[dict[str, Any]] = []
        # Devices upstream's client cannot construct (no usable aesKey): Zigbee
        # sub-devices, remotes, and other accessories that were never supported
        # here.  They are counted and reported once, not warned about
        # individually - an account with a dozen Zigbee sensors would otherwise
        # log a dozen WARNINGs on every refresh for devices nothing was ever
        # going to use.
        unbuildable: dict[str, int] = {}
        # CARRIED: drop when upstream's python-aidot controls lights behind a BleMesh_Hub
        skipped: list[dict[str, Any]] = []
        houses = await api_get_houses(self) or []
        include_shared = _include_shared_houses()
        for house in houses:
            if house.get(CONF_IS_OWNER) is False and not include_shared:
                continue
            device_list = await api_get_devices(self, house[CONF_ID]) or []
            for device in device_list:
                if _is_camera_device(device) or _upstream_can_build(device):
                    final_device_list.append(device)
                else:
                    model = device.get(CONF_MODEL_ID) or "unknown"
                    unbuildable[model] = unbuildable.get(model, 0) + 1
                    skipped.append(device)
                    _LOGGER.debug(
                        "skipping device %s (%s): no usable aesKey, upstream's "
                        "device client cannot be built for it",
                        device.get(CONF_ID),
                        model,
                    )
        # Which devices this version cannot build is a property of the account,
        # not an event, and the device list refreshes for the life of the
        # process - so "reported once" above was only ever once per refresh:
        # 143 identical lines in 11.7 hours of a real log.  Report it when it
        # CHANGES (which covers the first time, and covers it going away), and
        # keep the identical repeat at DEBUG so the detail is still there for
        # anyone who goes looking.
        _prev_unbuildable = getattr(self, "_unbuildable_last", None)
        if unbuildable:
            _LOGGER.log(
                logging.INFO if unbuildable != _prev_unbuildable else logging.DEBUG,
                "skipped %d device(s) with no usable aesKey (not supported here): %s",
                sum(unbuildable.values()),
                ", ".join(f"{m} x{n}" for m, n in sorted(unbuildable.items())),
            )
        self._unbuildable_last = unbuildable

        product_ids = ",".join(
            sorted(
                {
                    d[CONF_PRODUCT_ID]
                    for d in final_device_list
                    if d.get(CONF_PRODUCT_ID)
                }
            )
        )
        if product_ids:
            product_list = await api_get_products(self, product_ids) or []
            product_map = {p[CONF_ID]: p for p in product_list}
            for device in final_device_list:
                product = product_map.get(device.get(CONF_PRODUCT_ID))
                if product is not None:
                    device[CONF_PRODUCT] = product

        # Share the full device ID list with every CAMERA client so that
        # batchGetDeviceUserInfo is called with all IDs (the server may return
        # empty results when only a single device ID is sent).  Non-camera
        # clients are pure upstream and have no such field.
        all_ids = [d.get(CONF_ID) for d in final_device_list if d.get(CONF_ID)]
        for device_client in self._device_clients.values():
            if _is_camera(device_client):
                device_client._all_device_ids = all_ids

        return {
            CONF_DEVICE_LIST: final_device_list,
            # CARRIED: drop with ble_gateway.py.  Beside the list, never in it: a
            # consumer that is handed a light logs in to it.
            "skipped_devices": skipped,
        }

    # ---------------------------------------------------------------- #
    # THE dispatch seam
    # ---------------------------------------------------------------- #

    def get_device_client(self, device: dict[str, Any]) -> "DeviceClient":
        """Return the cached client for ``device``, creating one if needed.

        This is the only place device clients are constructed, upstream or
        here, and therefore the only place that decides which class to use.
        Non-cameras get a ``LightDeviceClient``: upstream's client plus the
        camera-free ``LanRetryMixin``, and nothing else.  No camera code RUNS in
        their path and no camera behavior is attached to them.  (Importing this
        module still pulls the camera package in - the guarantee is about
        execution, not imports.)

        The light branch is the one place an upstream method body is
        reproduced.  Upstream's ``get_device_client`` names ``DeviceClient``
        directly at construction, so there is no seam that lets a subclass be
        substituted; the alternative is patching upstream's module global, which
        would reach every consumer in the process rather than only ours.  The
        one behaviour that copy owes upstream - pushing the discovered LAN IP
        into the client, without which a light never logs in - is covered by
        ``test_a_discovered_address_still_reaches_a_light``.  It reads the map
        through ``CameraDiscover.discovered_device``.
        """
        if not _is_camera_device(device):
            device_id = device.get(CONF_ID)
            device_client = self._device_clients.get(device_id)
            if device_client is None:
                # Through the seam, not straight to upstream: the two arguments
                # this used to pass are short by one on >=0.3.57, which wants
                # the account client as well.
                device_client = LightDeviceClient(
                    *light_device_client_args(self, device)
                )
                self._device_clients[device_id] = device_client
            # The sweep exists for lights, so it starts with the first one -
            # lazily, because __init__ runs outside a loop on the stored-token
            # path. Cameras never start it: they ignore the broadcast, and an
            # account of cameras alone used to broadcast on every interface
            # every two minutes for nothing.
            if self._discover is None:
                self.setup_discover()
            if self._discover is not None:
                device_client.update_ip_address(
                    self._discover.discovered_device.get(device_id)
                )
            # CARRIED: drop when python-aidot#6 merges
            self._carry_active_color_mode(device_client)
            return device_client

        # Camera path.  Cache key and model parsing match upstream exactly.
        _device: DeviceModel = DeviceModel.from_json(data=device)
        if _aes_key_is_null(_device):
            # Cameras legitimately come back with aesKey [None] (see
            # _aes_key_is_null).  Blank it on OUR copy of the typed model only;
            # the raw dict, which is what upstream and the camera layer read,
            # is passed through untouched below.
            _device.aesKey = []
        device_client = self._device_clients.get(_device.id)
        if device_client is None:
            # raw_device / login_info are NOT optional in practice: the typed
            # DeviceModel has no field for any camera key, so a to_dict() round
            # trip drops every camera field (the whole `properties` block), and
            # a copy of login_info would detach the account-shared dict the
            # camera layer mutates in place.  Pass both originals through.
            device_client = CameraDeviceClient(
                _device,
                account_record(self),
                raw_device=device,
                login_info=self.login_info,
                client=self,
                stream_settings=self.stream_settings,
                dtls_pin_store=self.dtls_pin_store,
            )
            # Let the camera HTTP calls force a token refresh on 21026
            # ("Please login again") and retry.
            device_client.set_token_refresh_cb(self.async_ensure_token)
            # And let them fetch an MQTT password on demand.  It is never
            # persisted (it rotates on every account login), so on a restart from
            # a stored token nothing has fetched one yet.
            device_client.set_mqtt_credential_refresh_cb(
                self.async_ensure_mqtt_credential
            )
            self._device_clients[_device.id] = device_client
            # Pre-warm the ICE config cache so stream open does not block on it.
            _spawn_bg(_prefetch_ice_config(device_client))

        # No discovery sweep for a camera (the light branch above starts it),
        # and deliberately NO update_ip_address() here, which is the one thing this
        # branch drops from upstream's version.  Cameras do not answer the
        # broadcast sweep; their LAN IP comes from the WebRTC signaling host
        # candidate (iceCandidateReq).  Pushing a swept IP would make the
        # inherited update_ip_address kick off a light-protocol login on
        # TCP:10000, which a camera accepts and then never answers.
        return device_client

    # CARRIED: drop when python-aidot#6 merges
    def _carry_active_color_mode(self, device_client: "DeviceClient") -> None:
        """Give RGBW+CCT bulbs - and only them - the PR #6 color-mode tracker.

        Upstream's ``DeviceClient.__init__`` binds its own module-global
        ``DeviceStatusData``, which has no ``active_color_mode``; subclassing or
        re-exporting the class cannot change what a plain upstream client
        constructs.  So the status object is explicitly reassigned after
        construction, which leaves the device client itself exactly upstream's.
        Safe here: upstream's ``get_device_client`` has just returned and,
        within this synchronous call, nothing else can hold a reference to the
        status it built.

        ``enable_rgbw`` is upstream's own RGBW+CCT capability flag (it sets
        ``enable_cct`` alongside it for Identity.RGBW), so plain CCT-only and
        dimmer-only devices are untouched and stay 100% upstream.
        """
        info = getattr(device_client, "info", None)
        if info is None or not getattr(info, "enable_rgbw", False):
            return
        status = getattr(device_client, "status", None)
        if status is None or isinstance(status, _CarriedStatusData):
            return  # already carried (get_device_client is called repeatedly)
        if type(status) is not _UpstreamDeviceStatusData:
            # Upstream started using its own subclass: leave it alone rather
            # than silently dropping whatever it added.  Warn, not debug - this
            # means RGBW+CCT bulbs lost the color-mode tracking and will report
            # a stale color, which is otherwise invisible at runtime.
            _LOGGER.warning(
                "active_color_mode: unexpected status class %s, not carried",
                type(status).__name__,
            )
            return
        carried = _CarriedStatusData()
        carried.__dict__.update(status.__dict__)
        device_client.status = carried

    # ---------------------------------------------------------------- #
    # discovery + teardown
    # ---------------------------------------------------------------- #

    def setup_discover(self) -> None:
        """Start the LAN discovery sweep (for lights) once login info is available.

        Called from the light branch of ``get_device_client``: the sweep's only
        consumers are light clients, and cameras ignore the broadcast.

        Replaces upstream's body rather than extending it: upstream builds its
        own ``Discover`` and starts it, with no camera gate.  Calling both would
        double-broadcast, so ``super().setup_discover()`` is deliberately not
        called.  Discovered addresses still land in the map upstream reads,
        ``self._discover.discovered_device`` (see discover.py).
        """
        if self.login_info.get(CONF_ID) is None:
            return
        if self._discover is not None:
            return

        def _discover_callback(dev_id: str, event: dict[str, str]) -> None:
            device_ip = event[CONF_IPADDRESS]
            device_client = self._device_clients.get(dev_id)
            if device_client is not None and not _is_camera(device_client):
                device_client.update_ip_address(device_ip)

        try:
            self._discover = CameraDiscover(self.login_info, _discover_callback)
            self._discover.start_repeat_broadcast()
        except RuntimeError:
            # No running event loop (sync construction); retried on next call.
            self._discover = None

    async def async_close(self) -> None:
        """Close the client and release resources."""
        if self._refresh_task is not None and not self._refresh_task.done():
            self._refresh_task.cancel()
        self._refresh_task = None
        if self._discover is not None:
            self._discover.close()
            self._discover = None
        # CARRIED: drop when upstream cancels its reconnect timer on close
        # Upstream's DeviceClient.reset() arms a delayed re-login whenever a
        # connection drops, and close() only sets its closed flag - which stops
        # reset() from arming a NEW one but never cancels the one already
        # ticking.  So a light re-opens its TCP connection about 45 seconds
        # after the account was closed, leaking a socket, a receive task and a
        # ping timer past integration unload.  Cameras are shielded by their own
        # async_login gate; plain upstream device clients are not.  Cancel
        # before super(), which clears the cache.
        #
        # Through cancel_pending_reconnect rather than a bare getattr, so the
        # handle's name (which upstream has renamed before) lives in _upstream
        # alone.
        for device_client in self._device_clients.values():
            try:
                cancel_pending_reconnect(device_client)
            except Exception:
                _LOGGER.debug("reconnect timer cancel failed", exc_info=True)
        # Upstream closes and clears the device clients.
        await super().async_close()
        # Close the account-shared persistent MQTT connection, if one was opened.
        # It is stashed on the shared login_info by the camera command/attr
        # paths; closing it here stops its background paho loop.
        pm = self._login_info.pop(LOGIN_INFO_PERSISTENT_MQTT_KEY, None)
        # Its watches first, or they would ask for another connection.
        watches = self._login_info.pop(LOGIN_INFO_ACCOUNT_WATCHES_KEY, None)
        if watches is not None:
            watches.close()
        # Drop the lock too, so the asyncio.Lock does not linger on the
        # account-shared login_info after close.
        self._login_info.pop(LOGIN_INFO_PERSISTENT_MQTT_LOCK_KEY, None)
        if pm is not None:
            try:
                pm.close()
            except Exception:
                _LOGGER.debug("persistent mqtt close failed", exc_info=True)

    def cleanup(self) -> None:
        """Sync entry point: fire-and-forget async_close()."""
        _spawn_bg(self.async_close())


# Back-compat alias: the CLI and integrations import ``AidotClient`` from the
# library's client module.  Rebinding the name here shadows the upstream class
# for importers of THIS module only; the base class above is bound to the real
# upstream one under its private alias.
AidotClient = CameraClient


# Only what docs/API-STABILITY.md actually promises. The three underscore names
# that used to be here are declared private by that document, and exporting them
# through `import *` contradicted it. They remain importable by name - the one
# consumer, tests/test_post_merge_hardening.py, imports _is_camera explicitly.
__all__ = [
    "AidotClient",
    "CameraClient",
]

"""Control for BLE-mesh devices that sit behind an AiDot mesh hub.

A BLE-mesh bulb has no IP of its own: it is reached by talking to its **hub**
(``type == "BleMesh_Hub"``) over the hub's local TCP:10000 control channel and
naming the child in the payload.  The wire format is the one
:mod:`aidot_cameras.camera.lan_control` already speaks - 8-byte header
(``magic 0x1EED`` + ``msgtype:int16`` + ``bodysize:int32``) over an AES-ECB JSON
body - with these differences, all read off the vendor app's own hub route
(H5 bundle, main chunk: the mesh-hub service and the TCP session's ``publish``):

* the socket, ``aesKey`` and login ``password`` are the **hub's**;
* the frame's ``deviceId`` is the hub (the session's device), ``payload.devId``
  names the child, ``payload.parentId`` the hub, and ``payload.password`` is the
  **child's** own;
* there is no ``payload.channel``: the app sends none on this route, and the hub
  relays onto the mesh because ``devId`` is not its own id.

A reply carries the request's ``seq`` and is matched on it.  The mesh is slow and
battery lights sleep, so a reply can arrive seconds late and after frames that
belong to something else; those other frames are never taken for the answer.

**Session policy.**  One connection per hub, held open with a heartbeat and
shared by every light behind it (see :class:`BleMeshHubSession` for why).

Nothing here is Home Assistant specific: it is the hub-relay transport plus the
cloud-record predicates needed to recognise which devices use it.

Lights are upstream's ground, so this is a carried override (docs/UPSTREAM.md)
and is built to be deleted: everything for mesh lights is in this one module,
nothing else in the package imports it (the account client only returns the
records it needs, on marked lines), and no camera behaviour depends on it.
"""

# CARRIED: drop when upstream's python-aidot controls lights behind a BleMesh_Hub

from __future__ import annotations

import asyncio
import ctypes
import json
import logging
import time
from collections.abc import Callable
from dataclasses import dataclass
from datetime import datetime
from functools import partial
from typing import Any, Optional

# Single source of truth for the local control wire format - the hub relay is the
# same framing as the direct-to-device channel, so it reuses those helpers rather
# than restating the header layout (and its frame-size cap) a second time.
from .camera.lan_control import _CONTROL_PORT, _pack, _read_frame
from .crypto import aes_decrypt, aes_encrypt

_LOGGER = logging.getLogger(__name__)

_CONNECT_TIMEOUT = 8.0
_READ_TIMEOUT = 8.0
_MAX_RETRIES = 3
_BACKOFF_S = 0.5
# The heartbeat: the app's TCP session asks for one every 10 s.
_PING_S = 10.0
_PING = {
    "service": "test",
    "method": "pingreq",
    "seq": "123456",
    "srcAddr": "123456",
    "payload": {},
}
# After the hub ends our connection: the first wait before taking it back, the
# longest, and how long a connection must last to count as undisturbed.
_RECONNECT_FIRST_S = 30.0
_RECONNECT_LONGEST_S = 300.0
_SETTLED_S = 60.0
# How long a hub that could not be reached is not dialled again: a scene with
# twenty lights behind a dead hub must fail once, not wait twenty times.
_UNREACHABLE_S = 5.0
# A light confirms a command with a frame of its own, up to 32 s after the ack
# (measured).  One that has not by then is asked; a read takes about 7 s.
_CONFIRM_S = 45.0
_STATE_READ_TIMEOUT = 15.0
# The cloud's record runs behind the hub: for this long after the hub's last word
# on a light, what the record says is left for the next one.
_CLOUD_LAG_S = 120.0

_seq_counter = 0


def _next_seq() -> str:
    """A seq no other request of this process has: two within one millisecond
    must not share one, since answers are matched on it."""
    global _seq_counter
    _seq_counter = (_seq_counter + 1) % 100000
    return "ha%05d%s" % (_seq_counter, str(int(time.time() * 1000))[-6:])


BLE_MESH_HUB_TYPE = "BleMesh_Hub"

# ``accessFlag`` bits of the cloud device record, as the vendor app names them.
# A light that is reached over the mesh carries one of these two.
ACCESS_APP_BLE_MESH = 4
ACCESS_HUB_BLE_MESH = 8


class BleMeshError(ConnectionError):
    """A hub-relayed control operation failed (connect, login, or protocol).

    A ``ConnectionError``, as upstream's light client raises for a light it
    cannot reach, so a consumer's handling of one covers the other.
    """


# --------------------------------------------------------------------------- #
# Cloud-record predicates
# --------------------------------------------------------------------------- #


def find_ble_mesh_hubs(devices: list[dict[str, Any]]) -> dict[str, dict[str, Any]]:
    """Return ``{hub_id: device}`` for every BLE-mesh hub in a cloud device list."""
    return {
        d["id"]: d
        for d in devices
        if d.get("type") == BLE_MESH_HUB_TYPE and d.get("id")
    }


def hub_id_of(device: dict[str, Any]) -> str:
    """Return the id of the hub a device sits behind, or ``""`` if it is direct.

    The cloud record is not consistent about which field carries this:
    ``directGateway`` is the documented one, but ``parentId`` is populated on some
    firmware.  A device that is not proxied reports both as ``""`` and sets
    ``directId`` to its own id, so an empty result here means "talks for itself".
    """
    for key in ("directGateway", "parentId"):
        value = device.get(key)
        if value and value != device.get("id"):
            return str(value)
    return ""


def is_ble_mesh_child(device: dict[str, Any], hubs: dict[str, dict[str, Any]]) -> bool:
    """True when ``device`` must be driven through one of ``hubs``.

    Requires both that the record points at a known hub **and** that it is a
    mesh device: a mesh ``accessFlag`` bit (what the vendor app routes on) or
    mesh addressing (``bleMeshDeviceKey`` / ``bleMeshAddr``).  The corroboration
    matters: a hub id alone also appears on Zigbee children and on records that
    merely share a house, and building a mesh client for one of those produces a
    device that accepts commands and silently controls nothing.
    """
    if hub_id_of(device) not in hubs:
        return False
    if _as_int(device.get("accessFlag"), 0) & (
        ACCESS_APP_BLE_MESH | ACCESS_HUB_BLE_MESH
    ):
        return True
    return bool(device.get("bleMeshDeviceKey")) or bool(device.get("bleMeshAddr"))


def mesh_light_records(
    devices: list[dict[str, Any]], skipped: list[dict[str, Any]]
) -> list[tuple[dict[str, Any], dict[str, Any]]]:
    """``(light, its hub)`` for every mesh light of an account.

    ``devices`` is the list ``async_get_all_device`` returns, which has the
    hubs; ``skipped`` is ``skipped_devices`` of the same answer, which has the
    lights (they have no key of their own, so the list leaves them out).
    Only lights: a hub also relays for sensors and remotes, and those are not
    driven from here.
    """
    hubs = find_ble_mesh_hubs(devices)
    return [
        (device, hubs[hub_id_of(device)])
        for device in skipped
        if device.get("type") == "light" and is_ble_mesh_child(device, hubs)
    ]


# --------------------------------------------------------------------------- #
# Device state
# --------------------------------------------------------------------------- #


@dataclass
class BleMeshDeviceInfo:
    """Static description of a mesh device, derived from its cloud record."""

    dev_id: str
    model_id: str
    mac: str
    name: str
    hw_version: Optional[str] = None
    firmware_version: Optional[str] = None
    enable_rgbw: bool = False
    enable_cct: bool = False
    cct_min: int = 2700
    cct_max: int = 6500


@dataclass
class BleMeshDeviceStatus:
    """Last-known state of a mesh device.

    Seeded from the cloud record, advanced by each command the hub accepts, and
    corrected by the state frames the hub sends by itself while a connection is
    open.  A read through the hub takes seconds on a sleeping battery light, so
    nothing here polls the mesh.
    """

    online: bool = True
    on: bool = False
    dimming: int = 255
    cct: int = 2700
    rgbw: tuple[int, int, int, int] = (0, 0, 0, 0)
    # "cct" or "rgbw" once a command or a state frame has said which of the two
    # is showing; None while only a record with both is known.
    active_color_mode: Optional[str] = None
    # Solar and battery lights; None on a light that reports none of it.
    battery: Optional[int] = None
    charging: Optional[bool] = None
    mesh_rssi: Optional[int] = None


def _unpack_rgbw(raw: Any) -> tuple[int, int, int, int]:
    """Split a packed RGBW int into components.

    The cloud sends this as a *signed* 32-bit value, so any colour with the red
    channel above 0x7F arrives negative; masking through ``c_uint32`` first is
    what keeps those from shifting into nonsense.
    """
    packed = ctypes.c_uint32(_as_int(raw, 0)).value
    return (
        (packed >> 24) & 0xFF,
        (packed >> 16) & 0xFF,
        (packed >> 8) & 0xFF,
        packed & 0xFF,
    )


def _pack_rgbw(rgbw: tuple[int, int, int, int]) -> int:
    """Pack RGBW components into the signed 32-bit int the wire format expects."""
    packed = (
        ((rgbw[0] & 0xFF) << 24)
        | ((rgbw[1] & 0xFF) << 16)
        | ((rgbw[2] & 0xFF) << 8)
        | (rgbw[3] & 0xFF)
    )
    return ctypes.c_int32(packed).value


# --------------------------------------------------------------------------- #
# Hub session
# --------------------------------------------------------------------------- #


class BleMeshHubSession:
    """The one connection to a mesh hub, held open, shared by its lights.

    Held open because that is how state arrives: the hub acks a command at
    once, before the light has heard it, and the light's own confirmation comes
    later as a frame the hub sends by itself - up to a minute later for a
    sleeping battery light.  A light that changes by itself (a solar light
    switching off in daylight) is reported the same way.  The app does the
    same, with a heartbeat.

    The hub allows ONE session: a second login ends the first at once (seen on
    an LK.Mini_hub.A000026).  So a connection the hub ended is not rebuilt in a
    hurry - that would take it back from the phone app again and again - but a
    command always connects, because the user asked for something now.
    """

    def __init__(
        self,
        hub_id: str,
        hub_ip: str,
        aes_key: bytes,
        user_id: str,
        hub_password: str,
    ) -> None:
        self.hub_id = hub_id
        self.hub_ip = hub_ip
        self._key = aes_key
        self._user_id = user_id
        self._password = hub_password
        self._lock = asyncio.Lock()
        self._reader: Optional[asyncio.StreamReader] = None
        self._writer: Optional[asyncio.StreamWriter] = None
        self._asc = 1
        self._read_lock = asyncio.Lock()
        self._listeners: list[tuple[Any, Any]] = []
        self._pending: dict[str, asyncio.Future] = {}
        self._reader_task: Optional[asyncio.Task] = None
        self._ping_task: Optional[asyncio.Task] = None
        self._keep_task: Optional[asyncio.Task] = None
        self._keep_open = False
        self._last_frame = 0.0
        self._connected_at = 0.0
        self._retry_s = _RECONNECT_FIRST_S
        self._unreachable_until = 0.0
        self._closed = False

    @property
    def connected(self) -> bool:
        return self._writer is not None and not self._writer.is_closing()

    @property
    def in_use(self) -> bool:
        """Whether any light listens here."""
        return bool(self._listeners)

    def add_listener(self, listener: Any, on_connect: Any = lambda: None) -> Any:
        """Call ``listener(dev_id, attr)`` for a state frame the hub sends by
        itself, and ``on_connect()`` each time the connection is made: what was
        said before it was not heard.  Returns a function that removes both.
        """
        entry = (listener, on_connect)
        self._listeners.append(entry)

        def remove() -> None:
            if entry in self._listeners:
                self._listeners.remove(entry)

        return remove

    def _notify(self, frame: dict[str, Any]) -> None:
        """Hand a frame the hub sent by itself to the listeners.

        A ``*Resp`` is an answer to some request, ours or an earlier one, and
        is not state to be trusted here: a read of several attributes comes
        back with every value under the first name.
        """
        if str(frame.get("method") or "").endswith("Resp"):
            return
        payload = frame.get("payload") or {}
        dev_id, attr = payload.get("devId"), payload.get("attr")
        if not dev_id or not isinstance(attr, dict) or not attr:
            return
        for listener, _ in list(self._listeners):
            try:
                listener(str(dev_id), attr)
            except Exception:  # a consumer's fault must not end the reader
                _LOGGER.debug(
                    "mesh hub %s: listener failed", self.hub_id, exc_info=True
                )

    async def async_keep_open(self) -> None:
        """Connect now and stay connected, so state is heard without a command.

        Never raises: a hub that cannot be reached is tried again later.  Once
        is enough: every light behind the hub asks, and on a hub that does not
        answer each would otherwise wait out its own connect.
        """
        if self._keep_open:
            return
        self._keep_open = True
        try:
            async with self._lock:
                await self._ensure_connected()
        except BleMeshError:
            _LOGGER.debug("mesh hub %s: not reachable yet", self.hub_id, exc_info=True)
            self._reconnect_later()
        except BaseException:  # cancelled: nothing is being kept open
            self._keep_open = False
            raise

    async def async_send_attributes(
        self, dev_id: str, attr: dict[str, Any], dev_password: str = ""
    ) -> bool:
        """Relay one ``setDevAttrReq`` to ``dev_id``; True when the hub acks it.

        ``dev_password`` is the child's own ``password`` from its cloud record.
        The ack says the hub took the command, not that the light has acted:
        that is the state frame that follows.
        """
        async with self._lock:
            attempt = 0
            while True:
                # Only a connection that broke is worth another try; a hub that
                # cannot be reached raises here.
                await self._ensure_connected()
                try:
                    return await self._set_attr(dev_id, attr, dev_password)
                except OSError as exc:
                    # As the reader would: a held connection is taken back even
                    # when the next try fails too.
                    self._lost(self._reader, exc)
                    attempt += 1
                    if attempt == _MAX_RETRIES:
                        raise BleMeshError(
                            f"{self.hub_id}: relay to {dev_id} failed: {exc!r}"
                        ) from exc
                    await asyncio.sleep(_BACKOFF_S * attempt)

    async def async_read(
        self,
        dev_id: str,
        name: str,
        dev_password: str = "",
        unless: Callable[[], bool] = lambda: False,
    ) -> Optional[int]:
        """Ask ``dev_id`` for ONE attribute; None when it gives no number.

        The app's ``getDevAttrReq`` on the hub route.  One at a time, and one
        attribute each: the hub answers a read of several with every value under
        the first name.  Never connects, and does not hold up a command.
        ``unless`` is asked when its turn comes, minutes later behind many
        lights: a read that is no longer needed would wake the light for nothing.
        """
        async with self._read_lock:
            if not self.connected or unless():
                return None
            try:
                frame = await self._request(
                    "getDevAttrReq", dev_id, [name], dev_password, _STATE_READ_TIMEOUT
                )
            except OSError:
                return None
        if frame is None or (frame.get("ack") or {}).get("code") not in (None, 200):
            return None
        attr = (frame.get("payload") or {}).get("attr")
        return _numbers(attr).get(name) if isinstance(attr, dict) else None

    # -- connection lifecycle ---------------------------------------------- #

    async def _ensure_connected(self) -> None:
        """Connect if need be; ``BleMeshError`` when the hub cannot be reached."""
        if self._closed:
            # A command that was waiting its turn must not take the hub back.
            raise BleMeshError(f"{self.hub_id}: closed")
        if self.connected:
            return
        loop = asyncio.get_running_loop()
        if loop.time() < self._unreachable_until:
            raise BleMeshError(f"{self.hub_id}: the hub did not answer just now")
        while True:
            target = (self.hub_ip, self._key, self._password)
            try:
                await self._connect_and_login()
                return
            except (OSError, asyncio.IncompleteReadError) as exc:
                if target != (self.hub_ip, self._key, self._password):
                    continue  # it moved while it was dialled at the old address
                self._unreachable_until = loop.time() + _UNREACHABLE_S
                if isinstance(exc, BleMeshError):
                    raise
                raise BleMeshError(
                    f"{self.hub_id}: cannot be reached: {exc!r}"
                ) from exc

    def move_to(self, hub_ip: str, aes_key: bytes, hub_password: str) -> None:
        """Follow a hub whose address or credentials changed (a DHCP move, the
        hub paired again).

        In place, so the lights listening here go on listening.  The app dials
        the hub's current address the same way.
        """
        if (hub_ip, aes_key, hub_password) == (self.hub_ip, self._key, self._password):
            return
        self.hub_ip, self._key, self._password = hub_ip, aes_key, hub_password
        self._lost(self._reader, ConnectionResetError("the hub moved"))
        self._unreachable_until = 0.0
        self._retry_s = _RECONNECT_FIRST_S
        # A reconnect may be sleeping out its wait for the old address.
        if self._keep_task is not None:
            self._keep_task.cancel()
            self._keep_task = None
        self._reconnect_later(at_once=True)

    async def _connect_and_login(self) -> None:
        target = hub_ip, key, password = self.hub_ip, self._key, self._password
        reader, writer = await asyncio.wait_for(
            asyncio.open_connection(hub_ip, _CONTROL_PORT),
            timeout=_CONNECT_TIMEOUT,
        )
        # Only a connection that is logged in becomes the session's: a login
        # that is cancelled half way (a service call given up on) must not
        # leave one behind that looks open and that nothing reads.
        try:
            asc = await self._login(reader, writer, key, password)
            if target != (self.hub_ip, self._key, self._password):
                raise BleMeshError(f"{self.hub_id}: the hub moved during login")
        except BaseException:
            writer.close()
            raise
        self._reader, self._writer, self._asc = reader, writer, asc
        loop = asyncio.get_running_loop()
        self._last_frame = self._connected_at = loop.time()
        self._reader_task = loop.create_task(self._read_frames(reader))
        self._ping_task = loop.create_task(self._ping(writer))
        for _, on_connect in list(self._listeners):
            on_connect()

    async def _login(
        self,
        reader: asyncio.StreamReader,
        writer: asyncio.StreamWriter,
        key: bytes,
        password: str,
    ) -> int:
        """Log in to the hub; returns the next ``ascNumber`` to use."""
        msg = {
            "service": "device",
            "method": "loginReq",
            "seq": str(int(time.time() * 1000))[-9:],
            "srcAddr": self._user_id,
            "deviceId": self.hub_id,
            "payload": {
                "userId": self._user_id,
                "password": password,
                "timestamp": datetime.now().strftime("%Y-%m-%d %H:%M:%S.000"),
                "ascNumber": 1,
            },
        }
        writer.write(_pack(1, aes_encrypt(json.dumps(msg).encode(), key)))
        await writer.drain()
        try:
            resp = json.loads(
                aes_decrypt(await _read_frame(reader, _READ_TIMEOUT), key)
            )
        except Exception as exc:
            # A host that cannot answer with something our hub key decrypts is not
            # the hub. Surfacing that distinctly matters because the hub's IP comes
            # from an unauthenticated cloud "properties" field that can go stale
            # onto whatever else now holds the address.
            raise BleMeshError(
                f"{self.hub_id}: login response undecryptable (wrong host?)"
            ) from exc
        ack = (resp.get("ack") or {}).get("code")
        # Required, as on the direct channel: our own request sent back by a host
        # without the key has none.
        if ack != 200:
            raise BleMeshError(f"{self.hub_id}: login rejected ack={ack}")
        return _as_int((resp.get("payload") or {}).get("ascNumber"), 1) + 1

    async def _read_frames(self, reader: asyncio.StreamReader) -> None:
        """Read until the connection ends: answers to their waiters by seq,
        everything else to the listeners."""
        try:
            while True:
                raw = await _read_frame(reader, None)  # type: ignore[arg-type]
                self._last_frame = asyncio.get_running_loop().time()
                try:
                    frame = json.loads(aes_decrypt(raw, self._key))
                except Exception:
                    _LOGGER.debug("mesh hub %s: unreadable frame", self.hub_id)
                    continue
                if not isinstance(frame, dict) or frame.get("service") == "test":
                    continue  # the heartbeat's answer
                waiter = self._pending.get(str(frame.get("seq")))
                if waiter is not None:
                    if not waiter.done():
                        waiter.set_result(frame)
                    continue
                self._notify(frame)
        except Exception as exc:
            self._lost(reader, exc)

    def _lost(self, reader: Optional[asyncio.StreamReader], exc: BaseException) -> None:
        """The hub ended the connection ``reader`` belongs to."""
        if reader is None or reader is not self._reader:
            return  # no connection, or an old one already replaced
        lived = asyncio.get_running_loop().time() - self._connected_at
        _LOGGER.debug(
            "mesh hub %s: connection ended after %.0f s (%r)", self.hub_id, lived, exc
        )
        writer, self._writer, self._reader = self._writer, None, None
        if self._ping_task is not None:
            self._ping_task.cancel()
            self._ping_task = None
        self._reader_task = None
        for waiter in self._pending.values():
            if not waiter.done():
                waiter.set_exception(ConnectionResetError("mesh hub closed"))
        if writer is not None:
            writer.close()
        # Ended soon after it began: something else logged in to the hub (the
        # phone app).  Leave it the hub for longer each time.
        if lived >= _SETTLED_S:
            self._retry_s = _RECONNECT_FIRST_S
        else:
            self._retry_s = min(self._retry_s * 2, _RECONNECT_LONGEST_S)
        self._reconnect_later()

    def _reconnect_later(self, *, at_once: bool = False) -> None:
        if not self._keep_open or (
            self._keep_task is not None and not self._keep_task.done()
        ):
            return
        self._keep_task = asyncio.get_running_loop().create_task(
            self._reconnect(0.0 if at_once else self._retry_s)
        )

    async def _reconnect(self, wait_s: float) -> None:
        while self._keep_open and not self.connected:
            await asyncio.sleep(wait_s)
            if not self._keep_open or self.connected:
                return
            try:
                async with self._lock:
                    await self._ensure_connected()
            except BleMeshError:
                wait_s = self._retry_s
                self._retry_s = min(self._retry_s * 2, _RECONNECT_LONGEST_S)

    def _ping_frame(self) -> bytes:
        return _pack(2, aes_encrypt(json.dumps(_PING).encode(), self._key))

    async def _ping(self, writer: asyncio.StreamWriter) -> None:
        """The heartbeat of upstream's light client and of the app; a hub that
        has said nothing for three of them is taken for gone."""
        frame = self._ping_frame()
        while True:
            await asyncio.sleep(_PING_S)
            if asyncio.get_running_loop().time() - self._last_frame > 3 * _PING_S:
                self._lost(self._reader, TimeoutError("no heartbeat answer"))
                return
            try:
                writer.write(frame)
                await writer.drain()
            except OSError:
                return  # the reader reports the loss

    async def _set_attr(
        self, dev_id: str, attr: dict[str, Any], dev_password: str
    ) -> bool:
        sent_at = asyncio.get_running_loop().time()
        frame = await self._request(
            "setDevAttrReq", dev_id, attr, dev_password, _READ_TIMEOUT
        )
        if frame is None:
            if self._last_frame < sent_at and self._reader is not None:
                # Not even the heartbeat sent with it was answered: the hub is
                # gone, and whoever is waiting behind this need not find out too.
                self._lost(self._reader, TimeoutError("no answer to anything"))
                self._unreachable_until = (
                    asyncio.get_running_loop().time() + _UNREACHABLE_S
                )
            return False
        # Ours, but only an answer to a set that names no refusal is an ack.
        return frame.get("method") == "setDevAttrResp" and (frame.get("ack") or {}).get(
            "code"
        ) in (None, 200)

    async def _request(
        self, method: str, dev_id: str, attr: Any, dev_password: str, timeout: float
    ) -> Optional[dict[str, Any]]:
        """Send one request and wait for the frame with its seq, whatever
        arrives before it; None when there is none in time."""
        writer = self._writer
        if writer is None:
            raise ConnectionResetError("mesh hub closed")
        seq = _next_seq()
        msg = {
            "method": method,
            "service": "device",
            "srcAddr": "0." + self._user_id,
            "seq": seq,
            "tst": int(time.time() * 1000),
            "payload": {
                "devId": dev_id,
                "parentId": self.hub_id,
                "userId": self._user_id,
                "password": dev_password,
                "attr": attr,
                "ascNumber": self._asc,
            },
            "deviceId": self.hub_id,
        }
        self._asc += 1
        waiter: asyncio.Future = asyncio.get_running_loop().create_future()
        self._pending[seq] = waiter
        try:
            writer.write(
                _pack(1, aes_encrypt(json.dumps(msg).encode(), self._key))
                + self._ping_frame()
            )
            await writer.drain()
            try:
                frame = await asyncio.wait_for(waiter, timeout)
            except TimeoutError:
                return None
        finally:
            self._pending.pop(seq, None)
        new_asc = (frame.get("payload") or {}).get("ascNumber")
        if isinstance(new_asc, int):
            self._asc = max(self._asc, new_asc + 1)
        return frame

    async def async_close(self) -> None:
        """Close the hub connection and stay closed."""
        self._closed, self._keep_open = True, False
        if self._keep_task is not None:
            self._keep_task.cancel()
            self._keep_task = None
        async with self._lock:
            await self._close()

    async def _close(self) -> None:
        writer, self._writer, self._reader = self._writer, None, None
        for task in (self._reader_task, self._ping_task):
            if task is not None:
                task.cancel()
        self._reader_task = self._ping_task = None
        if writer is None:
            return
        try:
            writer.close()
            await writer.wait_closed()
        except Exception:  # teardown is best-effort
            pass


_HUB_SESSIONS: dict[str, BleMeshHubSession] = {}


def get_hub_session(
    hub_id: str, hub_ip: str, aes_key: bytes, user_id: str, hub_password: str
) -> BleMeshHubSession:
    """Return the process-wide session for a hub, creating it on first use.

    Keyed by hub id; a changed address moves the session, with its listeners.
    """
    session = _HUB_SESSIONS.get(hub_id)
    if session is not None:
        session.move_to(hub_ip, aes_key, hub_password)
    else:
        session = BleMeshHubSession(hub_id, hub_ip, aes_key, user_id, hub_password)
        _HUB_SESSIONS[hub_id] = session
    return session


# --------------------------------------------------------------------------- #
# Per-device client
# --------------------------------------------------------------------------- #


class BleMeshGatewayClient:
    """Drives one BLE-mesh light by relaying commands through its hub.

    Shaped to match the attribute surface the device clients expose (``info``,
    ``status``, ``on_status_update``) so a consumer can treat it as one more
    client flavour rather than a special case.
    """

    def __init__(
        self,
        device: dict[str, Any],
        hub_device: dict[str, Any],
        user_id: str,
    ) -> None:
        self.device_id: str = device.get("id") or ""
        if not self.device_id:
            raise BleMeshError("mesh device record has no id")

        self._hub_id: str = hub_device.get("id") or ""
        self._hub_ip: str = (hub_device.get("properties") or {}).get("ipAddress") or ""
        if not self._hub_id:
            raise BleMeshError(f"{self.device_id}: hub record has no id")
        if not self._hub_ip:
            raise BleMeshError(f"{self.device_id}: hub {self._hub_id} has no ipAddress")

        key = _hub_key(hub_device)
        if key is None:
            raise BleMeshError(f"{self.device_id}: hub {self._hub_id} has no aesKey")
        self._key = key
        self._hub_password: str = hub_device.get("password") or ""
        self._dev_password: str = device.get("password") or ""
        self._user_id = user_id

        # The account list fetches product metadata only for the devices it
        # returns, so what a light can do is read off what it reports.
        reported = device.get("properties") or {}
        self.info = BleMeshDeviceInfo(
            dev_id=self.device_id,
            model_id=device.get("modelId") or "unknown",
            mac=device.get("mac") or "",
            name=device.get("name") or "",
            hw_version=device.get("hardwareVersion"),
            firmware_version=device.get("firmwareVersion") or None,
            enable_rgbw="RGBW" in reported,
            enable_cct="CCT" in reported,
        )

        self.on_status_update: Any = None
        # The cloud's last word, to tell what it has learned since.
        self._cloud = _numbers(reported)
        self.status = BleMeshDeviceStatus(online=device.get("online") is not False)
        self._apply_attr(self._cloud, sets_mode=False)
        # When the hub last said each attribute, whether the light itself has
        # reported since the last cloud record, what it was told by a command
        # and has not confirmed, and what it may have changed unheard.
        self._said_at: dict[str, float] = {}
        self._reported = False
        self._commanded: dict[str, int] = {}
        self._confirm_by = 0.0
        self._missed: set[str] = set()
        self._closed = False
        self._check_task: Optional[asyncio.Task] = None
        # From the start, not from the first command: the hub reports a light
        # that changes by itself, and a command's effect after its ack.
        self._remove_listener: Any = None
        self._listening_on: Optional[BleMeshHubSession] = None
        self._keep_open = False
        self._hub_task: Optional[asyncio.Task] = None
        self._hub_session()

    @property
    def hub_id(self) -> str:
        return self._hub_id

    def update_hub(self, hub_device: dict[str, Any]) -> None:
        """Take the hub's address and credentials from a fresh cloud record.

        What the record leaves out is kept: a hub that is offline may be listed
        without an address, and that is no reason to forget the last one.  A
        light that was moved to another hub takes everything from that one.
        """
        if self._closed:
            return
        hub_id = hub_device.get("id") or self._hub_id
        address = (hub_device.get("properties") or {}).get("ipAddress")
        key = _hub_key(hub_device)
        if hub_id != self._hub_id:
            if not address or key is None:
                return
            self._hub_id = hub_id
            self._hub_password = ""
        self._hub_ip = address or self._hub_ip
        self._key = key or self._key
        self._hub_password = hub_device.get("password") or self._hub_password
        self._hub_session()

    def _hub_session(self) -> BleMeshHubSession:
        """The hub's session, with this light listening on it.

        When that is another one than before (the light was moved to another
        hub), the first is let go and the new one held open in its place.
        """
        if self._closed:
            raise BleMeshError(f"{self.device_id}: closed")
        session = get_hub_session(
            self._hub_id, self._hub_ip, self._key, self._user_id, self._hub_password
        )
        if session is not self._listening_on:
            unused = self._stop_listening()
            if unused is not None or self._keep_open:
                self._hub_task = asyncio.get_running_loop().create_task(
                    self._change_hubs(unused, session)
                )
            self._remove_listener = session.add_listener(
                self._on_hub_frame, self._connected
            )
            self._listening_on = session
        return session

    async def async_keep_open(self) -> None:
        """Hold the hub connection open so this light's state is heard."""
        if self._closed:
            return
        session = self._hub_session()
        self._keep_open = True
        await session.async_keep_open()

    async def _change_hubs(
        self, unused: Optional[BleMeshHubSession], session: BleMeshHubSession
    ) -> None:
        if unused is not None:
            await unused.async_close()
        if self._keep_open:
            await session.async_keep_open()

    def _on_hub_frame(self, dev_id: str, attr: dict[str, Any]) -> None:
        """Take a state frame the hub sent by itself, when it is about this light."""
        if dev_id == self.device_id:
            self._light_said(attr)

    def _light_said(self, attr: dict[str, Any], *, asked: bool = False) -> None:
        """State from the light itself: it is awake, whatever the cloud said.

        ``asked``: it is the answer to a read made just now.  Any other frame may
        be older than the last command: a sleeping light answers a question from
        before it 20 s later (measured).  So what contradicts the command is left
        out until the light has had time to act; then the light is asked.  The
        app does the same for 5 s.
        """
        now = time.monotonic()
        said = _numbers(attr)
        for name in self._commanded.keys() & said.keys():
            # Modulo 32 bits: a colour may come back signed or not.
            as_told = not (said[name] - self._commanded[name]) & 0xFFFFFFFF
            if as_told or asked or now >= self._confirm_by:
                del self._commanded[name]
                if as_told and name != "OnOff" and "OnOff" not in said:
                    # It was told to be on in the same command.
                    self._commanded.pop("OnOff", None)
            else:
                del said[name]
        self._missed -= said.keys()
        self._said_at.update(dict.fromkeys(said, now))
        self._reported = self.status.online = True
        self._apply_attr(said, sets_mode=True)

    def _since_said(self, name: str) -> float:
        """Seconds since the hub last said this attribute of the light."""
        return time.monotonic() - self._said_at.get(name, float("-inf"))

    def _check_later(self, delay_s: float) -> None:
        """Ask the light whether it is on, unless it says so by itself first."""
        self._cancel_check()
        self._check_task = asyncio.get_running_loop().create_task(self._check(delay_s))

    def _cancel_check(self) -> None:
        if self._check_task is not None:
            self._check_task.cancel()
            self._check_task = None

    def _connected(self) -> None:
        """A light that changed while there was no connection was not heard."""
        self._missed = {"OnOff", "Dimming"}
        self._check_later(0.0)

    def _settled(self, name: str) -> bool:
        """Whether there is nothing to ask the light about this attribute."""
        return name not in self._missed and name not in self._commanded

    async def _check(self, delay_s: float) -> None:
        await asyncio.sleep(delay_s)
        session = self._listening_on
        if session is None or not self.status.online:
            return  # asleep: it reports when it wakes
        for name in ("OnOff", "Dimming", "CCT", "RGBW"):
            if self._settled(name):
                continue
            if name != "OnOff" and not self.status.on:
                return  # a light that is off answers for OnOff alone
            value = await session.async_read(
                self.device_id,
                name,
                self._dev_password,
                unless=partial(self._settled, name),
            )
            if value is None:
                if self._settled(name):
                    continue  # it said so by itself meanwhile
                return
            if not self._settled(name):
                self._light_said({name: value}, asked=True)

    def _stop_listening(self) -> Optional[BleMeshHubSession]:
        """Leave the hub's session; returns it when no light is left on it."""
        self._cancel_check()
        session, self._listening_on = self._listening_on, None
        remove, self._remove_listener = self._remove_listener, None
        if session is None or remove is None:
            return None
        remove()
        if session.in_use:
            return None
        if _HUB_SESSIONS.get(session.hub_id) is session:
            del _HUB_SESSIONS[session.hub_id]
        return session

    async def async_close(self) -> None:
        """Stop for good, and let go of the hub when no other light is on it: a
        hub serves one client at a time."""
        self._closed, self._keep_open = True, False
        unused = self._stop_listening()
        if unused is not None:
            await unused.async_close()

    # -- commands ----------------------------------------------------------- #

    async def async_set_attributes(self, attr: dict[str, Any]) -> bool:
        """Relay ``attr`` (on-the-wire keys) and advance the optimistic status.

        Raises ``BleMeshError`` when the hub refuses it or does not answer, as
        upstream's light client raises for a light it cannot command: a caller
        that looks at no result must not take it for done.
        """
        session = self._hub_session()
        acked = await session.async_send_attributes(
            self.device_id, attr, self._dev_password
        )
        if not acked:
            raise BleMeshError(
                f"{self.device_id}: hub {self._hub_id} did not accept "
                f"or answer {sorted(attr)}"
            )
        # Only after an ack: a command the hub dropped must not leave a state
        # the light never reached.
        now = time.monotonic()
        self._said_at.update(dict.fromkeys(attr, now))
        told = _numbers(attr)
        # Beside what an earlier command set (a colour, then a brightness), but
        # only one of the two colour registers shows.
        for one, other in (("CCT", "RGBW"), ("RGBW", "CCT")):
            if one in told:
                self._commanded.pop(other, None)
        self._commanded.update(told)
        self._confirm_by = now + _CONFIRM_S
        self._apply_attr(attr, sets_mode=True)
        # The ack is the hub's; the light may be asleep or out of reach.
        self._check_later(_CONFIRM_S)
        return True

    def _apply_attr(self, raw: dict[str, Any], *, sets_mode: bool) -> None:
        """Fold wire attributes into ``status`` and say so.

        ``sets_mode``: whether a colour register on its own says which of the
        two is showing.  It does in a command and in what the light reports (the
        app's rule), not in a cloud record, which always holds both.
        """
        attr = _numbers(raw)
        if "OnOff" in attr:
            self.status.on = attr["OnOff"] == 1
        if "Dimming" in attr:
            self.status.dimming = _pct_to_255(attr["Dimming"])
        if "CCT" in attr:
            self.status.cct = attr["CCT"] or self.status.cct
        if "RGBW" in attr:
            self.status.rgbw = _unpack_rgbw(attr["RGBW"])
        if "Battery_remaining" in attr:
            self.status.battery = attr["Battery_remaining"]
        if "chargeState" in attr:
            self.status.charging = attr["chargeState"] != 0
        if "meshNetRssi" in attr:
            self.status.mesh_rssi = attr["meshNetRssi"]
        cct, rgbw = bool(attr.get("CCT")), bool(attr.get("RGBW"))
        if sets_mode and cct != rgbw:
            self.status.active_color_mode = "cct" if cct else "rgbw"
        if self.on_status_update:
            self.on_status_update(self.status)

    async def async_turn_on(self) -> bool:
        return await self.async_set_attributes({"OnOff": 1})

    async def async_turn_off(self) -> bool:
        return await self.async_set_attributes({"OnOff": 0})

    async def async_set_brightness(self, brightness: int) -> bool:
        """Set brightness from a 0-255 value (the wire field is 0-100)."""
        return await self.async_set_attributes(
            {"OnOff": 1, "Dimming": _255_to_pct(brightness)}
        )

    async def async_set_cct(self, cct: int) -> bool:
        clamped = max(self.info.cct_min, min(self.info.cct_max, int(cct)))
        return await self.async_set_attributes({"OnOff": 1, "CCT": clamped})

    async def async_set_rgbw(self, rgbw: tuple[int, int, int, int]) -> bool:
        return await self.async_set_attributes({"OnOff": 1, "RGBW": _pack_rgbw(rgbw)})

    def update_status_from_device(self, device: dict[str, Any]) -> None:
        """Take what a fresh cloud record says that the last one did not.

        The cloud runs behind the hub, whose frames and acks are also in
        ``status``: a value it merely repeats would undo a newer one, and so
        would one that was written just before the hub's last word.  Only what a
        command set and the light never confirmed gives way to the cloud's value.
        A light that has reported since the last record is not offline because
        one says so.
        """
        was_online = self.status.online
        online = device.get("online")
        if online or (online is False and not self._reported):
            self.status.online = bool(online)
        self._reported = False
        self.info.firmware_version = (
            device.get("firmwareVersion") or self.info.firmware_version
        )
        props = {
            name: value
            for name, value in _numbers(device.get("properties")).items()
            if self._since_said(name) > _CLOUD_LAG_S
        }
        news = {
            name: value
            for name, value in props.items()
            if name in self._commanded or self._cloud.get(name) != value
        }
        for name in props:
            self._commanded.pop(name, None)
        self._cloud.update(props)
        if news or self.status.online != was_online:
            self._apply_attr(news, sets_mode=False)


_NUMBERS = (
    "OnOff",
    "Dimming",
    "CCT",
    "RGBW",
    "Battery_remaining",
    "chargeState",
    "meshNetRssi",
)


def _numbers(attr: Any) -> dict[str, int]:
    """The attributes used here that hold a number; a blank one is left out, so
    that the last value known stays."""
    found: dict[str, int] = {}
    for name in _NUMBERS:
        try:
            found[name] = int((attr or {})[name])
        except (KeyError, TypeError, ValueError):
            pass
    return found


def _hub_key(hub_device: dict[str, Any]) -> Optional[bytes]:
    """The hub's AES key from its cloud record, or None when it has none."""
    aes = hub_device.get("aesKey") or []
    key_str = aes[0] if isinstance(aes, list) and aes else aes
    if not key_str:
        return None
    return str(key_str).encode()[:16].ljust(16, b"\0")


def _as_int(value: Any, default: int) -> int:
    try:
        return int(value)
    except (TypeError, ValueError):
        return default


def _pct_to_255(value: Any) -> int:
    """0-100 wire percentage -> 0-255, clamped."""
    pct = max(0, min(100, _as_int(value, 100)))
    return round(pct * 255 / 100)


def _255_to_pct(value: Any) -> int:
    """0-255 -> 0-100 wire percentage, clamped to a minimum of 1.

    Rounding 1-2/255 down to 0% would send "off" on a brightness command, which
    reads as the light ignoring the slider.
    """
    raw = max(0, min(255, _as_int(value, 255)))
    return max(1, round(raw * 100 / 255))

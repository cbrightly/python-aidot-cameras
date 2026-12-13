"""Unit tests for aidot_cameras.discover.

The networking (datagram endpoints, broadcast timers) is left to the live path;
what is exercised here is the logic that decides WHERE to broadcast and what to
do with a received packet: per-interface enumeration and its fallbacks, the
split-log packet handler, and the per-account discovered-address map.
"""

import asyncio
import errno
import json
import subprocess
from unittest import mock

import pytest


from aidot_cameras import discover
from aidot_cameras.crypto import aes_encrypt

_SWEEP_KEY = bytearray(b"T54uednca587".ljust(32, b"\x00"))


# -- _resolve_tool -----------------------------------------------------------


def test_resolve_tool_prefers_path(monkeypatch):
    monkeypatch.setattr(discover.shutil, "which", lambda n: "/usr/bin/ip")
    assert discover._resolve_tool("ip", "/sbin/ip") == "/usr/bin/ip"


def test_resolve_tool_falls_back_to_absolute_path(monkeypatch):
    monkeypatch.setattr(discover.shutil, "which", lambda n: None)
    monkeypatch.setattr(discover.os.path, "exists", lambda p: p == "/sbin/ip")
    assert discover._resolve_tool("ip", "/sbin/ip") == "/sbin/ip"


def test_resolve_tool_returns_none_when_missing(monkeypatch):
    monkeypatch.setattr(discover.shutil, "which", lambda n: None)
    monkeypatch.setattr(discover.os.path, "exists", lambda p: False)
    assert discover._resolve_tool("ip", "/sbin/ip") is None


# -- _get_broadcast_candidates -----------------------------------------------

_LINUX_IP = """\
1: lo: <LOOPBACK,UP> mtu 65536
    inet 127.0.0.1/8 scope host lo
2: eth0: <BROADCAST,UP> mtu 1500
    inet 192.0.2.50/24 brd 192.0.2.255 scope global eth0
3: docker0: <BROADCAST,UP> mtu 1500
    inet 172.17.0.1/16 brd 172.17.255.255 scope global docker0
4: veth: <BROADCAST,UP> mtu 1500
    inet 169.254.1.1/16 brd 169.254.255.255 scope global veth
"""

_MACOS_IFCONFIG = """\
lo0: flags=8049<UP,LOOPBACK> mtu 16384
    inet 127.0.0.1 netmask 0xff000000
en0: flags=8863<UP,BROADCAST> mtu 1500
    inet 192.0.2.175 netmask 0xffffff00 broadcast 192.0.2.255
"""


def test_linux_enumeration_keeps_real_interfaces_only(monkeypatch):
    monkeypatch.setattr(discover.sys, "platform", "linux")
    monkeypatch.setattr(discover.shutil, "which", lambda n: "/usr/bin/ip")
    monkeypatch.setattr(discover.subprocess, "check_output", lambda *a, **k: _LINUX_IP)
    got = discover._get_broadcast_candidates()
    # loopback (127.) and link-local (169.254.) excluded; eth0 + docker0 kept.
    assert got == [("192.0.2.50", "192.0.2.255"), ("172.17.0.1", "172.17.255.255")]


def test_macos_enumeration_parses_ifconfig(monkeypatch):
    monkeypatch.setattr(discover.sys, "platform", "darwin")
    monkeypatch.setattr(discover.shutil, "which", lambda n: "/sbin/ifconfig")
    monkeypatch.setattr(
        discover.subprocess, "check_output", lambda *a, **k: _MACOS_IFCONFIG
    )
    assert discover._get_broadcast_candidates() == [("192.0.2.175", "192.0.2.255")]


def test_missing_tool_falls_back_to_the_single_global_socket(monkeypatch):
    monkeypatch.setattr(discover.sys, "platform", "linux")
    monkeypatch.setattr(discover.shutil, "which", lambda n: None)
    monkeypatch.setattr(discover.os.path, "exists", lambda p: False)
    assert discover._get_broadcast_candidates() == [("0.0.0.0", "255.255.255.255")]


def test_subprocess_failure_falls_back(monkeypatch):
    monkeypatch.setattr(discover.sys, "platform", "linux")
    monkeypatch.setattr(discover.shutil, "which", lambda n: "/usr/bin/ip")

    def boom(*a, **k):
        raise subprocess.SubprocessError("ip blew up")

    monkeypatch.setattr(discover.subprocess, "check_output", boom)
    assert discover._get_broadcast_candidates() == [("0.0.0.0", "255.255.255.255")]


def test_output_without_a_usable_interface_falls_back(monkeypatch):
    monkeypatch.setattr(discover.sys, "platform", "linux")
    monkeypatch.setattr(discover.shutil, "which", lambda n: "/usr/bin/ip")
    monkeypatch.setattr(
        discover.subprocess, "check_output", lambda *a, **k: "no inet lines here"
    )
    assert discover._get_broadcast_candidates() == [("0.0.0.0", "255.255.255.255")]


# -- InterfaceBroadcastProtocol.datagram_received ----------------------------


def _proto(cb):
    return discover.InterfaceBroadcastProtocol(
        cb, "user-1", broadcast_addr="192.0.2.255"
    )


def test_a_valid_packet_records_the_device_address():
    seen = []
    proto = _proto(lambda dev, ev: seen.append((dev, ev)))
    packet = aes_encrypt(
        json.dumps({"payload": {"devId": "DEV1"}}).encode(), _SWEEP_KEY
    )
    proto.datagram_received(packet, ("192.0.2.7", 6666))
    assert seen == [("DEV1", {"ipAddress": "192.0.2.7"})]


def test_an_undecodable_packet_is_ignored():
    seen = []
    proto = _proto(lambda dev, ev: seen.append(dev))
    proto.datagram_received(b"not-encrypted-with-our-key", ("192.0.2.9", 6666))
    assert seen == []  # other vendors' chatter on 6666 is dropped quietly


def test_a_packet_without_a_device_id_fires_no_callback():
    seen = []
    proto = _proto(lambda dev, ev: seen.append(dev))
    packet = aes_encrypt(json.dumps({"payload": {}}).encode(), _SWEEP_KEY)
    proto.datagram_received(packet, ("192.0.2.9", 6666))
    assert seen == []


# -- InterfaceBroadcastProtocol.send_broadcast -------------------------------


class _FakeTransport:
    def __init__(self):
        self.sent = []

    def get_extra_info(self, _name):
        return None

    def sendto(self, data, addr):
        self.sent.append((data, addr))


def test_send_broadcast_targets_this_interfaces_address():
    proto = _proto(lambda *a: None)
    proto._is_closed = False
    proto.transport = _FakeTransport()
    proto.send_broadcast()
    assert len(proto.transport.sent) == 1
    data, addr = proto.transport.sent[0]
    assert addr == ("192.0.2.255", discover._DISCOVER_PORT)
    assert isinstance(data, (bytes, bytearray)) and data  # encrypted request


def test_send_broadcast_is_a_no_op_once_closed():
    proto = _proto(lambda *a: None)
    proto._is_closed = True
    proto.transport = _FakeTransport()
    proto.send_broadcast()
    assert proto.transport.sent == []


# -- CameraDiscover ----------------------------------------------------------


def _discover():
    return discover.CameraDiscover({"id": "acct-1"}, callback=None)


def test_discovered_callback_records_and_forwards():
    forwarded = []
    d = discover.CameraDiscover(
        {"id": "acct-1"}, callback=lambda *a: forwarded.append(a)
    )
    d._discover_callback("DEVX", {"ipAddress": "192.0.2.3"})
    assert d.discovered_device == {"DEVX": "192.0.2.3"}
    assert forwarded == [("DEVX", {"ipAddress": "192.0.2.3"})]


def test_two_accounts_keep_separate_maps():
    a = _discover()
    b = _discover()
    a._discover_callback("DEV", {"ipAddress": "10.0.0.1"})
    assert a.discovered_device == {"DEV": "10.0.0.1"}
    assert b.discovered_device == {}


def test_close_cancels_timers_tasks_and_sockets():
    d = _discover()
    proto = mock.Mock()
    task = mock.Mock()
    task.done.return_value = False
    timer = mock.Mock()
    d._protocols = [proto]
    d._broadcast_task = task
    d._timer_handle = timer
    d.close()
    task.cancel.assert_called_once()
    timer.cancel.assert_called_once()
    proto.close.assert_called_once()
    assert d._protocols == [] and d._is_close is True


def test_close_is_idempotent():
    d = _discover()
    d.close()
    d.close()  # must not raise with nothing to cancel


class _EndpointDouble:
    """Stands in for loop.create_datagram_endpoint; binds succeed unless listed."""

    def __init__(self, fail=()):
        self.fail = set(fail)
        self.bound = []
        self.closed = []

    async def __call__(self, factory, local_addr):
        if local_addr[0] in self.fail:
            raise OSError(errno.EADDRNOTAVAIL, "Cannot assign requested address")
        proto = factory()
        double = self

        class _Transport:
            def close(self):
                double.closed.append(proto.key)
                proto._is_closed = True

        proto.transport = _Transport()
        self.bound.append(proto.key)
        return proto.transport, proto


def _sweep(monkeypatch, rounds, fail=()):
    """A CameraDiscover whose interface listing returns ``rounds`` in turn."""
    listing = iter(rounds)
    monkeypatch.setattr(discover, "_get_broadcast_candidates", lambda: next(listing))
    endpoint = _EndpointDouble(fail)
    loop = asyncio.get_running_loop()
    monkeypatch.setattr(loop, "create_datagram_endpoint", endpoint)
    return _discover(), endpoint


LAN = ("192.0.2.111", "192.0.2.255")
WIFI_OLD = ("198.51.100.182", "198.51.100.255")
WIFI_NEW = ("192.0.2.108", "192.0.2.255")
BRIDGE = ("203.0.113.1", "203.0.113.255")


async def test_send_broadcast_hits_every_interface(monkeypatch):
    d, _ = _sweep(monkeypatch, [[LAN, BRIDGE]])
    await d.send_broadcast()
    assert sorted(p.key for p in d._protocols) == sorted([LAN, BRIDGE])


async def test_an_interface_that_changes_address_is_rebound(monkeypatch, caplog):
    """The field case: Wi-Fi moved to another address under a running sweep.

    The socket bound to the old address failed every send with ENETUNREACH
    (one ERROR per 120 s round, for hours) and the new address was never
    broadcast from. Each round now lists the interfaces again.
    """
    d, endpoint = _sweep(monkeypatch, [[LAN, WIFI_OLD], [LAN, WIFI_NEW]])
    await d._ensure_sockets()
    lan_socket = next(p for p in d._protocols if p.key == LAN)
    caplog.set_level("INFO", logger="aidot_cameras.discover")
    await d._ensure_sockets()
    assert sorted(p.key for p in d._protocols) == sorted([LAN, WIFI_NEW])
    assert endpoint.closed == [WIFI_OLD]
    assert next(p for p in d._protocols if p.key == LAN) is lan_socket  # kept
    changed = [r for r in caplog.records if "interface addresses changed" in r.message]
    assert len(changed) == 1 and changed[0].levelname == "INFO"


async def test_an_unchanged_listing_keeps_every_socket_and_says_nothing(
    monkeypatch, caplog
):
    d, endpoint = _sweep(monkeypatch, [[LAN, BRIDGE]] * 3)
    await d._ensure_sockets()
    caplog.set_level("DEBUG", logger="aidot_cameras.discover")
    await d._ensure_sockets()
    await d._ensure_sockets()
    assert endpoint.bound == [LAN, BRIDGE] and endpoint.closed == []
    assert not [r for r in caplog.records if r.levelname in ("INFO", "WARNING")]


async def test_a_socket_whose_address_is_gone_is_replaced_and_warned_once(
    monkeypatch, caplog
):
    d, endpoint = _sweep(monkeypatch, [[LAN]] * 2)
    await d._ensure_sockets()
    sock = d._protocols[0]
    caplog.set_level("DEBUG", logger="aidot_cameras.discover")
    gone = OSError(errno.ENETUNREACH, "Network is unreachable")
    sock.error_received(gone)
    sock.error_received(gone)
    levels = [r.levelname for r in caplog.records if "send from" in r.message]
    assert levels == ["WARNING", "DEBUG"]
    assert sock.stale
    await d._ensure_sockets()
    assert d._protocols[0] is not sock and d._protocols[0].key == LAN
    assert endpoint.closed == [LAN]


def test_a_transient_send_error_does_not_mark_the_socket_stale():
    proto = _proto(lambda *a: None)
    proto.error_received(OSError(errno.ENOBUFS, "No buffer space available"))
    assert not proto.stale


async def test_when_every_bind_fails_the_global_socket_is_used(monkeypatch):
    d, _ = _sweep(monkeypatch, [[LAN]], fail={LAN[0]})
    await d._ensure_sockets()
    assert [p.key for p in d._protocols] == [("0.0.0.0", "255.255.255.255")]


async def test_close_during_a_rebind_leaks_no_socket(monkeypatch):
    d, endpoint = _sweep(monkeypatch, [[LAN]])
    real = endpoint.__call__

    async def close_mid_bind(factory, local_addr):
        result = await real(factory, local_addr)
        d.close()
        return result

    monkeypatch.setattr(
        asyncio.get_running_loop(), "create_datagram_endpoint", close_mid_bind
    )
    await d._ensure_sockets()
    assert d._protocols == [] and endpoint.closed == [LAN]


async def _cancel_mid_bind(monkeypatch, *, close):
    """Run a sweep on the global socket, then cancel the next one while it is
    binding a newly listed address. Returns (discover, endpoint, fallback)."""
    d, endpoint = _sweep(monkeypatch, [[LAN], [LAN]], fail={LAN[0]})
    await d._ensure_sockets()
    (fallback,) = d._protocols
    binding = asyncio.Event()

    async def hang(factory, local_addr):
        binding.set()
        await asyncio.Event().wait()

    monkeypatch.setattr(asyncio.get_running_loop(), "create_datagram_endpoint", hang)
    task = asyncio.ensure_future(d._ensure_sockets())
    await binding.wait()
    if close:
        d.close()
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    return d, endpoint, fallback


async def test_a_sweep_cancelled_by_close_closes_the_set_aside_global_socket(
    monkeypatch,
):
    # It was in neither list while the new address was being bound, so
    # close() could not reach it and its port stayed bound.
    d, endpoint, fallback = await _cancel_mid_bind(monkeypatch, close=True)
    assert d._protocols == []
    assert endpoint.closed == [discover._FALLBACK] and fallback._is_closed


async def test_a_sweep_cancelled_without_close_keeps_the_global_socket(monkeypatch):
    d, endpoint, fallback = await _cancel_mid_bind(monkeypatch, close=False)
    assert d._protocols == [fallback] and endpoint.closed == []


async def test_a_kept_global_socket_is_not_rebound_every_round(monkeypatch, caplog):
    """Every listed address failing to bind again must not churn the fallback.

    The global socket used when no listed address binds is not in the listing,
    so it would otherwise be closed and bound anew - and an address change
    logged at INFO - on every round while nothing had changed.
    """
    d, endpoint = _sweep(monkeypatch, [[LAN]] * 3, fail={LAN[0]})
    await d._ensure_sockets()
    fallback = d._protocols[0]
    caplog.set_level("INFO", logger="aidot_cameras.discover")
    await d._ensure_sockets()
    await d._ensure_sockets()
    assert d._protocols == [fallback]
    assert endpoint.closed == []
    assert not [r for r in caplog.records if "changed" in r.message]


async def test_the_global_socket_is_closed_once_a_listed_address_binds(monkeypatch):
    d, endpoint = _sweep(monkeypatch, [[LAN], [LAN]])
    endpoint.fail = {LAN[0]}
    await d._ensure_sockets()
    assert [p.key for p in d._protocols] == [discover._FALLBACK]
    endpoint.fail = set()
    await d._ensure_sockets()
    assert [p.key for p in d._protocols] == [LAN]
    assert endpoint.closed == [discover._FALLBACK]


class _Sock:
    def __init__(self, key, stale=False, closed=False):
        self.key, self.stale, self._is_closed = key, stale, closed


def test_open_sockets_are_sorted_into_kept_set_aside_and_dropped():
    """One socket per wanted pair is kept, a healthy last-resort socket is set
    aside, and everything else - a duplicate, a stale one, a closed one, an
    address no longer listed - is dropped."""
    other = ("192.0.2.7", "192.0.2.255")
    kept, twin = _Sock(LAN), _Sock(LAN)
    stale, closed = _Sock(LAN, stale=True), _Sock(LAN, closed=True)
    gone, glob, glob2 = (
        _Sock(other),
        _Sock(discover._FALLBACK),
        _Sock(discover._FALLBACK),
    )

    keep, fallback, dropped = discover._classify_sockets(
        [stale, kept, twin, closed, gone, glob, glob2], [LAN]
    )

    assert keep == [kept]
    assert fallback is glob
    assert dropped == [stale, twin, closed, gone, glob2]


def test_a_stale_global_socket_is_dropped_not_set_aside():
    glob = _Sock(discover._FALLBACK, stale=True)
    assert discover._classify_sockets([glob], [LAN]) == ([], None, [glob])

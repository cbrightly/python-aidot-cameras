"""aidot-go2rtc --diag: host networks, STUN, cloud, signalling broker, cameras."""

import socket
import struct
from types import SimpleNamespace

import pytest

from aidot_cameras import diag

TXID = b"\x01" * 12


def _response(attr_type, ip, port, txid=TXID, family=0x01):
    addr = struct.unpack("!I", socket.inet_aton(ip))[0]
    if attr_type == 0x0020:
        port ^= 0x2112
        addr ^= 0x2112A442
    value = struct.pack("!BBHI", 0, family, port, addr)
    attr = struct.pack("!HH", attr_type, len(value)) + value
    return struct.pack("!HHI", 0x0101, len(attr), 0x2112A442) + txid + attr


def test_request_is_a_bare_binding_request():
    req = diag.stun_binding_request(TXID)
    assert req[:8] == b"\x00\x01\x00\x00\x21\x12\xa4\x42" and req[8:] == TXID


def test_xor_mapped_address_is_decoded():
    pkt = _response(0x0020, "198.51.100.7", 51399)
    assert diag.parse_stun_mapped_address(pkt, TXID) == ("198.51.100.7", 51399)


def test_plain_mapped_address_is_the_fallback():
    pkt = _response(0x0001, "203.0.113.9", 4000)
    assert diag.parse_stun_mapped_address(pkt, TXID) == ("203.0.113.9", 4000)


def test_anything_else_is_no_answer():
    good = _response(0x0020, "198.51.100.7", 1)
    assert diag.parse_stun_mapped_address(good, b"\x02" * 12) is None  # other txn
    assert diag.parse_stun_mapped_address(good[:19], TXID) is None  # truncated
    v6 = _response(0x0020, "198.51.100.7", 1, family=0x02)
    assert diag.parse_stun_mapped_address(v6, TXID) is None
    error = b"\x01\x11" + good[2:]  # Binding Error Response
    assert diag.parse_stun_mapped_address(error, TXID) is None


def test_host_port_from_ice_and_broker_uris():
    assert diag._host_port("stun:stun.l.google.com:19302", 3478) == (
        "stun.l.google.com",
        19302,
    )
    assert diag._host_port("stun:stun.example.org", 3478) == ("stun.example.org", 3478)
    assert diag._host_port("wss://mqtt.example.org:8084/mqtt", 443) == (
        "mqtt.example.org",
        8084,
    )
    assert diag._host_port("wss://mqtt.example.org/mqtt", 443) == (
        "mqtt.example.org",
        443,
    )


def test_cameras_are_listed_by_model_and_index_never_by_name():
    devices = [
        {
            "modelId": "LK.IPC.A001513",
            "name": "Back door",
            "online": True,
            "properties": {"networkRssi": "-67", "Battery_remaining": "45"},
        },
        {
            "modelId": "LK.IPC.A001513",
            "name": "Garden",
            "online": False,
            "properties": {},
        },
        {
            "modelId": "LK.IPC.A000088",
            "name": "Hall",
            "online": True,
            "properties": {"networkRssi": "-30"},
        },
    ]
    rows = diag.camera_rows(devices, lambda d: d["modelId"])
    assert [r["label"] for r in rows] == ["A001513 #1", "A001513 #2", "A000088 #1"]
    assert rows[0]["battery"] == "45" and rows[2]["battery"] is None
    assert "Back door" not in repr(rows)


def _quiet_host(monkeypatch, stun=("198.51.100.7", 4000)):
    from aidot_cameras import discover
    from aidot_cameras.camera import constants, sdes_open

    monkeypatch.setattr(sdes_open, "_local_ipv4_networks", lambda: ["192.0.2.0/24"])
    monkeypatch.setattr(
        discover, "_get_broadcast_candidates", lambda: [("192.0.2.5", "192.0.2.255")]
    )
    monkeypatch.setattr(
        constants, "stun_server_uris", lambda: ["stun:stun.example.org:3478"]
    )
    monkeypatch.setattr(diag, "stun_probe", lambda h, p: (stun, 0.02))


async def test_without_credentials_it_checks_the_network_and_says_what_it_skipped(
    monkeypatch,
):
    _quiet_host(monkeypatch)
    lines = []
    assert await diag.run(None, out=lines.append) == 0
    text = "\n".join(lines)
    assert "192.0.2.0/24" in text and "public address 198.51.100.7:4000" in text
    assert "skipped (no credentials" in text


async def test_blocked_stun_fails_the_run(monkeypatch):
    _quiet_host(monkeypatch, stun=None)
    lines = []
    assert await diag.run(None, out=lines.append) == 1
    assert any("NO ANSWER" in line for line in lines)


async def test_a_failed_login_is_reported(monkeypatch):
    _quiet_host(monkeypatch)

    async def bad(_session):
        raise RuntimeError("bad password")

    lines = []
    assert await diag.run(bad, out=lines.append) == 1
    assert any(
        "cloud login        : FAILED (RuntimeError: bad password)" in line
        for line in lines
    )


async def test_with_an_account_it_lists_cameras_and_probes_the_broker(monkeypatch):
    _quiet_host(monkeypatch)
    devices = [
        {
            "modelId": "LK.IPC.A001064",
            "name": "Porch",
            "online": True,
            "properties": {"networkRssi": "-75"},
        },
        {"modelId": "LK.light.A001497", "name": "Lamp"},
    ]

    async def get_url():
        return "wss://mqtt.example.org:8084/mqtt"

    client = SimpleNamespace(
        async_get_all_device=lambda: _coro({"device_list": devices}),
        get_device_client=lambda d: SimpleNamespace(_async_get_mqtt_url=get_url),
    )

    async def make(_session):
        return client

    probed = []

    async def fake_tcp(host, port, timeout=5.0):
        probed.append((host, port))
        return True, 0.04, ""

    monkeypatch.setattr(diag, "tcp_probe", fake_tcp)
    lines = []
    assert await diag.run(make, out=lines.append) == 0
    text = "\n".join(lines)
    assert "cameras            : 1" in text  # the light is not a camera
    assert "A001064 #1   online=True rssi=-75" in text and "Porch" not in text
    assert probed == [("mqtt.example.org", 8084)] and "reachable (40 ms)" in text


async def _coro(value):
    return value


def _account(devices, get_url):
    client = SimpleNamespace(
        async_get_all_device=lambda: _coro({"device_list": devices}),
        get_device_client=lambda d: SimpleNamespace(_async_get_mqtt_url=get_url),
    )

    async def make(_session):
        return client

    return make


async def test_a_failed_device_list_is_reported_not_raised(monkeypatch):
    _quiet_host(monkeypatch)

    async def boom():
        raise RuntimeError("HTTP 502")

    client = SimpleNamespace(async_get_all_device=boom)

    async def make(_session):
        return client

    lines = []
    assert await diag.run(make, out=lines.append) == 1
    assert "device list        : FAILED (RuntimeError: HTTP 502)" in lines


async def test_a_failed_broker_lookup_is_reported_not_raised(monkeypatch):
    _quiet_host(monkeypatch)

    async def boom():
        raise RuntimeError("no broker")

    make = _account([{"modelId": "LK.IPC.A001064", "online": True}], boom)
    lines = []
    assert await diag.run(make, out=lines.append) == 1
    assert "signalling broker  : lookup FAILED (RuntimeError: no broker)" in lines


async def test_no_broker_url_fails_the_run_even_after_a_stun_failure(monkeypatch):
    _quiet_host(monkeypatch, stun=None)

    async def none():
        return None

    make = _account([{"modelId": "LK.IPC.A001064", "online": True}], none)
    lines = []
    assert await diag.run(make, out=lines.append) == 1
    assert "signalling broker  : the cloud gave no broker URL" in lines


@pytest.mark.parametrize(
    ("env", "with_client"),
    [
        ({}, False),
        ({"AIDOT_USERNAME": "user@example.com"}, False),  # no password
        ({"AIDOT_USERNAME": "user@example.com", "AIDOT_PASSWORD": "x"}, True),
        ({"AIDOT_TOKEN_FILE": "/nonexistent/token.json"}, True),
    ],
)
def test_the_cli_runs_the_cloud_checks_only_with_credentials(
    monkeypatch, env, with_client
):
    from aidot_cameras import __main__ as cli

    for name in ("AIDOT_USERNAME", "AIDOT_PASSWORD", "AIDOT_TOKEN_FILE"):
        monkeypatch.delenv(name, raising=False)
    for name, value in env.items():
        monkeypatch.setenv(name, value)
    seen = []

    async def fake_run(make_client):
        seen.append(make_client)
        return 0

    monkeypatch.setattr(diag, "run", fake_run)
    assert cli.main(["--diag"]) == 0
    assert seen == [cli._make_client if with_client else None]

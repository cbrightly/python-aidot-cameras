"""``aidot-go2rtc --diag``: what this host can reach, before a camera is involved.

Most "the camera never streams" reports come down to the network the library
runs on, not the camera: which subnets the host is on, whether a NAT lets STUN
through, whether the cloud and the camera signalling broker answer. This runs
those checks and prints one line each. Nothing is streamed and no camera is
woken. With credentials it also lists the account's cameras by model and index
(never by name), with what the cloud reports about each.

The output contains this host's addresses (and, with STUN, its public one):
mask them before pasting it anywhere public.
"""

from __future__ import annotations

import asyncio
import os
import socket
import struct
import time
from collections import Counter
from typing import Any, Callable, Optional
from urllib.parse import urlparse

_STUN_MAGIC = 0x2112A442


def stun_binding_request(txid: bytes) -> bytes:
    """A STUN Binding Request (RFC 5389) with no attributes."""
    return struct.pack("!HHI", 0x0001, 0, _STUN_MAGIC) + txid


def parse_stun_mapped_address(data: bytes, txid: bytes) -> Optional[tuple[str, int]]:
    """(ip, port) from a Binding Success Response's (XOR-)MAPPED-ADDRESS.

    None for anything else: another message type, another transaction, IPv6,
    or a truncated packet.
    """
    if len(data) < 20:
        return None
    msg_type, length, cookie = struct.unpack_from("!HHI", data, 0)
    if msg_type != 0x0101 or cookie != _STUN_MAGIC or data[8:20] != txid:
        return None
    end = min(len(data), 20 + length)
    i = 20
    plain = None
    while i + 4 <= end:
        atype, alen = struct.unpack_from("!HH", data, i)
        value = data[i + 4 : i + 4 + alen]
        if atype in (0x0020, 0x0001) and len(value) >= 8 and value[1] == 0x01:
            port = struct.unpack_from("!H", value, 2)[0]
            addr = struct.unpack_from("!I", value, 4)[0]
            if atype == 0x0020:  # XOR-MAPPED-ADDRESS
                port ^= _STUN_MAGIC >> 16
                addr ^= _STUN_MAGIC
                return socket.inet_ntoa(struct.pack("!I", addr)), port
            plain = (socket.inet_ntoa(struct.pack("!I", addr)), port)
        i += 4 + alen + (-alen % 4)
    return plain


def stun_probe(
    host: str, port: int, timeout: float = 3.0
) -> tuple[Optional[tuple[str, int]], float]:
    """Send one Binding Request; (mapped address or None, seconds taken)."""
    txid = os.urandom(12)
    t0 = time.monotonic()
    with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as s:
        s.settimeout(timeout)
        try:
            s.sendto(stun_binding_request(txid), (host, port))
            data, _ = s.recvfrom(2048)
        except OSError:
            return None, time.monotonic() - t0
    return parse_stun_mapped_address(data, txid), time.monotonic() - t0


def _host_port(uri: str, default_port: int) -> tuple[str, int]:
    """``stun:host:port`` / ``wss://host:port/x`` -> (host, port)."""
    rest = uri.split(":", 1)[1] if uri.startswith(("stun:", "turn:", "turns:")) else uri
    if "//" in rest:
        parsed = urlparse(rest if "://" in rest else "x:" + rest)
        return parsed.hostname or "", parsed.port or default_port
    host, _, port = rest.partition(":")
    return host, int(port.split("?")[0]) if port else default_port


async def tcp_probe(
    host: str, port: int, timeout: float = 5.0
) -> tuple[bool, float, str]:
    """Can a TCP connection be opened? (ok, seconds, error text)."""
    t0 = time.monotonic()
    try:
        _r, w = await asyncio.wait_for(asyncio.open_connection(host, port), timeout)
    except (TimeoutError, OSError) as exc:
        return (
            False,
            time.monotonic() - t0,
            type(exc).__name__ + (f": {exc}" if str(exc) else ""),
        )
    w.close()
    try:
        await w.wait_closed()
    except OSError:
        pass
    return True, time.monotonic() - t0, ""


def camera_rows(devices: list[dict], model_of: Callable[[dict], str]) -> list[dict]:
    """Per camera, by model and index (registry order): what the cloud reports."""
    rows, seen = [], Counter()
    for d in devices:
        model = model_of(d).rsplit(".", 1)[-1] or "camera"
        seen[model] += 1
        props = d.get("properties") or {}
        rows.append(
            {
                "label": f"{model} #{seen[model]}",
                "online": d.get("online"),
                "rssi": props.get("networkRssi"),
                "battery": props.get("Battery_remaining"),
            }
        )
    return rows


async def run(
    make_client: Optional[Callable[[Any], Any]], out: Callable[[str], None] = print
) -> int:
    """Run every check, print one line each; 0 when nothing failed outright."""
    from .camera.constants import stun_server_uris
    from .camera.sdes_open import _local_ipv4_networks
    from .discover import _get_broadcast_candidates

    failed = False
    out("aidot diag - contains this host's addresses; mask them before posting.")
    nets = await asyncio.to_thread(_local_ipv4_networks)
    out(f"host networks      : {', '.join(str(n) for n in nets) or 'none found'}")
    cands = await asyncio.to_thread(_get_broadcast_candidates)
    out(f"discovery targets  : {', '.join(f'{b} via {a}' for a, b in cands)}")

    for uri in stun_server_uris():
        host, port = _host_port(uri, 3478)
        mapped, secs = await asyncio.to_thread(stun_probe, host, port)
        if mapped:
            out(
                f"STUN {host}:{port} : public address {mapped[0]}:{mapped[1]} ({secs * 1000:.0f} ms)"
            )
        else:
            failed = True
            out(
                f"STUN {host}:{port} : NO ANSWER in {secs:.1f} s - UDP to the internet may be blocked"
            )

    if make_client is None:
        out(
            "cloud              : skipped (no credentials: set AIDOT_USERNAME / AIDOT_PASSWORD or AIDOT_TOKEN_FILE)"
        )
        return 1 if failed else 0

    import aiohttp

    from .const import CONF_DEVICE_LIST, CONF_MODEL_ID, is_camera_model

    async with aiohttp.ClientSession() as session:
        t0 = time.monotonic()
        try:
            client = await make_client(session)
        except Exception as exc:
            out(f"cloud login        : FAILED ({type(exc).__name__}: {exc})")
            return 1
        out(f"cloud login        : ok ({(time.monotonic() - t0) * 1000:.0f} ms)")
        try:
            devices = [
                d
                for d in (await client.async_get_all_device())[CONF_DEVICE_LIST]
                if is_camera_model(d.get(CONF_MODEL_ID))
            ]
        except Exception as exc:
            out(f"device list        : FAILED ({type(exc).__name__}: {exc})")
            return 1
        rows = camera_rows(devices, lambda d: str(d.get(CONF_MODEL_ID) or ""))
        out(f"cameras            : {len(rows)}")
        for r in rows:
            out(
                f"  {r['label']:<12} online={r['online']} rssi={r['rssi']}"
                + (f" battery={r['battery']}%" if r["battery"] is not None else "")
            )
        if devices:
            dc = client.get_device_client(devices[0])
            getter = getattr(dc, "_async_get_mqtt_url", None)
            url, why = None, "the cloud gave no broker URL"
            try:
                url = await getter() if callable(getter) else None
            except Exception as exc:
                why = f"lookup FAILED ({type(exc).__name__}: {exc})"
            if url:
                host, port = _host_port(url, 443)
                ok, secs, err = await tcp_probe(host, port)
                failed |= not ok
                out(
                    f"signalling broker  : {host}:{port} "
                    + (
                        f"reachable ({secs * 1000:.0f} ms)"
                        if ok
                        else f"NOT reachable ({err})"
                    )
                )
            else:
                # No broker means no camera can be signalled: a failure.
                failed = True
                out(f"signalling broker  : {why}")
    return 1 if failed else 0

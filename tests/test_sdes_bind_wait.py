"""The open waits for ffmpeg's ports by polling, never with a blind sleep.

In a live validation run (2026-12-03) the try-bind probe missed ffmpeg's
ports on 4 of 6 SDES opens, costing its 3 s plus a fixed 1.5 s sleep each.
Measured on the runner, the probe is not what misses: ffmpeg binds 0.0.0.0,
which a try-bind of 127.0.0.1 collides with, and the probe saw the bind the
instant it happened (about 0.3 s after spawn, idle). ffmpeg itself started
late on the loaded host. So the open keeps polling and goes on the moment the
ports are bound; behind a media hold (SD playback) it waits for the bind,
since releasing into ports nobody has bound drops every held packet.
"""

import asyncio
import inspect
import socket

from aidot_cameras.camera import sdes_open as so


def _probe_bound_after(calls_needed):
    calls = {"n": 0}

    def probe(port):
        calls["n"] += 1
        return calls["n"] > calls_needed

    return probe, calls


def test_returns_as_soon_as_every_port_is_bound():
    probe, calls = _probe_bound_after(3)
    assert asyncio.run(so._await_ports_bound(probe, (1, 2), 5.0, interval_s=0.001))
    assert calls["n"] <= 6


def test_gives_up_at_the_deadline():
    assert not asyncio.run(
        so._await_ports_bound(lambda p: False, (1, 2), 0.05, interval_s=0.01)
    )


def test_a_real_bind_is_seen():
    # ffmpeg binds 0.0.0.0; the open's probe try-binds 127.0.0.1.
    taken = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    taken.bind(("0.0.0.0", 0))
    port = taken.getsockname()[1]

    def probe(p):
        s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        try:
            s.bind(("127.0.0.1", p))
            return False
        except OSError:
            return True
        finally:
            s.close()

    try:
        assert asyncio.run(so._await_ports_bound(probe, (port,), 1.0))
    finally:
        taken.close()


def test_held_media_waits_longer_than_a_live_session():
    assert so._BIND_EXTRA_HELD_S > so._BIND_EXTRA_S <= 1.5


def test_no_blind_fallback_sleep_is_left():
    src = inspect.getsource(so)
    assert "sleeping 1.5 s as fallback" not in src
    assert "await asyncio.sleep(1.5)" not in src

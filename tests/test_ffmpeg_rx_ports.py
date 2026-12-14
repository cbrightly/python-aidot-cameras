"""The ports ffmpeg is told to receive on are ones it can actually bind.

ffmpeg's SDP input binds 0.0.0.0 on the port each m= line names and on the
next one up (RTCP), whatever the SDP says about rtcp-mux or its address. The
open used to pick each port by asking the kernel for one free on 127.0.0.1,
which says nothing about the neighbour, nor about a socket bound to another
address on the same number. When either was taken ffmpeg exited with "bind
failed: Address already in use" and the open carried on feeding a serve that
was not there. The same choice of port made an end-to-end test fail about
once in a few hundred runs.
"""

import socket

import pytest

from aidot_cameras.camera import sdes_open


def test_each_port_and_its_neighbour_can_be_bound_on_every_address():
    ports = sdes_open._alloc_ffmpeg_rx_ports()
    assert len(ports) == 2
    wanted = [p for port in ports for p in (port, port + 1)]
    assert len(set(wanted)) == 4, "the audio and video pairs do not overlap"
    held = []
    try:
        for port in wanted:
            sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
            held.append(sock)
            sock.bind(("0.0.0.0", port))
    finally:
        for sock in held:
            sock.close()


class _ScriptedSockets:
    """Stands in for the socket module: a bind of port 0 gets the next of
    ``offers`` that nothing holds, and a bind of a port in ``taken`` is
    refused. What is bound stays taken, closed or not: the pairs are judged
    while all of them are held."""

    AF_INET, SOCK_DGRAM = socket.AF_INET, socket.SOCK_DGRAM

    def __init__(self, offers, taken=()):
        self.offers = list(offers)
        self.taken = set(taken)
        self.open = 0
        self.max_open = 0

    def socket(self, *_a):
        script = self

        class _Sock:
            port = None

            def bind(self, addr):
                assert addr[0] == "0.0.0.0", "ffmpeg binds every address"
                port = addr[1]
                if not port:
                    # As a kernel does: never a number something holds.
                    port = script.offers.pop(0)
                    while port in script.taken:
                        port = script.offers.pop(0)
                elif port in script.taken:
                    raise OSError(98, "Address already in use")
                script.taken.add(port)
                self.port = port

            def getsockname(self):
                return ("0.0.0.0", self.port)

            def close(self):
                script.open -= 1

        self.open += 1
        self.max_open = max(self.max_open, self.open)
        return _Sock()


def test_a_port_whose_neighbour_is_taken_is_passed_over(monkeypatch):
    script = _ScriptedSockets(offers=[40000, 41000, 42000], taken={40001})
    monkeypatch.setitem(__import__("sys").modules, "socket", script)
    assert sdes_open._alloc_ffmpeg_rx_ports() == (41000, 42000)
    assert script.open == 0, "every probe socket is closed again"


def test_the_second_port_cannot_land_on_the_first_ones_neighbour(monkeypatch):
    """The first pair is still held while the second is chosen, so the kernel
    cannot hand its RTCP number out again."""
    script = _ScriptedSockets(offers=[40000, 40001, 40002])
    monkeypatch.setitem(__import__("sys").modules, "socket", script)
    assert sdes_open._alloc_ffmpeg_rx_ports() == (40000, 40002)
    assert script.max_open >= 4


def test_the_top_port_has_no_neighbour_and_is_passed_over(monkeypatch):
    script = _ScriptedSockets(offers=[65535, 50000])
    monkeypatch.setitem(__import__("sys").modules, "socket", script)
    assert sdes_open._alloc_ffmpeg_rx_ports(1) == (50000,)


def test_a_host_with_no_free_pair_says_so(monkeypatch):
    script = _ScriptedSockets(
        offers=range(40000, 40128, 2), taken=set(range(40001, 40129, 2))
    )
    monkeypatch.setitem(__import__("sys").modules, "socket", script)
    with pytest.raises(OSError, match="no free UDP port pair"):
        sdes_open._alloc_ffmpeg_rx_ports()
    assert script.open == 0

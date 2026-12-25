"""A lost packet of the data channel handshake is sent again after 1 s, not 3.

An A000088 sends no media before SESSION_MODE has reached it on the data
channel, so aiortc's 3 s retransmission timer (RFC 4960; RFC 9260 has 1 s) was
3 s without a picture for each packet lost before that.
"""

import asyncio
import time
from types import SimpleNamespace

import pytest

from aidot_cameras._vendor.aiortc import rtcsctptransport as st
from aidot_cameras.camera.webrtc_open import _resend_handshake_sooner


class _Link:
    """One end of a DTLS transport that loses the first ``lost`` it is given."""

    state = "connected"

    def __init__(self, role, lost=None):
        self.transport = SimpleNamespace(role=role)
        self.other = self.receiver = None
        self.lost, self.lost_at = lost, None

    def _register_data_receiver(self, receiver):
        self.receiver = receiver

    def _unregister_data_receiver(self, receiver):
        self.receiver = None

    async def _send_data(self, data):
        if self.lost_at is None and any(
            isinstance(c, self.lost or ()) for c in st.parse_packet(data)[3]
        ):
            self.lost_at = time.monotonic()
        elif self.other.receiver is not None:
            asyncio.ensure_future(self.other.receiver._handle_data(data))


@pytest.mark.parametrize("lost", [st.InitChunk, st.CookieEchoChunk])
def test_a_lost_handshake_packet_costs_a_second(monkeypatch, lost):
    monkeypatch.setattr(st, "RTCDtlsTransport", _Link, raising=False)

    async def run():
        ours_link, camera_link = _Link("controlling", lost), _Link("controlled")
        ours_link.other, camera_link.other = camera_link, ours_link
        ours = st.RTCSctpTransport(ours_link)
        camera = st.RTCSctpTransport(camera_link)
        _resend_handshake_sooner(SimpleNamespace(sctp=ours))
        await camera.start(ours.getCapabilities(), 5000)
        await ours.start(camera.getCapabilities(), 5000)
        try:
            while ours._association_state != ours.State.ESTABLISHED:
                await asyncio.sleep(0.01)
            return time.monotonic() - ours_link.lost_at
        finally:
            await asyncio.gather(ours.stop(), camera.stop())

    assert 0.9 < asyncio.run(asyncio.wait_for(run(), 10)) < 1.5


def test_a_connection_without_a_data_channel_is_left_alone():
    _resend_handshake_sooner(SimpleNamespace(sctp=None))

"""Closing a DTLS view tells the camera so twice: an RTCP BYE and a close_notify.

An A000088 ends a session on either, and holds it for 20 s after the last
heartbeat when it gets neither. Both are single UDP packets. The BYE is the
audio sender's, whose reports are held back from 1.5 s after the open on
(webrtc_open.hold_empty_sender_reports).
"""

import asyncio

import pytest

from aidot_cameras._vendor.aiortc.rtp import RtcpByePacket, RtcpSrPacket
from tests.e2e.fakes.dtls_camera import FakeDtlsCamera

pytestmark = [pytest.mark.e2e, pytest.mark.timeout(60)]


async def test_a_closed_view_sends_the_camera_a_bye(e2e_device_client, fake_broker):
    dc = e2e_device_client("A000088")
    cam = FakeDtlsCamera(fake_broker.url, device_id=dc.device_id, user_id=dc.user_id)
    cam.audio_both_ways = True
    await cam.start()
    heard = []
    try:
        session = await dc.async_open_webrtc_stream(
            on_frame=lambda _f: None, timeout=10.0
        )
        (pc,) = cam._pcs.values()
        for transport in {tc.receiver.transport for tc in pc.getTransceivers()}:
            router = transport._rtp_router

            def _route(packet, _orig=router.route_rtcp):
                heard.append(packet)
                return _orig(packet)

            router.route_rtcp = _route
        await asyncio.sleep(2.0)  # the reports are held back by now
        assert not [p for p in heard if isinstance(p, RtcpByePacket)]
        heard.clear()
        await asyncio.sleep(2.0)
        assert not [p for p in heard if isinstance(p, RtcpSrPacket)]
        await session.stop()
        async with asyncio.timeout(3):
            while not [p for p in heard if isinstance(p, RtcpByePacket)]:
                await asyncio.sleep(0.02)
    finally:
        await cam.aclose()

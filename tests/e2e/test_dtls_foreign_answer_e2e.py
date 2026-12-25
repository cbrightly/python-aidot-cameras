"""A real DTLS open while the camera also answers another client.

The camera answers every client of an account on the account's topic. Here its
answer to somebody else, naming that client's peer id, lands before the answer
to our offer. Taken as ours it would set another session's ICE credentials on
our connection, and the open would end without media.
"""

import logging

import pytest

from tests.e2e.fakes.dtls_camera import FakeDtlsCamera

pytestmark = [pytest.mark.e2e, pytest.mark.timeout(60)]

FOREIGN = "0123456789abcdef0123456789abcdef_0a1b2c_0_0_0"


class _AnswersSomebodyElseFirst(FakeDtlsCamera):
    async def _build_answer(self, peer_id, offer_sdp):
        sdp = await super()._build_answer(peer_id, offer_sdp)
        lines = [
            "a=ice-ufrag:else"
            if line.startswith("a=ice-ufrag:")
            else "a=ice-pwd:somebodyelsespasswordxxx"
            if line.startswith("a=ice-pwd:")
            else line
            for line in sdp.split("\r\n")
        ]
        self._publish(
            "webrtcResp",
            {
                "peerid": FOREIGN,
                "offer": {"type": "answer", "sdp": "\r\n".join(lines)},
                "trackId": 0,
            },
        )
        return sdp


async def test_the_open_takes_its_own_answer(e2e_device_client, fake_broker, caplog):
    dc = e2e_device_client("A000088")
    cam = _AnswersSomebodyElseFirst(
        fake_broker.url, device_id=dc.device_id, user_id=dc.user_id
    )
    await cam.start()
    try:
        with caplog.at_level(logging.INFO, logger="aidot_cameras"):
            session = await dc.async_open_webrtc_stream(
                on_frame=lambda _f: None, timeout=10.0
            )
        await session.stop()
    finally:
        await cam.aclose()
    said = [r for r in caplog.records if "answered another peer id" in r.message]
    assert [r.levelno for r in said] == [logging.INFO]

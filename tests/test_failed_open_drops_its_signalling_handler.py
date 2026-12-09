"""A failed open takes its signalling handler off the shared MQTT connection.

The open registers a message handler on the account's one persistent MQTT
connection and starts a drain that removes it when the drain ends. A session
that opens owns the drain and ends it on stop; an open that failed before that
(a camera that refused the stream, a timeout, a cancellation) left the drain
running and the handler registered. Only the next open on the camera, or an
explicit stop, reaped it; ``_go_dormant`` does not, so a camera that went
dormant after a failed open kept a dead handler receiving every message on the
connection. The gated entry point now reaps the drain whenever the open ends by
an exception, and the handler is removed when the drain ends however it ends,
even when it was cancelled before its first step.
"""

import asyncio
import types
from unittest.mock import MagicMock

import pytest

from aidot_cameras.camera.webrtc_open import (
    _dtls_open_ice_config_and_user_info,
    _SignalQueue,
)
from aidot_cameras.exceptions import AidotCameraBusy

DEVICE_ID = "0123abcd0123abcd0123abcd0123abcd"


class _SharedConnection:
    """The account's persistent MQTT connection, as far as an open uses it."""

    def __init__(self):
        self.handlers = []
        self.published = []

    async def subscribe(self, topics):
        return None

    def add_handler(self, callback):
        self.handlers.append(callback)
        return callback

    def remove_handler(self, callback):
        try:
            self.handlers.remove(callback)
        except ValueError:
            pass

    async def publish(self, topic, payload):
        self.published.append(topic)


def _camera(conn):
    import aidot_cameras.camera.client as cc

    cls = next(
        v
        for v in vars(cc).values()
        if isinstance(v, type) and "async_open_webrtc_stream" in v.__dict__
    )
    cam = cls.__new__(cls)
    cam.device_id = DEVICE_ID
    cam._stream_mqtt_drain = None
    cam._stream_mqtt_outq = None
    cam._note_direct_session = lambda session: None

    async def _get_persistent_mqtt():
        return conn

    cam._get_persistent_mqtt = _get_persistent_mqtt
    return cam


def _open_state():
    ps = types.SimpleNamespace(
        _fetch_http_ice=False,
        _http_ice_config=None,
        _status=lambda *_a: None,
        _trace=lambda *_a: None,
        _wake_keepalive_sent=[False],
        device_id=DEVICE_ID,
        user_id="u1",
        peer_id="peer",
        mqtt_cid="cid",
        sub_topics=["iot/v1/c/u1/#"],
        loop=asyncio.get_running_loop(),
    )
    for name in (
        "answer_fut",
        "camera_offer_fut",
        "camera_ready_ev",
        "camera_reconnect_ev",
        "ice_cands_seen",
        "ice_config_fut",
        "ice_q",
        "liveplay_echo_ev",
        "liveplay_resp_fut",
        "second_answer_fut",
        "terminal_error_fut",
        "webrtc_req_echo_fut",
    ):
        setattr(ps, name, MagicMock())
    ps.outgoing_q = _SignalQueue(ps.loop)
    return ps


@pytest.mark.parametrize(
    "exc", [AidotCameraBusy(-50002), TimeoutError(), asyncio.CancelledError()]
)
@pytest.mark.parametrize("drain_started", [True, False])
def test_a_failed_open_leaves_no_handler_on_the_shared_connection(exc, drain_started):
    conn = _SharedConnection()
    cam = _camera(conn)

    async def _impl(*args, **kwargs):
        await _dtls_open_ice_config_and_user_info(cam, _open_state())
        assert len(conn.handlers) == 1  # registered for the open
        if drain_started:
            await asyncio.sleep(0)
        raise exc  # an early exit: no session took the drain

    cam._async_open_webrtc_stream_impl = _impl

    async def _drive():
        with pytest.raises(type(exc)):
            await cam.async_open_webrtc_stream()
        await asyncio.sleep(0)  # the drain's done callbacks
        assert conn.handlers == []
        assert cam._stream_mqtt_drain is None

    asyncio.run(_drive())


def test_a_successful_open_keeps_its_handler_until_its_session_stops():
    conn = _SharedConnection()
    cam = _camera(conn)
    session = object()
    opened = {}

    async def _impl(*args, **kwargs):
        ps = _open_state()
        await _dtls_open_ice_config_and_user_info(cam, ps)
        cam._release_stream_drain_to_session()  # the session owns the drain
        opened["ps"] = ps
        return session

    cam._async_open_webrtc_stream_impl = _impl

    async def _drive():
        assert await cam.async_open_webrtc_stream() is session
        for _ in range(3):
            await asyncio.sleep(0)
        assert len(conn.handlers) == 1  # the live session still signals
        # The session's stop sends the drain its sentinel.
        ps = opened["ps"]
        ps.outgoing_q.put_nowait(None)
        await asyncio.wait_for(asyncio.shield(ps.mqtt_fut), 1.0)
        await asyncio.sleep(0)
        assert conn.handlers == []

    asyncio.run(_drive())

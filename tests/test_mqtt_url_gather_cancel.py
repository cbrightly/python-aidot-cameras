"""A lookup cancelled on its own is a failure of that lookup, not a bare
cancellation out of ``_async_get_mqtt_url``.

``asyncio.gather(..., return_exceptions=True)`` hands a cancelled child back
as a CancelledError result. That is a BaseException: re-raised inside a
``try`` whose handler is ``except Exception`` it escaped uncaught to callers
that expect None (and then raise AidotMqttUnavailable). It is now an ordinary
failure of that lookup, while a cancellation of the calling task itself still
propagates.
"""

import asyncio
import logging

import aiohttp
import pytest

import aidot_cameras.camera.client as cc
from aidot_cameras.const import LOGIN_INFO_MQTT_CREDENTIALS_KEY as _REC
from aidot_cameras.device_client import CameraDeviceClient

_LOG = "aidot_cameras.camera.client"
_CFG2_URL = "wss://cfg2.example:8443/mqtt"
_SRV_URL = "wss://srv.example:8443/mqtt"
_SRV = {"code": 200, "data": {"mqttServerUrl": _SRV_URL, "ip": "203.0.113.7"}}


class _Resp:
    def __init__(self, body):
        self._body = body

    async def json(self, content_type=None):
        return self._body

    async def __aenter__(self):
        return self

    async def __aexit__(self, *exc):
        return False


class _Session:
    """getServerUrlConfig: raises ``exc`` while it is set, else ``_SRV``."""

    def __init__(self):
        self.exc = None

    def get(self, url, **kw):
        if self.exc is not None:
            raise self.exc
        return _Resp(_SRV)

    async def __aenter__(self):
        return self

    async def __aexit__(self, *exc):
        return False


def _camera(config2=False):
    c = CameraDeviceClient.__new__(CameraDeviceClient)
    li = {"id": "u1", "accessToken": "AT", "mqttPassword": "P"}
    if config2:
        li[_REC] = {
            "source": "mqttConfig2",
            "password": "P",
            "clientId": "cfg2-cid",
            "host": "cfg2.example:8443",
        }
    c._user_info = li
    c._smarthome_auth = None
    c._mqtt_credential_refresh_cb = None
    c._mqtt_url = None
    c._mqtt_url_refused_scheme = None
    c._mqtt_refused_at = 0.0
    c._region = "us"
    c.user_id = "u1"
    c._leedarson_headers = lambda: {}
    return c


@pytest.fixture(autouse=True)
def _env(monkeypatch):
    monkeypatch.delenv("AIDOT_MQTT_URL", raising=False)
    monkeypatch.delenv("AIDOT_MQTT_CONFIG2", raising=False)


@pytest.fixture
def session(monkeypatch):
    sess = _Session()
    monkeypatch.setattr(aiohttp, "ClientSession", lambda *a, **k: sess)
    return sess


async def _cancelled_lookup():
    raise asyncio.CancelledError()


def _failed_lines(caplog):
    return [
        r
        for r in caplog.records
        if r.getMessage().startswith("_async_get_mqtt_url failed")
    ]


def test_a_cancelled_config2_lookup_is_a_failure_not_a_cancellation(session, caplog):
    cam = _camera()
    cam._async_mqtt_config2_url = _cancelled_lookup
    with caplog.at_level(logging.DEBUG, logger=_LOG):
        assert asyncio.run(cam._async_get_mqtt_url()) is None
    (rec,) = _failed_lines(caplog)
    # Not known to be transient: an ERROR at once, and no run started.
    assert rec.levelno == logging.ERROR
    assert "mqttConfig2 lookup was cancelled" in rec.getMessage()
    assert getattr(cam, "_mqtt_url_fail_count", 0) == 0
    assert cam._mqtt_url is None


def test_a_cancelled_server_url_config_is_a_failure(session, caplog):
    session.exc = asyncio.CancelledError()
    cam = _camera()
    with caplog.at_level(logging.DEBUG, logger=_LOG):
        assert asyncio.run(cam._async_get_mqtt_url()) is None
    (rec,) = _failed_lines(caplog)
    assert rec.levelno == logging.ERROR
    assert "getServerUrlConfig lookup was cancelled" in rec.getMessage()


def test_a_cancelled_server_url_config_falls_back_to_mqtt_config2(
    session, caplog, monkeypatch
):
    monkeypatch.setenv("AIDOT_MQTT_CONFIG2", "1")
    session.exc = asyncio.CancelledError()
    cam = _camera(config2=True)
    with caplog.at_level(logging.DEBUG, logger=_LOG):
        assert asyncio.run(cam._async_get_mqtt_url()) == _CFG2_URL
    assert _failed_lines(caplog) == []
    (rec,) = [
        r for r in caplog.records if r.getMessage().startswith("getServerUrlConfig")
    ]
    assert rec.levelno == logging.ERROR and "was cancelled" in rec.getMessage()


def test_a_cancellation_of_the_caller_still_propagates(session):
    # The calling task has a cancellation pending (cancelling() > 0) when a
    # lookup comes back cancelled: that is the real thing, never swallowed.
    cam = _camera()
    cam._async_mqtt_config2_url = _cancelled_lookup

    async def _caller():
        task = asyncio.current_task()
        task.cancel()
        try:
            await asyncio.sleep(0)
        except asyncio.CancelledError:
            pass  # caught, not uncancelled: the task is still being cancelled
        assert task.cancelling() == 1
        await cam._async_get_mqtt_url()

    with pytest.raises(asyncio.CancelledError):
        asyncio.run(_caller())


def test_cancelling_the_caller_mid_lookup_propagates(session):
    # The ordinary case: the caller is cancelled while both lookups run.
    cam = _camera()
    started = []

    async def _slow():
        started.append(True)
        await asyncio.sleep(60)

    cam._async_mqtt_config2_url = _slow

    async def _caller():
        task = asyncio.create_task(cam._async_get_mqtt_url())
        while not started:
            await asyncio.sleep(0)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
        return task.cancelled()

    assert asyncio.run(_caller()) is True


def test_the_helper_passes_everything_else_through():
    assert cc._cancelled_lookup_as_failure("x", "l") == "x"
    err = ValueError("v")
    assert cc._cancelled_lookup_as_failure(err, "l") is err

    async def _outside_a_cancelled_task():
        cancelled = asyncio.CancelledError()
        out = cc._cancelled_lookup_as_failure(cancelled, "l")
        assert isinstance(out, Exception) and out.__cause__ is cancelled
        assert not cc._is_transient_cloud_error(out)

    asyncio.run(_outside_a_cancelled_task())

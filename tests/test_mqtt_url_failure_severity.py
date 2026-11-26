"""A box-side DNS blip at stream open must not page; a lasting one must.

Measured 2026-11-26: four cameras opened inside 8 s while the box briefly
could not resolve the vendor cloud host. ``_async_get_mqtt_url`` logged each
``ClientConnectorDNSError`` at ERROR, and the soak watcher paged on four
unclassified library errors. The name resolved again within minutes and the
serve loop retries a failed open on its own pacing, so one failed attempt is
a WARNING. ``_is_transient_cloud_error`` already called this error transient
for the motion poll (test_cloud_error_severity); this path ignored it.

ERROR is kept for what it means: a failure not known to be transient, or a
transient one that has gone on for ``_MQTT_URL_TRANSIENT_GRACE_S``.
"""

import asyncio
import logging

import aiohttp
import pytest

import aidot_cameras.camera.client as cc
from aidot_cameras.device_client import CameraDeviceClient

_LOG = "aidot_cameras.camera.client"
_PREFIX = "_async_get_mqtt_url failed"
_SRV = {
    "code": 200,
    "data": {"mqttServerUrl": "wss://srv.example:8443/mqtt", "ip": "203.0.113.7"},
}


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
    """Raises ``exc`` on every GET while it is set, else answers ``_SRV``."""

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


def _camera():
    c = CameraDeviceClient.__new__(CameraDeviceClient)
    c._user_info = {"id": "u1", "accessToken": "AT", "mqttPassword": "P"}
    c._smarthome_auth = None
    c._mqtt_credential_refresh_cb = None
    c._mqtt_url = None
    c._mqtt_url_refused_scheme = None
    c._mqtt_refused_at = 0.0
    c._region = "us"
    c.user_id = "u1"
    return c


def _dns_error():
    # ClientConnectorDNSError is aiohttp 3.10+; 3.9 (still allowed) raises its
    # base class for the same failure, which the classifier covers too.
    key = type("K", (), {"host": "cloud.invalid", "port": 443, "ssl": True})()
    cls = getattr(aiohttp, "ClientConnectorDNSError", aiohttp.ClientConnectorError)
    return cls(key, OSError(-3, "Try again"))


@pytest.fixture(autouse=True)
def _env(monkeypatch):
    for name in ("AIDOT_MQTT_CONFIG2", "AIDOT_MQTT_URL"):
        monkeypatch.delenv(name, raising=False)


@pytest.fixture
def session(monkeypatch):
    sess = _Session()
    monkeypatch.setattr(aiohttp, "ClientSession", lambda *a, **k: sess)
    return sess


@pytest.fixture
def clock(monkeypatch):
    now = [1000.0]
    monkeypatch.setattr(cc.time, "monotonic", lambda: now[0])
    return now


def _lines(caplog):
    return [r for r in caplog.records if r.getMessage().startswith(_PREFIX)]


def test_dns_blip_is_a_warning_that_names_the_exception(session, clock, caplog):
    session.exc = _dns_error()
    cam = _camera()
    with caplog.at_level(logging.DEBUG, logger=_LOG):
        assert asyncio.run(cam._async_get_mqtt_url()) is None
    (rec,) = _lines(caplog)
    assert rec.levelno == logging.WARNING
    assert "ClientConnectorDNSError" in rec.getMessage()


def test_a_run_past_the_grace_escalates(session, clock, caplog):
    session.exc = _dns_error()
    cam = _camera()
    with caplog.at_level(logging.DEBUG, logger=_LOG):
        asyncio.run(cam._async_get_mqtt_url())
        clock[0] += cc._MQTT_URL_TRANSIENT_GRACE_S - 1
        asyncio.run(cam._async_get_mqtt_url())
        clock[0] += 1
        asyncio.run(cam._async_get_mqtt_url())
    levels = [r.levelno for r in _lines(caplog)]
    assert levels == [logging.WARNING, logging.WARNING, logging.ERROR]


def test_success_resets_the_run(session, clock, caplog):
    cam = _camera()
    with caplog.at_level(logging.DEBUG, logger=_LOG):
        session.exc = _dns_error()
        asyncio.run(cam._async_get_mqtt_url())
        session.exc = None
        clock[0] += 10
        assert asyncio.run(cam._async_get_mqtt_url()) == "wss://srv.example:8443/mqtt"
        # The URL is cached; a later failure only happens once it is dropped.
        cam._mqtt_url = None
        session.exc = _dns_error()
        clock[0] += cc._MQTT_URL_TRANSIENT_GRACE_S * 10
        asyncio.run(cam._async_get_mqtt_url())
    levels = [r.levelno for r in _lines(caplog)]
    assert levels == [logging.WARNING, logging.WARNING]


def test_an_unknown_failure_is_an_error_at_once(session, clock, caplog):
    session.exc = RuntimeError("surprise")
    cam = _camera()
    with caplog.at_level(logging.DEBUG, logger=_LOG):
        asyncio.run(cam._async_get_mqtt_url())
    (rec,) = _lines(caplog)
    assert rec.levelno == logging.ERROR
    assert "RuntimeError" in rec.getMessage()


# --------------------------------------------------------------------------- #
# What counts as one run of failures
# --------------------------------------------------------------------------- #


def test_a_lone_blip_long_after_an_old_failure_is_a_warning(session, clock, caplog):
    # Only a success used to end a run: a camera nobody opened again (idle
    # release, offline pause) carried its last failure for hours, and the next
    # lone DNS blip logged ERROR "failing for 14400 s" at once - the page this
    # change exists to stop. Failures that far apart are separate runs.
    session.exc = _dns_error()
    cam = _camera()
    with caplog.at_level(logging.DEBUG, logger=_LOG):
        asyncio.run(cam._async_get_mqtt_url())
        clock[0] += 4 * 3600
        asyncio.run(cam._async_get_mqtt_url())
    assert [r.levelno for r in _lines(caplog)] == [logging.WARNING, logging.WARNING]


def test_an_outage_retried_at_the_pacer_cap_is_still_one_run(session, clock, caplog):
    # The serve loop's retries back off to 600 s apart: an outage whose
    # failures are that far apart is still one outage, and escalates on its
    # third failure.
    session.exc = _dns_error()
    cam = _camera()
    with caplog.at_level(logging.DEBUG, logger=_LOG):
        for _ in range(3):
            asyncio.run(cam._async_get_mqtt_url())
            clock[0] += 600
    assert [r.levelno for r in _lines(caplog)] == [
        logging.WARNING,
        logging.WARNING,
        logging.ERROR,
    ]
    assert cc._mqtt_url_run_gap_s() > 600


def test_two_blips_on_a_camera_released_in_between_stay_warnings(
    session, clock, caplog
):
    # One failure, the camera released (nothing retries), then a second blip
    # 800 s later: well past the 60 s grace, but two blips, not an outage.
    session.exc = _dns_error()
    cam = _camera()
    with caplog.at_level(logging.DEBUG, logger=_LOG):
        asyncio.run(cam._async_get_mqtt_url())
        clock[0] += 800
        asyncio.run(cam._async_get_mqtt_url())
    assert [r.levelno for r in _lines(caplog)] == [logging.WARNING, logging.WARNING]


def test_the_run_gap_follows_a_longer_offline_probe(monkeypatch):
    monkeypatch.setattr(cc, "_OFFLINE_PROBE_S", 1200)
    assert cc._mqtt_url_run_gap_s() > 1200


def test_a_failure_that_is_not_transient_does_not_start_the_clock(
    session, clock, caplog
):
    cam = _camera()
    with caplog.at_level(logging.DEBUG, logger=_LOG):
        session.exc = RuntimeError("surprise")
        asyncio.run(cam._async_get_mqtt_url())
        clock[0] += cc._MQTT_URL_TRANSIENT_GRACE_S + 1
        session.exc = _dns_error()
        asyncio.run(cam._async_get_mqtt_url())
    assert [r.levelno for r in _lines(caplog)] == [logging.ERROR, logging.WARNING]


def _config2_camera(monkeypatch):
    from aidot_cameras.const import LOGIN_INFO_MQTT_CREDENTIALS_KEY as _REC

    monkeypatch.setenv("AIDOT_MQTT_CONFIG2", "1")
    cam = _camera()
    cam._user_info = {
        "id": "u1",
        "accessToken": "AT",
        "mqttPassword": "CFG2-PASSWORD",
        "mqttClientId": "uc-cid",
        _REC: {
            "source": "mqttConfig2",
            "password": "CFG2-PASSWORD",
            "clientId": "cfg2-cid",
            "host": "cfg2.example:8443",
        },
    }
    return cam


@pytest.mark.parametrize(
    "exc,level", [(_dns_error(), logging.WARNING), (RuntimeError("x"), logging.ERROR)]
)
def test_a_working_mqtt_config2_broker_is_a_success_with_its_own_line(
    session, clock, caplog, monkeypatch, exc, level
):
    # getServerUrlConfig failing is not the call failing when the mqttConfig2
    # broker stands in: the URL is returned, the line has its own prefix (not
    # "_async_get_mqtt_url failed"), and no run is left behind. A transient
    # lookup failure is a WARNING; an unexpected one stays an ERROR.
    session.exc = exc
    cam = _config2_camera(monkeypatch)
    with caplog.at_level(logging.DEBUG, logger=_LOG):
        url = asyncio.run(cam._async_get_mqtt_url())
    assert url == "wss://cfg2.example:8443/mqtt"
    assert _lines(caplog) == []
    (rec,) = [
        r for r in caplog.records if r.getMessage().startswith("getServerUrlConfig")
    ]
    assert rec.levelno == level and "mqttConfig2" in rec.getMessage()
    assert cam._mqtt_url_fail_since is None and cam._mqtt_url_fail_count == 0


def test_a_refused_mqtt_config2_broker_is_an_error_not_a_blip(
    session, clock, caplog, monkeypatch
):
    # The None comes from the refusal (a non-TLS broker), not the network:
    # an ERROR on every call, as before, and no transient run.
    session.exc = _dns_error()
    cam = _config2_camera(monkeypatch)

    async def _plain():
        return "ws://plain.example.invalid/mqtt"

    cam._async_mqtt_config2_url = _plain
    with caplog.at_level(logging.DEBUG, logger=_LOG):
        for _ in range(2):
            assert asyncio.run(cam._async_get_mqtt_url()) is None
    lines = _lines(caplog)
    assert [r.levelno for r in lines] == [logging.ERROR, logging.ERROR]
    assert all("refused" in r.getMessage() for r in lines)
    assert getattr(cam, "_mqtt_url_fail_count", 0) == 0

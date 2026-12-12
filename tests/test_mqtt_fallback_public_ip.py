"""The mqttConfig2 fallback must not lose the srflx "ip" for good.

``_async_get_mqtt_url`` asks getServerUrlConfig alongside mqttConfig2 for its
"ip": the broker-observed public IP that ``_sdes_open_allocate_ports`` reads
from ``_smarthome_auth["raw"]["ip"]`` to put a srflx candidate in the SDES
offer, for a camera on another subnet or across the WAN. When that lookup
failed and the mqttConfig2 broker stood in, the URL was cached and every later
call returned it at once, so the ip was never asked for again until a token
refresh. A later call now starts a background lookup, at most every
``_MQTT_IP_RETRY_S`` and one at a time, until the ip is learned. The cached
URL is returned at once either way: no open waits on that lookup. Closing the
client cancels one in flight.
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
_IP = "203.0.113.7"
_SRV = {"code": 200, "data": {"mqttServerUrl": _SRV_URL, "ip": _IP}}


class _Resp:
    def __init__(self, body, gate):
        self._body = body
        self._gate = gate

    async def json(self, content_type=None):
        await asyncio.sleep(0)  # a real reply yields; concurrency tests need it
        if self._gate is not None:
            await self._gate.wait()  # a slow reply, held until the test says
        return self._body

    async def __aenter__(self):
        return self

    async def __aexit__(self, *exc):
        return False


class _Session:
    """Counts getServerUrlConfig GETs; raises ``exc`` while it is set."""

    def __init__(self):
        self.exc = None
        self.body = _SRV
        self.calls = 0
        self.on_get = None
        self.gate = None  # an asyncio.Event: replies wait on it while set

    def get(self, url, **kw):
        assert "getServerUrlConfig" in url
        self.calls += 1
        if self.on_get is not None:
            self.on_get()
        if self.exc is not None:
            raise self.exc
        return _Resp(self.body, self.gate)

    async def __aenter__(self):
        return self

    async def __aexit__(self, *exc):
        return False


def _camera(config2=True):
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
    c._token_refresh_cb = None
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
    monkeypatch.setenv("AIDOT_MQTT_CONFIG2", "1")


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


def _fallback_open(cam, session):
    """getServerUrlConfig fails, the mqttConfig2 broker stands in, and the
    credentials are fetched afterwards (as the open path does)."""
    session.exc = aiohttp.ClientError("getServerUrlConfig down")
    assert asyncio.run(cam._async_get_mqtt_url()) == _CFG2_URL
    asyncio.run(cam._async_get_smarthome_auth())
    raw = cam._smarthome_auth["raw"]
    assert "ip" not in raw
    session.exc = None
    session.calls = 0
    return raw


async def _call_and_settle(cam):
    """One cached-URL call, then wait out the background lookup it started."""
    url = await cam._async_get_mqtt_url()
    task = getattr(cam, "_mqtt_ip_retry_task", None)
    if task is not None:
        await task
    return url


def _call(cam):
    return asyncio.run(_call_and_settle(cam))


async def _spin(n=10):
    for _ in range(n):
        await asyncio.sleep(0)


def test_a_later_call_learns_the_ip_the_fallback_missed(session, clock):
    cam = _camera()
    raw = _fallback_open(cam, session)
    # Inside the retry interval: the cached URL, and no lookup.
    clock[0] += cc._MQTT_IP_RETRY_S - 1
    assert _call(cam) == _CFG2_URL
    assert session.calls == 0 and "ip" not in raw
    assert getattr(cam, "_mqtt_ip_retry_task", None) is None
    # Past it: one lookup, and the ip lands where the SDES open reads it.
    clock[0] += 1
    assert _call(cam) == _CFG2_URL
    assert session.calls == 1
    assert cam._smarthome_auth["raw"]["ip"] == _IP
    # The broker stays the mqttConfig2 one; the lookup was for the ip only.
    assert cam._mqtt_url == _CFG2_URL
    # Learned: no more lookups.
    clock[0] += 10 * cc._MQTT_IP_RETRY_S
    _call(cam)
    assert session.calls == 1


def test_the_lookup_never_delays_the_call(session, clock):
    """The call returns the cached URL while the lookup it started is still
    waiting on the cloud; the ip arrives when the lookup does."""
    cam = _camera()
    raw = _fallback_open(cam, session)
    clock[0] += cc._MQTT_IP_RETRY_S

    async def _run():
        session.gate = asyncio.Event()
        call = asyncio.ensure_future(cam._async_get_mqtt_url())
        await _spin()
        assert call.done() and call.result() == _CFG2_URL
        task = getattr(cam, "_mqtt_ip_retry_task", None)
        assert task is not None and not task.done()
        assert session.calls == 1 and "ip" not in raw
        session.gate.set()
        await task

    asyncio.run(_run())
    assert raw["ip"] == _IP


def test_one_lookup_at_a_time(session, clock):
    """A lookup slower than the retry interval: later calls do not start a
    second one beside it, and the spacing restarts from the try."""
    cam = _camera()
    raw = _fallback_open(cam, session)
    clock[0] += cc._MQTT_IP_RETRY_S

    async def _run():
        session.gate = asyncio.Event()
        await cam._async_get_mqtt_url()
        first = getattr(cam, "_mqtt_ip_retry_task", None)
        await _spin()
        for _ in range(3):
            clock[0] += 2 * cc._MQTT_IP_RETRY_S
            assert await cam._async_get_mqtt_url() == _CFG2_URL
            await _spin()
            assert getattr(cam, "_mqtt_ip_retry_task", None) is first
        assert session.calls == 1
        session.gate.set()
        await first

    asyncio.run(_run())
    assert session.calls == 1 and raw["ip"] == _IP


def test_a_failed_retry_is_debug_only_and_waits_again(session, clock, caplog):
    cam = _camera()
    raw = _fallback_open(cam, session)
    session.exc = aiohttp.ClientError("still down")
    clock[0] += cc._MQTT_IP_RETRY_S
    caplog.clear()  # the fallback's own line is not this test's subject
    with caplog.at_level(logging.DEBUG, logger=_LOG):
        assert _call(cam) == _CFG2_URL
        # Straight after a failed retry: no second lookup.
        assert _call(cam) == _CFG2_URL
    assert session.calls == 1 and "ip" not in raw
    retry_lines = [r for r in caplog.records if "for its ip" in r.getMessage()]
    assert retry_lines and all(r.levelno == logging.DEBUG for r in retry_lines)
    assert not [r for r in caplog.records if r.levelno >= logging.WARNING]
    # The lookup recovers: the next due call learns the ip.
    session.exc = None
    clock[0] += cc._MQTT_IP_RETRY_S
    _call(cam)
    assert session.calls == 2 and raw["ip"] == _IP


def test_a_reply_without_an_ip_keeps_it_owed(session, clock):
    cam = _camera()
    raw = _fallback_open(cam, session)
    session.body = {"code": 500, "desc": "busy"}
    clock[0] += cc._MQTT_IP_RETRY_S
    assert _call(cam) == _CFG2_URL
    session.body = _SRV
    clock[0] += cc._MQTT_IP_RETRY_S
    _call(cam)
    assert session.calls == 2 and raw["ip"] == _IP


def test_concurrent_calls_ask_once(session, clock):
    cam = _camera()
    _fallback_open(cam, session)
    clock[0] += cc._MQTT_IP_RETRY_S

    async def _both():
        urls = await asyncio.gather(
            cam._async_get_mqtt_url(), cam._async_get_mqtt_url()
        )
        await getattr(cam, "_mqtt_ip_retry_task", None)
        return urls

    assert asyncio.run(_both()) == [_CFG2_URL, _CFG2_URL]
    assert session.calls == 1


def test_a_token_refresh_inside_the_lookup_leaves_the_ip_owed(session, clock):
    # A refresh drops the URL cache and the auth while the lookup is out: the
    # ip has nowhere to go, the lookup ends quietly, and the next full lookup
    # starts afresh.
    cam = _camera()
    _fallback_open(cam, session)
    clock[0] += cc._MQTT_IP_RETRY_S

    def _refreshed():
        cam._mqtt_url = None
        cam._smarthome_auth = None

    session.on_get = _refreshed
    assert _call(cam) == _CFG2_URL
    assert cam._smarthome_auth is None
    assert cam._mqtt_ip_retry_last is not None


def test_no_retry_before_the_credentials_exist(session, clock):
    # No auth to patch yet: nothing is asked, and the ip stays owed.
    cam = _camera()
    session.exc = aiohttp.ClientError("down")
    assert asyncio.run(cam._async_get_mqtt_url()) == _CFG2_URL
    session.exc = None
    session.calls = 0
    clock[0] += cc._MQTT_IP_RETRY_S
    _call(cam)
    assert session.calls == 0
    asyncio.run(cam._async_get_smarthome_auth())
    _call(cam)
    assert session.calls == 1 and cam._smarthome_auth["raw"]["ip"] == _IP


@pytest.mark.parametrize("config2", [True, False])
def test_a_successful_lookup_never_asks_again(session, clock, config2):
    # Unchanged when getServerUrlConfig answers: the URL is cached and later
    # calls make no request, even when the reply named no ip.
    session.body = {"code": 200, "data": {"mqttServerUrl": _SRV_URL}}
    cam = _camera(config2=config2)
    asyncio.run(cam._async_get_smarthome_auth())
    url = asyncio.run(cam._async_get_mqtt_url())
    assert url == (_CFG2_URL if config2 else _SRV_URL)
    session.calls = 0
    for _ in range(3):
        clock[0] += 10 * cc._MQTT_IP_RETRY_S
        assert _call(cam) == url
    assert session.calls == 0
    assert getattr(cam, "_mqtt_ip_retry_task", None) is None
    assert "ip" not in cam._smarthome_auth["raw"]


def test_closing_the_client_cancels_the_lookup(
    session, clock, make_camera_device_client
):
    """A lookup in flight when the client closes is cancelled, and a call
    after the close starts no other."""
    cam = make_camera_device_client("A001064")
    cam._user_info = _camera()._user_info

    async def _run():
        session.exc = aiohttp.ClientError("getServerUrlConfig down")
        assert await cam._async_get_mqtt_url() == _CFG2_URL
        await cam._async_get_smarthome_auth()
        session.exc = None
        session.calls = 0
        session.gate = asyncio.Event()
        clock[0] += cc._MQTT_IP_RETRY_S
        await cam._async_get_mqtt_url()
        task = cam._mqtt_ip_retry_task
        await _spin()
        assert task is not None and not task.done() and session.calls == 1
        await cam.close()
        await _spin()
        assert task.cancelled()
        assert cam._mqtt_ip_retry_task is None
        clock[0] += cc._MQTT_IP_RETRY_S
        await cam._async_get_mqtt_url()
        assert cam._mqtt_ip_retry_task is None and session.calls == 1

    asyncio.run(_run())


# -- A rebuilt credential record owes the ip too --------------------------- #
#
# The ip reaches _smarthome_auth["raw"] only on a lookup of the broker URL,
# and the URL is cached. A record rebuilt while it stays cached (the shared
# MQTT password changed, or a broker refusal dropped the record) had no ip
# and nothing asked for it again until a token refresh - on the normal
# success path as much as after the fallback.


def _normal_open(cam, session):
    """getServerUrlConfig answers with the ip, as on the normal path."""
    asyncio.run(cam._async_get_smarthome_auth())
    assert asyncio.run(cam._async_get_mqtt_url()) == _SRV_URL
    assert cam._smarthome_auth["raw"]["ip"] == _IP
    assert getattr(cam, "_mqtt_ip_retry_last", None) is None
    session.calls = 0


def _rotate(cam):
    """Another login (or a broker refusal's refetch) changed the shared
    password: the cached record disagrees with it and is rebuilt."""
    cam._user_info["mqttPassword"] = "P2"


def _drop(cam):
    """A broker refusal dropped this client's record; the password in
    login_info is already the new one."""
    cam._smarthome_auth = None


@pytest.mark.parametrize("rebuild", [_rotate, _drop])
def test_a_rebuilt_record_learns_its_ip_in_the_background(session, clock, rebuild):
    cam = _camera(config2=False)
    _normal_open(cam, session)
    old = cam._smarthome_auth
    rebuild(cam)
    asyncio.run(cam._async_get_smarthome_auth())
    raw = cam._smarthome_auth["raw"]
    assert cam._smarthome_auth is not old and "ip" not in raw
    assert session.calls == 0  # the credential fetch itself asks nothing
    # The next cached-URL call returns at once and starts one lookup.
    assert _call(cam) == _SRV_URL
    assert session.calls == 1
    assert raw["ip"] == _IP
    assert cam._mqtt_url == _SRV_URL
    # Learned: no more lookups.
    for _ in range(3):
        clock[0] += 10 * cc._MQTT_IP_RETRY_S
        _call(cam)
    assert session.calls == 1


def test_no_lookup_when_the_record_keeps_its_ip(session, clock):
    cam = _camera(config2=False)
    _normal_open(cam, session)
    for _ in range(3):
        clock[0] += 10 * cc._MQTT_IP_RETRY_S
        asyncio.run(cam._async_get_smarthome_auth())  # the cached record
        _call(cam)
    assert session.calls == 0
    assert getattr(cam, "_mqtt_ip_retry_task", None) is None


def test_no_lookup_when_the_rebuilt_record_has_an_ip(session, clock):
    cam = _camera(config2=False)
    _normal_open(cam, session)
    rebuilt = {"mqttUser": "u1", "mqttPassword": "P2", "raw": {"ip": _IP}}

    async def _fetch():
        cam._smarthome_auth = rebuilt
        return rebuilt

    cam._async_fetch_smarthome_auth = _fetch
    asyncio.run(cam._async_get_smarthome_auth())
    clock[0] += cc._MQTT_IP_RETRY_S
    _call(cam)
    assert session.calls == 0
    assert getattr(cam, "_mqtt_ip_retry_last", None) is None


def test_no_background_lookup_when_the_url_was_dropped_too(session, clock):
    # A token refresh drops both: the next call is a full lookup, which
    # fills the ip itself, and nothing is left owed.
    cam = _camera(config2=False)
    _normal_open(cam, session)
    cam._smarthome_auth = None
    cam._mqtt_url = None
    asyncio.run(cam._async_get_smarthome_auth())
    assert getattr(cam, "_mqtt_ip_retry_last", None) is None
    assert _call(cam) == _SRV_URL
    assert session.calls == 1
    assert cam._smarthome_auth["raw"]["ip"] == _IP
    assert getattr(cam, "_mqtt_ip_retry_task", None) is None


def test_a_rebuilt_record_keeps_the_retry_spacing(session, clock):
    cam = _camera(config2=False)
    _normal_open(cam, session)
    _rotate(cam)
    asyncio.run(cam._async_get_smarthome_auth())
    raw = cam._smarthome_auth["raw"]
    session.exc = aiohttp.ClientError("down")
    _call(cam)  # due at once: one lookup, which fails
    assert session.calls == 1
    # Within the spacing: neither a call nor another rebuild asks again.
    clock[0] += cc._MQTT_IP_RETRY_S - 1
    _call(cam)
    cam._user_info["mqttPassword"] = "P3"
    asyncio.run(cam._async_get_smarthome_auth())
    raw = cam._smarthome_auth["raw"]
    _call(cam)
    assert session.calls == 1 and "ip" not in raw
    # Past it: the next call learns the ip for the newest record.
    session.exc = None
    clock[0] += 1
    _call(cam)
    assert session.calls == 2 and raw["ip"] == _IP


def test_a_rebuilt_record_asks_once_however_many_calls(session, clock):
    cam = _camera(config2=False)
    _normal_open(cam, session)
    _rotate(cam)
    asyncio.run(cam._async_get_smarthome_auth())

    async def _run():
        session.gate = asyncio.Event()
        urls = await asyncio.gather(*(cam._async_get_mqtt_url() for _ in range(3)))
        task = cam._mqtt_ip_retry_task
        await _spin()
        assert urls == [_SRV_URL] * 3 and not task.done()
        session.gate.set()
        await task

    asyncio.run(_run())
    assert session.calls == 1
    assert cam._smarthome_auth["raw"]["ip"] == _IP


def test_no_lookup_under_the_mqtt_url_override(session, clock, monkeypatch):
    monkeypatch.setenv("AIDOT_MQTT_URL", "ws://127.0.0.1:1883/mqtt")
    cam = _camera(config2=False)
    asyncio.run(cam._async_get_smarthome_auth())
    asyncio.run(cam._async_get_mqtt_url())
    _rotate(cam)
    asyncio.run(cam._async_get_smarthome_auth())
    clock[0] += cc._MQTT_IP_RETRY_S
    _call(cam)
    assert session.calls == 0
    assert getattr(cam, "_mqtt_ip_retry_last", None) is None

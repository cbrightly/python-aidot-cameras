"""What a view asks the cloud for while it opens survives an expired sign-in.

The wake, the ICE config and batchGetDeviceUserInfo sent the token they had and
gave up when the cloud refused it, so the first view after another login of the
account could fail until the next motion poll renewed the token. Everything
else went through ``_cloud_request``, which renews it and asks once more.
"""

from __future__ import annotations

import asyncio
import json

import pytest

import aidot_cameras.camera.client as cc

EXPIRED = {"code": 21026, "desc": "Please login again."}
ICE = {"app": [], "dev": [{"uris": ["turn:relay.invalid:3478"]}]}


class _Cloud:
    """Refuses every token but ``good``, with HTTP 200 as the cloud does."""

    def __init__(self, answer, good="new", delay=0.0):
        self.answer, self.good, self.delay = answer, good, delay
        self.calls = []

    def __call__(self, *a, **k):
        return self

    async def __aenter__(self):
        return self

    async def __aexit__(self, *a):
        return False

    def post(self, url, *, headers, **kw):
        return self._request(url, headers, kw)

    get = post

    def _request(self, url, headers, kw):
        cloud, token = self, headers.get("Token") or headers.get("token")
        body = kw.get("json") or json.loads(kw.get("data") or "null")
        self.calls.append((url.rsplit("/", 1)[-1].split("?")[0], token, body))

        class _Resp:
            status = 200

            async def __aenter__(self):
                await asyncio.sleep(cloud.delay)
                return self

            async def __aexit__(self, *a):
                return False

            async def json(self, content_type=None):
                return cloud.answer if token == cloud.good else EXPIRED

        return _Resp()

    @property
    def tokens(self):
        return [t for _, t, _ in self.calls]


@pytest.fixture
def cam(make_camera_device_client, monkeypatch):
    c = make_camera_device_client("A001513")
    c._region = "us"
    c._user_info["accessToken"] = "old"
    c.refreshes = 0

    async def _refresh(force_login=False):
        c.refreshes += 1
        c.forced = force_login
        await asyncio.sleep(0)
        c._user_info["accessToken"] = "new"
        return True

    async def _nosleep(d, _real=asyncio.sleep):
        await _real(0)

    c.set_token_refresh_cb(_refresh)
    monkeypatch.setattr(cc.asyncio, "sleep", _nosleep)
    return c


def _use(monkeypatch, cloud):
    import aiohttp

    monkeypatch.setattr(aiohttp, "ClientSession", cloud)
    return cloud


def test_the_wake_goes_out_again_with_the_new_token(cam, monkeypatch):
    cloud = _use(monkeypatch, _Cloud({"code": 200}))
    assert asyncio.run(cam.async_wake_camera()) is True
    assert cloud.tokens == ["old", "new"]
    assert cam.refreshes == 1
    assert cloud.calls[1][2] == {"deviceId": cam.device_id, "status": "wakeup"}


def test_the_wake_of_the_signalling_goes_out_again_too(cam, monkeypatch):
    cloud = _use(monkeypatch, _Cloud({"code": 200}))
    asyncio.run(cam._async_platform_wake())
    assert [c[:2] for c in cloud.calls] == [
        ("lowPowerActiveState", "old"),
        ("lowPowerActiveState", "new"),
    ]


def test_the_ice_config_is_asked_for_again(cam, monkeypatch):
    cloud = _use(monkeypatch, _Cloud(ICE))
    assert asyncio.run(cam.async_get_ice_config_http()) == ICE
    assert cloud.tokens == ["old", "new"]


def test_a_refused_token_is_not_handed_on_as_an_ice_config(cam, monkeypatch):
    _use(monkeypatch, _Cloud(ICE, good="other"))
    assert asyncio.run(cam.async_get_ice_config_http()) is None


def test_the_device_user_info_is_asked_for_again(cam, monkeypatch):
    item = {"deviceId": cam.device_id, "userId": 7}
    cloud = _use(monkeypatch, _Cloud([item]))
    assert asyncio.run(cam.async_get_device_user_info()) == item
    assert cloud.tokens == ["old", "new"]


@pytest.mark.parametrize("code", [21026, 21025])
def test_an_opens_requests_together_cost_one_refresh(cam, monkeypatch, code):
    """A forced login is not shared between callers, and a second one would
    void the token the first had just brought."""
    monkeypatch.setitem(EXPIRED, "code", code)
    _use(monkeypatch, _Cloud({**ICE, "code": 200}))

    async def _go():
        return await asyncio.gather(
            cam.async_get_ice_config_http(),
            cam.async_get_device_user_info(),
            cam.async_wake_camera(),
        )

    ice, _, woken = asyncio.run(_go())
    assert ice and woken
    assert cam.refreshes == 1
    assert cam.forced is (code == 21025)


def test_a_valid_token_costs_the_wake_nothing(cam, monkeypatch):
    cam._user_info["accessToken"] = "new"
    cloud = _use(monkeypatch, _Cloud({"code": 200}))
    assert asyncio.run(cam.async_wake_camera()) is True
    assert cloud.tokens == ["new"]
    assert cam.refreshes == 0


def test_a_failed_wake_tries_for_a_new_token_once_only(cam, monkeypatch):
    tried = []

    async def _fails(force_login=False):
        tried.append(force_login)
        return False

    cam.set_token_refresh_cb(_fails)
    cloud = _use(monkeypatch, _Cloud({"code": 200}))
    assert asyncio.run(cam.async_wake_camera()) is False
    assert len(tried) == 1
    assert cloud.tokens == ["old", "old"]


def test_a_login_that_hangs_does_not_hold_the_wake(cam, monkeypatch):
    """It goes on alone, and the token it brings serves the next request."""
    monkeypatch.setattr(cc, "_OPEN_REFRESH_MAX_S", 0.05)
    cloud = _use(monkeypatch, _Cloud({"code": 200}))

    async def _go():
        gate = asyncio.Event()

        async def _slow(force_login=False):
            cam.refreshes += 1
            await gate.wait()
            cam._user_info["accessToken"] = "new"
            return True

        cam.set_token_refresh_cb(_slow)
        first = await asyncio.wait_for(cam.async_wake_camera(), 5)
        gate.set()
        for _ in range(5):
            await asyncio.sleep(0)
        return first, await cam.async_wake_camera()

    assert asyncio.run(_go()) == (False, True)
    assert cam.refreshes == 1
    assert cloud.tokens == ["old", "old", "new"]

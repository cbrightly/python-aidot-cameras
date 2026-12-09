"""A battery keep-alive renewal is judged by the reply's code, not its status.

``_async_set_keep_alive`` read only the HTTP status, and only to log it, but
the cloud reports a refused setKeepAliveTime (a stale token included) in the
reply's ``code``, so a renewal it turned down looked like success and the
camera could go back to sleep mid-view with nothing in the log. The reply's ``code`` now decides: a refusal is
a WARNING naming the camera and returns False, and a stale-token code refreshes
the token and retries once.
"""

import asyncio
import logging
from unittest.mock import patch

from aidot_cameras.device_client import CameraDeviceClient

DEVICE_ID = "0123abcd0123abcd0123abcd0123abcd"


def _camera(refresh_calls: list) -> CameraDeviceClient:
    c = CameraDeviceClient.__new__(CameraDeviceClient)
    c._user_info = {"id": "u1", "accessToken": "stale"}
    c._region = "us"
    c.device_id = DEVICE_ID

    async def _refresh(force_login=False):
        refresh_calls.append(force_login)
        c._user_info["accessToken"] = "fresh"
        return True

    c._token_refresh_cb = _refresh
    return c


def _run(camera, replies):
    """Call the renewal against scripted replies; return (result, posts)."""
    posts = []
    replies = list(replies)

    class _Resp:
        def __init__(self, body):
            self._body = body
            self.status = 200

        async def __aenter__(self):
            return self

        async def __aexit__(self, *a):
            return False

        async def json(self, content_type=None):
            return self._body

    class _Sess:
        async def __aenter__(self):
            return self

        async def __aexit__(self, *a):
            return False

        def post(self, url, headers=None, timeout=None, json=None):
            posts.append({"url": url, "headers": headers, "json": json})
            return _Resp(replies.pop(0))

    with patch("aiohttp.ClientSession", lambda: _Sess()):
        result = asyncio.run(camera._async_set_keep_alive())
    return result, posts


def _warnings(caplog):
    return [r for r in caplog.records if r.levelno == logging.WARNING]


def test_an_accepted_renewal_is_a_success(caplog):
    refreshes = []
    with caplog.at_level(logging.DEBUG, logger="aidot_cameras.camera.client"):
        ok, posts = _run(_camera(refreshes), [{"code": 200, "desc": "success"}])
    assert ok is True
    assert len(posts) == 1
    assert posts[0]["url"].endswith(f"/devices/{DEVICE_ID}/setKeepAliveTime")
    assert posts[0]["json"] == {"keepAliveTime": 25}
    assert refreshes == []
    assert _warnings(caplog) == []


def test_a_refused_renewal_is_a_warning_and_a_failure(caplog):
    refreshes = []
    with caplog.at_level(logging.DEBUG, logger="aidot_cameras.camera.client"):
        ok, posts = _run(_camera(refreshes), [{"code": 30001, "desc": "refused"}])
    assert ok is False
    assert len(posts) == 1  # not an auth code: no refresh, no retry
    assert refreshes == []
    warnings = _warnings(caplog)
    assert len(warnings) == 1
    assert DEVICE_ID in warnings[0].getMessage()
    assert "30001" in warnings[0].getMessage()


def test_a_stale_token_is_refreshed_and_the_renewal_retried_once(caplog):
    refreshes = []
    with caplog.at_level(logging.DEBUG, logger="aidot_cameras.camera.client"):
        ok, posts = _run(
            _camera(refreshes),
            [{"code": 21026, "desc": "token expired"}, {"code": 200}],
        )
    assert ok is True
    assert refreshes == [False]  # 21026: the refresh token, not a full login
    assert len(posts) == 2
    assert posts[0]["headers"]["Token"] == "stale"
    assert posts[1]["headers"]["Token"] == "fresh"  # the retry carries the new one
    assert _warnings(caplog) == []


def test_a_retry_refused_again_fails_without_another_retry(caplog):
    refreshes = []
    with caplog.at_level(logging.DEBUG, logger="aidot_cameras.camera.client"):
        ok, posts = _run(
            _camera(refreshes),
            [{"code": 21027, "desc": "login again"}, {"code": 21026}],
        )
    assert ok is False
    assert refreshes == [True]  # 21027: a void session asks for a full login
    assert len(posts) == 2  # one retry, never a third POST
    warnings = _warnings(caplog)
    assert len(warnings) == 1
    assert DEVICE_ID in warnings[0].getMessage()


def test_a_network_failure_is_still_a_quiet_failure(caplog):
    camera = _camera([])

    class _Sess:
        async def __aenter__(self):
            raise OSError("connect failed")

        async def __aexit__(self, *a):
            return False

    with caplog.at_level(logging.DEBUG, logger="aidot_cameras.camera.client"):
        with patch("aiohttp.ClientSession", lambda: _Sess()):
            ok = asyncio.run(camera._async_set_keep_alive())
    assert ok is False
    assert _warnings(caplog) == []


def test_a_run_of_refusals_warns_once_and_the_recovery_is_logged(caplog):
    # The renewal repeats every few seconds while a battery camera is viewed:
    # a cloud that keeps refusing must not put a WARNING in the log each time.
    camera = _camera([])
    with caplog.at_level(logging.DEBUG, logger="aidot_cameras.camera.client"):
        results = [
            _run(camera, [{"code": 30001, "desc": "refused"}])[0] for _ in range(3)
        ]
        recovered, _ = _run(camera, [{"code": 200}])
        again, _ = _run(camera, [{"code": 30001, "desc": "refused"}])
    assert results == [False, False, False]
    assert recovered is True and again is False
    warnings = _warnings(caplog)
    assert len(warnings) == 2  # the first refusal, and the first after recovery
    infos = [
        r
        for r in caplog.records
        if r.levelno == logging.INFO and "accepted again" in r.getMessage()
    ]
    assert len(infos) == 1

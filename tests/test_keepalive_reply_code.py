"""A battery keep-alive renewal is judged by the reply's code, not its status.

``_async_set_keep_alive`` read only the HTTP status, and only to log it, but
the cloud reports a refused setKeepAliveTime (a stale token included) in the
reply's ``code``, so a renewal it turned down looked like success and the
camera could go back to sleep mid-view with nothing in the log. The reply's ``code`` now decides: a refusal is
a WARNING naming the camera and returns False, and a stale-token code refreshes
the token and retries once.

Only a reply that says so is an acceptance: an HTTP error status, a body that
is not a JSON object, and one with no ``code`` are failures too, under the same
once-per-run WARNING.
"""

import asyncio
import json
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


class _Reply:
    """A scripted reply with a status other than 200, or a body that is not JSON."""

    def __init__(self, body=None, status=200, raw=False):
        self.body, self.status, self.raw = body, status, raw


def _run(camera, replies):
    """Call the renewal against scripted replies; return (result, posts).

    A reply is a decoded body served with HTTP 200, or a ``_Reply``.
    """
    posts = []
    replies = list(replies)

    class _Resp:
        def __init__(self, reply):
            if not isinstance(reply, _Reply):
                reply = _Reply(reply)
            self._reply = reply
            self.status = reply.status

        async def __aenter__(self):
            return self

        async def __aexit__(self, *a):
            return False

        async def json(self, content_type=None):
            if self._reply.raw:
                raise json.JSONDecodeError("Expecting value", "<html>", 0)
            return self._reply.body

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


def _one_refusal_warning(caplog):
    warnings = _warnings(caplog)
    assert len(warnings) == 1
    assert DEVICE_ID in warnings[0].getMessage()
    return warnings[0].getMessage()


def test_a_reply_without_a_code_is_a_failure(caplog):
    with caplog.at_level(logging.DEBUG, logger="aidot_cameras.camera.client"):
        ok, posts = _run(_camera([]), [{"desc": "success"}])
    assert ok is False
    assert len(posts) == 1
    assert "code=None" in _one_refusal_warning(caplog)


def test_a_body_that_is_not_an_object_is_a_failure(caplog):
    for body in ([], "ok", None, 200):
        caplog.clear()
        with caplog.at_level(logging.DEBUG, logger="aidot_cameras.camera.client"):
            ok, _ = _run(_camera([]), [body])
        assert ok is False, body
        _one_refusal_warning(caplog)


def test_a_server_error_is_a_failure_whatever_its_body_says(caplog):
    for reply in (
        _Reply({"code": 200}, status=503),
        _Reply({}, status=500),
        _Reply(raw=True, status=502),  # an HTML error page from a proxy
        _Reply({"code": 0}, status=404),
    ):
        caplog.clear()
        with caplog.at_level(logging.DEBUG, logger="aidot_cameras.camera.client"):
            ok, posts = _run(_camera([]), [reply])
        assert ok is False, reply.status
        assert len(posts) == 1
        assert f"status={reply.status}" in _one_refusal_warning(caplog)


def test_a_success_body_that_is_not_json_is_a_failure(caplog):
    with caplog.at_level(logging.DEBUG, logger="aidot_cameras.camera.client"):
        ok, _ = _run(_camera([]), [_Reply(raw=True)])
    assert ok is False
    _one_refusal_warning(caplog)


def test_every_success_code_is_an_acceptance(caplog):
    for code in (0, 200, "0", "200"):
        caplog.clear()
        with caplog.at_level(logging.DEBUG, logger="aidot_cameras.camera.client"):
            ok, _ = _run(_camera([]), [_Reply({"code": code}, status=200)])
        assert ok is True, code
        assert _warnings(caplog) == []
    with caplog.at_level(logging.DEBUG, logger="aidot_cameras.camera.client"):
        ok, _ = _run(_camera([]), [_Reply({"code": 0}, status=204)])
    assert ok is True  # any 2xx


def test_a_boolean_code_is_not_a_success_code(caplog):
    with caplog.at_level(logging.DEBUG, logger="aidot_cameras.camera.client"):
        ok, _ = _run(_camera([]), [{"code": False}])
    assert ok is False


def test_failed_replies_of_every_kind_share_the_once_per_run_warning(caplog):
    camera = _camera([])
    with caplog.at_level(logging.DEBUG, logger="aidot_cameras.camera.client"):
        results = [
            _run(camera, [reply])[0]
            for reply in (
                {"desc": "no code"},
                _Reply({"code": 200}, status=500),
                [],
                {"code": 30001},
            )
        ]
        recovered, _ = _run(camera, [{"code": 0}])
    assert results == [False] * 4
    assert recovered is True
    assert len(_warnings(caplog)) == 1
    assert any(
        r.levelno == logging.INFO and "accepted again" in r.getMessage()
        for r in caplog.records
    )


def test_the_status_is_that_of_the_retry_after_a_token_refresh(caplog):
    refreshes = []
    with caplog.at_level(logging.DEBUG, logger="aidot_cameras.camera.client"):
        ok, posts = _run(
            _camera(refreshes),
            [_Reply({"code": 21026}, status=401), {"code": 200}],
        )
    assert ok is True
    assert refreshes == [False]
    assert len(posts) == 2
    assert _warnings(caplog) == []

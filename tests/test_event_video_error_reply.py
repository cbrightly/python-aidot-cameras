"""An error reply to getEventVideoUrl is reported as what it is.

The reply was summarised for the debug log before its code was checked, by
reading ``data`` as an object. An error reply whose ``data`` is a string made
that raise, so the warning that carries the cloud's actual answer never ran
and an unrelated-looking AttributeError was logged at ERROR in its place.
"""

import asyncio
import logging
import types

import pytest

from aidot_cameras.camera import client as cc


def _media(body, monkeypatch):
    async def _reply(self, method, url, **kw):
        return body

    monkeypatch.setattr(cc, "_cloud_request", _reply)
    cam = types.SimpleNamespace(
        device_id="dev-test", _aidot_v32_base="https://cloud", _aidot_headers=dict
    )
    return asyncio.run(cc.CameraMixin.async_get_event_video_media(cam, "ev1"))


@pytest.mark.parametrize("data", ["expired", ["expired"], 7])
def test_an_error_reply_with_non_object_data_gets_the_warning(
    data, monkeypatch, caplog
):
    with caplog.at_level(logging.DEBUG, logger=cc._LOGGER.name):
        assert _media({"code": 500, "data": data}, monkeypatch) is None
    levels = [r.levelno for r in caplog.records]
    assert logging.ERROR not in levels
    warning = next(r for r in caplog.records if r.levelno == logging.WARNING)
    assert "getEventVideoUrl code=500" in warning.getMessage()
    assert "expired" in warning.getMessage() or "7" in warning.getMessage()


def test_a_good_reply_still_resolves_and_counts_its_urls(monkeypatch, caplog):
    body = {
        "code": 200,
        "data": {
            "eventUrlList": [
                {"videoUrlList": [{"url": "https://cdn/clip.m3u8", "type": 2}]}
            ]
        },
    }
    with caplog.at_level(logging.DEBUG, logger=cc._LOGGER.name):
        assert _media(body, monkeypatch) == (
            "https://cdn/clip.m3u8",
            "application/x-mpegURL",
        )
    assert "1 url(s)" in caplog.text


def test_a_good_reply_with_no_urls_is_none(monkeypatch):
    assert _media({"code": 200, "data": {}}, monkeypatch) is None
    assert _media({"code": 200, "data": None}, monkeypatch) is None

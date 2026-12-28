"""One list for several cameras, and the server picking the kinds, as the app asks."""

import asyncio

import aidot_cameras.camera.client as cc


class _Client:
    device_id = "one"
    _aidot_v32_base = "https://api.invalid/v32/api/ipc"

    def _aidot_headers(self):
        return {}

    async_get_cloud_recordings = cc.CameraMixin.async_get_cloud_recordings


def _asked(monkeypatch, **kwargs):
    seen = []

    async def _raw(self, body, *, timeout):
        seen.append(body)
        return {"code": 200, "data": {"total": 1, "list": [{"eventUuid": "e"}]}}

    monkeypatch.setattr(cc, "_event_recording_list_raw", _raw)
    found = asyncio.run(_Client().async_get_cloud_recordings(1, 2, **kwargs))
    assert found == [{"eventUuid": "e"}]
    return seen[0]


def test_this_camera_and_every_kind_unless_told_otherwise(monkeypatch):
    assert _asked(monkeypatch) == {
        "deviceIds": ["one"],
        "pageNum": 1,
        "pageSize": 10,
        "recordSta": 1,
        "recordEnd": 2,
    }


def test_several_cameras_and_only_some_kinds(monkeypatch):
    body = _asked(monkeypatch, page=3, device_ids=["one", "two"], event_codes=["4"])
    assert body["deviceIds"] == ["one", "two"]
    assert body["eventCodes"] == ["4"]
    assert body["pageNum"] == 3

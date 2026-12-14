"""Unit tests for the go2rtc REST client + prefer/fallback helper.

No network: a hand-written fake aiohttp session models the go2rtc API
(GET /api, GET/PUT/DELETE /api/streams).
"""

import asyncio
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from aidot_cameras.camera.go2rtc import (
    PLACEHOLDER_SOURCE,
    EnsureOutcome,
    Go2rtcClient,
    async_ensure_stream,
    async_remove_stream,
    prefer_go2rtc,
)


class _Resp:
    def __init__(self, status, json_data=None, text=""):
        self.status = status
        self._json = json_data if json_data is not None else {}
        self._text = text

    async def __aenter__(self):
        return self

    async def __aexit__(self, *a):
        return False

    async def json(self):
        return self._json

    async def text(self):
        return self._text


class _FakeSession:
    def __init__(
        self,
        *,
        api_status=200,
        streams=None,
        put_status=200,
        put_text="",
        delete_status=200,
        raise_on=(),
        write_delay=0.0,
    ):
        self.api_status = api_status
        self.streams = streams if streams is not None else {}
        self.put_status = put_status
        self.put_text = put_text
        self.write_delay = write_delay
        self.writes_in_flight = 0
        self.max_writes_in_flight = 0
        self.delete_status = delete_status
        self.raise_on = set(raise_on)
        self.calls = []

    def get(self, url, **kw):
        self.calls.append(("GET", url, kw.get("params")))
        if "get" in self.raise_on:
            raise OSError("connection refused")
        if url.endswith("/api"):
            return _Resp(self.api_status)
        if url.endswith("/api/streams"):
            return _Resp(200, self.streams)
        return _Resp(404)

    def put(self, url, **kw):
        self.calls.append(("PUT", url, kw.get("params")))
        if "put" in self.raise_on:
            raise OSError("connection refused")
        return self._write(_Resp(self.put_status, text=self.put_text))

    def delete(self, url, **kw):
        self.calls.append(("DELETE", url, kw.get("params")))
        return self._write(_Resp(self.delete_status))

    def _write(self, resp):
        """A write that takes ``write_delay`` and counts how many overlap."""
        session = self

        class _Timed:
            async def __aenter__(self_):
                session.writes_in_flight += 1
                session.max_writes_in_flight = max(
                    session.max_writes_in_flight, session.writes_in_flight
                )
                await asyncio.sleep(session.write_delay)
                return resp

            async def __aexit__(self_, *a):
                session.writes_in_flight -= 1
                return False

        return _Timed()


def test_available():
    assert asyncio.run(Go2rtcClient(_FakeSession(api_status=200)).available()) is True
    assert asyncio.run(Go2rtcClient(_FakeSession(api_status=500)).available()) is False
    assert (
        asyncio.run(Go2rtcClient(_FakeSession(raise_on={"get"})).available()) is False
    )


def test_list_and_has_stream():
    s = _FakeSession(streams={"cam1": {}, "cam2": {}})
    c = Go2rtcClient(s)
    assert set(asyncio.run(c.list_streams())) == {"cam1", "cam2"}
    assert asyncio.run(c.has_stream("cam1")) is True
    assert asyncio.run(c.has_stream("nope")) is False


def test_ensure_stream():
    s = _FakeSession(put_status=200)
    assert asyncio.run(Go2rtcClient(s).ensure_stream("cam", "rtsp://x/y")) is True
    # the PUT carries name + src params
    put = [c for c in s.calls if c[0] == "PUT"][0]
    # An ORDERED list, not a dict: go2rtc serves a consumer from the first
    # source whose codecs match, so src order is part of the contract.
    assert put[2] == [("name", "cam"), ("src", "rtsp://x/y")]
    assert (
        asyncio.run(Go2rtcClient(_FakeSession(put_status=500)).ensure_stream("c", "s"))
        is False
    )
    assert (
        asyncio.run(
            Go2rtcClient(_FakeSession(raise_on={"put"})).ensure_stream("c", "s")
        )
        is False
    )


def test_ensure_stream_extra_sources_follow_the_primary():
    """A transcoding source is registered AFTER the live one, so it is used
    only by a consumer the live source cannot satisfy (HA's AAC-only HLS
    player), and never in place of the passthrough."""
    s = _FakeSession(put_status=200)
    assert (
        asyncio.run(
            Go2rtcClient(s).ensure_stream(
                "cam", "rtsp://x/y", extra_sources=("ffmpeg:cam#audio=aac",)
            )
        )
        is True
    )
    put = [c for c in s.calls if c[0] == "PUT"][0]
    assert put[2] == [
        ("name", "cam"),
        ("src", "rtsp://x/y"),
        ("src", "ffmpeg:cam#audio=aac"),
    ]


def test_remove_stream():
    assert (
        asyncio.run(Go2rtcClient(_FakeSession(delete_status=200)).remove_stream("cam"))
        is True
    )
    assert (
        asyncio.run(Go2rtcClient(_FakeSession(delete_status=404)).remove_stream("cam"))
        is False
    )


def test_rtsp_url():
    c = Go2rtcClient(_FakeSession(), base_url="http://ha.example.test:1984")
    assert c.rtsp_url("rear") == "rtsp://ha.example.test:8554/rear"
    assert c.rtsp_url("rear", rtsp_port=18554) == "rtsp://ha.example.test:18554/rear"


def test_prefer_go2rtc_registers_and_returns_url():
    s = _FakeSession(api_status=200, put_status=200)
    url = asyncio.run(
        prefer_go2rtc(
            s, "rear", "rtsp://cam/src", base_url="http://ha.example.test:1984"
        )
    )
    assert url == "rtsp://ha.example.test:8554/rear"


def test_prefer_go2rtc_falls_back_when_unavailable():
    # go2rtc down -> None (caller serves directly / HLS)
    assert asyncio.run(prefer_go2rtc(_FakeSession(api_status=502), "rear", "s")) is None
    assert (
        asyncio.run(prefer_go2rtc(_FakeSession(raise_on={"get"}), "rear", "s")) is None
    )


def test_prefer_go2rtc_none_when_register_fails():
    assert (
        asyncio.run(
            prefer_go2rtc(_FakeSession(api_status=200, put_status=500), "rear", "s")
        )
        is None
    )


def test_prefer_go2rtc_uses_a_stream_go2rtc_kept_despite_a_400():
    # go2rtc can answer the register call with 400 - a duplicate key in its own
    # config makes it reject every PUT - while still holding the stream. Falling
    # back on that 400 downgrades a camera go2rtc can actually serve to HLS.
    s = _FakeSession(api_status=200, put_status=400, streams={"rear": {}})
    url = asyncio.run(
        prefer_go2rtc(
            s, "rear", "rtsp://cam/src", base_url="http://ha.example.test:1984"
        )
    )
    assert url == "rtsp://ha.example.test:8554/rear"


if __name__ == "__main__":
    _fail = 0
    for _k, _v in sorted(globals().items()):
        if _k.startswith("test_"):
            try:
                _v()
                print(f"PASS {_k}")
            except Exception as _e:
                _fail += 1
                print(f"FAIL {_k}: {_e}")
    raise SystemExit(1 if _fail else 0)


def test_a_rejected_register_call_logs_what_go2rtc_said(caplog):
    # go2rtc 1.9.9 answers every PUT with 400 once its own config file holds a
    # duplicate key, and the body names the key: the one line that explains a
    # wall of "failed http=400" warnings. Logged on one line, cut short.
    s = _FakeSession(
        put_status=400,
        put_text='yaml: unmarshal errors:\n  line 4: mapping key "aidot_x" already defined at line 2\n'
        + "x" * 300,
    )
    with caplog.at_level("WARNING"):
        assert asyncio.run(Go2rtcClient(s).ensure_stream("cam", "rtsp://x/y")) is False
    (rec,) = [r for r in caplog.records if "failed http=400" in r.getMessage()]
    msg = rec.getMessage()
    assert 'mapping key "aidot_x" already defined' in msg
    assert "\n" not in msg and len(msg) < 260


def test_writes_to_one_go2rtc_never_overlap_even_from_two_clients():
    # go2rtc 1.9.9 saves every PUT and DELETE by reading its config file,
    # patching it and writing it back with nothing guarding the read-modify-
    # write. Two overlapping writes - for any two streams - can tear the file:
    # keys lost, or one duplicated, after which go2rtc rejects every later
    # write with 400 until the file is fixed by hand (reproduced 2026-10-08).
    # So the client queues every write to one server, across client objects.
    s = _FakeSession(write_delay=0.02)

    async def run():
        a, b = (
            Go2rtcClient(s, "http://127.0.0.1:1984"),
            Go2rtcClient(s, "http://127.0.0.1:1984/"),
        )
        await asyncio.gather(
            a.ensure_stream("cam_a", "rtsp://x/a"),
            b.ensure_stream("cam_b", "rtsp://x/b"),
            a.remove_stream("cam_c"),
            b.ensure_stream("cam_d", "rtsp://x/d"),
        )

    asyncio.run(run())
    assert len(s.calls) == 4
    assert s.max_writes_in_flight == 1


def test_writes_to_different_go2rtc_servers_do_not_queue_on_each_other():
    s = _FakeSession(write_delay=0.02)

    async def run():
        a, b = (
            Go2rtcClient(s, "http://127.0.0.1:1984"),
            Go2rtcClient(s, "http://127.0.0.1:1985"),
        )
        await asyncio.gather(
            a.ensure_stream("cam_a", "rtsp://x/a"),
            b.ensure_stream("cam_b", "rtsp://x/b"),
        )

    asyncio.run(run())
    assert s.max_writes_in_flight == 2


# --- async_ensure_stream / async_remove_stream: the one locked write path ---

_API = "http://127.0.0.1:1984"


def _seq(s):
    """The calls as (method, stream name) - what go2rtc sees, in order."""
    out = []
    for method, _url, params in s.calls:
        if isinstance(params, dict):
            out.append((method, params.get("src")))
        elif params:
            out.append((method, dict(params).get("name")))
        else:
            out.append((method, None))
    return out


def test_ensure_sends_one_put_with_the_source():
    s = _FakeSession()
    r = asyncio.run(async_ensure_stream(Go2rtcClient(s, _API), "cam", "rtsp://x/y"))
    assert r.outcome is EnsureOutcome.REGISTERED and r.ok
    assert s.calls == [
        ("PUT", f"{_API}/api/streams", [("name", "cam"), ("src", "rtsp://x/y")])
    ]


def test_ensure_without_a_source_defines_the_placeholder():
    s = _FakeSession()
    asyncio.run(async_ensure_stream(Go2rtcClient(s, _API), "cam"))
    assert s.calls[0][2] == [("name", "cam"), ("src", PLACEHOLDER_SOURCE)]


def test_recreate_is_delete_then_put():
    s = _FakeSession()
    r = asyncio.run(
        async_ensure_stream(Go2rtcClient(s, _API), "cam", "rtsp://x/y", recreate=True)
    )
    assert r.outcome is EnsureOutcome.REGISTERED
    assert _seq(s) == [("DELETE", "cam"), ("PUT", "cam")]


def test_a_rejected_put_with_the_stream_present_is_unchanged():
    # go2rtc with a duplicate key in its config answers every PUT with 400
    # while the streams stay registered: that is not a failure to serve.
    s = _FakeSession(put_status=400, streams={"cam": {"producers": []}})
    r = asyncio.run(async_ensure_stream(Go2rtcClient(s, _API), "cam", "rtsp://x/y"))
    assert r.outcome is EnsureOutcome.UNCHANGED and r.ok
    assert _seq(s) == [("PUT", "cam"), ("GET", None)]


def test_a_rejected_put_with_the_stream_absent_fails():
    s = _FakeSession(put_status=500)
    r = asyncio.run(async_ensure_stream(Go2rtcClient(s, _API), "cam", "rtsp://x/y"))
    assert r.outcome is EnsureOutcome.FAILED and not r.ok


def test_an_unreachable_go2rtc_fails_without_raising():
    s = _FakeSession(raise_on={"put", "get"})
    r = asyncio.run(async_ensure_stream(Go2rtcClient(s, _API), "cam", "rtsp://x/y"))
    assert r.outcome is EnsureOutcome.FAILED


def test_concurrent_ensures_on_one_server_run_one_after_the_other():
    # The DELETE-then-PUT that rebuilds a stream must be atomic: another
    # caller's write landing between the two would re-create the definition
    # the first is replacing, or tear go2rtc's config file. Holds across
    # client objects. The GET that settles a rejected PUT is a read and runs
    # after the lock is released, so it may land beside the next write.
    s = _FakeSession(write_delay=0.02, put_status=400, streams={"a": {}, "b": {}})

    async def run():
        a, b = Go2rtcClient(s, _API), Go2rtcClient(s, _API + "/")
        return await asyncio.gather(
            async_ensure_stream(a, "a", "rtsp://x/a", recreate=True),
            async_ensure_stream(b, "b", "rtsp://x/b", recreate=True),
            async_remove_stream(a, "c"),
        )

    ra, rb, removed = asyncio.run(run())
    assert ra.outcome is rb.outcome is EnsureOutcome.UNCHANGED and removed
    assert [c for c in _seq(s) if c[0] != "GET"] == [
        ("DELETE", "a"),
        ("PUT", "a"),
        ("DELETE", "b"),
        ("PUT", "b"),
        ("DELETE", "c"),
    ]
    assert [c for c in _seq(s) if c[0] == "GET"] == [("GET", None)] * 2
    assert s.max_writes_in_flight == 1


def test_the_settling_get_runs_with_the_lock_released():
    s = _FakeSession(put_status=400, streams={"cam": {}})
    c = Go2rtcClient(s, _API)
    held = []
    real_get = c._get

    async def spy_get():
        held.append(c._write_lock().locked())
        return await real_get()

    c._get = spy_get
    r = asyncio.run(async_ensure_stream(c, "cam", "rtsp://x/y"))
    assert r.outcome is EnsureOutcome.UNCHANGED and held == [False]


def test_ensures_on_different_servers_do_not_queue_on_each_other():
    s = _FakeSession(write_delay=0.02)

    async def run():
        await asyncio.gather(
            async_ensure_stream(Go2rtcClient(s, _API), "a", "rtsp://x/a"),
            async_ensure_stream(Go2rtcClient(s, "http://127.0.0.1:1985"), "b", "s"),
        )

    asyncio.run(run())
    assert s.max_writes_in_flight == 2


def test_prefer_go2rtc_goes_through_the_locked_call():
    # Standalone registration (_register_with_go2rtc -> prefer_go2rtc) and the
    # Home Assistant integration share one write path and one lock.
    s = _FakeSession(write_delay=0.02)

    async def run():
        c = Go2rtcClient(s, _API)
        await asyncio.gather(
            async_ensure_stream(c, "a", "rtsp://x/a", recreate=True),
            prefer_go2rtc(s, "b", "rtsp://x/b", base_url=_API),
        )

    asyncio.run(run())
    assert [c for c in _seq(s) if c[0] != "GET"] == [
        ("DELETE", "a"),
        ("PUT", "a"),
        ("PUT", "b"),
    ]


# --------------------------------------------------------------------------- #
# A go2rtc whose API asks for a user name and password
# --------------------------------------------------------------------------- #


class _AuthSession(_FakeSession):
    """Also keeps the headers each request was given."""

    def __init__(self, **kw):
        super().__init__(**kw)
        self.auths = []

    def get(self, url, **kw):
        self.auths.append(kw.get("headers"))
        return super().get(url, **kw)

    def put(self, url, **kw):
        self.auths.append(kw.get("headers"))
        return super().put(url, **kw)

    def delete(self, url, **kw):
        self.auths.append(kw.get("headers"))
        return super().delete(url, **kw)


_WITH_CREDENTIALS = "http://someone:s3cret@127.0.0.1:41984"


def test_credentials_in_the_url_go_with_every_request_and_nowhere_else():
    import base64

    s = _AuthSession()
    c = Go2rtcClient(s, _WITH_CREDENTIALS)

    async def run():
        await c.available()
        await c.list_streams()
        await async_ensure_stream(c, "cam", "rtsp://x/cam", recreate=True)
        await async_remove_stream(c, "cam")

    asyncio.run(run())
    assert len(s.auths) >= 5
    basic = "Basic " + base64.b64encode(b"someone:s3cret").decode()
    assert all(a == {"Authorization": basic} for a in s.auths)
    assert all(url.startswith("http://127.0.0.1:41984/") for _, url, _ in s.calls)
    assert c.base_url == "http://127.0.0.1:41984"
    assert c.rtsp_url("cam", 8554) == "rtsp://127.0.0.1:8554/cam"


def test_a_url_without_credentials_sends_none():
    s = _AuthSession()
    asyncio.run(Go2rtcClient(s, _API).list_streams())
    assert s.auths == [None]


def test_one_write_lock_for_a_server_named_with_and_without_credentials():
    async def run():
        with_them = Go2rtcClient(_FakeSession(), _WITH_CREDENTIALS)._write_lock()
        without = Go2rtcClient(_FakeSession(), "http://127.0.0.1:41984")._write_lock()
        return with_them is without

    assert asyncio.run(run())


def test_the_password_is_not_logged_when_the_server_does_not_answer(caplog):
    import logging

    caplog.set_level(logging.DEBUG, logger="aidot_cameras.camera.go2rtc")
    s = _AuthSession(raise_on={"get", "put"}, put_status=500)

    async def run():
        c = Go2rtcClient(s, _WITH_CREDENTIALS)
        await c.available()
        await c.list_streams()
        await async_ensure_stream(c, "cam", "rtsp://x/cam")

    asyncio.run(run())
    assert caplog.records, "the failures are logged"
    assert "s3cret" not in caplog.text and "someone" not in caplog.text


def test_credentials_with_characters_a_url_must_escape():
    import base64

    from aidot_cameras.camera.go2rtc import _split_credentials

    url, headers = _split_credentials("http://a%40b:p%3Aw%2Fd@[::1]:41984")
    assert url == "http://[::1]:41984"
    assert headers == {
        "Authorization": "Basic " + base64.b64encode(b"a@b:p:w/d").decode()
    }
    # A user name with no password, and an address that only looks like one.
    assert _split_credentials("http://only@127.0.0.1:1")[1] == {
        "Authorization": "Basic " + base64.b64encode(b"only:").decode()
    }
    assert _split_credentials("http://127.0.0.1:1/a@b") == (
        "http://127.0.0.1:1/a@b",
        None,
    )


def test_extra_sources_follow_the_first_in_the_one_locked_call():
    s = _FakeSession()
    c = Go2rtcClient(s, _API)

    async def run():
        return await async_ensure_stream(
            c, "cam", None, recreate=True, extra_sources=("isapi://127.0.0.1:9/",)
        )

    result = asyncio.run(run())
    assert result.outcome is EnsureOutcome.REGISTERED
    puts = [(m, params) for m, _, params in s.calls if m == "PUT"]
    assert puts == [
        (
            "PUT",
            [
                ("name", "cam"),
                ("src", PLACEHOLDER_SOURCE),
                ("src", "isapi://127.0.0.1:9/"),
            ],
        )
    ]
    assert [m for m, _, _ in s.calls if m != "GET"] == ["DELETE", "PUT"]

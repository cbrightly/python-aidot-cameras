"""Cloud reads go over the connections the account client keeps open.

A connection of its own cost each request 0.12 s of 0.2 s (2026-12-28). These
run the real request code against a local HTTP server that counts connections.
"""

import asyncio
import os
import sys
from types import SimpleNamespace

import aiohttp
import pytest
from aiohttp import web

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from aidot_cameras.camera.client import _cloud_request  # noqa: E402


class _Cloud:
    def __init__(self, drop=()):
        self.drop = set(drop)  # the requests whose connection is closed unanswered
        self.peers = []

    async def _answer(self, request):
        self.peers.append(request.transport.get_extra_info("peername"))
        if len(self.peers) in self.drop:
            request.transport.close()
        return web.json_response({"code": 200, "n": len(self.peers)})

    async def __aenter__(self):
        app = web.Application()
        app.router.add_route("*", "/x", self._answer)
        self._runner = web.AppRunner(app)
        await self._runner.setup()
        site = web.TCPSite(self._runner, "127.0.0.1", 0)
        await site.start()
        port = site._server.sockets[0].getsockname()[1]
        self.url = f"http://127.0.0.1:{port}/x"
        return self

    async def __aexit__(self, *exc):
        await self._runner.cleanup()


def _camera(session):
    return SimpleNamespace(
        client=SimpleNamespace(session=session),
        _user_info={"accessToken": "t"},
        _is_auth_error=lambda body: False,
    )


async def _ask(cam, url, **kw):
    return await _cloud_request(
        cam, "post", url, headers=dict, timeout=5, json_body={}, **kw
    )


def test_reads_use_one_connection_and_leave_it_open():
    async def _run():
        async with _Cloud() as cloud, aiohttp.ClientSession() as session:
            for _ in range(3):
                await _ask(_camera(session), cloud.url, read_only=True)
            return len(set(cloud.peers)), len(cloud.peers), session.closed

    assert asyncio.run(_run()) == (1, 3, False)


def test_a_request_that_changes_something_keeps_a_connection_of_its_own():
    async def _run():
        async with _Cloud() as cloud, aiohttp.ClientSession() as session:
            for _ in range(2):
                await _ask(_camera(session), cloud.url)
            return len(set(cloud.peers))

    assert asyncio.run(_run()) == 2


@pytest.mark.parametrize("read_only", [True, False])
def test_only_a_read_is_sent_again_when_its_connection_was_closed(read_only):
    async def _run():
        async with _Cloud(drop=[2]) as cloud, aiohttp.ClientSession() as session:
            cam = _camera(session)
            await _ask(cam, cloud.url, read_only=read_only)
            try:
                body = await _ask(cam, cloud.url, read_only=read_only)
            except aiohttp.ServerDisconnectedError:
                body = None
            return body, len(cloud.peers)

    body, asked = asyncio.run(_run())
    assert (body, asked) == (({"code": 200, "n": 3}, 3) if read_only else (None, 2))


def test_without_a_usable_session_a_read_opens_its_own():
    async def _run():
        async with _Cloud() as cloud:
            closed = aiohttp.ClientSession()
            await closed.close()
            for session in (None, closed):
                await _ask(_camera(session), cloud.url, read_only=True)
            await _ask(
                SimpleNamespace(
                    _user_info={"accessToken": "t"}, _is_auth_error=lambda b: False
                ),
                cloud.url,
                read_only=True,
            )
            return len(cloud.peers)

    assert asyncio.run(_run()) == 3


def test_a_cloud_that_cannot_be_reached_is_tried_once():
    calls = []

    class _Session:
        closed = False

        def post(self, *a, **k):
            calls.append(1)
            raise aiohttp.ClientConnectorError(
                SimpleNamespace(host="h", port=1, ssl=None), OSError("no")
            )

    with pytest.raises(aiohttp.ClientConnectorError):
        asyncio.run(_ask(_camera(_Session()), "http://h/", read_only=True))
    assert calls == [1]

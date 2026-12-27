"""Watches on the account's MQTT connection move to the next one by themselves."""

from __future__ import annotations

import asyncio

import pytest

from aidot_cameras.camera import account_watches
from aidot_cameras.camera.account_watches import AccountWatches


class _Connection:
    def __init__(self, fail: bool = False) -> None:
        self.handlers: list = []
        self.topics: list = []
        self.fail = fail

    async def subscribe(self, topics):
        if self.fail:
            raise ConnectionError("refused")
        self.topics += topics

    def add_handler(self, handler):
        self.handlers.append(handler)
        return handler

    def remove_handler(self, handler):
        self.handlers.remove(handler)


class _Camera:
    connection = None

    async def _get_persistent_mqtt(self):
        return self.connection


def _heard(*_):
    pass


@pytest.fixture(autouse=True)
def _quick(monkeypatch):
    monkeypatch.setattr(account_watches, "_FIRST_DELAY_S", 0.01)
    monkeypatch.setattr(account_watches, "_LONGEST_DELAY_S", 0.02)


async def test_a_watch_moves_to_the_connection_built_after_a_refusal():
    cam, watches = _Camera(), AccountWatches()
    old = cam.connection = _Connection()
    assert await watches.add(cam, "events", _heard, ["a/#"]) is True
    new = cam.connection = _Connection()
    watches.lost(old)
    await asyncio.sleep(0.1)
    assert new.handlers == [_heard] and new.topics == ["a/#"]


async def test_one_asked_for_before_there_is_a_connection_starts_with_it():
    cam, watches = _Camera(), AccountWatches()
    assert await watches.add(cam, "events", _heard, ["a/#"]) is False
    await asyncio.sleep(0.03)
    cam.connection = _Connection()
    await asyncio.sleep(0.1)
    assert cam.connection.handlers == [_heard]


async def test_a_connection_that_fails_is_asked_again():
    cam, watches = _Camera(), AccountWatches()
    cam.connection = _Connection(fail=True)
    assert await watches.add(cam, "events", _heard, ["a/#"]) is False
    cam.connection.fail = False
    await asyncio.sleep(0.1)
    assert cam.connection.handlers == [_heard]


async def test_a_second_watch_takes_the_place_of_the_first():
    cam, watches = _Camera(), AccountWatches()
    cam.connection = _Connection()

    def other(*_):
        pass

    await watches.add(cam, "events", _heard, ["a/#"])
    await watches.add(cam, "events", other, ["a/#"])
    assert cam.connection.handlers == [other]


async def test_a_stopped_watch_asks_for_no_connection():
    cam, watches = _Camera(), AccountWatches()
    await watches.add(cam, "events", _heard, ["a/#"])
    watches.remove(cam, "events")
    cam.connection = _Connection()
    await asyncio.sleep(0.05)
    assert cam.connection.handlers == []
    assert watches._task is None


async def test_one_stopped_while_it_is_installed_is_not_left_behind():
    cam, watches = _Camera(), AccountWatches()
    connection = cam.connection = _Connection()
    entered, go_on = asyncio.Event(), asyncio.Event()

    async def subscribe(_topics):
        entered.set()
        await go_on.wait()

    connection.subscribe = subscribe
    adding = asyncio.create_task(watches.add(cam, "events", _heard, ["a/#"]))
    await entered.wait()
    watches.remove(cam, "events")
    go_on.set()
    assert await adding is False
    assert connection.handlers == []


async def test_two_cameras_keep_their_own():
    a, b, watches = _Camera(), _Camera(), AccountWatches()
    a.connection = b.connection = _Connection()
    await watches.add(a, "events", _heard, ["a/#"])
    await watches.add(b, "events", _heard, ["b/#"])
    watches.remove(a, "events")
    assert a.connection.handlers == [_heard]

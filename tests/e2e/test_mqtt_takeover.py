"""Two clients on one client id, against a real broker: the log names it."""

import asyncio
import logging

import pytest

import aidot_cameras.camera.protocol as proto
from aidot_cameras.camera.protocol import _PersistentMqtt
from tests.e2e.fakes.mqtt_broker import FakeBroker

pytestmark = pytest.mark.e2e


async def test_two_clients_on_one_id_are_reported(caplog):
    caplog.set_level(logging.INFO, logger=proto._LOGGER.name)
    broker = await FakeBroker(takeover=True).start()
    a, b = (_PersistentMqtt(broker.url, "u", "p", "same-id") for _ in range(2))
    loop = asyncio.get_running_loop()
    try:
        assert await a.ensure_connected()
        assert await b.ensure_connected()
        deadline = loop.time() + 30
        while loop.time() < deadline and "signed in" not in caplog.text:
            await asyncio.sleep(0.1)
    finally:
        for pm in (a, b):
            await loop.run_in_executor(None, pm.close)
        await broker.stop()
    assert "connection lost, rc=" in caplog.text
    assert "Another client is probably signed in with the same credentials" in (
        caplog.text
    )


async def test_a_clean_close_is_not_reported(fake_broker, caplog):
    caplog.set_level(logging.INFO, logger=proto._LOGGER.name)
    pm = _PersistentMqtt(fake_broker.url, "u", "p", "only-id")
    assert await pm.ensure_connected()
    await asyncio.get_running_loop().run_in_executor(None, pm.close)
    assert "connection lost" not in caplog.text

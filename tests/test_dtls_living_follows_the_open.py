"""An A000088 is asked for its picture as soon as its data channel is open."""

import asyncio
import os
import sys
import time
from types import SimpleNamespace

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from aidot_cameras.camera.webrtc_open import dtls_on_dc_open  # noqa: E402


def test_the_channel_is_announced_first_and_living_follows_without_a_pause():
    sent = []

    async def _run():
        async def _send(stream, ppid, data):
            sent.append((stream, ppid, data[0]))

        tasks = []
        started = time.monotonic()
        dtls_on_dc_open(
            "label",
            SimpleNamespace(transport=SimpleNamespace(_send=_send)),
            lambda coro: tasks.append(asyncio.ensure_future(coro)),
            lambda line: None,
            None,
            [],
            lambda dc, label: sent.append(("living", time.monotonic() - started)),
            lambda dc: sent.append(("audio",)),
            lambda dc, on: sent.append(("speaker", on)),
            lambda dc: None,
        )
        await asyncio.sleep(0.05)
        for task in asyncio.all_tasks() - {asyncio.current_task()}:
            task.cancel()

    asyncio.run(_run())
    assert sent[0] == (0, 50, 0x03)
    assert [s[0] for s in sent[1:]] == ["living", "audio"]
    assert sent[1][1] < 0.05

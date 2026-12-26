"""A view given up while the loop before it winds down does not open the camera."""

import asyncio

import pytest


@pytest.mark.parametrize("gives_up", [True, False])
def test_a_view_that_gave_up_starts_no_stream(make_camera_device_client, gives_up):
    cam = make_camera_device_client("A001064")
    started = []

    async def _loop(*_a, **_kw):
        started.append(1)

    async def go():
        async def _winding_down():
            await asyncio.sleep(0.05)

        cam._streaming_active = False
        cam._stream_task = asyncio.ensure_future(_winding_down())
        cam._sdes_keepalive_loop = _loop
        cam._dtls_serve_loop = _loop
        view = asyncio.ensure_future(cam.start_keepalive("rtsp://127.0.0.1:1/x"))
        await asyncio.sleep(0.01)
        if gives_up:
            view.cancel()
            with pytest.raises(asyncio.CancelledError):
                await view
        else:
            await view
        active = cam._streaming_active
        cam._streaming_active = False
        for task in asyncio.all_tasks() - {asyncio.current_task()}:
            task.cancel()
        return active

    assert asyncio.run(go()) is not gives_up

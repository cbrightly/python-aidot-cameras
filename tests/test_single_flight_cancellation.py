"""A cancellation on either side of a shared refresh must not break the other.

``async_ensure_token`` and ``async_ensure_mqtt_credential`` coalesce concurrent
callers into one in-flight attempt. Two ways that went wrong:

* a joiner awaited the shared future unshielded, so cancelling the joiner
  cancelled the future; the leader's ``set_result`` then raised
  ``InvalidStateError`` and every other joiner was cancelled with it;
* a cancelled leader (``CancelledError`` is a ``BaseException``) never resolved
  the future, because only ``Exception`` was caught, so its joiners waited
  forever. The credential path did resolve it, but by handing each joiner a
  ``CancelledError`` that ended its task as if it had been cancelled itself.

A cancelled leader now cancels the future and its joiners start an attempt of
their own; a cancelled joiner leaves the flight alone.
"""

import asyncio

import pytest

from aidot_cameras.client import CameraClient


def _account() -> CameraClient:
    account = CameraClient.__new__(CameraClient)
    account._ensure_token_inflight = None
    account._user_config_inflight = None
    return account


async def _settle() -> None:
    for _ in range(5):
        await asyncio.sleep(0)


def test_a_cancelled_token_joiner_does_not_break_the_leader_or_other_joiners():
    account = _account()
    release = asyncio.Event()
    calls = []

    async def _do_ensure_token(force_login=False):
        calls.append(force_login)
        await release.wait()
        return True

    account._do_ensure_token = _do_ensure_token

    async def _drive():
        leader = asyncio.ensure_future(account.async_ensure_token())
        await _settle()
        doomed = asyncio.ensure_future(account.async_ensure_token())
        survivor = asyncio.ensure_future(account.async_ensure_token())
        await _settle()
        doomed.cancel()
        await _settle()
        release.set()
        assert await asyncio.wait_for(leader, 1.0) is True
        assert await asyncio.wait_for(survivor, 1.0) is True
        with pytest.raises(asyncio.CancelledError):
            await doomed
        assert calls == [False]  # one refresh, shared
        assert account._ensure_token_inflight is None

    asyncio.run(_drive())


def test_a_cancelled_token_leader_does_not_leave_its_joiners_hanging():
    account = _account()
    calls = []

    async def _do_ensure_token(force_login=False):
        calls.append(force_login)
        if len(calls) == 1:
            await asyncio.Event().wait()  # the leader's attempt never ends
        await asyncio.sleep(0)  # a real refresh yields, so the next joiner joins
        return True

    account._do_ensure_token = _do_ensure_token

    async def _drive():
        leader = asyncio.ensure_future(account.async_ensure_token())
        await _settle()
        joiners = [
            asyncio.ensure_future(account.async_ensure_token()) for _ in range(2)
        ]
        await _settle()
        leader.cancel()
        results = await asyncio.wait_for(asyncio.gather(*joiners), 1.0)
        assert results == [True, True]
        with pytest.raises(asyncio.CancelledError):
            await leader
        # The joiners took the refresh over between them: one more attempt.
        assert calls == [False, False]
        assert account._ensure_token_inflight is None

    asyncio.run(_drive())


def test_a_failed_token_leader_still_hands_its_error_to_the_joiners():
    account = _account()

    async def _do_ensure_token(force_login=False):
        await asyncio.sleep(0)
        raise RuntimeError("refresh 500")

    account._do_ensure_token = _do_ensure_token

    async def _drive():
        results = await asyncio.wait_for(
            asyncio.gather(
                *(account.async_ensure_token() for _ in range(3)),
                return_exceptions=True,
            ),
            1.0,
        )
        assert all(isinstance(r, RuntimeError) for r in results), results

    asyncio.run(_drive())


def test_a_cancelled_credential_joiner_does_not_break_the_flight():
    account = _account()
    release = asyncio.Event()
    fetches = []

    async def _fetch_user_config():
        fetches.append(1)
        await release.wait()

    account._async_fetch_user_config = _fetch_user_config

    async def _drive():
        leader = asyncio.ensure_future(account.async_ensure_mqtt_credential())
        await _settle()
        doomed = asyncio.ensure_future(account.async_ensure_mqtt_credential())
        survivor = asyncio.ensure_future(account.async_ensure_mqtt_credential())
        await _settle()
        doomed.cancel()
        await _settle()
        release.set()
        await asyncio.wait_for(asyncio.gather(leader, survivor), 1.0)
        with pytest.raises(asyncio.CancelledError):
            await doomed
        assert fetches == [1]

    asyncio.run(_drive())


def test_a_cancelled_credential_leader_hands_its_joiners_no_cancellation():
    account = _account()
    fetches = []

    async def _fetch_user_config():
        fetches.append(1)
        if len(fetches) == 1:
            await asyncio.Event().wait()
        await asyncio.sleep(0)

    account._async_fetch_user_config = _fetch_user_config

    async def _drive():
        leader = asyncio.ensure_future(account.async_ensure_mqtt_credential())
        await _settle()
        joiners = [
            asyncio.ensure_future(account.async_ensure_mqtt_credential())
            for _ in range(2)
        ]
        await _settle()
        leader.cancel()
        # Neither joiner was cancelled, so neither may end with CancelledError.
        await asyncio.wait_for(asyncio.gather(*joiners), 1.0)
        assert not any(j.cancelled() for j in joiners)
        with pytest.raises(asyncio.CancelledError):
            await leader
        assert fetches == [1, 1]
        assert account._user_config_inflight is None

    asyncio.run(_drive())

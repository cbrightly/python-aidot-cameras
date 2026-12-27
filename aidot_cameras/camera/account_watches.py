"""Listeners on the account's MQTT connection that outlive that connection.

There is one connection for each account, and the broker refuses its password as
soon as another login (the phone app, a second Home Assistant) has made a new one.
The connection is then retired and another is built, with nothing on it. A stream's
listener goes with its session, but a watch (``async_watch_attributes`` and the
like) is for as long as its consumer lives. So the watches of an account are kept
here, beside its connection, and put on whichever connection is current.
"""

from __future__ import annotations

import asyncio
import logging
import time
from typing import Any

_LOGGER = logging.getLogger(__name__)

#: The pause before a watch without a connection asks for one, doubled with each
#: try. The first is long enough for the login that took our password away to
#: finish; the last keeps two installations on one account from evicting each
#: other without end.
_FIRST_DELAY_S = 5.0
_LONGEST_DELAY_S = 300.0


class _Watch:
    """One listener: whose it is, what it hears, and where it is installed."""

    def __init__(self, camera: Any, handler: Any, topics: list) -> None:
        self.camera = camera
        self.handler = handler
        self.topics = topics
        self.connection: Any = None

    async def install(self, connection: Any) -> None:
        if self.connection is connection:
            return
        await connection.subscribe(self.topics)
        self.connection = connection
        connection.add_handler(self.handler)

    def uninstall(self) -> None:
        connection, self.connection = self.connection, None
        if connection is not None:
            connection.remove_handler(self.handler)


class AccountWatches:
    """The watches of one account. Used on the event loop only."""

    def __init__(self) -> None:
        self._watches: dict[tuple[int, str], _Watch] = {}
        self._task: asyncio.Task | None = None
        self._delay = _FIRST_DELAY_S
        self._installed_at = float("-inf")

    async def add(self, camera: Any, name: str, handler: Any, topics: list) -> bool:
        """Install a watch in place of the one ``camera`` has under ``name``.

        False when there is no connection to install it on: it is kept, and
        installed when there is one.
        """
        self.remove(camera, name)
        watch = self._watches[id(camera), name] = _Watch(camera, handler, topics)
        try:
            connection = await camera._get_persistent_mqtt()
            if connection is not None and self._has(watch):
                await watch.install(connection)
        except Exception as exc:
            _LOGGER.debug("account watch %s: not installed (%r)", name, exc)
        if not self._has(watch):
            # Stopped, or replaced, while it was being installed.
            watch.uninstall()
            return False
        if watch.connection is None:
            self._install_later()
            return False
        return True

    def remove(self, camera: Any, name: str) -> None:
        """Take a watch off its connection and forget it; never builds one."""
        watch = self._watches.pop((id(camera), name), None)
        if watch is not None:
            watch.uninstall()
        if not self._watches:
            self.close()

    def lost(self, connection: Any) -> None:
        """``connection`` is retired: move its watches to the next one."""
        for watch in self._watches.values():
            if watch.connection is connection:
                watch.connection = None
        self._install_later()

    def close(self) -> None:
        """Forget every watch; the account's connection is being closed."""
        self._watches.clear()
        task, self._task = self._task, None
        if task is not None:
            task.cancel()

    def _has(self, watch: _Watch) -> bool:
        return any(kept is watch for kept in self._watches.values())

    def _waiting(self) -> list[_Watch]:
        return [w for w in self._watches.values() if w.connection is None]

    def _install_later(self) -> None:
        if self._waiting() and (self._task is None or self._task.done()):
            self._task = asyncio.get_running_loop().create_task(self._install_waiting())

    async def _install_waiting(self) -> None:
        if time.monotonic() - self._installed_at > 2 * _LONGEST_DELAY_S:
            self._delay = _FIRST_DELAY_S
        while waiting := self._waiting():
            await asyncio.sleep(self._delay)
            self._delay = min(self._delay * 2, _LONGEST_DELAY_S)
            for watch in waiting:
                if not self._has(watch):
                    continue
                try:
                    connection = await watch.camera._get_persistent_mqtt()
                    if connection is None:
                        break
                    await watch.install(connection)
                except Exception as exc:
                    _LOGGER.debug("account watches: no connection yet (%r)", exc)
                    break
                if not self._has(watch):
                    watch.uninstall()
            else:
                self._installed_at = time.monotonic()
                _LOGGER.info(
                    "account MQTT: %d watch(es) are on the connection again",
                    len(waiting),
                )

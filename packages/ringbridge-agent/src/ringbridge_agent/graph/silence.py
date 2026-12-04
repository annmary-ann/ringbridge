"""Node-level silence timeouts.

LiveKit's "away" timeout is fixed for the whole session, but a node can set its own
`silence_timeout_s`. So the runtime keeps its own timer. It starts when the agent starts
listening and stops when the caller speaks. The first silence gets a short "are you still
there?"; a second one in a row ends the call politely.
"""

from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable

DEFAULT_SILENCE_S = 15.0


class SilenceWatch:
    def __init__(
        self,
        timeout_s: Callable[[], float],
        reprompt: Callable[[], Awaitable[None]],
        give_up: Callable[[], Awaitable[None]],
    ) -> None:
        self._timeout_s = timeout_s
        self._reprompt = reprompt
        self._give_up = give_up
        self._timer: asyncio.Task[None] | None = None
        self.reprompted = False
        self.stopped = False

    def agent_listening(self) -> None:
        """The agent finished speaking and waits for the caller: start counting."""
        if self.stopped:
            return
        self._cancel()
        self._timer = asyncio.create_task(self._wait())

    def caller_spoke(self) -> None:
        """Any speech from the caller resets the count and the reprompt."""
        self._cancel()
        self.reprompted = False

    def stop(self) -> None:
        self.stopped = True
        self._cancel()

    def _cancel(self) -> None:
        if self._timer is not None and not self._timer.done():
            self._timer.cancel()
        self._timer = None

    async def _wait(self) -> None:
        try:
            await asyncio.sleep(self._timeout_s())
        except asyncio.CancelledError:
            return  # the caller spoke, or the agent started listening again
        # Fired: from here on nothing may cancel this task, or a caller talking over the
        # goodbye would cancel the hang-up that follows it.
        self._timer = None
        if self.reprompted:
            self.stop()
            await self._give_up()
        else:
            self.reprompted = True
            await self._reprompt()

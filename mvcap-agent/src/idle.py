"""Hang up on a caller who has gone silent, so an open line does not run for minutes or hours.

On 2026-11-25, 8 calls where the caller never spoke took 38% of all session minutes and one stayed
open for 3 hours. The watcher counts silence from the moment the agent stops speaking: nothing is
counted while the agent is speaking, thinking or running a tool (a transfer is a tool), and any
words from the caller, even half a sentence, start the count again. After `prompt_after` seconds
of silence it asks once whether the caller is still there; after `hangup_after` more it says goodbye
and ends the call. Switched by the `idle_hangup_enabled` setting.
"""

import asyncio
import logging
import time
from collections.abc import Awaitable, Callable
from typing import Any

logger = logging.getLogger("idle")

PROMPT_AFTER_SECONDS = 25.0
HANGUP_AFTER_SECONDS = 15.0
CHECK_SECONDS = 1.0
PROMPT = "Are you still there?"


def enabled(value: Any) -> bool:
    """The `idle_hangup_enabled` setting. Off unless it is clearly on, so a missing setting changes nothing."""
    return value is True or str(value).strip().lower() in {"true", "on", "yes", "1"}


def seconds(value: Any, default: float) -> float:
    try:
        number = float(value)
    except (TypeError, ValueError):
        return default
    return number if number > 0 else default


class IdleWatch:
    def __init__(
        self,
        session: Any,
        prompt: Callable[[], Awaitable[None]],
        hang_up: Callable[[], Awaitable[None]],
        prompt_after: float = PROMPT_AFTER_SECONDS,
        hangup_after: float = HANGUP_AFTER_SECONDS,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self.session = session
        self.prompt, self.hang_up = prompt, hang_up
        self.prompt_after, self.hangup_after = prompt_after, hangup_after
        self.clock = clock
        self._quiet_since: float | None = self.clock()
        self._asked = False
        self._done = False
        self._task: asyncio.Task | None = None

    def start(self) -> None:
        self.session.on("agent_state_changed", self._agent_state)
        self.session.on("user_input_transcribed", self._heard)
        self.session.on("close", self._closed)
        self._task = asyncio.create_task(self._run())

    def stop(self) -> None:
        self._done = True
        if self._task and self._task is not asyncio.current_task():
            self._task.cancel()

    def _agent_state(self, event: Any) -> None:
        # Silence is counted only while the agent is waiting for the caller.
        self._quiet_since = self.clock() if event.new_state == "listening" else None

    def _heard(self, event: Any) -> None:
        self._asked = False
        if self._quiet_since is not None:
            self._quiet_since = self.clock()

    def _closed(self, event: Any = None) -> None:
        self.stop()

    async def _run(self) -> None:
        try:
            while not self._done:
                await asyncio.sleep(CHECK_SECONDS)
                since = self._quiet_since
                if since is None:
                    continue
                quiet = self.clock() - since
                if not self._asked and quiet >= self.prompt_after:
                    self._asked = True
                    logger.info(
                        "caller silent for %.0f s; asking if still there", quiet
                    )
                    await self.prompt()
                    # The question has been said: the caller gets a fresh `hangup_after` to answer.
                    if self._quiet_since is not None:
                        self._quiet_since = self.clock()
                elif self._asked and quiet >= self.hangup_after:
                    self._done = True
                    logger.info("caller still silent after the question; hanging up")
                    await self.hang_up()
        except asyncio.CancelledError:
            raise
        except Exception:
            logger.exception("idle watch stopped")  # never a reason to disturb the call

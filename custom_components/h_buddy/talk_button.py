"""The button of the board pressed from Home Assistant: the board decides what it does, here we wait and tell the outcome."""

from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable

from homeassistant.core import callback
from homeassistant.exceptions import HomeAssistantError

from .const import DOMAIN

BUTTON_TIMEOUT = 5
# What the board can answer, and the error to show.
RESULTS = {
    "listening": None,
    "cancelled": None,
    "stopped": None,
    "muted": "button_muted",
    "no_microphones": "button_no_microphones",
    "offline": "button_offline",
    "busy": "button_busy",
}
# A newer firmware can have a result that is not known here.
OTHER = "button_refused"


def _error(key: str) -> HomeAssistantError:
    return HomeAssistantError(translation_domain=DOMAIN, translation_key=key)


class TalkButton:
    """One press at a time."""

    def __init__(self, send: Callable[[str], Awaitable[None]]) -> None:
        """`send` sends a message to the board."""
        self._send = send
        self._waiting: asyncio.Future[str | None] | None = None

    async def async_press(self) -> None:
        """HomeAssistantError, with the reason, if the board could not do it."""
        if self._waiting is not None:
            raise _error("button_busy")
        self._waiting = waiting = asyncio.get_running_loop().create_future()
        try:
            await self._send("button")
            async with asyncio.timeout(BUTTON_TIMEOUT):
                error = await waiting
        except ConnectionError as err:
            raise _error("not_connected") from err
        except TimeoutError as err:
            raise _error("no_reply") from err
        finally:
            self._waiting = None
        if error:
            raise _error(error)

    @callback
    def result(self, result: str) -> None:
        """From the board. If nobody waits any more it does not count."""
        if self._waiting is not None and not self._waiting.done():
            self._waiting.set_result(RESULTS.get(result, OTHER))

    @callback
    def close(self) -> None:
        """The link is over."""
        if self._waiting is not None and not self._waiting.done():
            self._waiting.set_exception(ConnectionResetError())

"""One turn of the dialogue: listen, transcribe, ask the assistant, speak the answer. It stops at any point.

The audio of who speaks goes only to the chosen assistant and is not saved anywhere; neither audio nor texts end up in
the logs.
"""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator, Awaitable, Callable
import contextlib
import logging
from typing import TYPE_CHECKING

import aiohttp

from homeassistant.core import callback

from .audio import BYTES_PER_SECOND, MAX_SECONDS, Listener, async_to_pcm, to_wav
from .backend import Answer, BackendError, VoiceSession
from .messages import board_code, shown
from .texts import async_error, async_text

if TYPE_CHECKING:
    from .link import Link

_LOGGER = logging.getLogger(__name__)

# For the transcription, and for each part of the voice.
VOICE_TIMEOUT = 70
# Whoever waits in front of a speaker does not wait for minutes.
ANSWER_TIMEOUT = 120
CREDIT_TIMEOUT = 20
# The board gives up 90 seconds after the last message; hearing `thinking` again only starts that time over.
THINKING_INTERVAL = 30
LISTENING_MARGIN = 5
# 40 milliseconds; if the board has less space, at least 10.
AUDIO_CHUNK = 1280
MIN_CHUNK = 320
# Longer than this is a monologue, and it costs.
MAX_PARTS = 3
# Two minutes of uncompressed voice, at the best quality around.
MAX_ENCODED_PART = 24 * 1024 * 1024
# The question was not accepted: it can be asked again in a new conversation.
_ASK_AGAIN = frozenset({"conversation_busy", "not_found"})


def _ends_with(text: str, question: str) -> bool:
    return " ".join(text.split()).endswith(" ".join(question.split()))


class Turn:
    """From the question to the spoken answer."""

    def __init__(self, link: Link, number: int, origin: str, text: str | None, previous: Turn | None) -> None:
        """`previous` is the turn cancelled by this one: the assistant must have left it before starting again."""
        self.number = number
        self._link = link
        self._hass = link.hass
        self._text = text
        self._listener = Listener(reply=origin == "follow_up") if text is None else None
        self._ended_by_board = False
        self._credit = 0
        self._space = asyncio.Event()
        # The question of a confirmation was spoken to the end: only then can the command wait for a "yes".
        self._question_spoken = False
        # Cancelled or closing: a second cancellation would interrupt the clean-up.
        self._closing = False
        # Tells the board that the answer is still coming.
        self._reminder: asyncio.Task[None] | None = None
        # It must not end with the link: in the middle of a cancellation there is still the assistant to stop.
        self.task = link.hass.async_create_background_task(self._run(previous), "h_buddy turn")

    # --- From the board ---------------------------------------------------

    @callback
    def audio(self, data: bytes) -> bool:
        """False if nobody is listening here any more."""
        if self._listener is None or self._listener.finished.is_set():
            return False
        self._listener.add(data)
        return True

    @callback
    def end_audio(self) -> None:
        """The board stopped listening by itself."""
        if self._listener is not None and not self._listener.finished.is_set():
            self._ended_by_board = True
            self._listener.finished.set()

    @callback
    def credit(self, space: int) -> None:
        """Bytes that became free on the board, on top of those from before."""
        self._credit += space
        self._space.set()

    @callback
    def cancel(self) -> None:
        """From now on nothing starts; the assistant stops in `_run`. A turn that is over stays as it is."""
        if self._closing:
            return
        self._closing = True
        self._link.block_commands()
        self._link.forget_pending()
        self.task.cancel()

    # --- The turn ---------------------------------------------------------

    async def _run(self, previous: Turn | None) -> None:
        try:
            await self._perform(previous)
        except BackendError as err:
            await self._async_error(board_code(err.code), err.message)
        except ConnectionError, aiohttp.ClientError:
            _LOGGER.debug("H-Buddy disconnected during a turn")
        except Exception:
            _LOGGER.exception("A turn of H-Buddy was interrupted by an error")
            await self._async_error("internal_error", await async_text(self._hass, "internal_error"))
        finally:
            self._closing = True
            if self._reminder is not None:
                self._reminder.cancel()
            if not self._question_spoken:
                self._link.forget_pending()
            if previous is not None:
                # Who comes next waits only for this turn: here we wait for the one before.
                await asyncio.wait({previous.task})
            self._link.turn_ended()

    async def _async_error(self, code: str, message: str) -> None:
        with contextlib.suppress(ConnectionError, aiohttp.ClientError):
            await self._link.async_send("error", self.number, code=code, message=shown(message))

    async def _perform(self, previous: Turn | None) -> None:
        # The link has to know this turn first. Here and not before the task starts: a turn that is cancelled at once must
        # still wait for the one before it.
        await asyncio.sleep(0)
        # Better to say at once that nobody can answer than after having listened.
        await self._link.async_backend()
        if self._listener is None:
            text = self._text
            self._remind()
        else:
            text = await self._async_listen()
        await self._link.async_send("understood", self.number, text=shown(text))
        await self._link.async_send("thinking", self.number)
        if previous is not None:
            await asyncio.wait({previous.task})
        answer = await self._async_with_session(lambda session: self._async_ask(session, text))
        confirmation = answer.confirmation is not None
        if confirmation and not _ends_with(answer.text, answer.confirmation):
            # A "yes" must answer that very question.
            _LOGGER.warning("The answer does not end with the question to confirm: command cancelled")
            self._link.forget_pending()
            confirmation = False
        complete = await self._async_speak(answer, confirmation)
        self._question_spoken = confirmation and complete
        await self._link.async_send("finished", self.number, listen_again=self._question_spoken or answer.listen_again)

    @callback
    def _remind(self) -> None:
        """From now until the voice starts."""

        async def _repeat() -> None:
            with contextlib.suppress(ConnectionError, aiohttp.ClientError):
                while True:
                    await asyncio.sleep(THINKING_INTERVAL)
                    await self._link.async_send("thinking", self.number)

        self._reminder = self._hass.async_create_background_task(_repeat(), "h_buddy still thinking")

    async def _async_with_session[T](self, action: Callable[[VoiceSession], Awaitable[T]]) -> T:
        """If the conversation is stuck or no longer exists, once more in a new one, without pending commands."""
        try:
            try:
                return await action(await self._link.async_session())
            except BackendError as err:
                if err.code not in _ASK_AGAIN:
                    raise
            self._link.drop_session()
            return await action(await self._link.async_session())
        except (aiohttp.ClientError, OSError) as err:
            raise await self._async_unreachable(err) from err

    async def _async_unreachable(self, err: Exception) -> BackendError:
        """The network of the assistant, not that of the board: the person has to know."""
        _LOGGER.warning("The assistant of H-Buddy cannot be reached: %s", type(err).__name__)
        return await async_error(self._hass, "service_unreachable")

    async def _async_listen(self) -> str:
        """The spoken sentence, transcribed by the assistant."""
        listener = self._listener
        with contextlib.suppress(TimeoutError):
            async with asyncio.timeout(MAX_SECONDS + LISTENING_MARGIN):
                await listener.finished.wait()
        listener.finished.set()
        if not self._ended_by_board:
            await self._link.async_send("enough", self.number)
        self._remind()
        audio, listener.pcm = listener.pcm, bytearray()
        text = await self._async_with_session(lambda s: self._async_transcribe(s, audio)) if listener.heard_speech else ""
        if not text:
            raise await async_error(self._hass, "silence")
        return text

    async def _async_transcribe(self, session: VoiceSession, audio: bytearray) -> str:
        try:
            async with asyncio.timeout(VOICE_TIMEOUT):
                return (await session.async_transcribe(to_wav(audio))).strip()
        except TimeoutError as err:
            raise await async_error(self._hass, "listening_unavailable", "transcription_failed") from err

    async def _async_ask(self, session: VoiceSession, text: str) -> Answer:
        try:
            async with asyncio.timeout(ANSWER_TIMEOUT):
                return await session.async_ask(text)
        except TimeoutError as err:
            session.block()
            raise await async_error(self._hass, "timeout") from err

    # --- Voice ------------------------------------------------------------

    async def _async_speak(self, answer: Answer, confirmation: bool) -> bool:
        """Speak the answer; true if it got to the end.

        The next part is prepared while the one before plays, never more than one ahead.
        """
        parts = aiter((await self._link.async_session()).speech(answer))
        upcoming: asyncio.Task[bytes | None] | None = asyncio.create_task(self._async_part(parts))
        try:
            try:
                pcm = await upcoming
            finally:
                # Even if the voice does not work, the page of the board shows the answer.
                self._reminder.cancel()
                if upcoming.done() and not upcoming.cancelled():
                    await self._link.async_send("speak", self.number, text=shown(answer.text), rate=16_000)
            if pcm is None and answer.text.strip():
                raise await async_error(self._hass, "voice_unavailable")
            played = 0
            while pcm is not None:
                played += 1
                # Whether something is missing at the end matters only for a question to confirm.
                more = played < MAX_PARTS or (confirmation and played == MAX_PARTS)
                upcoming = asyncio.create_task(self._async_part(parts)) if more else None
                await self._async_play(pcm)
                if upcoming is None:
                    return False
                pcm = await upcoming
                if played == MAX_PARTS:
                    return pcm is None
            return True
        finally:
            if upcoming is not None:
                upcoming.cancel()
                await asyncio.gather(upcoming, return_exceptions=True)
            if (close := getattr(parts, "aclose", None)) is not None:
                await close()

    async def _async_part(self, parts: AsyncIterator[bytes]) -> bytes | None:
        """The PCM of the next part, or None at the end."""
        try:
            async with asyncio.timeout(VOICE_TIMEOUT):
                encoded = await anext(parts, None)
        except TimeoutError as err:
            raise await async_error(self._hass, "voice_unavailable") from err
        except (aiohttp.ClientError, OSError) as err:
            raise await self._async_unreachable(err) from err
        if encoded is None:
            return None
        if len(encoded) > MAX_ENCODED_PART:
            raise await async_error(self._hass, "invalid_answer")
        return await async_to_pcm(self._hass, encoded)

    async def _async_play(self, pcm: bytes) -> None:
        """Send the voice only into the space the board has declared."""
        done = 0
        while done < len(pcm):
            left = len(pcm) - done
            while self._credit < min(MIN_CHUNK, left):
                self._space.clear()
                try:
                    async with asyncio.timeout(CREDIT_TIMEOUT):
                        await self._space.wait()
                except TimeoutError as err:
                    raise await async_error(self._hass, "board_stalled") from err
            size = min(self._credit, AUDIO_CHUNK, left) & ~1
            self._credit -= size
            now = self._hass.loop.time()
            self._link.voice_until = max(self._link.voice_until, now) + size / BYTES_PER_SECOND
            await self._link.async_send_audio(pcm[done : done + size])
            done += size

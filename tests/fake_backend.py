"""An assistant offered by another integration, with the contract of `backend.py`. No AI, no network."""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator

from custom_components.h_buddy.backend import PERMISSIONS, Answer, BackendError, Speaker

YES = "yes, I confirm"


class FakeSession:
    """Remembers what happened to it."""

    def __init__(self, backend: FakeBackend, speaker: Speaker) -> None:
        self.backend = backend
        self.speaker = speaker
        self.blocked = False
        # The command that waits for a "yes".
        self.pending: str | None = None
        self.closed = 0

    async def _gate(self, name: str) -> None:
        """Hold the request if the test wants it, and remember if it was abandoned."""
        self.backend.reached.append(name)
        try:
            while name in self.backend.hold:
                await asyncio.sleep(0.005)
        except asyncio.CancelledError:
            self.backend.abandoned.append(name)
            await asyncio.sleep(self.backend.slow_stop)
            raise

    async def async_transcribe(self, wav: bytes) -> str:
        self.backend.recordings.append(wav)
        await self._gate("transcribe")
        return self.backend.heard

    async def async_ask(self, text: str) -> Answer:
        self.backend.asking += 1
        assert self.backend.asking == 1, "two questions at a time"
        try:
            return await self._async_answer(text)
        finally:
            self.backend.asking -= 1

    async def _async_answer(self, text: str) -> Answer:
        self.blocked = False
        if self.backend.errors:
            raise self.backend.errors.pop(0)
        self.backend.questions.append((self, text, self.speaker.permissions()))
        pending, self.pending = self.pending, None
        await self._gate("ask")
        if pending is not None and text == YES:
            self._execute(pending)
            return Answer(text="Done.", listen_again=False, confirmation=None)
        answer = self.backend.answer
        if answer.confirmation is not None:
            self.pending = answer.confirmation
        return answer

    def _execute(self, command: str) -> None:
        assert not self.blocked and not self.speaker.closed
        self.backend.executed.append((command, self.speaker.user.id))

    async def speech(self, answer: Answer) -> AsyncIterator[bytes]:
        for number, part in enumerate(self.backend.voice):
            await self._gate(f"speech:{number}")
            yield part

    def block(self) -> None:
        self.blocked = True

    def forget_pending(self) -> None:
        self.pending = None

    async def async_close(self) -> None:
        self.closed += 1


class FakeBackend:
    """The knobs of the tests."""

    id = "fake"
    name = "Fake assistant"

    def __init__(self) -> None:
        self.supported_permissions = frozenset(PERMISSIONS)
        # False: its integration is not loaded.
        self.available = True
        self.heard = "Turn on the light."
        self.answer = Answer(text="It is twenty-one degrees.", listen_again=False, confirmation=None)
        self.voice: list[bytes] = []
        self.errors: list[BackendError] = []
        # Requests to hold ("transcribe", "ask", "speech:1"), those that arrived and those interrupted.
        self.hold: set[str] = set()
        self.reached: list[str] = []
        self.abandoned: list[str] = []
        self.recordings: list[bytes] = []
        self.questions: list[tuple[FakeSession, str, frozenset[str]]] = []
        self.executed: list[tuple[str, str]] = []
        self.sessions: list[FakeSession] = []
        # How long it takes to stop, and the questions in progress.
        self.slow_stop = 0.0
        self.asking = 0
        # Set: opening a conversation waits for it, then raises `open_error` if there is one.
        self.opening: asyncio.Event | None = None
        self.open_error: Exception | None = None

    async def async_open(self, speaker: Speaker) -> FakeSession:
        if self.opening is not None:
            await self.opening.wait()
        if self.open_error is not None:
            raise self.open_error
        self.sessions.append(session := FakeSession(self, speaker))
        return session

    # The module `h_buddy.py` of the other integration.
    async def async_get_voice_backend(self, _hass) -> FakeBackend | None:
        return self if self.available else None

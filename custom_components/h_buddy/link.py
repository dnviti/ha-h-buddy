"""The link with a board: sections 4, 7, 8 and 10 of the protocol, https://github.com/dnviti/h-buddy/blob/main/docs/protocol.md.

The address does not ask for the login of Home Assistant: until the board shows its key it has little time, little space
and few places. After that, it can only do what its settings allow.
"""

from __future__ import annotations

import asyncio
from collections.abc import Callable
import contextlib
import json
import logging
import re
import time
from typing import TYPE_CHECKING, Any

import aiohttp
from aiohttp import WSMsgType, web

from homeassistant.auth.models import User
from homeassistant.components.http.auth_util import async_user_not_allowed_do_auth
from homeassistant.core import HomeAssistant, callback

from .assistants import async_check_assistant
from .audio import BYTES_PER_SECOND
from .backend import BackendError, VoiceBackend, VoiceSession
from .messages import MAX_NUMBER, InvalidMessage, bool_field, int_field, mac_field, parse, text_field
from .music import BOARD_STATES
from .talk_button import TalkButton
from .texts import async_error, async_text
from .turn import Turn

if TYPE_CHECKING:
    from .speakers import Speakers

_LOGGER = logging.getLogger(__name__)

PROTOCOL = 2
PING_S = 20
MAX_MESSAGE = 4096
MAX_QUESTION = 500
LOGIN_TIMEOUT = 10
CODE_TIMEOUT = 300
# Whoever is wrong waits, and meanwhile takes one of the few places: trying keys in bursts is useless.
ERROR_PAUSE = 2
# Audio that can arrive after the end of listening, because it was already on its way.
MAX_LOST_AUDIO = 5 * BYTES_PER_SECOND
SESSION_SILENCE = 300
OPEN_TIMEOUT = 20
_CODE = re.compile(r"[0-9]{6}")
ORIGINS = frozenset({"wake_word", "button", "web", "follow_up", "ha", "mqtt"})


class LinkedSpeaker:
    """What the assistant knows about who is asking. It lasts as long as the link."""

    user: User

    def __init__(self, speakers: Speakers) -> None:
        self._speakers = speakers
        self.id = ""
        self.closed = False

    @property
    def name(self) -> str:
        """The name people see."""
        return self._speakers.name(self.id)

    @property
    def language(self) -> str:
        """The language of Home Assistant."""
        return self._speakers.hass.config.language

    @property
    def pipeline(self) -> str:
        """For Assist: the chosen pipeline."""
        return self._speakers.paired[self.id].pipeline

    @property
    def device_id(self) -> str | None:
        """For Assist: the device, and so its area."""
        device = self._speakers.device(self.id)
        return device.id if device else None

    def permissions(self) -> frozenset[str]:
        """The switches that are on now; none if the link is over or the speaker was removed."""
        speaker = self._speakers.paired.get(self.id)
        return frozenset() if self.closed or speaker is None else speaker.permissions


class Link:
    """A connected board: who it is, its conversation, the question in progress."""

    def __init__(self, speakers: Speakers, request: web.Request, free_place: Callable[[], None]) -> None:
        self.speakers = speakers
        self.hass: HomeAssistant = speakers.hass
        self.speaker = LinkedSpeaker(speakers)
        self._request = request
        self._free: Callable[[], None] | None = free_place
        self._ws = web.WebSocketResponse(heartbeat=PING_S, max_msg_size=MAX_MESSAGE, compress=False)
        self._id = ""
        self._turn: Turn | None = None
        self._last_turn = 0
        self._lost_audio = 0
        # Before this time the board cannot have finished playing what it received.
        self.voice_until = 0.0
        self.button = TalkButton(self.async_send)
        # Are the microphones off? None until the board says it.
        self.muted: bool | None = None
        self._closing: tuple[int, str] | None = None
        self._cut: asyncio.Task[bool] | None = None
        self._session_deadline: asyncio.TimerHandle | None = None
        # The conversation with the assistant, from when it starts to open.
        self._session: asyncio.Task[VoiceSession] | None = None

    # --- Life of the link -------------------------------------------------

    @callback
    def free_place(self) -> None:
        """From now on it no longer counts among the strangers."""
        free, self._free = self._free, None
        if free is not None:
            free()

    async def async_serve(self) -> web.WebSocketResponse:
        """From the first message to the end."""
        await self._ws.prepare(self._request)
        self.speakers.opened(self)
        try:
            if not self.speaker.closed and await self._async_access():
                self.free_place()
                async for message in self._ws:
                    if message.type is WSMsgType.BINARY:
                        self._audio(message.data)
                    elif message.type is WSMsgType.TEXT:
                        await self._async_message(parse(message.data))
        except InvalidMessage:
            await self._async_refuse(4002, "invalid_message")
        except aiohttp.ClientError, ConnectionError, TimeoutError:
            _LOGGER.debug("H-Buddy disconnected: %s", self._id)
        finally:
            self._end()
            self.speakers.open.discard(self)
            if self._cut is not None:
                # Leave after the goodbye: otherwise the board might not read the reason.
                await asyncio.wait({self._cut})
            elif not self._ws.closed:
                code, reason = self._closing or (1000, "")
                await self._ws.close(code=code, message=reason.encode())
        return self._ws

    @callback
    def cut(self, code: int, reason: str) -> None:
        """Close from outside (revocation, replacement, reload). From now on no command starts."""
        if self._cut is not None:
            return
        self._closing = code, reason
        self._end()
        self._cut = self.hass.async_create_background_task(
            self._ws.close(code=code, message=reason.encode()), "h_buddy link closed"
        )

    @callback
    def _end(self) -> None:
        """Only once: the turn is cancelled and what waited for a "yes" is no longer valid."""
        if self.speaker.closed:
            return
        self.speaker.closed = True
        self.button.close()
        if self._turn is not None:
            self._turn.cancel()
        if self._id:
            self.speakers.left(self._id, self)
            self.drop_session()

    async def async_send(self, kind: str, turn: int | None = None, **data: Any) -> None:
        """A message to the board."""
        number = {} if turn is None else {"turn": turn}
        await self._ws.send_str(json.dumps({"type": kind, **number, **data}, ensure_ascii=False))

    async def async_send_audio(self, pcm: bytes) -> None:
        """A piece of voice."""
        await self._ws.send_bytes(pcm)

    async def _async_refuse(self, close_code: int, code: str, key: str | None = None) -> None:
        self._closing = close_code, code
        if not self._ws.closed:
            message = await async_text(self.hass, key or code)
            with contextlib.suppress(ConnectionError):
                await self.async_send("error", 0, code=code, message=message)

    # --- Login and pairing ------------------------------------------------

    async def _async_access(self) -> bool:
        """True once the board has shown the right key. Before that it can be paired."""
        paired = False
        while True:
            try:
                message = await self._ws.receive(timeout=LOGIN_TIMEOUT)
            except TimeoutError:
                await self._async_refuse(4008, "timeout", "login_timeout")
                return False
            if message.type is WSMsgType.BINARY:
                raise InvalidMessage
            if message.type is not WSMsgType.TEXT:
                return False
            data = parse(message.data)
            if data["type"] == "enter":
                return await self._async_enter(data)
            if data["type"] != "pair" or paired:
                raise InvalidMessage
            if not await self._async_pair(data):
                return False
            paired = True

    async def _async_enter(self, data: dict[str, Any]) -> bool:
        id_, key, version = mac_field(data), text_field(data, "key", 100), text_field(data, "version", 32)
        if not self.speakers.is_right_key(id_, key):
            _LOGGER.warning("H-Buddy refused from %s: wrong or revoked key", self._request.remote)
            await asyncio.sleep(ERROR_PAUSE)
            await self._async_refuse(4001, "access_denied")
            return False
        if type(data.get("protocol")) is not int or data["protocol"] != PROTOCOL:
            await self._async_refuse(4002, "protocol")
            return False
        if not await self._async_check_user(id_):
            return False
        # While the user was looked up the board may have been revoked or paired again.
        if self.speaker.closed or not self.speakers.is_right_key(id_, key):
            await self._async_refuse(4001, "access_denied")
            return False
        self._id = self.speaker.id = id_
        self.speakers.logged_in(id_, version, self)
        await self.async_send("ready", time=int(time.time()))
        return True

    async def _async_check_user(self, id_: str) -> bool:
        """The technical user, if it is still suitable and may log in from here; otherwise the link is closed."""
        user = await self.speakers.async_user(id_)
        if user is None:
            _LOGGER.warning("The user of H-Buddy %s is missing or no longer suitable: pair it again", id_)
            await self._async_refuse(4001, "unsuitable_user")
            return False
        if async_user_not_allowed_do_auth(self.hass, user, self._request):
            _LOGGER.warning("H-Buddy %s refused: it comes from outside the home network (%s)", id_, self._request.remote)
            await self._async_refuse(4001, "outside_home")
            return False
        self.speaker.user = user
        return True

    async def _async_pair(self, data: dict[str, Any]) -> bool:
        id_, version = mac_field(data), text_field(data, "version", 32)
        if not _CODE.fullmatch(code := text_field(data, "code", 6)):
            raise InvalidMessage
        request = self.speakers.wait_for_code(id_, version, code, self._request.remote or "")
        if request is None:
            await self._async_refuse(4029, "too_many_pairings")
            return False
        # Meanwhile we listen: if the board leaves, its code is no longer valid.
        listening = asyncio.ensure_future(self._ws.receive())
        try:
            await asyncio.wait({listening, request.result}, timeout=CODE_TIMEOUT, return_when=asyncio.FIRST_COMPLETED)
            if not request.result.done() and listening.done():
                return False
        finally:
            self.speakers.release(request)
            if not listening.done():
                listening.cancel()
                await asyncio.wait({listening})
        if (key := request.result.result()) is None:
            await self._async_refuse(4003, "invalid_code")
            return False
        await self.async_send("paired", key=key)
        return True

    # --- Settings ---------------------------------------------------------

    @callback
    def settings_changed(self) -> None:
        """What is in progress stops, and the conversation starts again: it knows things from the old settings."""
        turn = self._turn
        if turn is not None and not turn.task.done():
            turn.cancel()
            self.hass.async_create_background_task(self._async_warn(turn.number), "h_buddy settings changed")
        self.drop_session()

    async def _async_warn(self, number: int) -> None:
        message = await async_text(self.hass, "permissions_changed")
        with contextlib.suppress(ConnectionError, aiohttp.ClientError):
            await self.async_send("error", number, code="permissions_changed", message=message)

    # --- Dialogue ---------------------------------------------------------

    @callback
    def _audio(self, data: bytes) -> None:
        if len(data) % 2:
            raise InvalidMessage
        if self._turn is not None and self._turn.audio(data):
            return
        # On its way when listening ended: thrown away. If it goes on, the board does not follow the protocol.
        self._lost_audio += len(data)
        if self._lost_audio > MAX_LOST_AUDIO:
            raise InvalidMessage

    async def _async_message(self, data: dict[str, Any]) -> None:
        if self.speaker.closed:
            return
        kind = data["type"]
        if kind == "volume":
            self.speakers.player(self._id).board_volume(int_field(data, "percent", 100))
            return
        if kind == "music_state":
            if (state := text_field(data, "state", 16)) not in BOARD_STATES:
                raise InvalidMessage
            self.speakers.player(self._id).board_state(text_field(data, "id", 64), state, int_field(data, "position_ms"))
            return
        if kind == "button_result":
            self.button.result(text_field(data, "result", 32))
            return
        if kind == "mute_state":
            self.muted = bool_field(data, "enabled")
            self.speakers.notify(self._id)
            return
        if not 0 < (number := int_field(data, "turn")) < MAX_NUMBER:
            raise InvalidMessage
        if kind in ("begin", "text"):
            await self._async_begin(number, data)
            return
        if kind not in ("cancel", "credit", "end_audio"):
            raise InvalidMessage
        if (turn := self._turn) is None or number != turn.number:
            return  # an old turn
        if kind == "cancel":
            turn.cancel()
            # Even when the answer is over: the button, after the question, means no.
            self.forget_pending()
        elif kind == "end_audio":
            turn.end_audio()
        else:
            turn.credit(int_field(data, "bytes"))

    async def _async_begin(self, number: int, data: dict[str, Any]) -> None:
        text, origin = None, "text"
        if data["type"] == "text":
            if not (text := text_field(data, "text", MAX_QUESTION).strip()):
                raise InvalidMessage
        elif (origin := text_field(data, "origin", 16)) not in ORIGINS:
            raise InvalidMessage
        if number <= self._last_turn:
            return
        self._last_turn = number
        self._lost_audio = 0
        previous, self._turn = self._turn, None
        if previous is not None:
            previous.cancel()
        # Only the answer to the question just heard can confirm: everything else cancels it. If the voice cannot be over
        # yet, the microphone is hearing the voice itself.
        voice_over = self.hass.loop.time() >= self.voice_until
        if origin != "text" and not (origin == "follow_up" and voice_over):
            self.forget_pending()
        self.voice_until = 0.0
        if not await self._async_check_user(self._id):
            raise ConnectionResetError
        if self.speaker.closed:
            return
        if not self.speakers.count_question(self._id):
            message = await async_text(self.hass, "too_many_questions")
            await self.async_send("error", number, code="too_many_questions", message=message)
            return
        self.speakers.seen(self._id)
        self._turn = Turn(self, number, origin, text, previous)

    # --- Conversation with the assistant ----------------------------------

    async def async_backend(self) -> VoiceBackend:
        """The assistant chosen for this speaker. If it is gone we say so: another one is never used in its place."""
        backend = await async_check_assistant(self.speakers, self._id)
        if backend is None:
            raise await async_error(self.hass, "configuration_missing", "assistant_missing")
        return backend

    async def _async_open_session(self) -> VoiceSession:
        # The limit is here: later questions wait for this same task.
        try:
            async with asyncio.timeout(OPEN_TIMEOUT):
                return await (await self.async_backend()).async_open(self.speaker)
        except TimeoutError as err:
            raise await async_error(self.hass, "service_unreachable") from err

    async def async_session(self) -> VoiceSession:
        """The conversation of this link; after some silence a new one is opened."""
        self._keep_session()
        if self._session is not None and self._session.done() and self._open_session() is None:
            # It failed for a question that was cancelled meanwhile: that error is old.
            self._session = None
        if self._session is None:
            self._session = self.hass.async_create_background_task(self._async_open_session(), "h_buddy conversation")
        opening = self._session
        try:
            # If the turn is cancelled meanwhile, the conversation is opened all the same: this way it can be closed.
            return await asyncio.shield(opening)
        except Exception:
            if self._session is opening:
                self._session = None
            raise

    @callback
    def _open_session(self) -> VoiceSession | None:
        """The conversation, if it is open."""
        session = self._session
        if session is None or not session.done() or session.cancelled() or session.exception() is not None:
            return None
        return session.result()

    @callback
    def _keep_session(self) -> None:
        if self._session_deadline is not None:
            self._session_deadline.cancel()
            self._session_deadline = None

    @callback
    def turn_ended(self) -> None:
        """If nobody speaks any more, the conversation is closed."""
        self._keep_session()
        if self._session is not None and not self.speaker.closed:
            self._session_deadline = self.hass.loop.call_later(SESSION_SILENCE, self.drop_session)

    @callback
    def drop_session(self) -> None:
        """The conversation ends here, with the command that was waiting."""
        self._keep_session()
        self.forget_pending()
        session, self._session = self._session, None
        if session is not None:
            turn = self._turn.task if self._turn is not None else None
            self.hass.async_create_background_task(self._async_close_session(session, turn), "h_buddy conversation closed")

    async def _async_close_session(self, opening: asyncio.Task[VoiceSession], turn: asyncio.Task[None] | None) -> None:
        if turn is not None:
            await asyncio.wait({turn})
        await asyncio.wait({opening})
        if opening.cancelled() or opening.exception() is not None:
            return  # it never opened
        try:
            await opening.result().async_close()
        except BackendError as err:
            _LOGGER.debug("Conversation of H-Buddy not closed: %s", err.code)
        except Exception:
            _LOGGER.exception("The assistant of H-Buddy could not close a conversation")

    @callback
    def block_commands(self) -> None:
        """From now until the next question no command may start."""
        if (session := self._open_session()) is not None:
            session.block()

    @callback
    def forget_pending(self) -> None:
        """The command that is waiting can no longer be confirmed."""
        if (session := self._open_session()) is not None:
            session.forget_pending()

"""The paired speakers: who they are, what they may do, who is connected now.

Each one is a config subentry. It has its own identity in Home Assistant, created and removed from here: a technical user
nobody can log in with. Its commands in the log and its revocation are tied to it.

Only the fingerprint of the key is kept. The key is 32 random bytes: SHA-256 is enough to compare it.
"""

from __future__ import annotations

import asyncio
from collections import deque
from dataclasses import dataclass, field
from datetime import datetime
import hashlib
import hmac
import logging
import secrets
from typing import TYPE_CHECKING, Any

from homeassistant.auth.const import GROUP_ID_USER
from homeassistant.auth.models import User
from homeassistant.config_entries import ConfigEntry, ConfigSubentry
from homeassistant.core import HomeAssistant, callback
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers import device_registry as dr
from homeassistant.helpers.dispatcher import async_dispatcher_send
from homeassistant.util import dt as dt_util

from .assistants import async_check_assistant
from .const import (
    CONF_ASSISTANT,
    CONF_FINGERPRINT,
    CONF_PERMISSIONS,
    CONF_PIPELINE,
    CONF_USER_ID,
    DOMAIN,
    NAME,
    PREFERRED,
)
from .messages import MAC
from .music import MusicPlayer

if TYPE_CHECKING:
    from .link import Link

_LOGGER = logging.getLogger(__name__)

SIGNAL_NEW = f"{DOMAIN}_new_speaker"
SIGNAL_STATE = f"{DOMAIN}_state"
MAX_WAITING = 3
MAX_ATTEMPTS = 5
MAX_TURNS_PER_HOUR = 60
# A key that belongs to nobody: with an unknown id the comparison is made all the same.
_NOBODY = hashlib.sha256(secrets.token_bytes(32)).hexdigest()

type HBuddyConfigEntry = ConfigEntry[Speakers]


def fingerprint(key: str) -> str:
    """What stays of the key in Home Assistant."""
    return hashlib.sha256(key.encode()).hexdigest()


@callback
def is_suitable_user(hass: HomeAssistant, user: User | None) -> bool:
    """The identity created from here: technical, active, no administrator, local network only, of no person."""
    return (
        user is not None
        and user.is_active
        and user.local_only
        and not user.is_admin
        and not user.is_owner
        and user.system_generated
        and all(p.attributes.get("user_id") != user.id for p in hass.states.async_all("person"))
    )


async def _async_remove_user(hass: HomeAssistant, user_id: str) -> None:
    user = await hass.auth.async_get_user(user_id)
    # Never the user of a person, whatever is written in the configuration.
    if user is not None and user.system_generated:
        await hass.auth.async_remove_user(user)


async def async_remove_users(hass: HomeAssistant, entry: ConfigEntry) -> None:
    """The integration was removed: the identities of its speakers go with it."""
    for subentry in entry.subentries.values():
        await _async_remove_user(hass, subentry.data[CONF_USER_ID])


@dataclass(frozen=True, slots=True, kw_only=True)
class PairedSpeaker:
    """The settings of a speaker, copied: a subentry changes in place."""

    subentry_id: str
    title: str
    fingerprint: str
    user_id: str
    assistant: str
    pipeline: str
    permissions: frozenset[str]

    @classmethod
    def from_subentry(cls, subentry: ConfigSubentry) -> PairedSpeaker:
        """What the subentry says now."""
        return cls(
            subentry_id=subentry.subentry_id,
            title=subentry.title,
            fingerprint=subentry.data[CONF_FINGERPRINT],
            user_id=subentry.data[CONF_USER_ID],
            assistant=subentry.data[CONF_ASSISTANT],
            pipeline=subentry.data.get(CONF_PIPELINE, PREFERRED),
            permissions=frozenset(subentry.data.get(CONF_PERMISSIONS, ())),
        )

    @property
    def behaviour(self) -> tuple[str, str, frozenset[str]]:
        """What a running conversation depends on."""
        return self.assistant, self.pipeline, self.permissions


@dataclass(eq=False)
class PairingRequest:
    """A board that waits for somebody to type its code. The result is the key, or None if it was refused."""

    id: str
    version: str
    code: str
    address: str
    result: asyncio.Future[str | None] = field(repr=False)
    # Somebody typed the code and is choosing the settings.
    claimed: bool = False
    # Given to the board only once its fingerprint is saved.
    key: str = field(default="", repr=False)


class Speakers:
    """Pairing, revocation and open links."""

    def __init__(self, hass: HomeAssistant, entry: HBuddyConfigEntry) -> None:
        self.hass = hass
        self.entry = entry
        # MAC address -> settings
        self.paired = self._read()
        # Reloaded or stopped: from here nobody passes any more, not even who had connected without logging in.
        self.closed = False
        # Everybody, even who has not shown the key yet; `links` has only those who logged in.
        self.open: set[Link] = set()
        # When the questions arrived, for each board: connecting again does not clear the count.
        self._questions: dict[str, deque[float]] = {}
        self.links: dict[str, Link] = {}
        self.contacts: dict[str, datetime] = {}
        self._players: dict[str, MusicPlayer] = {}
        self._requests: list[PairingRequest] = []
        self._attempts = 0
        # Those with an open repair issue.
        self.with_problems: set[str] = set()

    def _read(self) -> dict[str, PairedSpeaker]:
        return {s.unique_id: PairedSpeaker.from_subentry(s) for s in self.entry.subentries.values() if s.unique_id}

    async def async_remove_orphans(self) -> None:
        """Identities left behind by a pairing that was never completed, or by a speaker removed while this was off."""
        used = {speaker.user_id for speaker in self.paired.values()}
        for user in await self.hass.auth.async_get_users():
            ours = user.system_generated and MAC.fullmatch((user.name or "").removeprefix(f"{NAME} "))
            if ours and user.id not in used:
                await self.hass.auth.async_remove_user(user)

    async def async_entry_updated(self, _hass: HomeAssistant, _entry: ConfigEntry) -> None:
        """A speaker was added, changed or removed. It applies at once, with the board connected too."""
        if self.closed:
            return
        before, self.paired = self.paired, self._read()
        unused = {s.user_id for s in before.values()} - {s.user_id for s in self.paired.values()}
        for id_ in before.keys() - self.paired.keys():
            self._revoked(id_)
        for id_, now in self.paired.items():
            old = before.get(id_)
            if old is None:
                async_dispatcher_send(self.hass, SIGNAL_NEW, id_)
                continue
            if link := self.links.get(id_):
                if now.fingerprint != old.fingerprint:
                    link.cut(4001, "revoked")
                elif now.behaviour != old.behaviour:
                    link.settings_changed()
            if now.title != old.title and (device := self.device(id_)):
                dr.async_get(self.hass).async_update_device(device.id, name=now.title)
        for request in [r for r in self._requests if r.key]:
            speaker = self.paired.get(request.id)
            if speaker is not None and speaker.fingerprint == fingerprint(request.key):
                self._requests.remove(request)
                if not request.result.done():
                    request.result.set_result(request.key)
                _LOGGER.info("H-Buddy paired: %s, from %s", request.id, request.address)
        for user_id in unused:
            await _async_remove_user(self.hass, user_id)
        await self.async_check_assistants()

    async def async_check_assistants(self, _hass: HomeAssistant | None = None) -> None:
        """Say in the repairs which speakers have no assistant to answer them."""
        for id_ in list(self.paired):
            if id_ in self.paired:
                await async_check_assistant(self, id_)

    async def async_recheck_assistants(self, _now: Any = None) -> None:
        """What was missing may be back, without anybody asking a question."""
        for id_ in list(self.with_problems):
            if id_ in self.paired and not self.closed:
                await async_check_assistant(self, id_)

    @callback
    def _revoked(self, id_: str) -> None:
        """The key stops working at once, with an open link too. Home Assistant removes the device by itself."""
        if link := self.links.get(id_):
            link.cut(4001, "revoked")
        if player := self._players.pop(id_, None):
            player.close()
        self.contacts.pop(id_, None)
        self.with_problems.discard(id_)
        _LOGGER.info("H-Buddy revoked: %s", id_)

    # --- Pairing ----------------------------------------------------------

    @callback
    def wait_for_code(self, id_: str, version: str, code: str, address: str) -> PairingRequest | None:
        """Put the board on hold. None if there are too many already, or one from the same address."""
        if self.closed:
            return None
        # The same board that tries again takes the place of the one before.
        for before in [r for r in self._requests if r.id == id_ and r.address == address]:
            self.release(before)
        if len(self._requests) >= MAX_WAITING or any(r.address == address for r in self._requests):
            return None
        request = PairingRequest(id_, version, code, address, self.hass.loop.create_future())
        self._requests.append(request)
        return request

    @callback
    def release(self, request: PairingRequest) -> None:
        """The board left, the code expired, or nobody completed the pairing."""
        if request in self._requests:
            self._requests.remove(request)
        if not request.result.done():
            request.result.set_result(None)

    @callback
    def claim(self, code: str) -> PairingRequest | str:
        """The code typed by the administrator: the board that shows it, or the name of the error."""
        waiting = [r for r in self._requests if not r.claimed]
        if not waiting:
            self._attempts = 0
            return "no_board"
        found = [r for r in waiting if hmac.compare_digest(r.code.encode(), code.encode())]
        # Two boards with the same code: one of them could be an intruder.
        if len(found) != 1:
            self._attempts += 1
            if self._attempts < MAX_ATTEMPTS and not found:
                return "wrong_code"
            for request in waiting:
                self.release(request)
            self._attempts = 0
            return "too_many_attempts"
        self._attempts = 0
        found[0].claimed = True
        return found[0]

    async def async_new_key(self, request: PairingRequest) -> dict[str, str] | None:
        """Identity and fingerprint to save for this board. The key reaches it as soon as they are saved.

        None if the board has gone in the meantime.
        """
        if request.result.done():
            return None
        user = await self._async_identity(request.id)
        if request.result.done():
            return None
        request.key = secrets.token_urlsafe(32)
        return {CONF_FINGERPRINT: fingerprint(request.key), CONF_USER_ID: user.id}

    async def _async_identity(self, id_: str) -> User:
        """The technical user of this board: the one from before if it is still good, otherwise a new one."""
        if (user := await self.async_user(id_)) is not None:
            return user
        return await self.hass.auth.async_create_system_user(f"{NAME} {id_}", group_ids=[GROUP_ID_USER], local_only=True)

    # --- Access -----------------------------------------------------------

    @callback
    def opened(self, link: Link) -> None:
        """A board connected, still without a key."""
        self.open.add(link)
        if self.closed:
            link.cut(1001, "restart")

    @callback
    def count_question(self, id_: str) -> bool:
        """False if it has asked too many in the last hour: the whole house pays for them."""
        questions = self._questions.setdefault(id_, deque(maxlen=MAX_TURNS_PER_HOUR))
        now = self.hass.loop.time()
        if len(questions) == MAX_TURNS_PER_HOUR and now - questions[0] < 3600:
            return False
        questions.append(now)
        return True

    @callback
    def is_right_key(self, id_: str, key: str) -> bool:
        """Compare in constant time; for an unknown id the work is the same."""
        speaker = self.paired.get(id_)
        equal = hmac.compare_digest(fingerprint(key), speaker.fingerprint if speaker else _NOBODY)
        return equal and speaker is not None

    async def async_user(self, id_: str) -> User | None:
        """The user of the board, if it is still suitable. It is checked again at every question."""
        if (speaker := self.paired.get(id_)) is None:
            return None
        user = await self.hass.auth.async_get_user(speaker.user_id)
        return user if is_suitable_user(self.hass, user) else None

    @callback
    def is_speaker(self, user_id: str | None) -> bool:
        """If a user is one of the speakers."""
        return user_id is not None and any(s.user_id == user_id for s in self.paired.values())

    @callback
    def device(self, id_: str) -> dr.DeviceEntry | None:
        """The device of a board, once its entities exist."""
        return dr.async_get(self.hass).async_get_device_by_identifier((DOMAIN, id_), self.entry.entry_id)

    @callback
    def name(self, id_: str) -> str:
        """The name people see."""
        if (device := self.device(id_)) and device.name_by_user:
            return device.name_by_user
        return self.paired[id_].title if id_ in self.paired else NAME

    @callback
    def logged_in(self, id_: str, version: str, link: Link) -> None:
        """One link for each board: the new one closes the old one, which is often dead already."""
        if before := self.links.get(id_):
            before.cut(4009, "replaced")
        self.links[id_] = link
        if device := self.device(id_):
            dr.async_get(self.hass).async_update_device(device.id, sw_version=version)
        self.player(id_).connected()
        self.seen(id_)

    @callback
    def left(self, id_: str, link: Link) -> None:
        """The link is over; if there is a new one in the meantime, that one stays."""
        if self.links.get(id_) is link:
            del self.links[id_]
            if id_ in self.paired:
                self.player(id_).disconnected()
                self.seen(id_)

    @callback
    def seen(self, id_: str) -> None:
        """Update the entities: at every question and when it connects or disconnects."""
        self.contacts[id_] = dt_util.utcnow()
        self.notify(id_)

    @callback
    def notify(self, id_: str) -> None:
        """The entities of the board read their state again."""
        async_dispatcher_send(self.hass, f"{SIGNAL_STATE}_{id_}")

    # --- Music ------------------------------------------------------------

    @callback
    def player(self, id_: str) -> MusicPlayer:
        """The player of a paired board."""
        if id_ not in self._players:
            self._players[id_] = MusicPlayer(self, id_)
        return self._players[id_]

    @callback
    def player_of(self, stream_id: str) -> MusicPlayer | None:
        """Who is offering this stream."""
        return next((p for p in self._players.values() if p.stream is not None and p.stream.id == stream_id), None)

    async def async_send(self, id_: str, kind: str, **data: Any) -> None:
        """A message outside the dialogue; HomeAssistantError if the board is not there."""
        try:
            if (link := self.links.get(id_)) is None:
                raise ConnectionError
            await link.async_send(kind, **data)
        except ConnectionError as err:
            raise HomeAssistantError(translation_domain=DOMAIN, translation_key="not_connected") from err

    @callback
    def close(self) -> None:
        """The integration stops or is reloaded."""
        self.closed = True
        for player in self._players.values():
            player.close()
        for link in list(self.open):
            link.cut(1001, "restart")
        for request in list(self._requests):
            self.release(request)

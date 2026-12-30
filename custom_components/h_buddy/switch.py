"""The microphones of H-Buddy: on means it listens. It is a command of the program, not an electrical disconnection."""

from __future__ import annotations

from typing import Any

from homeassistant.components.switch import SwitchEntity
from homeassistant.core import HomeAssistant
from homeassistant.helpers.entity_platform import AddConfigEntryEntitiesCallback

from .entity import ConnectedSpeakerEntity, add_now_and_later
from .speakers import HBuddyConfigEntry, Speakers


async def async_setup_entry(
    hass: HomeAssistant, entry: HBuddyConfigEntry, async_add_entities: AddConfigEntryEntitiesCallback
) -> None:
    """One for each speaker."""
    add_now_and_later(hass, entry, async_add_entities, Microphones)


class Microphones(ConnectedSpeakerEntity, SwitchEntity):
    """Shows what the board says, not what it was asked. A speaker can turn microphones off, never on."""

    def __init__(self, speakers: Speakers, id_: str) -> None:
        """Set the name."""
        super().__init__(speakers, id_, "microphones")

    @property
    def is_on(self) -> bool | None:
        """Unknown until the board says it."""
        link = self._speakers.links.get(self._id)
        return None if link is None or link.muted is None else not link.muted

    async def async_turn_on(self, **_: Any) -> None:
        """Listen again."""
        self._refuse_speakers()
        await self._speakers.async_send(self._id, "mute", enabled=False)

    async def async_turn_off(self, **_: Any) -> None:
        """Stop listening, after a restart too."""
        await self._speakers.async_send(self._id, "mute", enabled=True)

"""The button of the speaker, pressed from Home Assistant: dashboards and automations, never the assistant."""

from __future__ import annotations

from homeassistant.components.button import ButtonEntity
from homeassistant.core import HomeAssistant
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers.entity_platform import AddConfigEntryEntitiesCallback

from .const import DOMAIN
from .entity import ConnectedSpeakerEntity, add_now_and_later
from .speakers import HBuddyConfigEntry, Speakers


async def async_setup_entry(
    hass: HomeAssistant, entry: HBuddyConfigEntry, async_add_entities: AddConfigEntryEntitiesCallback
) -> None:
    """One for each speaker."""
    add_now_and_later(hass, entry, async_add_entities, Talk)


class Talk(ConnectedSpeakerEntity, ButtonEntity):
    """Does what the real button would do: listens, cancels or stops. The board decides."""

    def __init__(self, speakers: Speakers, id_: str) -> None:
        """Set the name."""
        super().__init__(speakers, id_, "talk")

    async def async_press(self) -> None:
        """If the board cannot listen, the error says why."""
        self._refuse_speakers()
        if (link := self._speakers.links.get(self._id)) is None:
            raise HomeAssistantError(translation_domain=DOMAIN, translation_key="not_connected")
        await link.button.async_press()

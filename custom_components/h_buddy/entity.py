"""Base of the entities of a speaker."""

from __future__ import annotations

from collections.abc import Callable

from homeassistant.core import HomeAssistant, callback
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers.device_registry import CONNECTION_NETWORK_MAC, DeviceInfo
from homeassistant.helpers.dispatcher import async_dispatcher_connect
from homeassistant.helpers.entity import Entity
from homeassistant.helpers.entity_platform import AddConfigEntryEntitiesCallback

from .const import DOMAIN, NAME
from .speakers import SIGNAL_NEW, SIGNAL_STATE, HBuddyConfigEntry, Speakers


class SpeakerEntity(Entity):
    """It updates when the board connects, disconnects or gets a question."""

    _attr_has_entity_name = True
    _attr_should_poll = False

    def __init__(self, speakers: Speakers, id_: str, key: str) -> None:
        self._speakers = speakers
        self._id = id_
        self._attr_translation_key = key
        self._attr_unique_id = f"{id_}_{key}"
        self._attr_device_info = DeviceInfo(
            identifiers={(DOMAIN, id_)},
            connections={(CONNECTION_NETWORK_MAC, id_)},
            name=speakers.paired[id_].title,
            model=NAME,
        )

    async def async_added_to_hass(self) -> None:
        """Listen to the changes of its own board."""
        await super().async_added_to_hass()
        self.async_on_remove(async_dispatcher_connect(self.hass, f"{SIGNAL_STATE}_{self._id}", self.async_write_ha_state))

    @callback
    def _refuse_speakers(self) -> None:
        """What nobody may ask by voice: to listen again, or to press the button of who is speaking."""
        if self._context is not None and self._speakers.is_speaker(self._context.user_id):
            raise HomeAssistantError(translation_domain=DOMAIN, translation_key="not_by_voice")


class ConnectedSpeakerEntity(SpeakerEntity):
    """An entity that needs the board connected."""

    @property
    def available(self) -> bool:
        """Only with the board connected."""
        return self._id in self._speakers.links


@callback
def add_now_and_later(
    hass: HomeAssistant,
    entry: HBuddyConfigEntry,
    async_add_entities: AddConfigEntryEntitiesCallback,
    create: Callable[[Speakers, str], Entity],
) -> None:
    """The speakers already paired, and those that will be."""
    speakers = entry.runtime_data

    @callback
    def _add(id_: str) -> None:
        async_add_entities([create(speakers, id_)], config_subentry_id=speakers.paired[id_].subentry_id)

    for id_ in speakers.paired:
        _add(id_)
    entry.async_on_unload(async_dispatcher_connect(hass, SIGNAL_NEW, _add))

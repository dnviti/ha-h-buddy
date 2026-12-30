"""If the speaker is connected."""

from __future__ import annotations

from homeassistant.components.binary_sensor import BinarySensorDeviceClass, BinarySensorEntity
from homeassistant.const import EntityCategory
from homeassistant.core import HomeAssistant
from homeassistant.helpers.entity_platform import AddConfigEntryEntitiesCallback

from .entity import SpeakerEntity, add_now_and_later
from .speakers import HBuddyConfigEntry, Speakers


async def async_setup_entry(
    hass: HomeAssistant, entry: HBuddyConfigEntry, async_add_entities: AddConfigEntryEntitiesCallback
) -> None:
    """One for each speaker."""
    add_now_and_later(hass, entry, async_add_entities, Connected)


class Connected(SpeakerEntity, BinarySensorEntity):
    """True while the board has a link that is open and accepted."""

    _attr_device_class = BinarySensorDeviceClass.CONNECTIVITY
    _attr_entity_category = EntityCategory.DIAGNOSTIC

    def __init__(self, speakers: Speakers, id_: str) -> None:
        """Set the name."""
        super().__init__(speakers, id_, "connected")

    @property
    def is_on(self) -> bool:
        """One link for each board."""
        return self._id in self._speakers.links

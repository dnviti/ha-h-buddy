"""When the speaker was last heard from."""

from __future__ import annotations

from datetime import datetime

from homeassistant.components.sensor import RestoreSensor, SensorDeviceClass
from homeassistant.const import EntityCategory
from homeassistant.core import HomeAssistant
from homeassistant.helpers.entity_platform import AddConfigEntryEntitiesCallback

from .entity import SpeakerEntity, add_now_and_later
from .speakers import HBuddyConfigEntry, Speakers


async def async_setup_entry(
    hass: HomeAssistant, entry: HBuddyConfigEntry, async_add_entities: AddConfigEntryEntitiesCallback
) -> None:
    """One for each speaker."""
    add_now_and_later(hass, entry, async_add_entities, LastContact)


class LastContact(SpeakerEntity, RestoreSensor):
    """It changes when the board connects, disconnects or gets a question: not at every ping."""

    _attr_device_class = SensorDeviceClass.TIMESTAMP
    _attr_entity_category = EntityCategory.DIAGNOSTIC

    def __init__(self, speakers: Speakers, id_: str) -> None:
        """Set the name."""
        super().__init__(speakers, id_, "last_contact")
        self._before: datetime | None = None

    async def async_added_to_hass(self) -> None:
        """After a restart the last known value is still good."""
        await super().async_added_to_hass()
        if (data := await self.async_get_last_sensor_data()) and isinstance(data.native_value, datetime):
            self._before = data.native_value

    @property
    def native_value(self) -> datetime | None:
        """The one in memory, or the one from before the restart."""
        return self._speakers.contacts.get(self._id, self._before)

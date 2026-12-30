"""H-Buddy: open-source smart speakers in Home Assistant."""

from __future__ import annotations

from datetime import timedelta

from homeassistant.const import EVENT_COMPONENT_LOADED, Platform
from homeassistant.core import HomeAssistant
from homeassistant.helpers import config_validation as cv
from homeassistant.helpers.device_registry import DeviceEntry
from homeassistant.helpers.event import async_track_time_interval
from homeassistant.helpers.start import async_at_started
from homeassistant.helpers.typing import ConfigType

from .assistants import async_setup_assistants
from .const import DOMAIN
from .speakers import HBuddyConfigEntry, Speakers, async_remove_users
from .views import async_register_views

CONFIG_SCHEMA = cv.config_entry_only_config_schema(DOMAIN)
PLATFORMS = [Platform.BINARY_SENSOR, Platform.BUTTON, Platform.MEDIA_PLAYER, Platform.SENSOR, Platform.SWITCH]
RECHECK_INTERVAL = timedelta(minutes=1)


async def async_setup(hass: HomeAssistant, _config: ConfigType) -> bool:
    """What stays for as long as Home Assistant runs."""
    async_register_views(hass)
    await async_setup_assistants(hass)
    return True


async def async_setup_entry(hass: HomeAssistant, entry: HBuddyConfigEntry) -> None:
    """Wait for the boards."""
    speakers = Speakers(hass, entry)
    await speakers.async_remove_orphans()
    entry.runtime_data = speakers
    entry.async_on_unload(entry.add_update_listener(speakers.async_entry_updated))
    entry.async_on_unload(speakers.close)
    await hass.config_entries.async_forward_entry_setups(entry, PLATFORMS)
    # The other integrations have to be there before we can say that something is missing.
    entry.async_on_unload(async_at_started(hass, speakers.async_check_assistants))
    recheck = speakers.async_recheck_assistants
    entry.async_on_unload(hass.bus.async_listen(EVENT_COMPONENT_LOADED, recheck))
    entry.async_on_unload(async_track_time_interval(hass, recheck, RECHECK_INTERVAL, cancel_on_shutdown=True))


async def async_unload_entry(hass: HomeAssistant, entry: HBuddyConfigEntry) -> None:
    """The links are closed by what was registered in the setup."""
    await hass.config_entries.async_unload_platforms_or_raise(entry, PLATFORMS)


async def async_remove_entry(hass: HomeAssistant, entry: HBuddyConfigEntry) -> None:
    """Leave nothing behind in Home Assistant."""
    await async_remove_users(hass, entry)


async def async_remove_config_entry_device(hass: HomeAssistant, entry: HBuddyConfigEntry, device: DeviceEntry) -> bool:
    """Deleting the device revokes the speaker: its key stops working at once."""
    if (subentry_id := device.config_subentry_id) in entry.subentries:
        hass.config_entries.async_remove_subentry(entry, subentry_id)
    return True

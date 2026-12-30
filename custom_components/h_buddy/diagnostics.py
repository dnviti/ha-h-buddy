"""Diagnostics, without keys, addresses, names or texts."""

from __future__ import annotations

from typing import Any

from homeassistant.core import HomeAssistant

from .assist import pipeline_problems
from .assistants import async_get_assistants
from .const import ASSIST
from .speakers import HBuddyConfigEntry


async def async_get_config_entry_diagnostics(hass: HomeAssistant, entry: HBuddyConfigEntry) -> dict[str, Any]:
    """What is needed to understand why a speaker does not answer. Only chosen fields, so nothing private can slip in."""
    speakers = entry.runtime_data
    assistants = await async_get_assistants(hass)
    return {
        "assistants": sorted(assistants),
        "speakers": [
            {
                "connected": (link := speakers.links.get(id_)) is not None,
                "microphones_muted": link.muted if link else None,
                "last_contact": contact.isoformat() if (contact := speakers.contacts.get(id_)) else None,
                "firmware": device.sw_version if (device := speakers.device(id_)) else None,
                "user_suitable": await speakers.async_user(id_) is not None,
                "assistant": speaker.assistant,
                "assistant_available": speaker.assistant in assistants,
                "pipeline_problems": sorted(pipeline_problems(hass, speaker.pipeline))
                if speaker.assistant == ASSIST
                else [],
                "permissions": sorted(speaker.permissions),
                "music": speakers.player(id_).state,
            }
            for id_, speaker in speakers.paired.items()
        ],
    }

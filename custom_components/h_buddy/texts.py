"""The sentences the board shows, in the language of Home Assistant."""

from __future__ import annotations

from homeassistant.core import HomeAssistant
from homeassistant.helpers.translation import async_get_translations

from .backend import BackendError
from .const import DOMAIN


async def async_text(hass: HomeAssistant, key: str) -> str:
    """A sentence from the translations; English where a language is missing."""
    texts = await async_get_translations(hass, hass.config.language, "exceptions", {DOMAIN})
    return texts.get(f"component.{DOMAIN}.exceptions.{key}.message", key)


async def async_error(hass: HomeAssistant, code: str, key: str | None = None) -> BackendError:
    """An error with a code of the protocol; its sentence is called `key`, or like the code."""
    return BackendError(code, await async_text(hass, key or code))

"""The assistants a speaker can use: Assist, and those offered by other integrations."""

from __future__ import annotations

import asyncio
import logging
from typing import TYPE_CHECKING, Any

from homeassistant.core import HomeAssistant, callback
from homeassistant.helpers import issue_registry as ir
from homeassistant.helpers.integration_platform import async_process_integration_platforms
from homeassistant.util.hass_dict import HassKey

from .assist import PIPELINE_PROBLEMS, AssistBackend, pipeline_problems
from .backend import VoiceBackend
from .const import ASSIST, DOMAIN

if TYPE_CHECKING:
    from .speakers import Speakers

_LOGGER = logging.getLogger(__name__)
PROVIDER_TIMEOUT = 5
# Domain of the integration -> its module `h_buddy.py`
_PLATFORMS: HassKey[dict[str, Any]] = HassKey(f"{DOMAIN}_platforms")


async def async_setup_assistants(hass: HomeAssistant) -> None:
    """Find them among the integrations loaded now and later."""
    platforms = hass.data[_PLATFORMS] = {}

    @callback
    def _found(_hass: HomeAssistant, domain: str, platform: Any) -> None:
        platforms[domain] = platform

    await async_process_integration_platforms(hass, DOMAIN, _found)


async def async_get_assistants(hass: HomeAssistant) -> dict[str, VoiceBackend]:
    """Those that can answer now, by id. Assist is always there."""
    assist = AssistBackend(hass)
    found: dict[str, VoiceBackend] = {}
    for domain, platform in hass.data[_PLATFORMS].items():
        try:
            async with asyncio.timeout(PROVIDER_TIMEOUT):
                backend = await platform.async_get_voice_backend(hass)
        except Exception:
            _LOGGER.exception("The assistant of %s cannot be used", domain)
            continue
        if backend is not None:
            found[backend.id] = backend
    # Last: nobody takes the place of the built-in one.
    return {**found, assist.id: assist}


async def async_check_assistant(speakers: Speakers, id_: str) -> VoiceBackend | None:
    """The assistant chosen for a speaker, or None if it is gone: another one is never used in its place.

    What is missing becomes a repair issue, which closes by itself when it is there again.
    """
    speaker = speakers.paired[id_]
    backend = (await async_get_assistants(speakers.hass)).get(speaker.assistant)
    problems = pipeline_problems(speakers.hass, speaker.pipeline) if speaker.assistant == ASSIST else set()
    if backend is None:
        problems.add("assistant_missing")
    if id_ not in speakers.paired:
        problems.clear()  # removed meanwhile
    (speakers.with_problems.add if problems else speakers.with_problems.discard)(id_)
    for problem in ("assistant_missing", *PIPELINE_PROBLEMS):
        # Without the MAC address: Home Assistant puts the ids in the diagnostics.
        issue_id = f"{problem}_{speaker.subentry_id}"
        if problem not in problems:
            ir.async_delete_issue(speakers.hass, DOMAIN, issue_id)
            continue
        ir.async_create_issue(
            speakers.hass,
            DOMAIN,
            issue_id,
            config_entry_id=speakers.entry.entry_id,
            config_subentry_id=speaker.subentry_id,
            is_fixable=False,
            severity=ir.IssueSeverity.ERROR,
            learn_more_url="homeassistant://config/voice-assistants/assistants",
            translation_key=problem,
            translation_placeholders={"speaker": speakers.name(id_), "assistant": speaker.assistant},
        )
    return backend

"""Setup of the integration, and pairing and settings of each speaker."""

from __future__ import annotations

from typing import Any

import probatio

from homeassistant.config_entries import (
    SOURCE_USER,
    ConfigEntry,
    ConfigEntryState,
    ConfigFlow,
    ConfigFlowResult,
    ConfigSubentryFlow,
    SubentryFlowResult,
)
from homeassistant.const import CONF_CODE, CONF_NAME
from homeassistant.core import callback
from homeassistant.helpers import selector
from homeassistant.helpers.service_info.zeroconf import ZeroconfServiceInfo

from .assist import find_pipeline
from .assistants import async_get_assistants
from .backend import PERMISSIONS, VoiceBackend
from .const import (
    ASSIST,
    CONF_ASSISTANT,
    CONF_PERMISSIONS,
    CONF_PIPELINE,
    DOMAIN,
    NAME,
    PREFERRED,
    SUBENTRY_SPEAKER,
)
from .speakers import PairingRequest, Speakers


class HBuddyConfigFlow(ConfigFlow, domain=DOMAIN):
    """There is nothing to type: the speakers are paired afterwards."""

    VERSION = 1

    async def async_step_user(self, user_input: dict[str, Any] | None = None) -> ConfigFlowResult:
        """Confirm."""
        if user_input is not None:
            return self.async_create_entry(title=NAME, data={})
        return self.async_show_form(step_id="user")

    async def async_step_zeroconf(self, discovery_info: ZeroconfServiceInfo) -> ConfigFlowResult:
        """A board is on the network. It does not say its MAC address: this only offers to set up the integration."""
        await self.async_set_unique_id(DOMAIN)
        self._abort_if_unique_id_configured()
        return await self.async_step_user()

    @classmethod
    @callback
    def async_get_supported_subentry_types(cls, config_entry: ConfigEntry) -> dict[str, type[ConfigSubentryFlow]]:
        """Each speaker is a subentry."""
        return {SUBENTRY_SPEAKER: SpeakerFlow}


class SpeakerFlow(ConfigSubentryFlow):
    """Pair a speaker, or change its settings."""

    def __init__(self) -> None:
        """Nothing chosen yet."""
        self._request: PairingRequest | None = None
        self._title = NAME
        self._backend: VoiceBackend | None = None
        self._settings: dict[str, Any] = {}

    @property
    def _speakers(self) -> Speakers | None:
        """Only while the integration is active: pairing means talking to a board that is connected now."""
        entry = self._get_entry()
        return entry.runtime_data if entry.state is ConfigEntryState.LOADED else None

    @callback
    def async_remove(self) -> None:
        """If it was closed half way the board is told; after a pairing this does nothing."""
        if self._request is not None and not self._request.key and (speakers := self._speakers) is not None:
            speakers.release(self._request)

    async def async_step_user(self, user_input: dict[str, Any] | None = None) -> SubentryFlowResult:
        """The code shown on the page of the speaker."""
        if (speakers := self._speakers) is None:
            return self.async_abort(reason="not_loaded")
        errors: dict[str, str] = {}
        if user_input is not None:
            request = speakers.claim("".join(user_input[CONF_CODE].split()))
            if isinstance(request, str):
                errors["base"] = request
            else:
                self._request = request
                if request.id in speakers.paired:
                    return await self._async_pair_again(speakers, request)
                return await self.async_step_assistant()
        return self.async_show_form(
            step_id="user",
            data_schema=probatio.Schema({probatio.Required(CONF_CODE): selector.TextSelector()}),
            errors=errors,
            last_step=False,
        )

    async def _async_pair_again(self, speakers: Speakers, request: PairingRequest) -> SubentryFlowResult:
        """The board lost its key: it gets a new one, and keeps its identity and settings."""
        if (identity := await speakers.async_new_key(request)) is None:
            return self.async_abort(reason="board_gone")
        entry = self._get_entry()
        subentry = entry.subentries[speakers.paired[request.id].subentry_id]
        return self.async_update_and_abort(entry, subentry, data_updates=identity, reason="paired_again")

    async def async_step_reconfigure(self, user_input: dict[str, Any] | None = None) -> SubentryFlowResult:
        """Change a speaker. It applies at once, even while it is connected."""
        if self._speakers is None:
            return self.async_abort(reason="not_loaded")
        subentry = self._get_reconfigure_subentry()
        self._title, self._settings = subentry.title, dict(subentry.data)
        return await self.async_step_assistant()

    async def async_step_assistant(self, user_input: dict[str, Any] | None = None) -> SubentryFlowResult:
        """Its name and who answers."""
        assistants = await async_get_assistants(self.hass)
        chosen = self._settings.get(CONF_ASSISTANT, ASSIST)
        errors: dict[str, str] = {}
        if user_input is not None:
            self._title = user_input[CONF_NAME].strip() or NAME
            chosen = user_input[CONF_ASSISTANT]
            if (backend := assistants.get(chosen)) is None:
                errors[CONF_ASSISTANT] = "assistant_missing"
            else:
                self._backend = backend
                if chosen == ASSIST:
                    return await self.async_step_pipeline()
                if backend.supported_permissions:
                    return await self.async_step_permissions()
                return await self._async_finish({})
        # The one in use may be missing now: it stays in the list, so that it can be seen.
        names = {chosen: chosen} | {id_: backend.name for id_, backend in assistants.items()}
        options = [selector.SelectOptionDict(value=id_, label=name) for id_, name in names.items()]
        return self.async_show_form(
            step_id="assistant",
            data_schema=probatio.Schema(
                {
                    probatio.Required(CONF_NAME, default=self._title): selector.TextSelector(),
                    probatio.Required(CONF_ASSISTANT, default=chosen): selector.SelectSelector(
                        selector.SelectSelectorConfig(options=options, mode=selector.SelectSelectorMode.LIST)
                    ),
                }
            ),
            errors=errors,
            last_step=False,
        )

    async def async_step_pipeline(self, user_input: dict[str, Any] | None = None) -> SubentryFlowResult:
        """For Assist: which pipeline."""
        chosen = self._settings.get(CONF_PIPELINE, PREFERRED)
        errors: dict[str, str] = {}
        if user_input is not None:
            chosen = user_input[CONF_PIPELINE]
            if find_pipeline(self.hass, chosen) is not None:
                return await self._async_finish({CONF_PIPELINE: chosen})
            errors[CONF_PIPELINE] = "pipeline_missing"
        return self.async_show_form(
            step_id="pipeline",
            data_schema=probatio.Schema(
                {probatio.Required(CONF_PIPELINE, default=chosen): selector.AssistPipelineSelector()}
            ),
            errors=errors,
            last_step=True,
        )

    async def async_step_permissions(self, user_input: dict[str, Any] | None = None) -> SubentryFlowResult:
        """What this speaker may do, among what its assistant supports."""
        offered = [p for p in PERMISSIONS if p in self._backend.supported_permissions]
        if user_input is not None:
            return await self._async_finish({CONF_PERMISSIONS: [p for p in offered if user_input[p]]})
        same = self._settings.get(CONF_ASSISTANT) == self._backend.id
        on = self._settings.get(CONF_PERMISSIONS, ()) if same else offered
        return self.async_show_form(
            step_id="permissions",
            data_schema=probatio.Schema(
                {probatio.Required(p, default=p in on): selector.BooleanSelector() for p in offered}
            ),
            description_placeholders={"speaker": self._title, "assistant": self._backend.name},
            last_step=True,
        )

    async def _async_finish(self, settings: dict[str, Any]) -> SubentryFlowResult:
        settings = {CONF_ASSISTANT: self._backend.id, **settings}
        if self.source != SOURCE_USER:
            subentry = self._get_reconfigure_subentry()
            # The key can have changed while the form was open.
            identity = {k: v for k, v in subentry.data.items() if k not in (CONF_ASSISTANT, CONF_PIPELINE, CONF_PERMISSIONS)}
            return self.async_update_and_abort(self._get_entry(), subentry, title=self._title, data={**identity, **settings})
        if (speakers := self._speakers) is None:
            return self.async_abort(reason="not_loaded")
        if (identity := await speakers.async_new_key(self._request)) is None:
            return self.async_abort(reason="board_gone")
        return self.async_create_entry(title=self._title, data={**identity, **settings}, unique_id=self._request.id)

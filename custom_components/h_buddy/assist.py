"""The built-in assistant: any Assist pipeline, with its speech-to-text, conversation agent and text-to-speech.

What it can see and do is decided by Assist (Settings, Voice assistants, Expose). Assist asks for no confirmation, so
there is never a pending command here.
"""

from __future__ import annotations

from collections.abc import AsyncGenerator, AsyncIterator
import logging
import re
import textwrap
from typing import TYPE_CHECKING, Any

from homeassistant.components import stt, tts
from homeassistant.components.assist_pipeline import (
    AudioSettings,
    Pipeline,
    PipelineEvent,
    PipelineEventType,
    PipelineNotFound,
    PipelineStage,
    async_get_pipeline,
    async_pipeline_from_audio_stream,
)
from homeassistant.components.assist_pipeline.pipeline import PipelineInput, PipelineRun
from homeassistant.core import Context, HomeAssistant, callback
from homeassistant.helpers import chat_session

from .audio import SAMPLE_RATE
from .backend import Answer
from .const import ASSIST, PREFERRED
from .texts import async_error

if TYPE_CHECKING:
    from .link import LinkedSpeaker

_LOGGER = logging.getLogger(__name__)

# The header written by `to_wav`.
_WAV_HEADER = 44
# The first part is short, so that the voice starts soon.
FIRST_PART = 200
NEXT_PARTS = 600
# What can be wrong with a pipeline: these are also the names of the repair issues.
PIPELINE_PROBLEMS = ("pipeline_missing", "no_stt", "no_tts")
# The error of the pipeline -> the code for the board and the sentence.
_ERRORS = {
    "intent-busy": ("conversation_busy", "conversation_busy"),
    "intent-not-supported": ("configuration_missing", "agent_missing"),
    "intent-agent-not-found": ("configuration_missing", "agent_missing"),
}


@callback
def find_pipeline(hass: HomeAssistant, pipeline_id: str) -> Pipeline | None:
    """The chosen pipeline, or None if it was deleted."""
    try:
        return async_get_pipeline(hass, None if pipeline_id == PREFERRED else pipeline_id)
    except PipelineNotFound:
        return None


@callback
def pipeline_problems(hass: HomeAssistant, pipeline_id: str) -> set[str]:
    """What is missing for a speaker, among PIPELINE_PROBLEMS."""
    if (pipeline := find_pipeline(hass, pipeline_id)) is None:
        return {"pipeline_missing"}
    problems = set()
    if not pipeline.stt_engine or stt.async_get_speech_to_text_engine(hass, pipeline.stt_engine) is None:
        problems.add("no_stt")
    if not pipeline.tts_engine or tts.async_resolve_engine(hass, pipeline.tts_engine) is None:
        problems.add("no_tts")
    return problems


def split_text(text: str) -> list[str]:
    """Sentences together, in a short part followed by longer ones."""
    parts = [""]
    for sentence in re.split(r"(?<=[.!?…。！？])\s+", text):
        for piece in textwrap.wrap(sentence, FIRST_PART):
            limit = FIRST_PART if len(parts) == 1 else NEXT_PARTS
            if len(parts[-1]) + len(piece) < limit or not parts[-1]:
                parts[-1] = f"{parts[-1]} {piece}".strip()
            else:
                parts.append(piece)
    return [part for part in parts if part]


class AssistSession:
    """A conversation with a pipeline. Home Assistant keeps it in memory and forgets it after five minutes."""

    def __init__(self, hass: HomeAssistant, speaker: LinkedSpeaker) -> None:
        self._hass = hass
        self._speaker = speaker
        self._conversation_id: str | None = None

    async def _async_pipeline(self, problem: str = "", code: str = "") -> Pipeline:
        """Read again every time: it can be changed in Home Assistant. With `problem`, that one stops us too."""
        if (pipeline := find_pipeline(self._hass, self._speaker.pipeline)) is None:
            raise await async_error(self._hass, "configuration_missing", "pipeline_missing")
        if problem in pipeline_problems(self._hass, self._speaker.pipeline):
            raise await async_error(self._hass, code, problem)
        return pipeline

    async def async_transcribe(self, wav: bytes) -> str:
        """With the speech-to-text of the pipeline. The end of the sentence has already been found."""
        pipeline = await self._async_pipeline("no_stt", "listening_unavailable")
        events = _Events()

        async def _audio() -> AsyncGenerator[bytes]:
            yield wav[_WAV_HEADER:]

        await async_pipeline_from_audio_stream(
            self._hass,
            context=self._context(),
            event_callback=events.add,
            stt_metadata=stt.SpeechMetadata(
                language="",  # the pipeline sets it
                format=stt.AudioFormats.WAV,
                codec=stt.AudioCodecs.PCM,
                bit_rate=stt.AudioBitRates.BITRATE_16,
                sample_rate=stt.AudioSampleRates.SAMPLERATE_16000,
                channel=stt.AudioChannels.CHANNEL_MONO,
            ),
            stt_stream=_audio(),
            pipeline_id=pipeline.id,
            conversation_id=self._conversation_id,
            device_id=self._speaker.device_id,
            audio_settings=AudioSettings(is_vad_enabled=False),
            start_stage=PipelineStage.STT,
            end_stage=PipelineStage.STT,
        )
        if events.error == "stt-no-text-recognized":
            return ""
        if (heard := events.get(PipelineEventType.STT_END)) is None:
            _LOGGER.warning("The speech-to-text of Assist failed: %s", events.error)
            raise await async_error(self._hass, "listening_unavailable", "transcription_failed")
        return heard["stt_output"]["text"]

    async def async_ask(self, text: str) -> Answer:
        """With the conversation agent, in the same conversation as before and for the area of the speaker."""
        pipeline = await self._async_pipeline()
        events = _Events()
        with chat_session.async_get_chat_session(self._hass, self._conversation_id, context=None) as session:
            # A new one if Home Assistant has forgotten the old one.
            self._conversation_id = session.conversation_id
            await PipelineInput(
                session=session,
                intent_input=text,
                device_id=self._speaker.device_id,
                run=PipelineRun(
                    self._hass,
                    context=self._context(),
                    pipeline=pipeline,
                    start_stage=PipelineStage.INTENT,
                    end_stage=PipelineStage.INTENT,
                    event_callback=events.add,
                ),
            ).execute(validate=True)
        if (answer := events.get(PipelineEventType.INTENT_END)) is None:
            _LOGGER.warning("The conversation agent of Assist failed: %s", events.error)
            code, key = _ERRORS.get(events.error or "", ("model_error", "agent_failed"))
            raise await async_error(self._hass, code, key)
        result = answer["intent_output"]
        speech = result["response"].get("speech", {}).get("plain", {}).get("speech") or ""
        return Answer(text=speech, listen_again=result["continue_conversation"], confirmation=None)

    async def speech(self, answer: Answer) -> AsyncIterator[bytes]:
        """With the text-to-speech of the pipeline, one part at a time."""
        if not (parts := split_text(answer.text)):
            return
        pipeline = await self._async_pipeline("no_tts", "voice_unavailable")
        # The format of the board, for the engines that can produce it.
        options: dict[str, Any] = {
            tts.ATTR_PREFERRED_FORMAT: "wav",
            tts.ATTR_PREFERRED_SAMPLE_RATE: SAMPLE_RATE,
            tts.ATTR_PREFERRED_SAMPLE_CHANNELS: 1,
            tts.ATTR_PREFERRED_SAMPLE_BYTES: 2,
        }
        if pipeline.tts_voice is not None:
            options[tts.ATTR_VOICE] = pipeline.tts_voice
        for part in parts:
            try:
                stream = tts.async_create_stream(
                    self._hass, engine=pipeline.tts_engine, language=pipeline.tts_language, options=options
                )
                stream.async_set_message(part)
                audio = b"".join([chunk async for chunk in stream.async_stream_result()])
            except Exception as err:  # an engine can raise anything, and Home Assistant has logged it
                raise await async_error(self._hass, "voice_unavailable") from err
            yield audio

    def _context(self) -> Context:
        """The commands run as the technical user of the speaker."""
        return Context(user_id=self._speaker.user.id)

    @callback
    def block(self) -> None:
        """Nothing to do: the turn is cancelled right after, and with it the pipeline."""

    @callback
    def forget_pending(self) -> None:
        """Nothing to do: Assist has no commands that wait for a confirmation."""

    async def async_close(self) -> None:
        """The next conversation has a new id: Home Assistant deletes this one by itself."""
        self._conversation_id = None


class _Events:
    """What a pipeline run says."""

    def __init__(self) -> None:
        self._events: list[PipelineEvent] = []

    @callback
    def add(self, event: PipelineEvent) -> None:
        """One event of the run."""
        self._events.append(event)

    def get(self, kind: PipelineEventType) -> dict[str, Any] | None:
        """The data of an event, or None if it never came."""
        return next((e.data for e in self._events if e.type is kind), None)

    @property
    def error(self) -> str | None:
        """The code of the error, if there was one."""
        return (self.get(PipelineEventType.ERROR) or {}).get("code")


class AssistBackend:
    """Assist, with the pipeline chosen for each speaker."""

    id = ASSIST
    name = "Assist (Home Assistant)"
    supported_permissions: frozenset[str] = frozenset()

    def __init__(self, hass: HomeAssistant) -> None:
        self._hass = hass

    async def async_open(self, speaker: LinkedSpeaker) -> AssistSession:
        """Start a conversation."""
        return AssistSession(self._hass, speaker)

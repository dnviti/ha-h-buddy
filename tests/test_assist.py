"""The built-in assistant: speech-to-text, conversation agent and text-to-speech of an Assist pipeline."""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterable
from datetime import timedelta

from helpers import SECOND, audio_file, change, defaults, fill, open_settings, pair, tone, type_code, until, waiting
import pytest
from pytest_homeassistant_custom_component.common import (
    MockConfigEntry,
    MockModule,
    MockPlatform,
    async_fire_time_changed,
    mock_config_flow,
    mock_integration,
    mock_platform,
)

from custom_components.h_buddy.assist import FIRST_PART, NEXT_PARTS, split_text
from homeassistant.components import conversation, stt, tts
from homeassistant.components.assist_pipeline import async_get_pipeline, async_update_pipeline
from homeassistant.components.homeassistant.exposed_entities import async_expose_entity
from homeassistant.config_entries import ConfigFlow
from homeassistant.const import EVENT_COMPONENT_LOADED, Platform
from homeassistant.helpers import area_registry as ar, device_registry as dr, entity_registry as er, intent
from homeassistant.setup import async_setup_component
from homeassistant.util import dt as dt_util


class FakeStt(stt.SpeechToTextEntity):
    """Always hears the same sentence."""

    _attr_name = "Fake STT"
    supported_languages = ["en"]
    supported_formats = [stt.AudioFormats.WAV]
    supported_codecs = [stt.AudioCodecs.PCM]
    supported_bit_rates = [stt.AudioBitRates.BITRATE_16]
    supported_sample_rates = [stt.AudioSampleRates.SAMPLERATE_16000]
    supported_channels = [stt.AudioChannels.CHANNEL_MONO]
    text: str | None = "what time is it"
    result = stt.SpeechResultState.SUCCESS
    received = b""

    async def async_process_audio_stream(
        self, metadata: stt.SpeechMetadata, stream: AsyncIterable[bytes]
    ) -> stt.SpeechResult:
        self.received = b"".join([chunk async for chunk in stream])
        return stt.SpeechResult(self.text, self.result)


class FakeTts(tts.TextToSpeechEntity):
    """Half a second of sound for each request."""

    _attr_name = "Fake TTS"
    supported_languages = ["en"]
    default_language = "en"
    supported_options = ["voice"]

    def __init__(self) -> None:
        self.said: list[str] = []
        self.fails = False

    def get_tts_audio(self, message, language, options):
        self.said.append(message)
        return (None, None) if self.fails else ("mp3", audio_file(0.5))


class FakeAgent(conversation.ConversationEntity):
    """Remembers who asked, and asks back if the test wants."""

    _attr_name = "Fake agent"
    supported_languages = "*"

    def __init__(self) -> None:
        self.inputs: list[conversation.ConversationInput] = []
        self.asks_back = False
        self.hold: asyncio.Event | None = None
        self.cancelled = False

    async def _async_handle_message(self, user_input, chat_log):
        self.inputs.append(user_input)
        try:
            if self.hold is not None:
                await self.hold.wait()
        except asyncio.CancelledError:
            self.cancelled = True
            raise
        response = intent.IntentResponse(language=user_input.language)
        response.async_set_speech("Which room?" if self.asks_back else "Twelve o'clock.")
        return conversation.ConversationResult(response, user_input.conversation_id, self.asks_back)


@pytest.fixture
async def engines(hass, new_board):
    """The three engines, and the preferred pipeline that uses them."""
    entities = {"stt": FakeStt(), "tts": FakeTts(), "conversation": FakeAgent()}

    async def setup_entry(hass, config_entry):
        await hass.config_entries.async_forward_entry_setups(config_entry, [Platform(d) for d in entities])

    mock_integration(hass, MockModule("engines", async_setup_entry=setup_entry))
    mock_platform(hass, "engines.config_flow")
    for domain, entity in entities.items():

        async def setup_platform(_hass, _entry, async_add_entities, entity=entity):
            async_add_entities([entity])

        mock_platform(hass, f"engines.{domain}", MockPlatform(async_setup_entry=setup_platform))
    config_entry = MockConfigEntry(domain="engines")
    config_entry.add_to_hass(hass)

    class Flow(ConfigFlow):
        """Never used."""

    with mock_config_flow("engines", Flow):
        assert await hass.config_entries.async_setup(config_entry.entry_id)
    await hass.async_block_till_done()
    await async_update_pipeline(
        hass,
        async_get_pipeline(hass),
        conversation_engine=entities["conversation"].entity_id,
        conversation_language="en",
        stt_engine=entities["stt"].entity_id,
        stt_language="en",
        tts_engine=entities["tts"].entity_id,
        tts_language="en",
    )
    return entities


@pytest.fixture
async def board(hass, entry, new_board):
    """Paired with Assist and connected."""
    simulated = await new_board()
    await simulated.pair("123456")
    await waiting(entry)
    assert (await pair(hass, entry, "123456", assistant="assist"))["type"] == "create_entry"
    simulated.key = (await simulated.receive(5))["key"]
    assert (await simulated.enter())["type"] == "ready"
    return simulated


def device(hass, entry):
    (found,) = dr.async_entries_for_config_entry(dr.async_get(hass), entry.entry_id)
    return found


async def test_the_whole_pipeline_by_voice(hass, entry, engines, board, speaker_user, ear):
    said = tone(1.5)
    reply = await board.talk(said + bytes(2 * SECOND))
    assert reply.kinds == ["enough", "understood", "thinking", "speak", "finished"]
    assert reply.one("understood")["text"] == "what time is it"
    assert reply.one("speak")["text"] == "Twelve o'clock." and reply.one("finished")["listen_again"] is False
    assert 0.45 * SECOND <= len(reply.pcm) <= 0.7 * SECOND and any(reply.pcm)
    # The engine gets the plain audio, without the WAV header.
    assert engines["stt"].received.startswith(said) and engines["tts"].said == ["Twelve o'clock."]
    (asked,) = engines["conversation"].inputs
    # It acts as the technical user, for the device of the speaker.
    assert asked.context.user_id == speaker_user.id and asked.device_id == device(hass, entry).id


async def test_the_conversation_goes_on(hass, engines, board, ear, monkeypatch):
    engines["conversation"].asks_back = True
    reply = await board.ask("turn on the light")
    assert reply.one("finished")["listen_again"] is True
    await board.talk(tone(1.2) + bytes(2 * SECOND), "follow_up")
    await board.ask("and then?")
    first, second, third = (i.conversation_id for i in engines["conversation"].inputs)
    assert first and first == second == third
    # A new link is a new conversation.
    await board.close()
    await board.connect()
    await board.enter()
    await board.ask("hello")
    assert engines["conversation"].inputs[-1].conversation_id != first


async def test_the_built_in_agent_knows_the_room(hass, entry, engines, board, issue_registry):
    """ "Turn on the lights" means those in the area of the speaker."""
    await async_update_pipeline(hass, async_get_pipeline(hass), conversation_engine="conversation.home_assistant")
    areas, entities = ar.async_get(hass), er.async_get(hass)
    calls = []
    hass.services.async_register("light", "turn_on", lambda call: calls.append((call.data, call.context.user_id)))
    for name in ("Kitchen", "Bedroom"):
        light = entities.async_get_or_create("light", "demo", name, suggested_object_id=name.lower(), original_name=name)
        entities.async_update_entity(light.entity_id, area_id=areas.async_get_or_create(name).id)
        hass.states.async_set(light.entity_id, "off", {"friendly_name": name})
        async_expose_entity(hass, "conversation", light.entity_id, True)
    dr.async_get(hass).async_update_device(device(hass, entry).id, area_id=areas.async_get_area_by_name("Kitchen").id)
    reply = await board.ask("turn on the lights")
    assert reply.kinds[-1] == "finished", reply.messages
    assert calls and {e for data, _ in calls for e in data["entity_id"]} == {"light.kitchen"}
    assert {user for _, user in calls} == {entry.runtime_data.paired[board.id].user_id}


async def test_cancelling_stops_the_agent(engines, board):
    agent = engines["conversation"]
    agent.hold = asyncio.Event()
    await board.write("a long story")
    await until(lambda: agent.inputs)
    await board.send("cancel", turn=1)
    await until(lambda: agent.cancelled)
    agent.hold = None
    assert (await board.ask("hello")).kinds[-1] == "finished"


async def test_a_long_answer_is_read_in_parts(engines, board, monkeypatch):
    story = " ".join(f"This is sentence number {n} of the story." for n in range(100))
    monkeypatch.setattr(intent.IntentResponse, "async_set_speech", _always(story))
    await board.ask("tell me a story")
    said = engines["tts"].said
    # Three parts are played, and nothing more is generated.
    assert len(said) == 3 and len(said[0]) <= FIRST_PART and all(len(s) <= NEXT_PARTS for s in said)


def _always(text):
    def set_speech(self, *_args, **_kwargs):
        self.speech = {"plain": {"speech": text, "extra_data": None}}

    return set_speech


def test_split_text():
    assert split_text("  ") == [] and split_text("Yes.") == ["Yes."]
    text = "One two three. " * 200
    parts = split_text(text)
    assert " ".join(parts) == text.strip() and all(p.endswith(".") for p in parts)
    assert len(parts[0]) <= FIRST_PART < len(parts[1]) <= NEXT_PARTS
    endless = "語" * 1500
    assert "".join(split_text(endless)).replace(" ", "") == endless


async def test_missing_engines(hass, entry, engines, board, ear, issue_registry):
    """A clear error on the board and a repair issue, which goes away when it is fixed."""

    def issue(kind):
        return issue_registry.async_get_issue("h_buddy", f"{kind}_{entry.runtime_data.paired[board.id].subentry_id}")

    pipeline = async_get_pipeline(hass)
    assert (await board.ask("hello")).error is None and not issue("no_stt") and not issue("no_tts")
    await async_update_pipeline(hass, pipeline, stt_engine=None, tts_engine="tts.gone")
    reply = await board.talk(tone(1.5) + bytes(2 * SECOND))
    assert reply.error == "listening_unavailable" and "speech-to-text" in reply.one("error")["message"]
    # A written question is answered, but it cannot be spoken.
    reply = await board.ask("hello")
    assert reply.kinds == ["understood", "thinking", "speak", "error"] and reply.error == "voice_unavailable"
    assert reply.one("speak")["text"] == "Twelve o'clock." and "text-to-speech" in reply.one("error")["message"]
    assert issue("no_stt").translation_placeholders["speaker"] == "H-Buddy" and issue("no_tts")
    await async_update_pipeline(hass, pipeline, stt_engine=engines["stt"].entity_id, tts_engine=engines["tts"].entity_id)
    assert (await board.ask("hello")).error is None and not issue("no_stt") and not issue("no_tts")


async def test_engines_that_fail(engines, board, ear, caplog):
    engines["stt"].text = " "
    assert (await board.talk(tone(1.5) + bytes(2 * SECOND))).error == "silence"
    engines["stt"].result = stt.SpeechResultState.ERROR
    reply = await board.talk(tone(1.5) + bytes(2 * SECOND))
    assert reply.error == "listening_unavailable" and "did not work" in reply.one("error")["message"]
    engines["tts"].fails = True
    assert (await board.ask("hello")).error == "voice_unavailable"


async def test_the_agent_is_gone(hass, engines, board):
    await async_update_pipeline(hass, async_get_pipeline(hass), conversation_engine="conversation.gone")
    reply = await board.ask("hello")
    assert reply.error == "configuration_missing" and "conversation agent" in reply.one("error")["message"]


async def test_a_pipeline_of_its_own(hass, entry, engines, board, issue_registry):
    store = hass.data["assist_pipeline"].pipeline_store
    settings = async_get_pipeline(hass).to_json() | {"name": "Night", "tts_engine": engines["tts"].entity_id}
    settings.pop("id")
    night = await store.async_create_item(settings)
    flow = await fill(hass, await open_settings(hass, entry, board.id), {"name": "H-Buddy", "assistant": "assist"})
    assert flow["step_id"] == "pipeline" and defaults(flow) == {"pipeline": "preferred"}
    flow = await fill(hass, flow, {"pipeline": "never existed"})
    assert flow["errors"] == {"pipeline": "pipeline_missing"}
    assert (await fill(hass, flow, {"pipeline": night.id}))["reason"] == "reconfigure_successful"
    assert (await board.ask("hello")).error is None
    # Deleted: the speaker does not go back to the preferred one by itself.
    await store.async_delete_item(night.id)
    reply = await board.ask("hello")
    assert reply.error == "configuration_missing" and "no longer exists" in reply.one("error")["message"]
    issue = "h_buddy", f"pipeline_missing_{entry.runtime_data.paired[board.id].subentry_id}"
    assert issue_registry.async_get_issue(*issue)
    # The issue leaves with the speaker.
    hass.config_entries.async_remove_subentry(entry, entry.runtime_data.paired[board.id].subentry_id)
    await hass.async_block_till_done()
    assert not issue_registry.async_get_issue(*issue)


async def test_the_problem_is_known_right_after_the_pairing(hass, new_board, entry, issue_registry):
    """A new Home Assistant has a pipeline without speech-to-text and text-to-speech."""
    board = await new_board()
    await board.pair("123456")
    await waiting(entry)
    flow = await type_code(hass, entry, "123456")
    await fill(hass, flow, {"name": "Kitchen", "assistant": "assist"}, {"pipeline": "preferred"})

    def issues():
        return {i.translation_key for (domain, _), i in issue_registry.issues.items() if domain == "h_buddy"}

    assert issues() == {"no_stt", "no_tts"}
    # Choosing another assistant closes them.
    await change(hass, entry, board.id)
    assert issues() == set()


@pytest.mark.parametrize("how", ["time", "component"])
async def test_repairs_close_by_themselves(hass, entry, engines, board, issue_registry, how):
    """Without waiting for somebody to ask a question."""
    issue = "h_buddy", f"no_tts_{entry.runtime_data.paired[board.id].subentry_id}"
    pipeline = async_get_pipeline(hass)
    await async_update_pipeline(hass, pipeline, tts_engine=None)
    await board.ask("hello")
    assert issue_registry.async_get_issue(*issue)
    await async_update_pipeline(hass, pipeline, tts_engine=engines["tts"].entity_id)
    if how == "time":
        async_fire_time_changed(hass, dt_util.utcnow() + timedelta(seconds=61))
    else:
        hass.bus.async_fire(EVENT_COMPONENT_LOADED, {"component": "something"})
    await until(lambda: not issue_registry.async_get_issue(*issue))


async def test_a_voice_of_the_pipeline(hass, engines, board, monkeypatch):
    """The chosen voice is used."""
    used = []

    def get_tts_audio(self, message, language, options):
        used.append(options["voice"])
        return "mp3", audio_file(0.5)

    monkeypatch.setattr(FakeTts, "get_tts_audio", get_tts_audio)
    await async_update_pipeline(hass, async_get_pipeline(hass), tts_voice="alice")
    assert (await board.ask("hello")).error is None and used == ["alice"]


async def test_dependencies_are_set_up(hass, new_board):
    assert await async_setup_component(hass, "assist_pipeline", {})

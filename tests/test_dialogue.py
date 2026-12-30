"""A turn of the dialogue: listening, transcription, answer spoken with the credit, cancellation at every point."""

from __future__ import annotations

import asyncio
import io
import json
import shutil
import subprocess
import wave

from aiohttp import ClientError
from helpers import SECOND, audio_file, start, tone, until
import pytest

from custom_components.h_buddy import assistants, audio, link, turn
from custom_components.h_buddy.backend import PERMISSIONS, Answer, BackendError
from custom_components.h_buddy.messages import MAX_SHOWN_BYTES, shown


async def test_written_turn(board, backend, speaker_user, entry, caplog):
    backend.voice = [audio_file(1.5)]
    reply = await board.ask("How warm is the kitchen?")
    assert reply.kinds == ["understood", "thinking", "speak", "finished"]
    assert reply.messages[0] == {"type": "understood", "turn": 1, "text": "How warm is the kitchen?"}
    assert reply.one("speak") == {"type": "speak", "turn": 1, "text": "It is twenty-one degrees.", "rate": 16_000}
    assert reply.one("finished")["listen_again"] is False
    # PCM, 16 bit, mono, 16 kHz: a second and a half, plus the tail of the MP3.
    assert 1.45 * SECOND <= len(reply.pcm) <= 1.65 * SECOND and any(reply.pcm)
    ((session, text, permissions),) = backend.questions
    assert text == "How warm is the kitchen?" and permissions == set(PERMISSIONS)
    speaker = session.speaker
    assert (speaker.id, speaker.name, speaker.user, speaker.language) == (board.id, "H-Buddy", speaker_user, "en")
    assert "degrees" not in caplog.text and "kitchen" not in caplog.text
    # The same conversation for the next question; when the link closes it is closed too.
    await board.ask("And the bathroom?")
    assert len(backend.sessions) == 1 and not session.closed
    await board.close()
    await until(lambda: session.closed == 1)
    assert speaker.closed and speaker.permissions() == frozenset()


async def test_spoken_turn(board, backend, ear):
    said = bytes(SECOND // 5) + tone(1.5)
    reply = await board.talk(said + bytes(2 * SECOND))
    assert reply.kinds == ["enough", "understood", "thinking", "speak", "finished"]
    assert reply.one("understood")["text"] == "Turn on the light."
    (recording,) = backend.recordings
    with wave.open(io.BytesIO(recording)) as w:
        assert (w.getnchannels(), w.getsampwidth(), w.getframerate()) == (1, 2, 16_000)
        heard = w.readframes(w.getnframes())
    # The whole sentence and about 0.7 seconds of silence, not everything that arrived.
    assert heard.startswith(said) and 0.6 * SECOND < len(heard) - len(said) < 1.2 * SECOND


@pytest.mark.skipif(shutil.which("espeak-ng") is None, reason="needs espeak-ng")
async def test_end_of_a_sentence_with_the_real_microvad(hass, entry, tmp_path):
    """The sentence closes shortly after the last word; silence and a hum are not voice."""
    file = tmp_path / "f.wav"
    subprocess.run(["espeak-ng", "-v", "en", "-w", str(file), "Turn on the light in the kitchen"], check=True)
    command = ["ffmpeg", "-loglevel", "error", "-i", str(file), "-ac", "1", "-ar", "16000", "-f", "s16le", "-"]
    voice = subprocess.run(command, check=True, capture_output=True).stdout
    listener = audio.Listener()
    listener.add(bytes(SECOND // 2) + voice + bytes(3 * SECOND))
    assert listener.finished.is_set() and listener.heard_speech
    assert len(voice) < len(listener.pcm) < len(voice) + 2 * SECOND
    for nothing in (bytes(10 * SECOND), tone(10, 50)):
        listener = audio.Listener()
        listener.add(nothing)
        assert listener.finished.is_set() and not listener.heard_speech


async def test_silence_is_not_transcribed(board, backend, ear):
    reply = await board.talk(bytes(8 * SECOND))
    assert reply.kinds == ["enough", "error"] and reply.error == "silence"
    assert backend.recordings == [] and backend.sessions == []
    backend.heard = "  "
    assert (await board.talk(tone(1.5) + bytes(2 * SECOND))).error == "silence"
    assert not backend.questions


async def test_audio_too_long(board, backend, ear):
    """At 15 seconds listening ends anyway; if the audio does not stop, the link is closed."""
    reply = await board.talk(tone(17))
    assert reply.kinds[:2] == ["enough", "understood"]
    (recording,) = backend.recordings
    assert len(recording) - 44 <= 15 * SECOND
    await board.audio(tone(6))
    end = await board.listen()
    assert end.error == "invalid_message" and await board.receive(3) is None
    assert board.close_code == 4002 and len(backend.recordings) == 1


async def test_no_audio(board, monkeypatch):
    monkeypatch.setattr(turn, "MAX_SECONDS", 0)
    monkeypatch.setattr(turn, "LISTENING_MARGIN", 0.1)
    await board.begin()
    assert (await board.listen()).error == "silence"


async def test_button_released(board, ear):
    await board.begin()
    await board.audio(tone(0.3))
    await board.send("end_audio", turn=1)
    assert (await board.listen()).kinds == ["understood", "thinking", "speak", "finished"]


async def test_never_more_audio_than_the_credit(board, backend):
    backend.voice = [audio_file(1)]
    await board.write("hello")
    reply = await board.listen(until="speak", play=False)
    assert reply.kinds[-1] == "speak"
    with pytest.raises(TimeoutError):
        await board.receive(0.2)
    # `receive` also checks that the declared space is never exceeded.
    await board.credit(3000)
    assert sum([len(await board.receive(3)) for _ in range(3)]) == 3000
    with pytest.raises(TimeoutError):
        await board.receive(0.2)
    await board.send("credit", turn=99, bytes=50_000)  # another turn: it does not count
    with pytest.raises(TimeoutError):
        await board.receive(0.2)
    await board.credit(100_000)
    assert (await board.listen(play=False)).kinds == ["finished"]


async def test_a_board_that_does_not_play(board, monkeypatch):
    monkeypatch.setattr(turn, "CREDIT_TIMEOUT", 0.1)
    await board.write("hello")
    assert (await board.listen(play=False)).error == "board_stalled"


async def test_the_next_part_is_asked_for_while_the_first_plays(board, backend):
    backend.voice = [audio_file(1)] * 3
    await board.write("hello")
    await board.listen(until="speak", play=False)
    await board.credit(1280)
    await board.listen(until="audio", play=False)

    def asked():
        return [r for r in backend.reached if r.startswith("speech")]

    await until(lambda: asked() == ["speech:0", "speech:1"])
    await asyncio.sleep(0.1)
    assert asked() == ["speech:0", "speech:1"]  # never more than one ahead: if somebody stops it, little is wasted
    await board.credit(1_000_000)
    reply = await board.listen(play=False)
    assert reply.kinds == ["finished"] and asked() == ["speech:0", "speech:1", "speech:2"]


async def test_a_very_long_answer(board, backend):
    backend.voice = [audio_file(0.2)] * 5
    assert (await board.ask("hello")).kinds[-1] == "finished"
    assert sum(r.startswith("speech") for r in backend.reached) == turn.MAX_PARTS


@pytest.mark.parametrize(("kind", "rate"), [("mp3", 24_000), ("wav", 48_000), ("flac", 22_050), ("ogg", 48_000)])
async def test_any_audio_format(board, backend, kind, rate):
    backend.voice = [audio_file(1, kind, rate)]
    reply = await board.ask("hello")
    assert reply.kinds[-1] == "finished" and 0.95 * SECOND <= len(reply.pcm) <= 1.2 * SECOND


async def test_a_voice_that_does_not_work(board, backend):
    backend.voice = []
    reply = await board.ask("hello")
    # The page of the board shows the answer all the same.
    assert reply.kinds == ["understood", "thinking", "speak", "error"]
    assert reply.one("speak")["text"] == "It is twenty-one degrees." and reply.error == "voice_unavailable"
    backend.voice = [b"this is not an mp3"]
    assert (await board.ask("hello")).error == "voice_unavailable"


async def test_an_answer_without_words(board, backend):
    """An automation can answer with nothing: it is not an error."""
    backend.answer, backend.voice = Answer(text="", listen_again=False, confirmation=None), []
    reply = await board.ask("hello")
    assert reply.kinds == ["understood", "thinking", "speak", "finished"] and not reply.pcm


async def test_errors_of_the_assistant(board, backend):
    backend.errors = [BackendError("model_error", "Try again in a moment.")]
    reply = await board.ask("hello")
    assert reply.one("error") == {
        "type": "error", "turn": 1, "code": "model_error", "message": "Try again in a moment."}  # fmt: skip
    # A code the board does not know, and a bug.
    backend.errors = [BackendError("something_new_of_the_provider", "Sorry.")]
    assert (await board.ask("hello")).error == "service"
    backend.errors = [RuntimeError("secret detail")]
    reply = await board.ask("hello")
    assert reply.error == "internal_error" and "secret" not in str(reply.messages)


@pytest.mark.parametrize("error", [ConnectionResetError(), ClientError(), TimeoutError()])
async def test_the_assistant_cannot_be_reached(board, backend, error):
    """It is not the board that has lost the network: it must not be left waiting."""
    backend.errors = [error]
    reply = await board.ask("hello")
    assert reply.error in ("service_unreachable", "timeout")


@pytest.mark.parametrize("code", ["not_found", "conversation_busy"])
async def test_a_lost_conversation_starts_again_once(board, backend, code):
    await board.ask("one")
    backend.errors = [BackendError(code, "Gone.")]
    assert (await board.ask("two")).kinds[-1] == "finished"
    old, new = backend.sessions
    assert backend.questions[-1][0] is new
    await until(lambda: (old.closed, new.closed) == (1, 0))
    backend.errors = [BackendError(code, "Gone.")] * 2
    assert (await board.ask("three")).error == code


async def test_an_assistant_that_never_answers(board, backend, monkeypatch):
    monkeypatch.setattr(turn, "ANSWER_TIMEOUT", 0.1)
    backend.hold = {"ask"}
    reply = await board.ask("hello")
    assert reply.error == "timeout" and "before you repeat it" in reply.one("error")["message"]
    assert backend.abandoned == ["ask"] and backend.sessions[0].blocked


async def test_the_chosen_assistant_disappears(hass, board, backend, entry, issue_registry, ear):
    """The speaker says so at once, without listening. It never uses another assistant."""
    issue = ("h_buddy", f"assistant_missing_{entry.runtime_data.paired[board.id].subentry_id}")
    assert issue_registry.async_get_issue(*issue) is None
    backend.available = False
    await board.begin()
    reply = await board.listen()
    assert reply.kinds == ["error"] and reply.error == "configuration_missing"
    assert "not available" in reply.one("error")["message"]
    assert issue_registry.async_get_issue(*issue).translation_placeholders == {"speaker": "H-Buddy", "assistant": "fake"}
    # When it is back everything works again.
    backend.available = True
    assert (await board.ask("hello")).kinds[-1] == "finished"
    assert issue_registry.async_get_issue(*issue) is None


async def test_a_broken_provider_does_not_break_the_others(board, backend, monkeypatch):
    async def broken(_hass):
        raise RuntimeError

    monkeypatch.setattr(backend, "async_get_voice_backend", broken)
    assert (await board.ask("hello")).error == "configuration_missing"


async def test_the_language_of_the_messages(hass, board, backend, ear):
    backend.heard = ""
    for language, said in (("it", "Non ho sentito nulla."), ("fi", "I did not hear anything.")):
        hass.config.language = language
        reply = await board.talk(tone(1.5) + bytes(2 * SECOND))
        assert reply.one("error")["message"] == said


@pytest.mark.parametrize("letter", ["a", "è", "語", "😀", '"'])
async def test_texts_fit_in_the_buffer_of_the_board(board, backend, letter):
    backend.answer = Answer(text=letter * 3000, listen_again=False, confirmation=None)
    # The simulated board checks the size of the whole message.
    text = (await board.ask("hello")).one("speak")["text"]
    assert text.endswith("…") and 200 < len(text) <= 600
    assert len(json.dumps(text, ensure_ascii=False).encode()) <= MAX_SHOWN_BYTES + 3
    assert shown("  a\n b ") == "a b"


# --- Cancellation ---------------------------------------------------------


async def test_cancel_while_listening(board, backend, ear):
    await board.begin()
    await board.audio(tone(0.5))
    await board.send("cancel", turn=1)
    await board.audio(tone(0.5) + bytes(2 * SECOND))
    assert (await board.ask("hello")).messages[0]["turn"] == 2
    assert backend.recordings == []


async def test_cancel_while_transcribing(board, backend, ear):
    backend.hold = {"transcribe"}
    await board.begin()
    await board.audio(tone(1.5) + bytes(SECOND))
    await board.listen(until="enough")
    await until(lambda: backend.recordings)
    await board.send("cancel", turn=1)
    await until(lambda: backend.abandoned == ["transcribe"])
    assert not backend.questions


async def test_cancel_while_thinking(board, backend):
    backend.hold = {"ask"}
    await board.write("hello")
    await board.listen(until="thinking")
    await until(lambda: backend.reached == ["ask"])
    await board.send("cancel", turn=1)
    await until(lambda: backend.abandoned == ["ask"])
    assert backend.sessions[0].blocked
    # The next question gets only its own answer.
    backend.hold = set()
    reply = await board.ask("and now?")
    assert reply.kinds == ["understood", "thinking", "speak", "finished"] and {m["turn"] for m in reply.messages} == {2}


async def test_cancel_while_speaking(board, backend):
    backend.voice = [audio_file(1)] * 3
    backend.hold = {"speech:1"}
    await board.write("hello")
    await board.listen(until="speak", play=False)
    await board.credit(2560)
    await board.listen(until="audio", play=False)
    await board.send("cancel", turn=1)
    # The voice already asked for is interrupted, and the next part is not asked for.
    await until(lambda: backend.abandoned == ["speech:1"])
    await board.send("credit", turn=1, bytes=100_000)
    backend.hold = set()
    await board.write("something else")
    reply = await board.listen(until="understood", play=False)
    assert reply.messages[-1]["turn"] == 2 and len(reply.pcm) <= 1280
    assert "speech:2" not in backend.reached


async def test_a_new_question_cancels_the_one_before(board, backend):
    backend.hold = {"ask"}
    await board.write("first")
    await board.listen(until="thinking")
    await until(lambda: backend.reached == ["ask"])
    await board.write("second")
    await until(lambda: backend.abandoned == ["ask"])
    backend.hold = set()
    reply = await board.listen()
    assert {m["turn"] for m in reply.messages} == {2} and reply.kinds[-1] == "finished"


async def test_a_turn_cancelled_before_it_starts(board, backend):
    """A quick double press while the first question is still stopping: the third must wait for the first all the same."""
    backend.hold, backend.slow_stop = {"ask"}, 0.3
    await board.write("one")
    await until(lambda: backend.reached == ["ask"])
    # In one burst: the second is cancelled before it could do anything.
    writer = board.ws._writer.transport
    pieces, real = [], writer.write
    writer.write = pieces.append
    await board.begin()
    await board.send("cancel", turn=2)
    writer.write = real
    writer.write(b"".join(bytes(p) for p in pieces))
    await until(lambda: backend.abandoned == ["ask"])
    backend.hold = set()
    reply = await board.ask("three")
    assert reply.kinds[-1] == "finished" and [q[1] for q in backend.questions] == ["one", "three"]


async def test_the_board_is_told_that_the_answer_is_coming(board, backend, monkeypatch):
    """Otherwise it gives up after 90 seconds. Nothing more once the voice starts."""
    monkeypatch.setattr(turn, "THINKING_INTERVAL", 0.05)
    backend.hold = {"ask"}
    await board.write("a slow command")
    for _ in range(4):
        assert (await board.listen(until="thinking")).kinds[-1] == "thinking"
    backend.hold = {"speech:0"}
    await until(lambda: "speech:0" in backend.reached)
    assert (await board.listen(until="thinking")).kinds == ["thinking"]
    backend.hold, backend.voice = set(), [audio_file(0.5)]
    reply = await board.listen(until="speak", play=False)
    assert set(reply.kinds) <= {"thinking", "speak"}
    with pytest.raises(TimeoutError):
        await board.receive(0.2)
    await board.credit(100_000)
    assert (await board.listen(play=False)).kinds == ["finished"]


async def test_an_assistant_that_never_opens(board, backend, monkeypatch):
    monkeypatch.setattr(link, "OPEN_TIMEOUT", 0.1)
    backend.opening = asyncio.Event()
    assert (await board.ask("hello")).error == "service_unreachable"
    backend.opening = None
    assert (await board.ask("hello")).kinds[-1] == "finished"


async def test_a_provider_that_never_answers(board, backend, monkeypatch):
    monkeypatch.setattr(assistants, "PROVIDER_TIMEOUT", 0.1)
    monkeypatch.setattr(backend, "async_get_voice_backend", lambda _hass: asyncio.sleep(60))
    assert (await board.ask("hello")).error == "configuration_missing"


async def test_an_old_opening_error_is_forgotten(entry, board, backend):
    """It belongs to a question that was cancelled: the next one tries again."""
    backend.opening, backend.open_error = asyncio.Event(), ConnectionResetError()
    await board.write("one")
    connected = entry.runtime_data.links[board.id]
    await until(lambda: connected._session is not None)
    await board.send("cancel", turn=1)
    await until(lambda: connected._turn.task.done())
    backend.opening.set()
    await until(lambda: connected._session.done())
    backend.opening = backend.open_error = None
    assert (await board.ask("two")).kinds[-1] == "finished"


async def test_old_turn(board, backend):
    await board.ask("one")
    await board.send("text", turn=1, text="repeated")
    await board.send("begin", turn=1, origin="button")
    await board.send("cancel", turn=1)
    await board.send("end_audio", turn=7)
    with pytest.raises(TimeoutError):
        await board.receive(0.2)
    assert len(backend.questions) == 1
    assert (await board.ask("two")).kinds[-1] == "finished"


async def test_network_lost_while_thinking(board, backend):
    backend.hold = {"ask"}
    await board.write("hello")
    await board.listen(until="thinking")
    await until(lambda: backend.reached == ["ask"])
    board.ws._response.connection.transport.abort()
    await until(lambda: backend.abandoned == ["ask"] and backend.sessions[0].closed == 1)


async def test_after_some_silence_the_conversation_is_closed(board, backend, monkeypatch):
    monkeypatch.setattr(link, "SESSION_SILENCE", 0.1)
    await board.ask("hello")
    await until(lambda: backend.sessions[0].closed == 1)
    await board.ask("hello")
    assert len(backend.sessions) == 2


async def test_setup_without_speakers(hass, entry, hass_admin_user):
    await start(hass, entry)
    assert entry.runtime_data.paired == {}
    assert await hass.config_entries.async_unload(entry.entry_id)

"""When a "yes" counts: only as the spoken answer to a question that was read to the end, on the same link."""

from __future__ import annotations

from fake_backend import YES
from helpers import SECOND, audio_file, change, tone, until
import pytest

from custom_components.h_buddy import turn
from custom_components.h_buddy.backend import Answer

QUESTION = "I am about to open the garage. Do you confirm?"


@pytest.fixture
async def says(board, backend, ear):
    """The command, then what the person answers."""
    backend.answer = Answer(text=f"All right. {QUESTION}", listen_again=True, confirmation=QUESTION)
    backend.heard = YES

    async def answer(origin="follow_up", sound=None):
        return await board.talk(sound or tone(1.2) + bytes(2 * SECOND), origin)

    return answer


async def test_confirmed_by_voice(board, backend, speaker_user, says):
    reply = await board.ask("open the garage")
    assert reply.one("speak")["text"].endswith(QUESTION) and reply.one("finished")["listen_again"] is True
    assert backend.executed == []
    assert (await says()).one("speak")["text"] == "Done."
    assert backend.executed == [(QUESTION, speaker_user.id)]
    # Only once.
    await says()
    assert len(backend.executed) == 1


async def test_a_short_yes_is_heard(board, backend, says):
    """After a question a single word is enough: otherwise listening would go on until the timeout."""
    await board.ask("open the garage")
    reply = await says(sound=tone(0.2) + bytes(2 * SECOND))
    assert reply.kinds[-1] == "finished" and len(backend.executed) == 1
    assert (await says("button", tone(0.2) + bytes(2 * SECOND))).error is None


async def test_a_written_yes(board, backend, says):
    """From the page of the board, on the same link."""
    await board.ask("open the garage")
    await board.ask(YES)
    assert len(backend.executed) == 1


@pytest.mark.parametrize("origin", ["wake_word", "button", "web", "ha", "mqtt"])
async def test_only_as_a_follow_up(board, backend, says, origin):
    await board.ask("open the garage")
    await says(origin)
    assert backend.executed == []


async def test_the_follow_up_arrives_while_the_question_plays(board, backend, says):
    """The board cannot have finished: the "yes" heard now could be its own voice."""
    backend.voice = [audio_file(4)]
    board.waits_for_the_end = False
    await board.ask("open the garage")
    await says()
    assert backend.executed == []
    # The wait is for that voice, not for the questions after it.
    backend.voice = [audio_file(0.1)]
    board.plays_until, board.waits_for_the_end = 0.0, True
    await board.ask("open the garage")
    await says()
    assert len(backend.executed) == 1


@pytest.mark.parametrize("how", ["silence", "button", "voice interrupted", "broken voice", "too long", "changed settings"])
async def test_the_command_is_dropped(hass, entry, board, backend, says, how):
    if how == "broken voice":
        backend.voice = []
    if how == "too long":
        backend.voice = [audio_file(0.1)] * (turn.MAX_PARTS + 1)
    if how == "voice interrupted":
        await board.write("open the garage")
        await board.listen(until="speak", play=False)
        await board.send("cancel", turn=board.turn)
    else:
        await board.ask("open the garage")
    backend.voice = [audio_file(0.1)]
    if how == "silence":
        assert (await says(sound=bytes(8 * SECOND))).error == "silence"
    if how == "button":
        await board.send("cancel", turn=board.turn)
    if how == "changed settings":
        await change(hass, entry, board.id, cameras=False)
    await says()
    assert backend.executed == []


async def test_as_long_as_it_can_be(board, backend, says):
    """All the parts were spoken: the question was heard."""
    backend.voice = [audio_file(0.1)] * turn.MAX_PARTS
    assert (await board.ask("open the garage")).one("finished")["listen_again"] is True
    await says()
    assert len(backend.executed) == 1


async def test_network_lost_with_a_pending_confirmation(entry, board, backend, says):
    await board.ask("open the garage")
    board.ws._response.connection.transport.abort()
    await until(lambda: not entry.runtime_data.links)
    assert backend.sessions[0].pending is None
    await board.connect()
    assert (await board.enter())["type"] == "ready"
    await says()
    assert backend.executed == []


async def test_the_answer_must_end_with_the_question(board, backend, says):
    """If the text read aloud is not the real question, a "yes" would answer something else."""
    backend.answer = Answer(text="Would you like a coffee?", listen_again=True, confirmation=QUESTION)
    assert (await board.ask("open the garage")).one("finished")["listen_again"] is True
    await says()
    assert backend.executed == []

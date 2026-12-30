"""The settings while the board is connected, the virtual button and the microphones."""

from __future__ import annotations

import asyncio

from helpers import ALL, SECOND, change, defaults, fill, open_settings, pair, tone, until, waiting
import pytest

from custom_components.h_buddy import talk_button
from homeassistant.core import Context
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers import device_registry as dr

TALK = "button.h_buddy_talk"
MICROPHONES = "switch.h_buddy_microphones"


async def test_they_apply_at_once_and_stay(hass, entry, board, backend):
    connected = board.ws
    assert await change(hass, entry, board.id, commands=False, private_data=False) == ALL
    await board.ask("hello")
    assert backend.questions[-1][2] == {"archive_edit", "archive_read", "cameras", "internet"}
    assert board.ws is connected and not connected.closed
    (subentry,) = entry.subentries.values()
    assert subentry.data["permissions"] == ["cameras", "archive_read", "archive_edit", "internet"]
    assert await change(hass, entry, board.id, commands=True) == ALL | {"commands": False, "private_data": False}
    await board.ask("hello")
    assert "commands" in backend.questions[-1][2]


async def test_a_change_stops_what_is_in_progress(hass, entry, board, backend):
    backend.hold = {"ask"}
    await board.write("read the archive")
    await board.listen(until="thinking")
    await until(lambda: backend.reached == ["ask"])
    await change(hass, entry, board.id, archive_read=False)
    assert (await board.listen()).error == "permissions_changed"
    # The conversation starts again: the old one knows things read with the old permissions.
    await until(lambda: backend.abandoned == ["ask"] and backend.sessions[0].closed == 1)


async def test_no_change_and_a_new_name_disturb_nobody(hass, entry, board, backend):
    await board.ask("hello")
    await change(hass, entry, board.id)
    await change(hass, entry, board.id, name="Bedroom")
    await board.ask("hello")
    (session,) = backend.sessions
    (device,) = dr.async_entries_for_config_entry(dr.async_get(hass), entry.entry_id)
    assert device.name == session.speaker.name == "Bedroom"
    dr.async_get(hass).async_update_device(device.id, name_by_user="Office")
    assert session.speaker.name == "Office"


async def test_another_assistant(hass, entry, board, backend):
    """The switches belong to the assistant: coming back they start from the beginning."""
    await change(hass, entry, board.id, commands=False)
    await board.ask("hello")
    flow = await fill(
        hass,
        await open_settings(hass, entry, board.id),
        {"name": "H-Buddy", "assistant": "assist"},
        {"pipeline": "preferred"},
    )
    assert flow["reason"] == "reconfigure_successful"
    speaker = entry.runtime_data.paired[board.id]
    assert (speaker.assistant, speaker.pipeline, speaker.permissions) == ("assist", "preferred", frozenset())
    await until(lambda: backend.sessions[0].closed == 1)
    assert await change(hass, entry, board.id) == ALL


async def test_an_assistant_that_is_missing_now(hass, entry, board, backend):
    """It stays in the list, but it cannot be chosen again."""
    backend.available = False
    flow = await open_settings(hass, entry, board.id)
    assert defaults(flow)["assistant"] == "fake"
    flow = await fill(hass, flow, {"name": "H-Buddy", "assistant": "fake"})
    assert flow["errors"] == {"assistant": "assistant_missing"}


async def test_only_the_switches_the_assistant_supports(hass, entry, new_board, backend):
    backend.supported_permissions = frozenset({"commands"})
    board = await new_board()
    await board.pair("123456")
    await waiting(entry)
    assert (await pair(hass, entry, "123456", last={"commands": True}))["type"] == "create_entry"
    backend.supported_permissions = frozenset()
    flow = await fill(hass, await open_settings(hass, entry, board.id), {"name": "H-Buddy", "assistant": "fake"})
    assert flow["reason"] == "reconfigure_successful" and not entry.runtime_data.paired[board.id].permissions


# --- The virtual button -----------------------------------------------------


async def press(hass, board, result):
    """Press the button from Home Assistant while the board answers `result`."""
    board.button_result = result
    pressing = asyncio.create_task(hass.services.async_call("button", "press", {"entity_id": TALK}, blocking=True))
    assert await board.receive(3) == {"type": "button"}
    # The simulated board has answered: let the answer arrive.
    return await asyncio.wait_for(asyncio.gather(pressing, return_exceptions=True), 3)


async def test_button(hass, board):
    for result in ("listening", "cancelled", "stopped"):
        assert await press(hass, board, result) == [None]
    for result, said in (
        ("muted", "are off"),
        ("no_microphones", "no microphones"),
        ("busy", "is busy"),
        ("offline", "not ready"),
        ("new", "cannot do that"),
    ):
        (error,) = await press(hass, board, result)
        assert isinstance(error, HomeAssistantError) and said in str(error)


async def test_button_with_the_board_disconnected(hass, board, monkeypatch):
    assert hass.states.get(TALK).state != "unavailable"
    # It disappears while we wait for the answer.
    board.button_result = ""
    pressing = asyncio.create_task(hass.services.async_call("button", "press", {"entity_id": TALK}, blocking=True))
    assert await board.receive(3) == {"type": "button"}
    await board.close()
    with pytest.raises(HomeAssistantError, match="not connected"):
        await pressing
    await until(lambda: hass.states.get(TALK).state == "unavailable")
    await board.connect()
    await board.enter()
    await until(lambda: hass.states.get(TALK).state != "unavailable")
    monkeypatch.setattr(talk_button, "BUTTON_TIMEOUT", 0.05)
    with pytest.raises(HomeAssistantError, match="did not reply"):
        await hass.services.async_call("button", "press", {"entity_id": TALK}, blocking=True)


async def test_button_then_the_board_listens(hass, board, ear):
    """The turn that starts from the virtual button is like the others; a result nobody asked for does no harm."""
    await press(hass, board, "listening")
    assert (await board.talk(tone(1.2) + bytes(2 * SECOND), "ha")).kinds[-1] == "finished"
    await board.send("button_result", result="listening")
    assert (await board.ask("hello")).kinds[-1] == "finished"


async def test_a_speaker_cannot_press_nor_unmute(hass, board, speaker_user):
    """Whatever its assistant tries, also through a script: muting is the only thing it can ask for."""
    for domain, service, entity_id in (("button", "press", TALK), ("switch", "turn_on", MICROPHONES)):
        with pytest.raises(HomeAssistantError, match="by itself"):
            await hass.services.async_call(
                domain, service, {"entity_id": entity_id}, blocking=True, context=Context(user_id=speaker_user.id)
            )
    await hass.services.async_call(
        "switch", "turn_off", {"entity_id": MICROPHONES}, blocking=True, context=Context(user_id=speaker_user.id)
    )
    assert await board.receive(3) == {"type": "mute", "enabled": True}


# --- The microphones --------------------------------------------------------


async def flip(hass, board, service):
    """From a dashboard: the board gets the message and answers."""
    flipping = asyncio.create_task(hass.services.async_call("switch", service, {"entity_id": MICROPHONES}, blocking=True))
    message = await board.receive(3)
    await flipping
    return message


async def test_microphones(hass, board):
    await until(lambda: (s := hass.states.get(MICROPHONES)) is not None and s.state == "on")
    assert await flip(hass, board, "turn_off") == {"type": "mute", "enabled": True}
    await until(lambda: hass.states.get(MICROPHONES).state == "off")
    (error,) = await press(hass, board, "listening")
    assert "microphones of H-Buddy are off" in str(error)
    # Changed on the device, or found like this after a restart.
    await board.send("mute_state", enabled=False)
    await until(lambda: hass.states.get(MICROPHONES).state == "on")
    await board.close()
    await until(lambda: hass.states.get(MICROPHONES).state == "unavailable")
    board.muted = True
    await board.connect()
    await board.enter()
    await until(lambda: hass.states.get(MICROPHONES).state == "off")
    assert await flip(hass, board, "turn_on") == {"type": "mute", "enabled": False}
    await board.send("mute_state", enabled=1)
    assert (await board.receive(3))["code"] == "invalid_message"

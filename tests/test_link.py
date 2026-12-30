"""The link of the board: pairing, key, revocation, limits."""

from __future__ import annotations

import asyncio
import json

from aiohttp import WSServerHandshakeError
from helpers import ALL, SECOND, defaults, fill, pair, type_code, until, waiting
import pytest
from simulated_board import LINK_PATH, SimulatedBoard

from custom_components.h_buddy import link as module, speakers as speakers_module, views
from custom_components.h_buddy.speakers import is_suitable_user
from homeassistant.data_entry_flow import FlowResultType
from homeassistant.helpers import device_registry as dr, entity_registry as er
from homeassistant.setup import async_setup_component

MUSIC = "/api/h_buddy/music/x"


@pytest.fixture(autouse=True)
def _no_pauses(monkeypatch):
    monkeypatch.setattr(module, "ERROR_PAUSE", 0)


async def test_pairing(hass, entry, new_board, hass_storage, caplog):
    board = await new_board()
    await board.pair("042137")
    await waiting(entry)
    flow = await type_code(hass, entry, "042 137")
    assert flow["step_id"] == "assistant" and defaults(flow) == {"name": "H-Buddy", "assistant": "assist"}
    flow = await fill(hass, flow, {"name": "Kitchen", "assistant": "fake"})
    # The switches are shown at once, all on; there is no user to choose.
    assert flow["step_id"] == "permissions" and defaults(flow) == ALL
    flow = await fill(hass, flow, ALL | {"cameras": False})
    assert flow["type"] is FlowResultType.CREATE_ENTRY and flow["title"] == "Kitchen"
    paired = await board.receive(3)
    board.key = paired["key"]
    assert paired["type"] == "paired" and len(board.key) == 43
    # It enters on the same link, or on a new one.
    ready = await board.enter()
    assert ready["type"] == "ready" and type(ready["time"]) is int
    await board.close()
    await board.connect()
    assert (await board.enter())["type"] == "ready"
    # Only the fingerprint stays in Home Assistant.
    (subentry,) = entry.subentries.values()
    assert subentry.unique_id == board.id and "cameras" not in subentry.data["permissions"]
    saved = json.dumps([dict(subentry.data), hass_storage.get("core.config_entries")], default=str)
    assert board.key not in saved and "fingerprint" in saved and board.key not in caplog.text

    await hass.async_block_till_done()
    (device,) = dr.async_entries_for_config_entry(dr.async_get(hass), entry.entry_id)
    assert (device.name, device.sw_version, device.config_subentry_id) == ("Kitchen", "0.0.1", subentry.subentry_id)
    assert device.connections == {("mac", board.id)}
    assert hass.states.get("binary_sensor.kitchen_connected").state == "on"
    assert hass.states.get("sensor.kitchen_last_contact").state != "unknown"
    await board.close()
    await until(lambda: hass.states.get("binary_sensor.kitchen_connected").state == "off")


async def test_wrong_code_five_times(hass, entry, new_board):
    board = await new_board()
    assert (await type_code(hass, entry, "000000"))["errors"] == {"base": "no_board"}
    await board.pair("123456")
    await waiting(entry)
    errors = [(await type_code(hass, entry, "000000"))["errors"]["base"] for _ in range(5)]
    assert errors == ["wrong_code"] * 4 + ["too_many_attempts"]
    assert (await board.receive(3))["code"] == "invalid_code"
    assert await board.receive(3) is None and board.close_code == 4003
    assert (await type_code(hass, entry, "123456"))["errors"] == {"base": "no_board"}


async def test_expired_code_and_board_gone(hass, entry, new_board, monkeypatch):
    board = await new_board()
    await board.pair("123456")
    await waiting(entry)
    # It leaves while the administrator is choosing the settings.
    flow = await type_code(hass, entry, "123456")
    await board.close()
    await waiting(entry, 0)
    flow = await fill(hass, flow, {"name": "H-Buddy", "assistant": "fake"}, ALL)
    assert (flow["type"], flow["reason"]) == ("abort", "board_gone")
    monkeypatch.setattr(module, "CODE_TIMEOUT", 0.1)
    board = await new_board()
    await board.pair("123456")
    assert (await board.receive(3))["code"] == "invalid_code"
    assert not entry.runtime_data.paired


async def test_a_pairing_closed_half_way(hass, entry, new_board):
    """The board is told, and its code cannot be used by a second window meanwhile."""
    board = await new_board()
    await board.pair("123456")
    await waiting(entry)
    flow = await type_code(hass, entry, "123456")
    assert (await type_code(hass, entry, "123456"))["errors"] == {"base": "no_board"}
    hass.config_entries.subentries.async_abort(flow["flow_id"])
    assert (await board.receive(3))["code"] == "invalid_code"


async def test_only_one_waiting_board_for_each_address(entry, new_board):
    first, second = await new_board(1), await new_board(2)
    await first.pair("111111")
    await waiting(entry)
    await second.pair("222222")
    assert (await second.receive(3))["code"] == "too_many_pairings"
    assert await second.receive(3) is None and second.close_code == 4029


async def test_two_boards_with_the_same_code(entry, new_board):
    speakers = entry.runtime_data
    requests = [speakers.wait_for_code(f"aa:bb:cc:00:00:0{n}", "1", "123456", f"192.0.2.{n}") for n in (1, 2)]
    assert speakers.claim("123456") == "too_many_attempts"
    assert [r.result.result() for r in requests] == [None, None] and not speakers.paired


async def test_the_identity_of_the_board(hass, entry, board, speaker_user, hass_admin_user):
    """A technical user with the MAC in its name: it belongs to no person and cannot log in to Home Assistant."""
    assert speaker_user.name == f"H-Buddy {board.id}" and speaker_user.system_generated and speaker_user.local_only
    assert not speaker_user.is_admin and not speaker_user.credentials
    assert is_suitable_user(hass, speaker_user)
    assert not is_suitable_user(hass, hass_admin_user) and not is_suitable_user(hass, None)
    count = len(await hass.auth.async_get_users())

    async def again():
        """The board lost its key. It keeps its settings, and the old link is closed."""
        entry.runtime_data.wait_for_code(board.id, "2", "654321", "192.0.2.9")
        result = await type_code(hass, entry, "654321")
        await hass.async_block_till_done()
        assert (result["type"], result["reason"]) == ("abort", "paired_again")
        assert len(entry.runtime_data.paired[board.id].permissions) == 6
        return entry.runtime_data.paired[board.id].user_id

    # Pairing again keeps the same identity; if it is no longer good a new one is made. Removing the speaker deletes it.
    assert await again() == speaker_user.id
    assert await board.receive(3) is None and board.close_code == 4001
    hass.states.async_set("person.alice", "home", {"user_id": speaker_user.id})
    assert not is_suitable_user(hass, speaker_user)
    new = await again()
    assert new != speaker_user.id and await hass.auth.async_get_user(speaker_user.id) is None
    assert len(await hass.auth.async_get_users()) == count
    hass.config_entries.async_remove_subentry(entry, entry.runtime_data.paired[board.id].subentry_id)
    await hass.async_block_till_done()
    assert await hass.auth.async_get_user(new) is None


async def test_orphan_identities(hass, entry, board, speaker_user):
    """Those of a pairing that was not completed go away; nobody else is touched."""
    make = hass.auth.async_create_system_user
    orphan = await make("H-Buddy aa:bb:cc:00:00:99", group_ids=["system-users"], local_only=True)
    others = [await make("Supervisor"), await hass.auth.async_create_user("H-Buddy aa:bb:cc:00:00:98")]
    assert await hass.config_entries.async_reload(entry.entry_id)
    left = {u.id for u in await hass.auth.async_get_users()}
    assert orphan.id not in left and {speaker_user.id, *(u.id for u in others)} <= left


@pytest.mark.parametrize("id_", ["board-1", "AA:BB:CC:00:00:01", "aabbcc000001", "aa:bb:cc:00:00:0g", "aa:bb:cc:00:00", ""])
async def test_the_id_is_a_mac_address(new_board, id_):
    for kind in ("pair", "enter"):
        board = await new_board()
        await board.send(kind, id=id_, version="1", code="123456", key="x", protocol=1)
        assert (await board.receive(3))["code"] == "invalid_message"
        await board.close()


async def test_voiceprint_ignored(board, backend, caplog):
    """The field `voice` is reserved: it is accepted, not used and goes nowhere."""
    board.new_turn()
    await board.send("text", turn=1, text="hello", voice={"print": "THIS-VOICE"})
    assert (await board.receive(3))["type"] == "understood"
    await board.listen()
    assert "THIS-VOICE" not in str(backend.questions) and "THIS-VOICE" not in caplog.text


@pytest.mark.parametrize("what", ["key", "id"])
async def test_wrong_key(board, what, caplog):
    await board.close()
    if what == "key":
        board.key = ("A" if board.key[0] != "A" else "B") + board.key[1:]
    else:
        board.id = "aa:bb:cc:00:01:99"
    await board.connect()
    reply = await board.enter()
    assert (reply["type"], reply["code"], reply["turn"]) == ("error", "access_denied", 0)
    assert await board.receive(3) is None and board.close_code == 4001
    assert board.key not in caplog.text


@pytest.mark.parametrize("how", ["speaker", "device"])
async def test_revoked_while_connected(hass, hass_ws_client, entry, board, backend, speaker_user, how):
    backend.hold = {"ask"}
    await board.write("hello")
    await board.listen(until="thinking")
    await until(lambda: backend.reached == ["ask"])
    devices = dr.async_get(hass)
    who = ("h_buddy", board.id), entry.entry_id
    device = devices.async_get_device_by_identifier(*who)
    if how == "speaker":
        hass.config_entries.async_remove_subentry(entry, entry.runtime_data.paired[board.id].subentry_id)
    else:
        assert await async_setup_component(hass, "config", {})
        client = await hass_ws_client(hass)
        await client.send_json_auto_id({"type": "config/device_registry/remove", "device_id": device.id})
        assert (await client.receive_json())["success"]
    assert await board.receive(3) is None and board.close_code == 4001
    await hass.async_block_till_done()
    assert not devices.async_get_device_by_identifier(*who) and not entry.subentries
    assert not er.async_entries_for_config_entry(er.async_get(hass), entry.entry_id)
    assert await hass.auth.async_get_user(speaker_user.id) is None
    # The work in progress stops too, its conversation is closed, and the key is no longer valid.
    await until(lambda: backend.abandoned == ["ask"] and backend.sessions[0].closed == 1)
    await board.connect()
    assert (await board.enter())["code"] == "access_denied"


async def test_user_removed_or_promoted(hass, board, speaker_user):
    await hass.auth.async_update_user(speaker_user, group_ids=["system-admin"])
    assert (await board.ask("hello")).error == "unsuitable_user"
    assert await board.receive(3) is None and board.close_code == 4001


@pytest.fixture
async def behind_a_proxy(hass):
    """The real address arrives in X-Forwarded-For."""
    options = {"use_x_forwarded_for": True, "trusted_proxies": ["127.0.0.1"]}
    assert await async_setup_component(hass, "http", {"http": options})


async def test_from_the_internet_nothing_is_taken(behind_a_proxy, board, entry, hass_client_no_auth):
    client = await hass_client_no_auth()
    for n in range(views.MAX_STRANGERS + 2):
        outside = {"X-Forwarded-For": f"8.8.8.{n + 1}"}
        with pytest.raises(WSServerHandshakeError) as error:
            await client.ws_connect(LINK_PATH, headers=outside)
        assert error.value.status == 403
        assert (await client.get(MUSIC, headers=outside)).status == 403
    assert len(entry.runtime_data.open) == 1
    # From home, through the same proxy, it enters.
    home = SimulatedBoard(
        lambda: client.ws_connect(LINK_PATH, headers={"X-Forwarded-For": "10.0.0.20"}), board.id, key=board.key
    )
    await home.connect()
    assert (await home.enter())["type"] == "ready"
    await home.close()


async def test_not_from_the_cloud(board, hass_client_no_auth, monkeypatch):
    monkeypatch.setattr(views, "is_cloud_connection", lambda _: True)
    client = await hass_client_no_auth()
    assert (await client.get(LINK_PATH)).status == (await client.get(MUSIC)).status == 403


async def test_only_from_the_home_network(board, monkeypatch):
    await board.close()
    monkeypatch.setattr(module, "async_user_not_allowed_do_auth", lambda *_: "User cannot authenticate remotely")
    await board.connect()
    assert (await board.enter())["code"] == "outside_home"


async def test_one_link_for_each_board(entry, board):
    old = board.ws
    await board.connect()
    assert (await board.enter())["type"] == "ready"
    await old.receive(timeout=3)
    assert old.close_code == 4009
    await until(lambda: len(entry.runtime_data.open) == 1)
    assert list(entry.runtime_data.links) == [board.id]


async def test_another_protocol(board):
    await board.close()
    await board.connect()
    assert (await board.enter(protocol=1))["code"] == "protocol"


@pytest.mark.parametrize(
    "message",
    [
        *("{", "[]", "{}", '{"type": 1}', '{"type": "unknown", "turn": 1}'),
        '{"type": "begin", "turn": "1", "origin": "button"}',
        '{"type": "begin", "turn": 1, "origin": "other"}',
        '{"type": "text", "turn": 1, "text": ""}',
        json.dumps({"type": "text", "turn": 1, "text": "a" * 501}),
        b"\x00\x01\x02",
    ],
)
async def test_messages_outside_the_protocol(board, backend, message):
    await (board.ws.send_bytes if isinstance(message, bytes) else board.ws.send_str)(message)
    assert (await board.receive(3))["code"] == "invalid_message"
    assert await board.receive(3) is None and board.close_code == 4002
    assert not backend.sessions


async def test_message_too_big(board):
    await board.ws.send_bytes(bytes(8192))
    assert await board.receive(3) is None and board.close_code == 1009


async def test_who_does_not_introduce_itself(new_board, monkeypatch):
    monkeypatch.setattr(module, "LOGIN_TIMEOUT", 0.05)
    board = await new_board()
    assert (await board.receive(3))["code"] == "timeout"
    # Before the key nothing can be asked.
    board = await new_board()
    await board.write("hello")
    assert (await board.receive(3))["code"] == "invalid_message"


async def test_few_strangers_at_a_time(hass_client_no_auth, new_board, entry):
    boards = [await new_board(n) for n in range(views.MAX_PER_ADDRESS)]
    client = await hass_client_no_auth()
    assert (await client.get(LINK_PATH)).status == 429
    await boards[0].close()
    await until(lambda: len(entry.runtime_data.open) < views.MAX_PER_ADDRESS)
    await asyncio.sleep(0.02)
    await new_board(9)


async def test_too_many_questions_in_an_hour(board, backend, monkeypatch):
    monkeypatch.setattr(speakers_module, "MAX_TURNS_PER_HOUR", 1)
    assert (await board.ask("hello")).error is None
    assert (await board.ask("hello")).error == "too_many_questions"
    # Connecting again does not clear the count.
    await board.close()
    await board.connect()
    assert (await board.enter())["type"] == "ready"
    assert (await board.ask("hello")).error == "too_many_questions"
    assert len(backend.questions) == 1


@pytest.mark.parametrize("waiting_for_the_code", [False, True])
async def test_reloading_closes_who_has_not_entered_too(hass, entry, new_board, waiting_for_the_code):
    """Otherwise it would enter the old instance, where nobody can revoke it any more."""
    board = await new_board()
    await until(lambda: entry.runtime_data.open)
    if waiting_for_the_code:
        await board.pair("123456")
        await waiting(entry)
    old = entry.runtime_data
    assert await hass.config_entries.async_reload(entry.entry_id)
    assert await board.receive(3) is None and board.close_code == 1001
    await until(lambda: not old.open)
    assert old.wait_for_code(board.id, "1", "123456", "") is None


async def test_reloading_closes_and_the_board_comes_back(hass, entry, board, speaker_user, hass_client_no_auth):
    assert await hass.config_entries.async_reload(entry.entry_id)
    assert await board.receive(3) is None and board.close_code == 1001
    await board.connect()
    assert (await board.enter())["type"] == "ready"
    assert (await board.ask("hello")).kinds[-1] == "finished"
    assert await hass.config_entries.async_unload(entry.entry_id)
    assert (await (await hass_client_no_auth()).get(LINK_PATH)).status == 503
    assert await hass.config_entries.async_remove(entry.entry_id)
    assert await hass.auth.async_get_user(speaker_user.id) is None


async def test_a_second_speaker_does_not_disturb_the_first(hass, entry, board, new_board, backend):
    backend.hold = {"ask"}
    await board.write("hello")
    await until(lambda: backend.reached == ["ask"])
    second = await new_board(2)
    await second.pair("222222")
    await waiting(entry)
    assert (await pair(hass, entry, "222222"))["type"] == "create_entry"
    assert (await second.receive(3))["type"] == "paired"
    backend.hold = set()
    assert (await board.listen()).kinds[-1] == "finished" and not board.ws.closed


async def test_lost_audio_is_limited(board, ear):
    await board.audio(bytes(6 * SECOND))
    assert (await board.listen()).error == "invalid_message"

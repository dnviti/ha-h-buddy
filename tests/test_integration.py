"""Setup, discovery, diagnostics and translations."""

from __future__ import annotations

from ipaddress import ip_address
import json
from pathlib import Path
import re

from helpers import pair, waiting
import pytest

from custom_components.h_buddy.diagnostics import async_get_config_entry_diagnostics
from homeassistant.config_entries import SOURCE_USER, SOURCE_ZEROCONF
from homeassistant.data_entry_flow import FlowResultType
from homeassistant.helpers.service_info.zeroconf import ZeroconfServiceInfo
from homeassistant.setup import async_setup_component

FOLDER = Path(__file__).parents[1] / "custom_components/h_buddy"
FOUND = ZeroconfServiceInfo(
    ip_address=ip_address("192.0.2.7"),
    ip_addresses=[ip_address("192.0.2.7")],
    hostname="h-buddy-1234.local.",
    name="H-Buddy._http._tcp.local.",
    port=80,
    properties={"type": "speaker", "version": "0.5.0"},
    type="_http._tcp.local.",
)


@pytest.fixture
async def core(hass):
    """What every Home Assistant has."""
    assert await async_setup_component(hass, "homeassistant", {})


async def test_nothing_to_type(hass, core):
    flow = await hass.config_entries.flow.async_init("h_buddy", context={"source": SOURCE_USER})
    assert flow["type"] is FlowResultType.FORM and not flow["data_schema"]
    flow = await hass.config_entries.flow.async_configure(flow["flow_id"], {})
    assert flow["type"] is FlowResultType.CREATE_ENTRY and flow["title"] == "H-Buddy"
    await hass.async_block_till_done()
    flow = await hass.config_entries.flow.async_init("h_buddy", context={"source": SOURCE_USER})
    assert (flow["type"], flow["reason"]) == (FlowResultType.ABORT, "single_instance_allowed")


async def test_discovered(hass, core):
    """Two boards on the network offer the setup once."""
    flow = await hass.config_entries.flow.async_init("h_buddy", context={"source": SOURCE_ZEROCONF}, data=FOUND)
    assert flow["type"] is FlowResultType.FORM
    other = await hass.config_entries.flow.async_init("h_buddy", context={"source": SOURCE_ZEROCONF}, data=FOUND)
    assert (other["type"], other["reason"]) == (FlowResultType.ABORT, "already_in_progress")
    flow = await hass.config_entries.flow.async_configure(flow["flow_id"], {})
    assert flow["type"] is FlowResultType.CREATE_ENTRY
    await hass.async_block_till_done()


async def test_pairing_needs_the_integration_active(hass, entry, new_board):
    assert await hass.config_entries.async_unload(entry.entry_id)
    flow = await hass.config_entries.subentries.async_init((entry.entry_id, "speaker"), context={"source": SOURCE_USER})
    assert (flow["type"], flow["reason"]) == (FlowResultType.ABORT, "not_loaded")


async def test_diagnostics(hass, entry, board, speaker_user, new_board):
    second = await new_board(2)
    await second.pair("222222")
    await waiting(entry)
    await pair(hass, entry, "222222", assistant="assist")
    data = await async_get_config_entry_diagnostics(hass, entry)
    assert data["assistants"] == ["assist", "fake"]
    first, other = data["speakers"]
    assert (first["connected"], first["firmware"], first["microphones_muted"]) == (True, "0.0.1", False)
    assert first["assistant_available"] and first["user_suitable"] and len(first["permissions"]) == 6
    assert not other["connected"] and other["pipeline_problems"] == ["no_stt", "no_tts"]
    text = json.dumps(data)
    speaker = entry.runtime_data.paired[board.id]
    for private in (board.id, board.key, speaker.fingerprint, speaker_user.id, "H-Buddy"):
        assert private not in text


async def test_the_diagnostics_file(hass, entry, board, backend, speaker_user, hass_client):
    """The whole file: Home Assistant adds the repair issues to it."""
    assert await async_setup_component(hass, "diagnostics", {})
    await hass.async_block_till_done()
    backend.available = False
    assert (await board.ask("hello")).error == "configuration_missing"
    response = await (await hass_client()).get(f"/api/diagnostics/config_entry/{entry.entry_id}")
    assert response.status == 200
    text = await response.text()
    assert "assistant_missing_" in text
    for private in (board.id, board.key, entry.runtime_data.paired[board.id].fingerprint, speaker_user.id):
        assert private not in text


def _flat(data, prefix=""):
    for key, value in data.items():
        yield from _flat(value, f"{prefix}{key}.") if isinstance(value, dict) else [(prefix + key, value)]


def _load(name):
    return dict(_flat(json.loads((FOLDER / name).read_text())))


def test_translations_match():
    english, italian = _load("strings.json"), _load("translations/it.json")
    assert english == _load("translations/en.json") and english.keys() == italian.keys()
    for key, text in english.items():
        assert re.findall(r"{\w+}", text) == re.findall(r"{\w+}", italian[key]), key


def test_every_sentence_in_the_code_is_translated():
    """And nothing is translated that the code does not use."""
    known = {key.split(".")[1] for key in _load("strings.json") if key.startswith("exceptions.")}
    code = "".join(f.read_text() for f in FOLDER.glob("*.py"))
    assert {key for key in known if f'"{key}"' not in code} == set()
    used = set(re.findall(r'(?:translation_key=|_invalid\(|_error\()"([a-z_]+)"', code))
    assert used <= known


@pytest.mark.parametrize("name", ["icon.png", "icon@2x.png"])
def test_brand(name):
    size = 512 if "2x" in name else 256
    header = (FOLDER / "brand" / name).read_bytes()[:24]
    assert header[:8] == b"\x89PNG\r\n\x1a\n" and int.from_bytes(header[16:20]) == int.from_bytes(header[20:24]) == size

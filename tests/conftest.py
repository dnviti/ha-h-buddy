"""Common tools: a real Home Assistant, a simulated board and a fake assistant."""

from __future__ import annotations

from collections.abc import AsyncGenerator
from pathlib import Path
from typing import Any

from fake_backend import FakeBackend
from helpers import audio_file, pair, start, waiting
import pytest
from pytest_homeassistant_custom_component.common import MockConfigEntry, MockModule, mock_integration, mock_platform
from simulated_board import LINK_PATH, SimulatedBoard

from custom_components.h_buddy.const import DOMAIN
from homeassistant.auth.models import User
from homeassistant.components.assist_pipeline.audio_enhancer import EnhancedAudioChunk, MicroVadSpeexEnhancer
from homeassistant.core import HomeAssistant
from homeassistant.setup import async_setup_component


@pytest.fixture(scope="session")
def mock_bluetooth_adapters() -> None:
    """Bluetooth is not needed here, and the plugin adapts it only to 2026.10."""


@pytest.fixture(autouse=True)
def _custom_integrations(enable_custom_integrations: None, socket_enabled: None) -> None:
    """Load custom_components and allow local connections."""


@pytest.fixture(autouse=True)
def _tts_cache(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    """The text-to-speech must not write in the folder of the test plugin."""
    monkeypatch.setattr("homeassistant.components.tts._init_tts_cache_dir", lambda *_: str(tmp_path))


@pytest.fixture
def entry() -> MockConfigEntry:
    return MockConfigEntry(domain=DOMAIN, title="H-Buddy")


@pytest.fixture
async def backend(hass: HomeAssistant) -> FakeBackend:
    """Another integration that offers an assistant."""
    fake = FakeBackend()
    fake.voice = [audio_file(0.1)]
    mock_integration(hass, MockModule("fake_assistant"))
    mock_platform(hass, "fake_assistant.h_buddy", fake)
    assert await async_setup_component(hass, "fake_assistant", {})
    return fake


@pytest.fixture
async def core_pages(hass: HomeAssistant) -> None:
    """Pages of Home Assistant that a test opens. Ask for this before `board`.

    Two pytest plugins offer `aiohttp_client`, and with one of them nothing can be registered once a client has started.
    """
    for component in ("homeassistant", "config", "diagnostics", "websocket_api"):
        assert await async_setup_component(hass, component, {})


@pytest.fixture
def expected_lingering_timers(request: pytest.FixtureRequest) -> bool:
    """aiohttp arms the ping again when the other side closes: it fires once and does nothing."""
    return not {"board", "new_board"}.isdisjoint(request.fixturenames)


@pytest.fixture
async def new_board(
    hass: HomeAssistant, entry: MockConfigEntry, backend: FakeBackend, hass_client_no_auth: Any, hass_admin_user: User
) -> AsyncGenerator[Any]:
    """Creates boards that are not paired yet. The first user of all is the owner of the home."""
    await start(hass, entry)
    client = await hass_client_no_auth()
    created = []

    async def create(number: int = 1) -> SimulatedBoard:
        created.append(board := SimulatedBoard(lambda: client.ws_connect(LINK_PATH), f"aa:bb:cc:00:01:{number:02x}"))
        await board.connect()
        return board

    yield create
    for board in created:
        await board.close()


@pytest.fixture
async def board(hass: HomeAssistant, entry: MockConfigEntry, new_board: Any) -> SimulatedBoard:
    """A board paired with the fake assistant and connected, with all the permissions."""
    simulated = await new_board()
    await simulated.pair("123456")
    await waiting(entry)
    assert (await pair(hass, entry, "123456"))["type"] == "create_entry"
    simulated.key = (await simulated.receive(5))["key"]
    assert (await simulated.enter())["type"] == "ready"
    return simulated


@pytest.fixture
async def speaker_user(hass: HomeAssistant, board: SimulatedBoard, entry: MockConfigEntry) -> User:
    """The identity the pairing created for the board."""
    return await hass.auth.async_get_user(entry.runtime_data.paired[board.id].user_id)


@pytest.fixture
def ear(monkeypatch: pytest.MonkeyPatch) -> None:
    """In place of microVAD: whoever is not silent is speaking."""
    monkeypatch.setattr(
        MicroVadSpeexEnhancer,
        "enhance_chunk",
        lambda _s, data, t: EnhancedAudioChunk(data, t, 1.0 if any(data) else 0.0),
    )

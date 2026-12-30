"""Small tools shared by the tests."""

from __future__ import annotations

import asyncio
import math
import struct
import subprocess
from typing import Any

from pytest_homeassistant_custom_component.common import MockConfigEntry

from custom_components.h_buddy.backend import PERMISSIONS
from homeassistant.config_entries import SOURCE_RECONFIGURE, SOURCE_USER
from homeassistant.core import HomeAssistant
from homeassistant.setup import async_setup_component

SECOND = 32_000
ALL = dict.fromkeys(PERMISSIONS, True)


async def start(hass: HomeAssistant, entry: MockConfigEntry) -> None:
    """Start the integration."""
    assert await async_setup_component(hass, "homeassistant", {})
    if hass.config_entries.async_get_entry(entry.entry_id) is None:
        entry.add_to_hass(hass)
    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()


async def until(condition, timeout: float = 3) -> None:
    async with asyncio.timeout(timeout):
        while not condition():
            await asyncio.sleep(0.01)


async def waiting(entry, count: int = 1) -> None:
    """Until that many boards wait for their code."""
    await until(lambda: len(entry.runtime_data._requests) == count)


async def type_code(hass: HomeAssistant, entry, code: str) -> dict[str, Any]:
    """First step of "Add speaker"."""
    flows = hass.config_entries.subentries
    flow = await flows.async_init((entry.entry_id, "speaker"), context={"source": SOURCE_USER})
    if flow["type"] == "abort":
        return flow
    return await flows.async_configure(flow["flow_id"], {"code": code})


async def fill(hass: HomeAssistant, flow: dict[str, Any], *steps: dict[str, Any]) -> dict[str, Any]:
    """The following steps."""
    for step in steps:
        flow = await hass.config_entries.subentries.async_configure(flow["flow_id"], step)
    await hass.async_block_till_done()
    return flow


async def pair(hass: HomeAssistant, entry, code: str, assistant: str = "fake", last: dict[str, Any] | None = None):
    """The whole pairing, as an administrator does it."""
    flow = await type_code(hass, entry, code)
    if last is None:
        last = ALL if assistant == "fake" else {"pipeline": "preferred"}
    return await fill(hass, flow, {"name": "H-Buddy", "assistant": assistant}, last)


async def open_settings(hass: HomeAssistant, entry, id_: str) -> dict[str, Any]:
    subentry_id = entry.runtime_data.paired[id_].subentry_id
    return await hass.config_entries.subentries.async_init(
        (entry.entry_id, "speaker"), context={"source": SOURCE_RECONFIGURE, "subentry_id": subentry_id}
    )


def defaults(flow: dict[str, Any]) -> dict[str, Any]:
    """What the form shows."""
    return {str(k): k.default() for k in flow["data_schema"].schema}


async def change(hass: HomeAssistant, entry, id_: str, name: str = "H-Buddy", **switches: bool) -> dict[str, bool]:
    """Change the switches of a speaker; returns those that were on before."""
    flow = await fill(hass, await open_settings(hass, entry, id_), {"name": name, "assistant": "fake"})
    assert flow["step_id"] == "permissions"
    now = defaults(flow)
    flow = await fill(hass, flow, now | switches)
    assert (flow["type"], flow["reason"]) == ("abort", "reconfigure_successful")
    return now


def tone(seconds: float, hertz: int = 440) -> bytes:
    count = int(seconds * 16_000)
    return struct.pack(f"<{count}h", *(int(8000 * math.sin(math.tau * hertz * n / 16_000)) for n in range(count)))


def audio_file(seconds: float, kind: str = "mp3", rate: int = 24_000) -> bytes:
    source = f"sine=duration={seconds}:sample_rate={rate}"
    command = ["ffmpeg", "-loglevel", "error", "-f", "lavfi", "-i", source, "-f", kind, "-"]
    return subprocess.run(command, check=True, capture_output=True).stdout

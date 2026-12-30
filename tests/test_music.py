"""The music: player of Home Assistant and stream to the board."""

from __future__ import annotations

import asyncio
import os
from pathlib import Path

from aiohttp import web
from aiohttp.test_utils import TestServer
from helpers import audio_file, until
import pytest

from custom_components.h_buddy import music as module
from homeassistant.components.media_player import MediaPlayerEntityFeature
from homeassistant.core import Context
from homeassistant.exceptions import HomeAssistantError, ServiceValidationError

PLAYER = "media_player.h_buddy"
MUSIC = "/api/h_buddy/music"
SECOND = 48_000 * 2 * 2
TRACK = audio_file(2)


def running_ffmpeg():
    """ffmpeg processes that are children of this test."""
    found = 0
    for stat in Path("/proc").glob("[0-9]*/stat"):
        try:
            name, _, rest = stat.read_text().partition("(")[2].rpartition(")")
        except OSError:
            continue
        found += name == "ffmpeg" and int(rest.split()[1]) == os.getpid() and rest.split()[0] != "Z"
    return found


@pytest.fixture
async def site():
    """A site on the home network: a track, an endless radio, a switch."""
    asked = []

    async def radio(request):
        asked.append(request.path)
        response = web.StreamResponse(headers={"Content-Type": "audio/mpeg"})
        await response.prepare(request)
        while True:
            await response.write(TRACK)

    async def track(request):
        asked.append(request.path)
        return web.Response(body=TRACK, content_type="audio/mpeg")

    async def relay(request):
        asked.append(request.path_qs)
        return web.json_response({"ison": True})

    app = web.Application()
    app.add_routes([web.get("/track.mp3", track), web.get("/radio", radio), web.get("/relay/0", relay)])
    async with TestServer(app, host="127.0.0.1") as server:
        server.asked = asked
        yield server


@pytest.fixture
async def player(hass, site, board, hass_client_no_auth, entry):
    """The player, and the board that asks for the music. `site` closes later: its radio ends when nobody listens."""

    class Tools:
        client = None

        async def call(self, service, user=None, **data):
            await hass.services.async_call(
                "media_player",
                service,
                {"entity_id": PLAYER, **data},
                blocking=True,
                context=Context(user_id=user.id if user else None),
            )

        async def play(self, content, user=None, **data):
            """Start a track and return the message for the board."""
            await self.call("play_media", user, media_content_id=str(content), media_content_type="music", **data)
            return await self.message("play")

        async def message(self, action):
            m = await board.receive(3)
            assert (m["type"], m["action"]) == ("music", action), m
            return m

        async def open(self, m, token=None):
            return await self.client.get(f"{MUSIC}/{m['id']}", headers={"X-Token": token or m["token"]})

        async def says(self, m, state, ms=0):
            await board.send("music_state", id=m["id"], state=state, position_ms=ms)
            await asyncio.sleep(0.03)

        @property
        def now(self):
            return hass.states.get(PLAYER)

    speakers = entry.runtime_data
    tools = Tools()
    tools.client = await hass_client_no_auth()
    yield tools
    speakers.close()
    await until(lambda: running_ffmpeg() == 0)


async def test_a_whole_track(player, site):
    url = site.make_url("/track.mp3")
    m = await player.play(url, extra={"metadata": {"title": "Song", "artist": "Band"}})
    assert {k: v for k, v in m.items() if k not in ("id", "token")} == {
        "type": "music", "action": "play", "title": "Song", "artist": "Band", "rate": 48_000, "channels": 2}  # fmt: skip
    assert player.now.state == "buffering"
    r = await player.open(m)
    assert r.status == 200 and r.headers["X-Accel-Buffering"] == "no"
    pcm = await r.read()
    assert 1.95 * SECOND <= len(pcm) <= 2.2 * SECOND and len(pcm) % 4 == 0
    await player.says(m, "playing", 1500)
    a = player.now.attributes
    assert player.now.state == "playing" and a["media_position"] == 1
    # Music Assistant recognises its stream by the address it gave.
    assert (a["media_content_id"], a["media_title"], a["media_artist"]) == (str(url), "Song", "Band")
    await player.says(m, "finished", 2000)
    assert player.now.state == "idle"
    await until(lambda: running_ffmpeg() == 0)


async def test_the_token_works_once(player, site, monkeypatch):
    m = await player.play(site.make_url("/track.mp3"))
    assert (await player.open(m, "wrong")).status == 403
    assert (await player.client.get(f"{MUSIC}/{m['id']}")).status == 403
    assert (await player.client.get(f"{MUSIC}/other", headers={"X-Token": m["token"]})).status == 403
    assert (await player.open(m)).status == 200
    assert (await player.open(m)).status == 403
    monkeypatch.setattr(module, "TOKEN_LIFE", 0.05)
    m = await player.play(site.make_url("/track.mp3"))
    await asyncio.sleep(0.1)
    assert (await player.open(m)).status == 403 and player.now.state == "idle"


async def test_the_board_sets_the_pace(player, site, monkeypatch):
    """An endless radio: if the board does not read, Home Assistant does not pile it up."""
    written = 0
    real = web.StreamResponse.write

    async def count(self, data):
        nonlocal written
        await real(self, data)
        if self.headers.get("Content-Type") == "application/octet-stream":
            written += len(data)

    monkeypatch.setattr(web.StreamResponse, "write", count)
    m = await player.play(site.make_url("/radio"))
    r = await player.open(m)
    await r.content.readexactly(SECOND)
    before = -1
    async with asyncio.timeout(10):
        while written != before:
            before = written
            await asyncio.sleep(0.5)
    assert running_ffmpeg() == 1
    # The test client has its own large buffers; Home Assistant adds less than a second.
    assert written < 60 * SECOND
    await r.content.readexactly(4 * SECOND)
    await player.call("media_stop")
    await player.message("stop")
    await until(lambda: running_ffmpeg() == 0)


@pytest.mark.parametrize("how", ["stop", "another track", "the board leaves", "revoked", "unloaded", "disappeared"])
async def test_ffmpeg_always_ends(hass, player, board, site, entry, monkeypatch, how):
    monkeypatch.setattr(module, "RETURN_TIMEOUT", 0.1)
    m = await player.play(site.make_url("/radio"))
    r = await player.open(m)
    await r.content.readexactly(SECOND)
    await player.says(m, "playing")
    assert running_ffmpeg() == 1
    if how == "stop":
        await player.call("media_stop")
    elif how == "another track":
        await player.play(site.make_url("/track.mp3"))
    elif how == "the board leaves":
        r.close()
    elif how == "revoked":
        hass.config_entries.async_remove_subentry(entry, entry.runtime_data.paired[board.id].subentry_id)
    elif how == "unloaded":
        assert await hass.config_entries.async_unload(entry.entry_id)
    else:
        await board.close()
    await until(lambda: running_ffmpeg() == 0)


async def test_pause_and_resume(player, site, monkeypatch):
    m = await player.play(site.make_url("/radio"))
    r = await player.open(m)
    await r.content.readexactly(SECOND)
    await player.says(m, "playing", 1000)
    await player.call("media_pause")
    await player.message("pause")
    assert player.now.state == "paused" and running_ffmpeg() == 1
    await player.call("media_play")
    await player.message("resume")
    assert player.now.state == "playing"
    # A very long pause keeps nothing busy; then it starts again with a new stream.
    monkeypatch.setattr(module, "MAX_PAUSE", 0.05)
    await player.call("media_pause")
    await player.message("pause")
    await until(lambda: running_ffmpeg() == 0)
    assert player.now.state == "paused"
    await player.says(m, "finished")  # of the old stream
    assert player.now.state == "paused"
    await player.call("media_play")
    new = await player.message("play")
    assert new["id"] != m["id"] and (await player.open(new)).status == 200


async def test_the_music_survives_a_lost_websocket(player, board, site):
    m = await player.play(site.make_url("/radio"))
    r = await player.open(m)
    await board.close()
    await until(lambda: player.now.state == "unavailable")
    await r.content.readexactly(3 * SECOND)
    await board.connect()
    await board.enter()
    await player.says(m, "playing", 3000)
    assert player.now.state == "playing" and player.now.attributes["media_position"] == 3


async def test_announcement_then_the_music_goes_on(player, site):
    m = await player.play(site.make_url("/radio"), extra={"metadata": {"title": "Radio"}})
    await player.says(m, "playing", 1000)
    a = await player.play(site.make_url("/track.mp3"), announce=True)
    await player.says(a, "finished")
    resumed = await player.message("play")
    assert resumed["title"] == "Radio"
    # If it was paused it stays paused.
    await player.says(resumed, "playing")
    await player.call("media_pause")
    await player.message("pause")
    a = await player.play(site.make_url("/track.mp3"), announce=True)
    await player.says(a, "finished")
    assert player.now.state == "paused" and player.now.attributes["media_title"] == "Radio"


async def test_queue_and_next(player, site, monkeypatch):
    track = str(site.make_url("/track.mp3"))
    first = await player.play(track)
    for title, mode in (("B", "add"), ("C", "add"), ("A", "next")):
        extra = {"metadata": {"title": title}}
        await player.call("play_media", media_content_id=track, media_content_type="music", enqueue=mode, extra=extra)
    await player.says(first, "finished")
    second = await player.message("play")
    assert player.now.attributes["supported_features"] & MediaPlayerEntityFeature.NEXT_TRACK
    await player.call("media_next_track")
    assert (second["title"], (await player.message("play"))["title"]) == ("A", "B")
    await player.play(track, enqueue="replace")
    assert not player.now.attributes["supported_features"] & MediaPlayerEntityFeature.NEXT_TRACK


async def test_volume(player, board):
    await board.send("volume", percent=35)
    await until(lambda: player.now.attributes.get("volume_level") == 0.35)
    await player.call("volume_set", volume_level=0.5)
    assert await board.receive(3) == {"type": "volume", "percent": 50}
    await player.call("volume_up")
    assert await board.receive(3) == {"type": "volume", "percent": 55}


async def test_play_some_music(player, site):
    """With nothing paused the last choice starts again; if there never was one, it says so."""
    with pytest.raises(HomeAssistantError, match="first choose"):
        await player.call("media_play")
    await player.play(site.make_url("/radio"), extra={"metadata": {"title": "Radio"}})
    await player.call("media_stop")
    await player.message("stop")
    await player.call("media_play")
    assert (await player.message("play"))["title"] == "Radio"


async def test_a_full_queue(player, site, entry, board):
    await player.play(site.make_url("/radio"))
    music = entry.runtime_data.player(board.id)
    music.queue.extend([music.track] * module.MAX_QUEUE)
    with pytest.raises(ServiceValidationError, match="full"):
        await player.call(
            "play_media", media_content_id=str(site.make_url("/radio")), media_content_type="music", enqueue="add"
        )

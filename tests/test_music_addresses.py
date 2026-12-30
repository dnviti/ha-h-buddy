"""The music and the addresses: what ffmpeg can reach on the home network."""

# ruff: noqa: F811

from __future__ import annotations

import asyncio

from aiohttp import web
from aiohttp.test_utils import TestServer
import pytest
from test_music import PLAYER, player, site  # noqa: F401

from custom_components.h_buddy import music_proxy
from homeassistant.components.media_source import PlayMedia
from homeassistant.exceptions import HomeAssistantError, ServiceValidationError


async def test_home_addresses_only_from_who_may(player, site, speaker_user, hass_admin_user):
    relay = site.make_url("/relay/0?turn=on")
    m = await player.play(relay, speaker_user)
    assert (await player.open(m)).status == 502 and site.asked == []
    # An administrator can point to a service at home, for example Music Assistant.
    m = await player.play(site.make_url("/track.mp3"), hass_admin_user)
    assert (await player.open(m)).status == 200 and site.asked == ["/track.mp3"]


@pytest.mark.parametrize(
    "address",
    [
        *("file:///etc/passwd", "/api/config", "/api/states", "/media/../api/states", "concat:a|b", "ftp://x/y"),
        *("rtsp://x/y", "data:audio/wav;base64,AAAA", ""),
    ],
)
async def test_addresses_that_never_pass(player, hass_admin_user, address):
    with pytest.raises((ServiceValidationError, HomeAssistantError)):
        await player.call("play_media", hass_admin_user, media_content_id=address, media_content_type="music")


@pytest.mark.parametrize("how", ["redirect", "playlist"])
async def test_a_source_does_not_lead_into_the_home(player, site, hass_admin_user, how):
    """The accepted radio tries to send ffmpeg to a switch."""
    relay = str(site.make_url("/relay/0?turn=on"))

    async def bad(_request):
        if how == "redirect":
            raise web.HTTPFound(relay)
        text = f"#EXTM3U\n#EXT-X-TARGETDURATION:2\n#EXTINF:2,\n{relay}\n#EXTINF:2,\nfile:///etc/passwd\n#EXT-X-ENDLIST\n"
        return web.Response(text=text, content_type="application/vnd.apple.mpegurl")

    app = web.Application()
    app.add_routes([web.get("/list.m3u8", bad)])
    async with TestServer(app, host="127.0.0.1") as other:
        m = await player.play(other.make_url("/list.m3u8"), hass_admin_user)
        assert (await player.open(m)).status == 502
    assert site.asked == []


@pytest.fixture
def source(monkeypatch):
    """What a source of Home Assistant answers: `source["url"]`."""
    data = {}

    async def resolve(_hass, _content, entity_id):
        assert entity_id == PLAYER
        return PlayMedia(str(data["url"]), "audio/mpeg")

    monkeypatch.setattr("homeassistant.components.media_source.async_resolve_media", resolve)
    return data


@pytest.fixture
async def names(monkeypatch):
    """A fake DNS: to each name its IP addresses."""
    data = {}
    loop = asyncio.get_running_loop()
    real = loop.getaddrinfo

    async def resolve(name, port, **options):
        if name not in data:
            return await real(name, port, **options)
        return [(2, 1, 6, "", (ip, port)) for ip in data[name]]

    monkeypatch.setattr(loop, "getaddrinfo", resolve)
    return data


@pytest.mark.parametrize("where", ["dlna_dms/nas/1", "jellyfin/1", "system_bridge/1"])
async def test_a_home_source(player, site, source, speaker_user, where):
    """A media server added to Home Assistant is fine for everybody, even if it is at home."""
    source["url"] = site.make_url("/track.mp3")
    m = await player.play(f"media-source://{where}", speaker_user)
    assert (await player.open(m)).status == 200
    assert player.now.attributes["media_content_id"] == f"media-source://{where}"


@pytest.mark.parametrize("name", ["127.0.0.1", "radio.example", "nas.local"])
@pytest.mark.parametrize("who", ["user", "automation", "administrator"])
async def test_a_public_list_stays_on_the_internet(player, site, source, names, speaker_user, hass_admin_user, name, who):
    names.update({"radio.example": ["127.0.0.1"], "nas.local": ["127.0.0.1"]})
    source["url"] = f"http://{name}:{site.port}/relay/0?turn=on"
    user = {"user": speaker_user, "automation": None, "administrator": hass_admin_user}[who]
    m = await player.play("media-source://radio_browser/x", user)
    assert (await player.open(m)).status == 502 and site.asked == []


@pytest.mark.parametrize("path", ["/api/states", "/api/webhook/x", "/media/%2e%2e/api/states"])
async def test_a_station_that_points_to_home_assistant(hass, player, source, path):
    """It would be signed: the path is checked even if the address comes from a source."""
    hass.config.internal_url = "http://10.0.0.5:8123"
    source["url"] = hass.config.internal_url + path
    with pytest.raises(ServiceValidationError, match="only media files"):
        await player.play("media-source://radio_browser/x")


@pytest.mark.parametrize("before", ["8.8.8.8", "127.0.0.1"])
async def test_an_internet_name_does_not_become_a_home_one(player, site, names, before):
    """The automation accepted a radio, then the name changes: when it is opened, or the time after."""
    names["radio.example"] = [before]
    m = await player.play(f"http://radio.example:{site.port}/relay/0?turn=on")
    names["radio.example"] = ["127.0.0.1"]
    assert (await player.open(m)).status == 502
    await player.call("media_stop")
    await player.message("stop")
    await player.call("media_play")
    assert (await player.open(await player.message("play"))).status == 502 and site.asked == []


async def test_a_home_name_is_valid_for_the_ip_of_that_time(player, site, names):
    names["nas.local"] = ["127.0.0.1"]
    m = await player.play(f"http://nas.local:{site.port}/track.mp3")
    assert (await player.open(m)).status == 200 and site.asked == ["/track.mp3"]
    m = await player.play(f"http://nas.local:{site.port}/track.mp3")
    names["nas.local"] = ["127.0.0.2"]
    assert (await player.open(m)).status == 502 and site.asked == ["/track.mp3"]


@pytest.mark.parametrize(
    ("address", "expected"),
    [
        *(("8.8.8.8", True), ("10.0.0.1", False), ("127.0.0.1", False), ("169.254.169.254", False)),
        *(("100.64.0.1", False), ("::1", False), ("::ffff:10.0.0.1", False), ("64:ff9b::c0a8:101", False)),
        *(("fd00::1", False), ("2606:4700:4700::1111", True), ("224.0.0.1", False), ("0.0.0.0", False)),
    ],
)
def test_public(address, expected):
    assert music_proxy.is_public(address) is expected


async def test_a_public_name_that_points_into_the_home(monkeypatch, site):
    """The real address counts, and one at home is enough."""

    async def resolve(_name, port, **_k):
        return [(2, 1, 6, "", ("8.8.8.8", port)), (2, 1, 6, "", ("127.0.0.1", port))]

    monkeypatch.setattr(asyncio.get_running_loop(), "getaddrinfo", resolve)
    with pytest.raises(music_proxy.Refused):
        await music_proxy.MusicProxy(frozenset())._connect(("radio.example", site.port))

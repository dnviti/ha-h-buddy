"""The two doors of the speaker: the link and the music. They are the only ones without the login of Home Assistant."""

from __future__ import annotations

from ipaddress import ip_address

from aiohttp import web

from homeassistant.components.http import KEY_HASS, HomeAssistantView
from homeassistant.core import HomeAssistant, callback
from homeassistant.helpers.network import is_cloud_connection
from homeassistant.util.network import is_local

from .const import DOMAIN, LINK_PATH, MUSIC_PATH
from .link import Link
from .speakers import Speakers

MAX_STRANGERS = 12
MAX_PER_ADDRESS = 4


@callback
def _is_from_home(request: web.Request) -> bool:
    """The boards are at home. Whoever comes from the internet stops here, before taking a place."""
    try:
        return is_local(ip_address(request.remote or "")) and not is_cloud_connection(request.app[KEY_HASS])
    except ValueError:
        return False


@callback
def _speakers(request: web.Request) -> Speakers | None:
    entries = request.app[KEY_HASS].config_entries.async_loaded_entries(DOMAIN)
    return entries[0].runtime_data if entries else None


class LinkView(HomeAssistantView):
    """The key travels in the first message, never in the address."""

    url = LINK_PATH
    name = f"api:{DOMAIN}:link"
    requires_auth = False

    def __init__(self) -> None:
        """Links that have not shown a key yet, by address."""
        self.strangers: dict[str, int] = {}

    async def get(self, request: web.Request) -> web.StreamResponse:
        """From here on the WebSocket speaks."""
        if not _is_from_home(request):
            return web.Response(status=403)
        if (speakers := _speakers(request)) is None:
            return web.Response(status=503)
        address = request.remote or ""
        if sum(self.strangers.values()) >= MAX_STRANGERS or self.strangers.get(address, 0) >= MAX_PER_ADDRESS:
            return web.Response(status=429)
        self.strangers[address] = self.strangers.get(address, 0) + 1
        link = Link(speakers, request, lambda: self._known(address))
        try:
            return await link.async_serve()
        finally:
            link.free_place()

    @callback
    def _known(self, address: str) -> None:
        self.strangers[address] -= 1
        if not self.strangers[address]:
            del self.strangers[address]


class MusicView(HomeAssistantView):
    """The PCM of a track, for the board that received the token."""

    url = MUSIC_PATH + "/{stream_id:[A-Za-z0-9_-]{1,64}}"
    name = f"api:{DOMAIN}:music"
    requires_auth = False

    async def get(self, request: web.Request, stream_id: str) -> web.StreamResponse:
        """The token is in a header: addresses end up in logs."""
        if not _is_from_home(request):
            return web.Response(status=403)
        speakers = _speakers(request)
        if speakers is None or (player := speakers.player_of(stream_id)) is None:
            return web.Response(status=403)
        return await player.async_serve(request, stream_id, request.headers.get("X-Token", ""))


@callback
def async_register_views(hass: HomeAssistant) -> None:
    """Views cannot be removed: this is called once, not at every setup of the entry."""
    hass.http.register_view(LinkView())
    hass.http.register_view(MusicView())

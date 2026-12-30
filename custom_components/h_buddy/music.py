"""The music of a speaker: what plays, the conversion with ffmpeg and the stream to the board.

The board asks for the audio on a connection of its own, with a token that works once. The board sets the pace: if it stops
reading, ffmpeg and the source stop too. There is at most one ffmpeg for each board, and it always ends with its stream.
"""

from __future__ import annotations

import asyncio
from collections import deque
from collections.abc import Callable
import contextlib
from dataclasses import dataclass, field, replace
from datetime import datetime
import hmac
import logging
import os
import secrets
import socket
from typing import TYPE_CHECKING, Any

from aiohttp import web

from homeassistant.components.ffmpeg import get_ffmpeg_manager
from homeassistant.core import callback
from homeassistant.exceptions import HomeAssistantError
from homeassistant.util import dt as dt_util

from .const import DOMAIN
from .music_proxy import Destination, MusicProxy

if TYPE_CHECKING:
    from .speakers import Speakers

_LOGGER = logging.getLogger(__name__)

SAMPLE_RATE = 48_000
CHANNELS = 2
TOKEN_LIFE = 60
# The board can disappear for a moment: the music travels on another connection and goes on.
RETURN_TIMEOUT = 60
MAX_PAUSE = 1800
SOURCE_TIMEOUT = 25
CHUNK = 16_384
# On top of what the board already has: about half a second. Without a limit Linux would keep a lot ready.
SEND_BUFFER = 65_536
MAX_QUEUE = 100
MAX_LABEL = 120
# The states the board can declare; the player adds "idle".
BOARD_STATES = frozenset({"loading", "playing", "paused", "finished", "error"})
PROTOCOLS = "http,https,httpproxy,tls,tcp,crypto"


@dataclass(frozen=True)
class Track:
    """An address that has already been accepted."""

    url: str = field(repr=False)
    # The only IP addresses of the home network ffmpeg can reach, fixed when the track was accepted.
    allowed: frozenset[Destination]
    # What was asked for, before it was resolved and signed.
    content_id: str
    content_type: str
    title: str = ""
    artist: str = ""
    announcement: bool = False
    # Only the files of Home Assistant go on from the middle; a radio starts again from now.
    resumable: bool = False
    start_s: float = 0


@dataclass(eq=False)
class Stream:
    """A track offered to the board, once."""

    track: Track
    id: str = field(default_factory=lambda: secrets.token_urlsafe(16))
    token: str = field(default_factory=lambda: secrets.token_urlsafe(32), repr=False)
    # Until when the token is valid.
    expires: float = 0
    used: bool = False
    task: asyncio.Task[None] | None = None


class MusicPlayer:
    """The player of one board."""

    def __init__(self, speakers: Speakers, id_: str) -> None:
        self._speakers = speakers
        self._hass = speakers.hass
        self._id = id_
        # idle, loading, playing, paused
        self.state = "idle"
        self.track: Track | None = None
        self.volume: int | None = None
        self.position = 0.0
        self.position_at: datetime | None = None
        self.queue: deque[Track] = deque(maxlen=MAX_QUEUE)
        self.stream: Stream | None = None
        # What an announcement interrupted, and if it was paused.
        self._interrupted: tuple[Track, bool] | None = None
        self._deadline: asyncio.TimerHandle | None = None
        self._return: asyncio.TimerHandle | None = None

    # --- Commands of Home Assistant ---------------------------------------

    async def async_play(self, track: Track) -> None:
        """Now. An announcement then puts back what was there."""
        if not track.announcement:
            self._interrupted = None
        elif self.track is not None and not self.track.announcement and self.state != "idle":
            self._interrupted = self._from_here(), self.state == "paused"
        await self._async_start(track)

    async def async_next(self) -> None:
        """The next one in the queue."""
        if not self.queue:
            raise HomeAssistantError(translation_domain=DOMAIN, translation_key="queue_empty")
        self._interrupted = None
        await self._async_start(self.queue.popleft())

    async def async_pause(self) -> None:
        """The board stops reading; after a while the stream is closed, but the position stays."""
        if self.state not in ("loading", "playing") or self.stream is None:
            return
        await self._async_send("pause")
        self._mark(self._now(), "paused")
        self._in(MAX_PAUSE, self._detach)

    async def async_resume(self) -> bool:
        """False if nothing is paused."""
        if self.state != "paused" or self.track is None:
            return False
        if self.stream is None:
            await self._async_start(self._from_here())
            return True
        await self._async_send("resume")
        self._in(None)
        self._mark(self.position, "playing")
        return True

    async def async_stop(self) -> None:
        """The end, of the queue too."""
        self.queue.clear()
        self._interrupted = None
        try:
            await self._async_send("stop")
        finally:
            self._finish()

    async def async_set_volume(self, percent: int) -> None:
        """The one chosen by the person: the board sends the same one back."""
        await self._speakers.async_send(self._id, "volume", percent=percent)
        self.volume = percent
        self._notify()

    # --- From the board ---------------------------------------------------

    @callback
    def board_state(self, id_: str, state: str, position_ms: int) -> None:
        """An old id no longer counts."""
        if self.stream is None or not hmac.compare_digest(self.stream.id.encode(), id_.encode()):
            return
        if state in ("finished", "error"):
            if state == "error":
                _LOGGER.warning("H-Buddy %s could not play a track", self._id)
            self._hass.async_create_background_task(self._async_after(), "h_buddy music")
            return
        if state == "playing" and self.state == "paused":
            self._in(None)
        if state == "paused" and self.state != "paused":
            # Stopped from its page: the same limit applies.
            self._in(MAX_PAUSE, self._detach)
        self._mark(self.stream.track.start_s + position_ms / 1000, state)

    @callback
    def board_volume(self, percent: int) -> None:
        """Changed by hand, or told after the login."""
        self.volume = percent
        self._notify()

    @callback
    def connected(self) -> None:
        """The board came back in time: it will say what it is playing."""
        if self._return is not None:
            self._return.cancel()
            self._return = None

    @callback
    def disconnected(self) -> None:
        """The music goes on for a while."""
        self.connected()
        if self.stream is not None:
            self._return = self._hass.loop.call_later(RETURN_TIMEOUT, self._detach)

    @callback
    def close(self) -> None:
        """The board was revoked, or the integration stops."""
        self.connected()
        self.queue.clear()
        self._interrupted = None
        self._finish()

    # --- State ------------------------------------------------------------

    def _now(self) -> float:
        if self.state == "playing" and self.position_at is not None:
            return self.position + (dt_util.utcnow() - self.position_at).total_seconds()
        return self.position

    def _from_here(self) -> Track:
        return replace(self.track, start_s=self._now() if self.track.resumable else 0)

    @callback
    def _mark(self, position: float, state: str) -> None:
        self.position, self.position_at, self.state = position, dt_util.utcnow(), state
        self._notify()

    @callback
    def _notify(self) -> None:
        self._speakers.notify(self._id)

    @callback
    def _in(self, seconds: float | None, action: Callable[[], None] | None = None) -> None:
        """One deadline at a time."""
        if self._deadline is not None:
            self._deadline.cancel()
            self._deadline = None
        if seconds is not None:
            self._deadline = self._hass.loop.call_later(seconds, action)

    @callback
    def _close_stream(self) -> None:
        self._in(None)
        stream, self.stream = self.stream, None
        if stream is not None and stream.task is not None:
            stream.task.cancel()

    @callback
    def _detach(self) -> None:
        """The pause is too long or the board is gone: ffmpeg is closed, the position stays."""
        position = self._now()
        self._close_stream()
        self._mark(position, "paused")

    @callback
    def _finish(self) -> None:
        self._close_stream()
        self.track = None
        self._mark(0, "idle")

    async def _async_send(self, action: str, **data: Any) -> None:
        await self._speakers.async_send(self._id, "music", action=action, **data)

    async def _async_start(self, track: Track) -> None:
        self._close_stream()
        self.track = track
        self.stream = stream = Stream(track, expires=self._hass.loop.time() + TOKEN_LIFE)
        self._mark(track.start_s, "loading")
        self._in(TOKEN_LIFE, self._expired)
        try:
            await self._async_send(
                "play",
                id=stream.id,
                token=stream.token,
                title=track.title[:MAX_LABEL],
                artist=track.artist[:MAX_LABEL],
                rate=SAMPLE_RATE,
                channels=CHANNELS,
            )
        except HomeAssistantError:
            if self.stream is stream:
                self._finish()
            raise

    @callback
    def _expired(self) -> None:
        _LOGGER.warning("H-Buddy %s did not ask for the music in time", self._id)
        self._finish()

    async def _async_after(self) -> None:
        """The track is over: what was there before the announcement, or the next one in the queue."""
        interrupted, self._interrupted = self._interrupted, None
        try:
            if interrupted is not None:
                track, paused = interrupted
                if paused:
                    self._close_stream()
                    self.track = track
                    self._mark(track.start_s, "paused")
                else:
                    await self._async_start(track)
            elif self.queue and not self.track.announcement:
                await self._async_start(self.queue.popleft())
            else:
                self._finish()
        except HomeAssistantError as err:
            _LOGGER.debug("Music not resumed: %s", err)

    # --- To the board -----------------------------------------------------

    async def async_serve(self, request: web.Request, id_: str, token: str) -> web.StreamResponse:
        """The PCM of the track, once."""
        stream = self.stream
        if (
            stream is None
            or stream.used
            or self._hass.loop.time() > stream.expires
            or not hmac.compare_digest(stream.id.encode(), id_.encode())
            or not hmac.compare_digest(stream.token.encode(), token.encode())
        ):
            return web.Response(status=403)
        stream.used = True
        if self.state == "loading":
            self._in(None)
        response = web.StreamResponse(
            headers={
                "Content-Type": "application/octet-stream",
                "Cache-Control": "no-store, no-transform",
                # A proxy in front of Home Assistant must not pile up the music in place of the board.
                "X-Accel-Buffering": "no",
            }
        )
        # A task of its own: it can be stopped from here without touching the server, and it ends with Home Assistant.
        stream.task = self._hass.async_create_background_task(
            self._async_convert(request, response, stream.track), "h_buddy music"
        )
        try:
            await stream.task
        except asyncio.CancelledError:
            if not stream.task.cancelled():
                # The reader is the one who left.
                stream.task.cancel()
                raise
            if request.transport is not None:
                request.transport.abort()
        except ConnectionError:
            _LOGGER.debug("H-Buddy left the music")
        return response if response.prepared else web.Response(status=502)

    async def _async_convert(self, request: web.Request, response: web.StreamResponse, track: Track) -> None:
        async with MusicProxy(track.allowed) as proxy:
            process = await self._async_ffmpeg(track, proxy)
            try:
                try:
                    async with asyncio.timeout(SOURCE_TIMEOUT):
                        chunk = await process.stdout.read(CHUNK)
                except TimeoutError:
                    chunk = b""
                if not chunk:
                    _LOGGER.warning("The source of the music does not open or has no audio")
                    return
                await response.prepare(request)
                if (connection := request.transport.get_extra_info("socket")) is not None:
                    connection.setsockopt(socket.SOL_SOCKET, socket.SO_SNDBUF, SEND_BUFFER)
                request.transport.set_write_buffer_limits(high=SEND_BUFFER // 2)
                while chunk:
                    await response.write(chunk)
                    chunk = await process.stdout.read(CHUNK)
                if await process.wait():
                    # Broken off half way: if the body ended well it would look finished.
                    request.transport.abort()
                    return
                await response.write_eof()
            finally:
                if process.returncode is None:
                    with contextlib.suppress(ProcessLookupError):
                        process.kill()
                    # Collects the process even while this is being cancelled.
                    self._hass.async_create_background_task(process.wait(), "h_buddy ffmpeg")

    async def _async_ffmpeg(self, track: Track, proxy: str) -> asyncio.subprocess.Process:
        seek = ("-ss", f"{track.start_s:.2f}") if track.start_s else ()
        # All the traffic goes through the proxy, redirects and playlists too; the files of the computer are not an allowed
        # protocol.
        environment = {n: os.environ[n] for n in ("PATH", "LD_LIBRARY_PATH") if n in os.environ} | {"http_proxy": proxy}
        try:
            return await asyncio.create_subprocess_exec(
                get_ffmpeg_manager(self._hass).binary,
                *("-hide_banner", "-loglevel", "error", "-nostdin", "-protocol_whitelist", PROTOCOLS),
                *("-reconnect", "1", "-reconnect_streamed", "1", "-reconnect_delay_max", "5"),
                *("-rw_timeout", "20000000", *seek, "-i", track.url),
                *("-map", "0:a:0", "-vn", "-sn", "-dn", "-ac", str(CHANNELS), "-ar", str(SAMPLE_RATE)),
                *("-f", "s16le", "pipe:1"),
                stdin=asyncio.subprocess.DEVNULL,
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.DEVNULL,
                env=environment,
                limit=CHUNK,
            )
        except (OSError, ValueError) as err:
            raise ConnectionError("ffmpeg does not start") from err

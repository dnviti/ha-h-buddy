"""The speaker as a player of Home Assistant: music, radio, announcements."""

from __future__ import annotations

from typing import Any

import yarl

from homeassistant.components import media_source
from homeassistant.components.media_player import (
    ATTR_MEDIA_ANNOUNCE,
    ATTR_MEDIA_ENQUEUE,
    ATTR_MEDIA_EXTRA,
    BrowseMedia,
    MediaPlayerDeviceClass,
    MediaPlayerEnqueue,
    MediaPlayerEntity,
    MediaPlayerEntityFeature as Feature,
    MediaPlayerState,
    async_process_play_media_url,
)
from homeassistant.core import HomeAssistant
from homeassistant.exceptions import HomeAssistantError, ServiceValidationError
from homeassistant.helpers.entity_platform import AddConfigEntryEntitiesCallback
from homeassistant.helpers.network import is_hass_url
from homeassistant.helpers.restore_state import ExtraStoredData, RestoredExtraData, RestoreEntity

from .const import DOMAIN
from .entity import ConnectedSpeakerEntity, add_now_and_later
from .music import Track
from .music_proxy import Destination, async_home_addresses, is_home_name, parse_destination
from .speakers import HBuddyConfigEntry, Speakers

STATES = {
    "idle": MediaPlayerState.IDLE,
    "loading": MediaPlayerState.BUFFERING,
    "playing": MediaPlayerState.PLAYING,
    "paused": MediaPlayerState.PAUSED,
}
# Of Home Assistant only audio is played, not any API: its addresses are signed with its permissions.
AUDIO_PATHS = ("/media/", "/local/", "/api/tts_proxy/", "/api/assist_satellite/static/")
# The sources of Home Assistant that lead to another device at home: whoever added them chose it. A radio taken from a
# public list, where anybody writes, stays on the internet.
HOME_SOURCES = frozenset({"dlna_dms", "jellyfin", "system_bridge"})
FEATURES = (
    Feature.PLAY_MEDIA | Feature.PLAY | Feature.PAUSE | Feature.STOP | Feature.VOLUME_SET | Feature.VOLUME_STEP
    | Feature.MEDIA_ANNOUNCE | Feature.MEDIA_ENQUEUE | Feature.BROWSE_MEDIA
)  # fmt: skip


async def async_setup_entry(
    hass: HomeAssistant, entry: HBuddyConfigEntry, async_add_entities: AddConfigEntryEntitiesCallback
) -> None:
    """One for each speaker."""
    add_now_and_later(hass, entry, async_add_entities, Player)


def _invalid(key: str) -> ServiceValidationError:
    return ServiceValidationError(translation_domain=DOMAIN, translation_key=key)


class Player(ConnectedSpeakerEntity, MediaPlayerEntity, RestoreEntity):
    """It is called like the speaker."""

    _attr_name = None
    _attr_device_class = MediaPlayerDeviceClass.SPEAKER
    _attr_volume_step = 0.05

    def __init__(self, speakers: Speakers, id_: str) -> None:
        """The music outlives the entity: it stays with the board."""
        super().__init__(speakers, id_, "player")
        self._music = speakers.player(id_)
        # The last thing chosen by a person: "play some music" starts again from here.
        self._last: dict[str, Any] | None = None

    async def async_added_to_hass(self) -> None:
        """After a restart it remembers the last choice, it does not start by itself."""
        await super().async_added_to_hass()
        if data := await self.async_get_last_extra_data():
            self._last = data.as_dict().get("last")

    @property
    def extra_restore_state_data(self) -> ExtraStoredData:
        """Only for Home Assistant, it is not an attribute."""
        return RestoredExtraData({"last": self._last})

    # --- State ------------------------------------------------------------

    @property
    def state(self) -> MediaPlayerState:
        """The one told by the board."""
        return STATES[self._music.state]

    @property
    def supported_features(self) -> Feature:
        """Offer "next" only if there is something in the queue."""
        return FEATURES | Feature.NEXT_TRACK if self._music.queue else FEATURES

    @property
    def volume_level(self) -> float | None:
        """The chosen volume, never the one lowered while somebody speaks."""
        return None if self._music.volume is None else self._music.volume / 100

    @property
    def media_content_id(self) -> str | None:
        """What was asked for: this is how Music Assistant recognises its stream."""
        return self._music.track.content_id if self._music.track else None

    @property
    def media_content_type(self) -> str | None:
        """What it was called by who asked for it."""
        return self._music.track.content_type if self._music.track else None

    @property
    def media_title(self) -> str | None:
        """Title, if known."""
        return self._music.track.title or None if self._music.track else None

    @property
    def media_artist(self) -> str | None:
        """Artist, if known."""
        return self._music.track.artist or None if self._music.track else None

    @property
    def media_position(self) -> int | None:
        """Seconds played."""
        return int(self._music.position) if self._music.track else None

    @property
    def media_position_updated_at(self) -> Any:
        """When the board told the position."""
        return self._music.position_at if self._music.track else None

    # --- Commands ---------------------------------------------------------

    async def async_play_media(self, media_type: str, media_id: str, **kwargs: Any) -> None:
        """A source of Home Assistant, an address, an announcement."""
        metadata = (kwargs.get(ATTR_MEDIA_EXTRA) or {}).get("metadata")
        metadata = metadata if isinstance(metadata, dict) else {}
        choice = {
            "content_id": media_id,
            "content_type": str(media_type),
            "title": str(metadata.get("title") or ""),
            "artist": str(metadata.get("artist") or ""),
        }
        announcement = bool(kwargs.get(ATTR_MEDIA_ANNOUNCE))
        track = await self._async_track(choice, await self._async_is_trusted(), announcement)
        queue = self._music.queue
        mode = kwargs.get(ATTR_MEDIA_ENQUEUE)
        if announcement:
            await self._music.async_play(track)
            return
        # With the IP addresses of now: who plays it again may not be who chose it.
        self._last = {**choice, "allowed": [list(d) for d in track.allowed]}
        if self._music.state != "idle" and mode in (MediaPlayerEnqueue.ADD, MediaPlayerEnqueue.NEXT):
            if len(queue) == queue.maxlen:
                raise _invalid("queue_full")
            queue.append(track) if mode == MediaPlayerEnqueue.ADD else queue.appendleft(track)
            self.async_write_ha_state()
            return
        if mode != MediaPlayerEnqueue.PLAY:
            queue.clear()
        await self._music.async_play(track)

    async def _async_is_trusted(self) -> bool:
        """Can give an address of the home network: an administrator, or an automation written by one."""
        if self._context is None or self._context.user_id is None:
            return True
        user = await self.hass.auth.async_get_user(self._context.user_id)
        return user is not None and user.is_admin

    async def _async_track(
        self,
        choice: dict[str, Any],
        trusted: bool,
        announcement: bool = False,
        already_allowed: frozenset[Destination] | None = None,
    ) -> Track:
        """Check and resolve. The home network is open only to Home Assistant, a home source or who may point to it."""
        url = content_id = choice["content_id"]
        home_source = False
        if from_source := media_source.is_media_source_id(url):
            source = yarl.URL(url).host
            url = (await media_source.async_resolve_media(self.hass, url, self.entity_id)).url
            home_source = source in HOME_SOURCES
        ours = url.startswith("/") or is_hass_url(self.hass, url)
        if ours:
            # For whoever gave it, radio stations too: the address is signed below.
            path = yarl.URL(url).path
            if not path.startswith(AUDIO_PATHS) or ".." in path:
                raise _invalid("only_media_files")
            url = async_process_play_media_url(self.hass, url)
        try:
            parse_destination(url)
        except ValueError as err:
            raise _invalid("invalid_address") from err
        allowed: frozenset[Destination] = frozenset()
        if not from_source and not ours and already_allowed is not None:
            allowed = already_allowed
        elif ours or home_source or (not from_source and trusted and is_home_name(url)):
            allowed = await async_home_addresses(url)
        return Track(
            url,
            allowed,
            content_id,
            choice["content_type"],
            choice["title"],
            choice["artist"],
            announcement,
            ours and yarl.URL(url).path.startswith("/media/"),
        )

    async def async_media_play(self) -> None:
        """Resume, or play again the last thing listened to."""
        if self._music.state in ("loading", "playing") or await self._music.async_resume():
            return
        if self._last is None:
            raise HomeAssistantError(translation_domain=DOMAIN, translation_key="nothing_to_play")
        allowed = frozenset((str(ip), int(port)) for ip, port in self._last["allowed"])
        await self._music.async_play(await self._async_track(self._last, False, already_allowed=allowed))

    async def async_media_pause(self) -> None:
        """The board keeps the position."""
        await self._music.async_pause()

    async def async_media_stop(self) -> None:
        """Stop and empty the queue."""
        await self._music.async_stop()

    async def async_media_next_track(self) -> None:
        """The next one in the queue."""
        await self._music.async_next()

    async def async_set_volume_level(self, volume: float) -> None:
        """From 0 to 1."""
        await self._music.async_set_volume(round(volume * 100))

    async def async_browse_media(
        self, media_content_type: str | None = None, media_content_id: str | None = None
    ) -> BrowseMedia:
        """The sources of Home Assistant that have audio."""
        return await media_source.async_browse_media(
            self.hass, media_content_id, content_filter=lambda item: item.media_content_type.startswith("audio/")
        )

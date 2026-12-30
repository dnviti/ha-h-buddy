"""Constants of the H-Buddy integration."""

from __future__ import annotations

from typing import Final

DOMAIN: Final = "h_buddy"
# The product name, as people read it.
NAME: Final = "H-Buddy"

SUBENTRY_SPEAKER: Final = "speaker"

# The data of a paired speaker, kept in its config subentry. Its unique id is the MAC address.
CONF_FINGERPRINT: Final = "fingerprint"
CONF_USER_ID: Final = "user_id"
CONF_ASSISTANT: Final = "assistant"
CONF_PIPELINE: Final = "pipeline"
CONF_PERMISSIONS: Final = "permissions"

# The assistant that comes with this integration, and the pipeline that follows the choice made in Home Assistant.
ASSIST: Final = "assist"
PREFERRED: Final = "preferred"

LINK_PATH: Final = "/api/h_buddy/link"
MUSIC_PATH: Final = "/api/h_buddy/music"

"""The test plugin follows Home Assistant 2026.10: this adapts it to 2026.12."""

import homeassistant  # noqa: F401  must be imported before the plugin: it replaces httpx
from homeassistant.components import logger
from homeassistant.components.logger import helpers

logger._clear_logger_overwrites = helpers._clear_logger_overwrites

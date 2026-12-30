"""The messages of the board, checked field by field.

An unknown field is ignored: for example `voice`, reserved for a future voiceprint, which today is not used, not kept and not
passed on.
"""

from __future__ import annotations

import json
import re
from typing import Any

# The MAC address identifies the board, it does not authenticate it: the proof is the key.
MAC = re.compile(r"[0-9a-f]{2}(:[0-9a-f]{2}){5}")
MAX_NUMBER = 2**31
# What the board shows on its page. Its buffer holds 2300 bytes for a whole message.
MAX_SHOWN = 600
MAX_SHOWN_BYTES = 2000
# The codes of the dialogue in the protocol. The board gets `service` for anything else.
_CODES = frozenset(
    {
        "agent_interrupted",
        "board_stalled",
        "busy",
        "configuration_missing",
        "conversation_busy",
        "different_certificate",
        "internal_error",
        "interrupted",
        "invalid_answer",
        "invalid_key",
        "invalid_request",
        "key_missing",
        "listening_unavailable",
        "model_error",
        "model_not_allowed",
        "not_found",
        "permissions_changed",
        "service_unreachable",
        "silence",
        "spending_limit",
        "timeout",
        "too_many_questions",
        "voice_unavailable",
        "wrong_token",
    }
)


class InvalidMessage(Exception):
    """The board sent something that is not in the protocol."""


def board_code(code: str) -> str:
    """The code of the protocol for an error of the assistant."""
    return code if code in _CODES else "service"


def shown(text: str) -> str:
    """A text on one line, short enough for the page of the board."""
    text = " ".join(text.split())
    short = text[:MAX_SHOWN]
    while len(json.dumps(short, ensure_ascii=False).encode()) > MAX_SHOWN_BYTES:
        short = short[: len(short) * 9 // 10]
    return text if short == text else short[:-1] + "…"


def parse(text: str) -> dict[str, Any]:
    """A JSON object with its type."""
    try:
        data = json.loads(text)
    except (ValueError, RecursionError) as err:
        raise InvalidMessage from err
    if not isinstance(data, dict) or not isinstance(data.get("type"), str):
        raise InvalidMessage
    return data


def text_field(data: dict[str, Any], field: str, maximum: int) -> str:
    """A text on one line that is not empty."""
    value = data.get(field)
    if not isinstance(value, str) or not 0 < len(value) <= maximum or not value.isprintable():
        raise InvalidMessage
    return value


def mac_field(data: dict[str, Any]) -> str:
    """The `id`: the lower-case MAC address with colons."""
    if not MAC.fullmatch(id_ := text_field(data, "id", 17)):
        raise InvalidMessage
    return id_


def int_field(data: dict[str, Any], field: str, maximum: int = MAX_NUMBER) -> int:
    """An integer from zero up."""
    value = data.get(field)
    if type(value) is not int or not 0 <= value <= maximum:
        raise InvalidMessage
    return value


def bool_field(data: dict[str, Any], field: str) -> bool:
    """A real boolean, not a number."""
    if type(value := data.get(field)) is not bool:
        raise InvalidMessage
    return value

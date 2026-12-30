# Writing an assistant

Any integration can offer an assistant for H-Buddy. Add a module called `h_buddy.py` to it:

```python
from custom_components.h_buddy.backend import Answer, BackendError, Speaker


async def async_get_voice_backend(hass):
    """None while this integration is not ready."""
    entries = hass.config_entries.async_loaded_entries("my_assistant")
    return MyBackend(entries[0]) if entries else None


class MyBackend:
    id = "my_assistant"
    name = "My assistant"
    supported_permissions = frozenset({"commands", "internet"})

    async def async_open(self, speaker: Speaker):
        return MySession(speaker)


class MySession:
    async def async_transcribe(self, wav: bytes) -> str: ...
    async def async_ask(self, text: str) -> Answer: ...
    async def speech(self, answer: Answer):
        yield b"..."  # a whole MP3 or WAV file, once or more

    def block(self) -> None: ...
    def forget_pending(self) -> None: ...
    async def async_close(self) -> None: ...
```

Home Assistant loads the module only when H-Buddy is there, so neither integration requires the other. The assistant then appears in the settings of every speaker, with the switches listed in `supported_permissions`.

The exact contract is in the comments of [`backend.py`](../custom_components/h_buddy/backend.py). The rules that matter most:

- **Permissions:** call `speaker.permissions()` before every action, not once. If `speaker.closed` is true, nothing may start.
- **Identity:** act as `speaker.user`, so that the log of Home Assistant says who did it.
- **Confirmations:** put the exact question in `Answer.confirmation` and end `Answer.text` with it. H-Buddy calls `forget_pending()` unless the question was read to the end and the answer is spoken as its follow-up or typed on the page of the board. The question must not contain the words that confirm it: the microphone could hear them.
- **Cancellation:** when the task of `async_ask` is cancelled, stop the work and its cost.
- **Errors:** raise `BackendError(code, message)`. Use the codes of the [protocol](https://github.com/dnviti/h-buddy/blob/main/docs/protocol.md) and a message in the language of `speaker.language`.

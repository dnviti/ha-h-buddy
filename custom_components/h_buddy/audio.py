"""When a sentence ends, and the audio in the two formats that are needed.

The end of a sentence is found by what Home Assistant already has for Assist: microVAD and its segmenter. It runs here and
not on the board; the audio stays in memory.
"""

from __future__ import annotations

import asyncio
import contextlib
import struct

from homeassistant.components.assist_pipeline.audio_enhancer import MicroVadSpeexEnhancer
from homeassistant.components.assist_pipeline.vad import VoiceCommandSegmenter
from homeassistant.components.ffmpeg import get_ffmpeg_manager
from homeassistant.core import HomeAssistant

from .backend import BackendError
from .texts import async_error

SAMPLE_RATE = 16_000
BYTES_PER_SECOND = SAMPLE_RATE * 2
# microVAD works in steps of 10 milliseconds.
STEP = BYTES_PER_SECOND // 100
MAX_SECONDS = 15
# Nobody speaks: no point in keeping the microphone open to the end.
SPEECH_TIMEOUT = 7
# A plain "yes" is too short for the segmenter: after a question it is enough to have heard this, then a silence.
MIN_SPEECH = 0.1
SILENCE_AFTER_SHORT = 1.2
SPEECH_THRESHOLD = 0.5
CONVERSION_TIMEOUT = 20
# A part of an answer lasts less than a minute; beyond this something is wrong.
MAX_PART_SECONDS = 120


class Listener:
    """A sentence coming in. It keeps at most MAX_SECONDS of audio, whatever the board sends."""

    def __init__(self, reply: bool = False) -> None:
        """With `reply` a "yes" or a "no" is expected, which can be very short."""
        self._vad = MicroVadSpeexEnhancer(auto_gain=0, noise_suppression=0, is_vad_enabled=True)
        self._segmenter = VoiceCommandSegmenter(timeout_seconds=MAX_SECONDS)
        self._reply = reply
        self._read = 0
        self._speech_s = 0.0
        self._silence_s = 0.0
        self._started = False
        self.pcm = bytearray()
        self.finished = asyncio.Event()

    @property
    def heard_speech(self) -> bool:
        """If somebody said something: silence is not sent to be transcribed."""
        return self._started or self._speech_s >= MIN_SPEECH

    def add(self, data: bytes) -> None:
        """Audio of the board. After the end nothing more is added."""
        if self.finished.is_set():
            return
        self.pcm += data[: MAX_SECONDS * BYTES_PER_SECOND - len(self.pcm)]
        while len(self.pcm) - self._read >= STEP:
            step = bytes(self.pcm[self._read : self._read + STEP])
            self._read += STEP
            probability = self._vad.enhance_chunk(step, 0).speech_probability
            if (probability or 0) > SPEECH_THRESHOLD:
                self._speech_s += 0.01
                self._silence_s = 0.0
            else:
                self._silence_s += 0.01
            goes_on = self._segmenter.process(0.01, probability)
            self._started = self._started or self._segmenter.in_command
            if not goes_on or (not self._started and self._is_enough()):
                del self.pcm[self._read :]
                self.finished.set()
                return
        if len(self.pcm) >= MAX_SECONDS * BYTES_PER_SECOND:
            self.finished.set()

    def _is_enough(self) -> bool:
        """Without a real sentence: nobody speaks, or it was a single word."""
        if self._reply and self._speech_s >= MIN_SPEECH and self._silence_s >= SILENCE_AFTER_SHORT:
            return True
        return self._read >= SPEECH_TIMEOUT * BYTES_PER_SECOND


def to_wav(pcm: bytes | bytearray) -> bytes:
    """Add the WAV header: PCM, 16 bit, mono, 16 kHz."""
    kind = struct.pack("<HHIIHH", 1, 1, SAMPLE_RATE, BYTES_PER_SECOND, 2, 16)
    chunks = b"WAVEfmt " + struct.pack("<I", len(kind)) + kind + b"data" + struct.pack("<I", len(pcm))
    return b"RIFF" + struct.pack("<I", len(chunks) + len(pcm)) + chunks + pcm


async def async_to_pcm(hass: HomeAssistant, encoded: bytes) -> bytes:
    """Any audio file to PCM, 16 bit, mono, 16 kHz, with the ffmpeg of Home Assistant.

    If it is cancelled the process dies.
    """

    async def _error() -> BackendError:
        return await async_error(hass, "voice_unavailable")

    try:
        process = await asyncio.create_subprocess_exec(
            get_ffmpeg_manager(hass).binary,
            # The file decides its format, but it can lead nowhere: only the pipe can be opened.
            *("-hide_banner", "-loglevel", "error", "-protocol_whitelist", "pipe", "-i", "pipe:0", "-map", "0:a:0"),
            *("-t", str(MAX_PART_SECONDS), "-ac", "1", "-ar", str(SAMPLE_RATE), "-f", "s16le", "pipe:1"),
            stdin=asyncio.subprocess.PIPE,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.DEVNULL,
        )
    except (OSError, ValueError) as err:
        raise await _error() from err
    try:
        async with asyncio.timeout(CONVERSION_TIMEOUT):
            pcm, _ = await process.communicate(encoded)
    except TimeoutError as err:
        raise await _error() from err
    finally:
        if process.returncode is None:
            with contextlib.suppress(ProcessLookupError):
                process.kill()
            # Collects the process even while this is being cancelled.
            hass.async_create_background_task(process.wait(), "h_buddy ffmpeg")
    if process.returncode or not pcm:
        raise await _error()
    return pcm[: len(pcm) & ~1]

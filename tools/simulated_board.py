"""A simulated board that speaks the protocol of H-Buddy, version 2.

The tests use it, and it can be run against a real Home Assistant on the same network. It needs only `aiohttp`. The key is
in a file that only you can read:

    python simulated_board.py --key /tmp/key https://home.example.org pair 123456
    python simulated_board.py --key /tmp/key https://home.example.org ask "what time is it?" --save answer.wav
    python simulated_board.py --key /tmp/key https://home.example.org talk question.wav --save answer.wav
    python simulated_board.py --key /tmp/key https://home.example.org button muted

`pair` waits until the code is typed in Home Assistant. `talk` wants a WAV file: PCM, 16 bit, mono, 16 kHz. More questions on
the same link: `--then "and tomorrow?"`. `button` waits for "Talk" to be pressed in Home Assistant and answers with that
result.
"""

from __future__ import annotations

import argparse
import asyncio
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
import json
import os
from pathlib import Path
from typing import Any
import wave

import aiohttp

LINK_PATH = "/api/h_buddy/link"
SAMPLE_RATE = 16_000
# 20 milliseconds, like the board.
CHUNK = 640
# The buffer of the firmware: a longer message makes it close the link.
MAX_MESSAGE = 2303


@dataclass
class Reply:
    """What arrived in one turn."""

    messages: list[dict[str, Any]] = field(default_factory=list)
    pcm: bytearray = field(default_factory=bytearray)

    @property
    def kinds(self) -> list[str]:
        return [m["type"] for m in self.messages]

    def one(self, kind: str) -> dict[str, Any]:
        """The only message of that type."""
        (found,) = [m for m in self.messages if m["type"] == kind]
        return found

    @property
    def error(self) -> str | None:
        return next((m["code"] for m in self.messages if m["type"] == "error"), None)


class SimulatedBoard:
    """The board, with an audio memory of `memory` bytes that empties as it plays."""

    def __init__(
        self,
        connect: Callable[[], Awaitable[aiohttp.ClientWebSocketResponse]],
        id_: str = "aa:bb:cc:00:00:01",
        key: str = "",
        memory: int = 16_000,
    ) -> None:
        self._connect = connect
        self.id, self.key, self.memory = id_, key, memory
        # What it answers when the button is pressed from Home Assistant.
        self.button_result = "listening"
        # Microphones off by software: Home Assistant changes it and it is always told, at login too.
        self.muted = False
        # Like the real board, the follow-up starts when the voice has finished playing.
        self.waits_for_the_end = True
        self.plays_until = 0.0
        self.turn = 0
        self.free = 0
        # The audio does not carry the number of the turn: until the `speak` of this one arrives, it belongs to an old one.
        self._speaking = False
        self.ws: aiohttp.ClientWebSocketResponse | None = None
        self.close_code: int | None = None

    # --- Messages ---------------------------------------------------------

    async def send(self, kind: str, **data: Any) -> None:
        await self.ws.send_str(json.dumps({"type": kind, **data}, ensure_ascii=False))

    async def receive(self, timeout: float = 180) -> dict[str, Any] | bytes | None:
        """The next message; None if the link is closed (the reason is in `close_code`)."""
        message = await self.ws.receive(timeout=timeout)
        while message.type is aiohttp.WSMsgType.BINARY and not self._speaking:
            message = await self.ws.receive(timeout=timeout)
        if message.type is aiohttp.WSMsgType.TEXT:
            assert len(message.data.encode()) <= MAX_MESSAGE, "Home Assistant sent a message the board cannot hold"
            data = json.loads(message.data)
            if data["type"] == "speak" and data["turn"] == self.turn:
                self._speaking = True
            if data["type"] == "button" and self.button_result:
                await self.send("button_result", result="muted" if self.muted else self.button_result)
            if data["type"] == "mute":
                self.muted = data["enabled"]
            if data["type"] in ("mute", "ready"):
                await self.send("mute_state", enabled=self.muted)
            return data
        if message.type is aiohttp.WSMsgType.BINARY:
            # The most important agreement: never more audio than the space that was declared.
            assert len(message.data) % 2 == 0 and len(message.data) <= 1280
            self.free -= len(message.data)
            now = asyncio.get_running_loop().time()
            self.plays_until = max(self.plays_until, now) + len(message.data) / (SAMPLE_RATE * 2)
            assert self.free >= 0, "Home Assistant sent more audio than the declared space"
            return message.data
        if message.type is aiohttp.WSMsgType.CLOSE:
            self.close_code = message.data
        return None

    async def credit(self, size: int) -> None:
        """Space that has just become free."""
        self.free += size
        await self.send("credit", turn=self.turn, bytes=size)

    # --- Link -------------------------------------------------------------

    async def connect(self) -> None:
        self.ws = await self._connect()

    async def pair(self, code: str) -> None:
        """Introduce itself with the code; the key arrives when somebody types it in Home Assistant."""
        await self.send("pair", id=self.id, version="0.0.1", code=code)

    async def enter(self, protocol: int = 2) -> dict[str, Any] | bytes | None:
        self.turn = 0
        await self.send("enter", id=self.id, key=self.key, version="0.0.1", protocol=protocol)
        return await self.receive()

    async def close(self) -> None:
        if self.ws is not None:
            await self.ws.close()

    # --- Dialogue ---------------------------------------------------------

    def new_turn(self) -> None:
        self.turn += 1
        self.free = 0
        self._speaking = False

    async def begin(self, origin: str = "button") -> None:
        if origin == "follow_up" and self.waits_for_the_end:
            await asyncio.sleep(self.plays_until - asyncio.get_running_loop().time())
        self.new_turn()
        await self.send("begin", turn=self.turn, origin=origin)

    async def write(self, text: str) -> None:
        self.new_turn()
        await self.send("text", turn=self.turn, text=text)

    async def audio(self, pcm: bytes, in_time: bool = False) -> None:
        """Send the audio in chunks; with `in_time` as if it came from the microphone."""
        for i in range(0, len(pcm), CHUNK):
            await self.ws.send_bytes(pcm[i : i + CHUNK])
            if in_time:
                await asyncio.sleep(CHUNK / (SAMPLE_RATE * 2))

    async def listen(self, until: str = "", play: bool = True) -> Reply:
        """Receive until `finished`, an error, the end of the link, or the first message of type `until`."""
        reply = Reply()
        while (arrived := await self.receive()) is not None:
            if isinstance(arrived, bytes):
                reply.pcm += arrived
                if play:
                    await self.credit(len(arrived))
                if until == "audio":
                    break
                continue
            reply.messages.append(arrived)
            if arrived["type"] == "speak" and play:
                await self.credit(self.memory)
            if arrived["type"] in ("finished", "error", until):
                break
        return reply

    async def ask(self, text: str) -> Reply:
        await self.write(text)
        return await self.listen()

    async def talk(self, pcm: bytes, origin: str = "button") -> Reply:
        await self.begin(origin)
        await self.audio(pcm)
        return await self.listen()


def read_wav(path: Path) -> bytes:
    with wave.open(str(path)) as w:
        if (w.getnchannels(), w.getsampwidth(), w.getframerate()) != (1, 2, SAMPLE_RATE):
            raise SystemExit("A WAV file is needed: PCM, 16 bit, mono, 16 kHz.")
        return w.readframes(w.getnframes())


def save_wav(path: Path, pcm: bytes) -> None:
    with wave.open(str(path), "wb") as w:
        w.setnchannels(1)
        w.setsampwidth(2)
        w.setframerate(SAMPLE_RATE)
        w.writeframes(pcm)


def save_key(path: Path, key: str) -> None:
    path.unlink(missing_ok=True)
    with open(os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600), "w") as f:
        f.write(key)


async def _pair(board: SimulatedBoard, code: str, key_file: Path) -> None:
    await board.pair(code)
    print("Waiting: in Home Assistant open H-Buddy, choose Add speaker and type the code.", flush=True)
    reply = await board.receive(320)
    if not isinstance(reply, dict) or reply["type"] != "paired":
        raise SystemExit(f"Not paired: {reply}")
    save_key(key_file, reply["key"])
    print("Paired.")


async def _dialogue(board: SimulatedBoard, args: argparse.Namespace) -> None:
    if args.action == "ask":
        replies = [await board.ask(args.value)]
    else:
        question = read_wav(Path(args.value))
        await board.begin()
        # Three seconds of silence at the end: Home Assistant hears where the sentence ends.
        sending = asyncio.create_task(board.audio(question + bytes(3 * SAMPLE_RATE * 2), in_time=True))
        replies = [await board.listen()]
        sending.cancel()
    for question in args.then:
        replies.append(await board.ask(question))
    for reply in replies:
        for message in reply.messages:
            print(message)
        print(f"audio: {len(reply.pcm) / (SAMPLE_RATE * 2):.1f} s")
    if args.save:
        save_wav(args.save, b"".join(bytes(r.pcm) for r in replies))


async def _main(args: argparse.Namespace) -> None:
    async with aiohttp.ClientSession() as session:
        key = args.key.read_text().strip() if args.key.exists() else ""
        board = SimulatedBoard(lambda: session.ws_connect(args.address.rstrip("/") + LINK_PATH, heartbeat=20), args.id, key)
        await board.connect()
        if args.action == "pair":
            await _pair(board, args.value, args.key)
        else:
            print(await board.enter())
            if args.action == "button":
                board.button_result = args.value
                print('Waiting: press "Talk" in Home Assistant.', flush=True)
                print(await board.listen(until="button"))
            else:
                await _dialogue(board, args)
        await board.close()


if __name__ == "__main__":
    p = argparse.ArgumentParser(description="Simulated H-Buddy board")
    p.add_argument("--key", type=Path, required=True, help="file with the key; written by `pair`")
    p.add_argument("--id", default="02:00:00:00:00:01", help="lower-case MAC address with colons")
    p.add_argument("--save", type=Path, help="WAV file with the voice received")
    p.add_argument("--then", action="append", default=[], help="another question on the same link")
    p.add_argument("address")
    p.add_argument("action", choices=["pair", "ask", "talk", "button"])
    p.add_argument("value", help="code, question, WAV file, or result to answer with when Talk is pressed")
    asyncio.run(_main(p.parse_args()))

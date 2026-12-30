"""The only way ffmpeg has to the network while it converts music.

A radio or a playlist can redirect to any address, even to that of a switch at home that turns on with a plain GET. So ffmpeg
goes through a proxy that lives as long as the track: on the home network it reaches only the IP addresses fixed when the
track was accepted, on the internet only public addresses, at every redirect.
"""

from __future__ import annotations

import asyncio
import contextlib
from ipaddress import IPv4Address, ip_address, ip_network
import logging
import socket
from urllib.parse import urlsplit

_LOGGER = logging.getLogger(__name__)

MAX_HEADER = 32 * 1024
MAX_CONNECTIONS = 12
NETWORK_TIMEOUT = 10
# Public for Python, but they can lead to any IPv4 address.
_TRANSLATED = [ip_network(r) for r in ("64:ff9b::/96", "64:ff9b:1::/48", "2002::/16", "2001::/23")]
_PUBLIC_IPV6 = ip_network("2000::/3")

# Names that exist only at home: the others are decided by somebody on the internet, who can point them here at any time.
_HOME_NAMES = (".local", ".lan", ".home", ".internal", ".home.arpa", ".localdomain", ".fritz.box")

type Destination = tuple[str, int]


class Refused(Exception):
    """An address or a request that does not pass."""


def is_public(address: str) -> bool:
    """An address of the internet, not of the home network."""
    ip = ip_address(address.partition("%")[0])
    if isinstance(ip, IPv4Address):
        return ip.is_global and not ip.is_multicast and not ip.is_reserved
    return ip in _PUBLIC_IPV6 and ip.is_global and not any(ip in r for r in _TRANSLATED)


def parse_destination(url: str) -> Destination:
    """Name and port of an http or https address; ValueError for everything else."""
    parts = urlsplit(url)
    if parts.scheme not in ("http", "https") or not parts.hostname:
        raise ValueError("an http or https address is needed")
    return parts.hostname.lower(), parts.port or (443 if parts.scheme == "https" else 80)


async def _async_resolve(destination: Destination) -> list[str]:
    name, port = destination
    found = await asyncio.get_running_loop().getaddrinfo(name, port, type=socket.SOCK_STREAM)
    return list(dict.fromkeys(str(t[4][0]) for t in found))


async def async_home_addresses(url: str) -> frozenset[Destination]:
    """The home IP addresses, with the port, the URL leads to now. Empty if it is on the internet or cannot be found."""
    destination = parse_destination(url)
    try:
        async with asyncio.timeout(NETWORK_TIMEOUT):
            addresses = await _async_resolve(destination)
    except OSError, TimeoutError:
        return frozenset()
    return frozenset((ip, destination[1]) for ip in addresses if not is_public(ip))


def is_home_name(url: str) -> bool:
    """An IP address, or a name that only the home network can assign."""
    name = parse_destination(url)[0].removesuffix(".")
    with contextlib.suppress(ValueError):
        ip_address(name)
        return True
    return "." not in name or name.endswith(_HOME_NAMES)


class MusicProxy:
    """A proxy on 127.0.0.1, to use with `async with`."""

    def __init__(self, allowed: frozenset[Destination]) -> None:
        """`allowed` are the only IP addresses, with the port, that can be on the home network."""
        self._allowed = allowed
        self._server: asyncio.Server | None = None
        self._open: set[asyncio.Task[None]] = set()

    async def __aenter__(self) -> str:
        """The address to give to ffmpeg."""
        self._server = await asyncio.start_server(self._serve, "127.0.0.1", 0, limit=MAX_HEADER)
        return f"http://127.0.0.1:{self._server.sockets[0].getsockname()[1]}"

    async def __aexit__(self, *_: object) -> None:
        self._server.close()
        for task in self._open:
            task.cancel()

    async def _serve(self, client_reader: asyncio.StreamReader, client_writer: asyncio.StreamWriter) -> None:
        task = asyncio.current_task()
        self._open.add(task)
        remote_writer: asyncio.StreamWriter | None = None
        try:
            if len(self._open) > MAX_CONNECTIONS:
                raise Refused
            async with asyncio.timeout(NETWORK_TIMEOUT):
                header = (await client_reader.readuntil(b"\r\n\r\n")).decode("latin-1")
            destination, start = _parse_header(header)
            async with asyncio.timeout(NETWORK_TIMEOUT):
                remote_reader, remote_writer = await self._connect(destination)
            if start:
                remote_writer.write(start)
            else:
                client_writer.write(b"HTTP/1.1 200 OK\r\n\r\n")
            await _pump(client_reader, client_writer, remote_reader, remote_writer)
        except Refused:
            _LOGGER.warning("Music: an address that is not public was refused")
            client_writer.write(b"HTTP/1.1 403 Forbidden\r\nContent-Length: 0\r\nConnection: close\r\n\r\n")
        except OSError, TimeoutError, ValueError, asyncio.IncompleteReadError, asyncio.LimitOverrunError:
            client_writer.write(b"HTTP/1.1 502 Bad Gateway\r\nContent-Length: 0\r\nConnection: close\r\n\r\n")
        finally:
            self._open.discard(task)
            for writer in (client_writer, remote_writer):
                if writer is not None:
                    writer.close()

    async def _connect(self, destination: Destination) -> tuple[asyncio.StreamReader, asyncio.StreamWriter]:
        """Connect to the address that was checked, not to the name: this way it cannot change in the meantime."""
        addresses = await _async_resolve(destination)
        if not all(is_public(ip) or (ip, destination[1]) in self._allowed for ip in addresses):
            raise Refused
        error: OSError = OSError("no address")
        for address in addresses:
            try:
                return await asyncio.open_connection(address, destination[1])
            except OSError as err:
                error = err
        raise error


def _parse_header(header: str) -> tuple[Destination, bytes]:
    """Where to go and what to send; nothing to send for a CONNECT."""
    first, *lines = header.removesuffix("\r\n\r\n").split("\r\n")
    method, target, _version = first.split(" ", 2)
    if method == "CONNECT":
        return parse_destination(f"https://{target}"), b""
    if method not in ("GET", "HEAD") or not target.lower().startswith("http://"):
        raise Refused
    parts = urlsplit(target)
    path = (parts.path or "/") + (f"?{parts.query}" if parts.query else "")
    # One request for each connection: the next one has to pass the checks again.
    kept = [line for line in lines if not line.lower().startswith(("proxy-", "connection:", "keep-alive:"))]
    request = "\r\n".join([f"{method} {path} HTTP/1.1", *kept, "Connection: close", "", ""])
    return parse_destination(target), request.encode("latin-1")


async def _pump(
    client_reader: asyncio.StreamReader,
    client_writer: asyncio.StreamWriter,
    remote_reader: asyncio.StreamReader,
    remote_writer: asyncio.StreamWriter,
) -> None:
    """Copy both ways. If ffmpeg does not read, the site slows down too."""

    async def _copy(reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        with contextlib.suppress(OSError):
            while chunk := await reader.read(16_384):
                writer.write(chunk)
                await writer.drain()

    ways = {
        asyncio.create_task(_copy(client_reader, remote_writer)),
        asyncio.create_task(_copy(remote_reader, client_writer)),
    }
    try:
        await asyncio.wait(ways, return_when=asyncio.FIRST_COMPLETED)
    finally:
        for way in ways:
            way.cancel()

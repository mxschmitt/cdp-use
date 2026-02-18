"""Transport abstraction for CDP communication.

Provides three concrete implementations:
- WebSocketTransport: wraps websockets.connect() (works on all platforms)
- PipeTransport: reads/writes via OS pipes using \\0-delimited JSON (Unix/macOS)
- WindowsPipeTransport: same \\0-delimited protocol but with thread-based blocking I/O (Windows)
"""

from __future__ import annotations

import asyncio
import logging
import os
from abc import ABC, abstractmethod
from typing import IO, Any, Dict, Optional

import websockets

logger = logging.getLogger(__name__)


class Transport(ABC):
    """Abstract base for CDP message transport."""

    @abstractmethod
    async def connect(self) -> None: ...

    @abstractmethod
    async def recv(self) -> str: ...

    @abstractmethod
    async def send(self, data: str) -> None: ...

    @abstractmethod
    async def close(self) -> None: ...


class WebSocketTransport(Transport):
    """CDP transport over a WebSocket connection."""

    def __init__(
        self,
        url: str,
        additional_headers: Optional[Dict[str, str]] = None,
        max_size: int = 100 * 1024 * 1024,
    ):
        self._url = url
        self._additional_headers = additional_headers
        self._max_size = max_size
        self.ws: Optional[websockets.ClientConnection] = None

    async def connect(self) -> None:
        connect_kwargs: Dict[str, Any] = {"max_size": self._max_size}
        if self._additional_headers:
            connect_kwargs["additional_headers"] = self._additional_headers
        self.ws = await websockets.connect(self._url, **connect_kwargs)

    async def recv(self) -> str:
        if self.ws is None:
            raise RuntimeError("WebSocket transport is not connected")
        raw = await self.ws.recv()
        if isinstance(raw, bytes):
            return raw.decode("utf-8")
        return raw

    async def send(self, data: str) -> None:
        if self.ws is None:
            raise RuntimeError("WebSocket transport is not connected")
        await self.ws.send(data)

    async def close(self) -> None:
        if self.ws is not None:
            await self.ws.close()
            self.ws = None


class PipeTransport(Transport):
    """CDP transport over OS pipes using ``\\0``-delimited JSON.

    Chrome's ``--remote-debugging-pipe`` reads from FD 3 and writes to FD 4.
    The parent process holds the opposite ends of those two pipes:
    - *read_fd*: the parent reads Chrome's output from here
    - *write_fd*: the parent writes commands to Chrome through here
    """

    def __init__(self, read_fd: int, write_fd: int):
        self._read_fd = read_fd
        self._write_fd = write_fd
        self._reader: Optional[asyncio.StreamReader] = None
        self._write_transport: Optional[asyncio.WriteTransport] = None
        self._closed = False

    async def connect(self) -> None:
        loop = asyncio.get_running_loop()

        # Wrap the read FD as an asyncio StreamReader
        reader = asyncio.StreamReader()
        read_file = os.fdopen(self._read_fd, "rb", 0)
        await loop.connect_read_pipe(
            lambda: asyncio.StreamReaderProtocol(reader), read_file
        )
        self._reader = reader

        # Wrap the write FD as an asyncio WriteTransport
        write_file = os.fdopen(self._write_fd, "wb", 0)
        transport, _ = await loop.connect_write_pipe(
            asyncio.BaseProtocol, write_file
        )
        self._write_transport = transport

    async def recv(self) -> str:
        if self._reader is None:
            raise RuntimeError("Pipe transport is not connected")
        data = await self._reader.readuntil(b"\0")
        # Strip the trailing \0 delimiter
        return data[:-1].decode("utf-8")

    async def send(self, data: str) -> None:
        if self._write_transport is None:
            raise RuntimeError("Pipe transport is not connected")
        self._write_transport.write(data.encode("utf-8") + b"\0")

    async def close(self) -> None:
        if self._closed:
            return
        self._closed = True
        if self._write_transport is not None:
            self._write_transport.close()
            self._write_transport = None
        self._reader = None


def _read_until_null_blocking(f: IO[bytes]) -> bytes:
    """Read from *f* one byte at a time until a ``\\0`` delimiter is found."""
    buf = bytearray()
    while True:
        ch = f.read(1)
        if not ch:
            raise EOFError("CDP pipe closed")
        if ch == b"\0":
            return bytes(buf)
        buf.extend(ch)


class WindowsPipeTransport(Transport):
    """CDP transport over OS pipes using ``\\0``-delimited JSON (Windows).

    Functionally equivalent to :class:`PipeTransport` but uses blocking I/O
    offloaded to threads via :func:`asyncio.to_thread`, because
    ``asyncio.connect_read_pipe`` does not support anonymous pipes on Windows.
    """

    def __init__(self, rfile: IO[bytes], wfile: IO[bytes]):
        self._rfile = rfile
        self._wfile = wfile
        self._closed = False

    async def connect(self) -> None:
        pass  # files are already open

    async def recv(self) -> str:
        data = await asyncio.to_thread(_read_until_null_blocking, self._rfile)
        return data.decode("utf-8")

    async def send(self, data: str) -> None:
        payload = data.encode("utf-8") + b"\0"
        await asyncio.to_thread(self._wfile.write, payload)
        await asyncio.to_thread(self._wfile.flush)

    async def close(self) -> None:
        if self._closed:
            return
        self._closed = True
        for f in (self._rfile, self._wfile):
            try:
                f.close()
            except OSError:
                pass

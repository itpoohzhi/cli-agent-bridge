#!/usr/bin/env python3
"""TCP accept proxy. Reload an atomically replaced port file with SIGHUP."""
from __future__ import annotations

import argparse
import asyncio
import io
import logging
import os
from pathlib import Path
import signal
from typing import cast

LOG = logging.getLogger(__name__)


def port_number(raw: str) -> int:
    """Validate a TCP port (zero is reserved for test listeners)."""
    port = int(raw.strip())
    if not 0 < port <= 65535:
        raise ValueError("port must be between 1 and 65535")
    return port


class Generation:
    """One immutable destination snapshot per accepted connection."""

    def __init__(
        self, port: int, control_file: Path | None = None, *, listener_port: int | None = None,
    ) -> None:
        self.port: int = port_number(str(port))
        self.control_file: Path | None = control_file
        self.listener_port: int | None = listener_port
        self.adopted: bool = False

    def reload(self) -> None:
        """Publish only a complete valid update; keep the old port on failure."""
        if self.control_file is None:
            return
        try:
            port = port_number(self.control_file.read_text(encoding="ascii"))
            if port == self.listener_port:
                raise ValueError("backend points to proxy")
        except (OSError, ValueError):
            LOG.error("generation reload refused: invalid port file")
            return
        self.port = port

    def adopt_control_file(self) -> None:
        """На старте предпочесть актуальный порт из control-файла устаревшему `--backend-port`."""
        self.adopted = True
        if self.control_file is not None and self.control_file.is_file():
            self.reload()


async def copy_half(
    reader: asyncio.StreamReader, writer: asyncio.StreamWriter, buffer_bytes: int,
) -> None:
    """Propagate EOF as FIN while leaving the reverse direction alive."""
    while data := await reader.read(buffer_bytes):
        writer.write(data)
        await writer.drain()
    writer.write_eof()
    await writer.drain()


async def relay(
    reader: asyncio.StreamReader, writer: asyncio.StreamWriter,
    backend_port: int, buffer_bytes: int,
) -> None:
    """Connect exactly once; never inspect HTTP or replay bytes."""
    upstream: asyncio.StreamWriter | None = None
    tasks: list[asyncio.Task[None]] = []
    try:
        remote, upstream = await asyncio.open_connection("127.0.0.1", backend_port, limit=buffer_bytes)
        tasks = [asyncio.create_task(copy_half(reader, upstream, buffer_bytes)),
                 asyncio.create_task(copy_half(remote, writer, buffer_bytes))]
        done, pending = await asyncio.wait(tasks, return_when=asyncio.FIRST_EXCEPTION)
        for task in done:
            task.result()
        _ = await asyncio.gather(*pending)
    except (OSError, ConnectionError):
        LOG.warning("connection closed after transport failure")
    finally:
        for task in tasks:
            _ = task.cancel()
        _ = await asyncio.gather(*tasks, return_exceptions=True)
        for connection in (upstream, writer):
            if connection is not None:
                connection.close()
                try:
                    await connection.wait_closed()
                except OSError:
                    pass


class Acceptor:
    """Snapshot the destination synchronously when the client is accepted."""

    def __init__(self, generation: Generation, buffer_bytes: int) -> None:
        self.generation: Generation = generation
        self.buffer_bytes: int = buffer_bytes
        self.tasks: set[asyncio.Task[None]] = set()

    def __call__(self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        task = asyncio.create_task(relay(reader, writer, self.generation.port, self.buffer_bytes))
        self.tasks.add(task)
        task.add_done_callback(self.tasks.discard)


async def serve(port: int, generation: Generation, buffer_bytes: int) -> None:
    """Keep the acceptor stable while connection pairs drain independently."""
    if not generation.adopted:  # `main()` делает это до event loop; прямой вызов не блокирует loop файловым I/O
        await asyncio.to_thread(generation.adopt_control_file)  # рестарт proxy не должен вернуть порт из plist
    loop = asyncio.get_running_loop()
    loop.add_signal_handler(signal.SIGHUP, generation.reload)
    acceptor = Acceptor(generation, buffer_bytes)
    server = await asyncio.start_server(acceptor, "127.0.0.1", port, limit=buffer_bytes)
    async with server:
        await server.serve_forever()


class Options(argparse.Namespace):
    listen_port: int
    backend_port: int | None
    control_file: Path | None
    buffer_bytes: int


def main() -> None:
    """All operational parameters can be set through arguments or environment."""
    parser = argparse.ArgumentParser(description=__doc__)
    _ = parser.add_argument("--listen-port", type=port_number,
                        default=os.environ.get("BRIDGE_ACCEPT_PROXY_PORT", "9882"))
    _ = parser.add_argument("--backend-port", type=port_number,
                        default=os.environ.get("BRIDGE_ACCEPT_PROXY_BACKEND_PORT"))
    _ = parser.add_argument("--control-file", type=Path,
                        default=os.environ.get("BRIDGE_ACCEPT_PROXY_CONTROL_FILE"))
    _ = parser.add_argument("--buffer-bytes", type=int,
                        default=os.environ.get("BRIDGE_ACCEPT_PROXY_BUFFER_BYTES", io.DEFAULT_BUFFER_SIZE))
    args = cast(Options, parser.parse_args())
    if args.backend_port is None or args.buffer_bytes <= 0:
        parser.error("--backend-port is required; --buffer-bytes must be positive")
    if args.backend_port == args.listen_port:
        parser.error("backend and listener ports must differ")
    generation = Generation(args.backend_port, args.control_file, listener_port=args.listen_port)
    generation.adopt_control_file()  # синхронно ДО event loop: рестарт proxy не должен вернуть порт из plist
    asyncio.run(serve(args.listen_port, generation, args.buffer_bytes))


if __name__ == "__main__":
    main()

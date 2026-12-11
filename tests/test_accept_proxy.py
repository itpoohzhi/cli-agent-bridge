"""Byte relay, FIN and generation handover without replay."""
import asyncio
import io
from functools import partial
from unittest.mock import AsyncMock, Mock

import pytest

from deploy.accept_proxy import Acceptor, Generation, copy_half, port_number, relay


def test_generation_atomic_reload(tmp_path):
    control = tmp_path / "backend.port"
    generation = Generation(1111, control)
    replacement = tmp_path / "next"
    replacement.write_text("2222\n")
    replacement.replace(control)
    generation.reload()
    assert generation.port == 2222
    control.write_text("broken")
    generation.reload()
    assert generation.port == 2222


@pytest.mark.parametrize("port", ["0", "-1", "65536", "bad"])
def test_invalid_port(port):
    with pytest.raises(ValueError):
        port_number(port)


@pytest.mark.asyncio
async def test_half_close_keeps_writer_open():
    reader = AsyncMock()
    reader.read.side_effect = [b"raw\x00\xff", b""]
    writer = Mock()
    writer.drain = AsyncMock()
    await copy_half(reader, writer, io.DEFAULT_BUFFER_SIZE)
    writer.write.assert_called_once_with(b"raw\x00\xff")
    writer.write_eof.assert_called_once()
    writer.close.assert_not_called()


@pytest.mark.asyncio
async def test_failed_connect_is_never_retried(monkeypatch):
    connect = AsyncMock(side_effect=ConnectionRefusedError)
    monkeypatch.setattr(asyncio, "open_connection", connect)
    writer = Mock()
    writer.wait_closed = AsyncMock()
    await relay(AsyncMock(), writer, 1111, io.DEFAULT_BUFFER_SIZE)
    connect.assert_awaited_once()
    writer.close.assert_called_once()


@pytest.mark.asyncio
async def test_live_handover_keeps_old_connection(tmp_path):
    async def echo(reader, writer, tag):
        writer.write(tag)
        await writer.drain()
        while data := await reader.read(io.DEFAULT_BUFFER_SIZE):
            writer.write(data)
            await writer.drain()
        writer.write(b"after-fin")
        await writer.drain()
        writer.close()
        await writer.wait_closed()

    try:
        old = await asyncio.start_server(partial(echo, tag=b"old"), "127.0.0.1", 0)
        new = await asyncio.start_server(partial(echo, tag=b"new"), "127.0.0.1", 0)
    except PermissionError:
        pytest.skip("sandbox forbids TCP bind; mock socket contracts still run")
    control = tmp_path / "port"
    gen = Generation(old.sockets[0].getsockname()[1], control)
    acceptor = Acceptor(gen, io.DEFAULT_BUFFER_SIZE)
    proxy = await asyncio.start_server(acceptor, "127.0.0.1", 0)
    try:
        first = await asyncio.open_connection("127.0.0.1", proxy.sockets[0].getsockname()[1])
        assert await first[0].readexactly(3) == b"old"
        first[1].write(b"old")
        await first[1].drain()
        assert await first[0].readexactly(3) == b"old"
        control.write_text(str(new.sockets[0].getsockname()[1]))
        gen.reload()
        await _new_connection(proxy, first)
        await asyncio.gather(*acceptor.tasks)
    finally:
        for server in (proxy, old, new):
            server.close()
            await server.wait_closed()


async def _new_connection(proxy, first):
    second = await asyncio.open_connection("127.0.0.1", proxy.sockets[0].getsockname()[1])
    assert await second[0].readexactly(3) == b"new"
    for reader, writer in (first, second):
        writer.write(b"still alive\x00\xff")
        await writer.drain()
        writer.write_eof()
        assert await reader.read() == b"still alive\x00\xffafter-fin"
        writer.close()
        await writer.wait_closed()


@pytest.mark.asyncio
async def test_mock_handover_snapshots_port_while_old_pair_lives(tmp_path, monkeypatch):
    control = tmp_path / "port"
    generation = Generation(1111, control)
    acceptor = Acceptor(generation, io.DEFAULT_BUFFER_SIZE)
    release = asyncio.Event()
    started = asyncio.Queue()
    completed = []

    async def connected(reader, writer, port, buffer_bytes):
        await started.put(port)
        await release.wait()
        completed.append(port)

    monkeypatch.setattr("deploy.accept_proxy.relay", connected)
    acceptor(Mock(), Mock())
    assert await started.get() == 1111
    control.write_text("2222")
    generation.reload()
    acceptor(Mock(), Mock())
    assert await started.get() == 2222
    assert len(acceptor.tasks) == 2
    assert not completed
    release.set()
    await asyncio.gather(*acceptor.tasks)
    assert completed == [1111, 2222]


def test_reload_cannot_target_listener(tmp_path):
    control = tmp_path / "port"
    generation = Generation(1111, control, listener_port=9882)
    control.write_text("9882")
    generation.reload()
    assert generation.port == 1111


@pytest.mark.asyncio
async def test_relay_fin_preserves_reverse_stream(monkeypatch):
    incoming, remote = asyncio.StreamReader(), asyncio.StreamReader()
    client, upstream = Mock(), Mock()
    for writer in (client, upstream):
        writer.drain = AsyncMock()
        writer.wait_closed = AsyncMock()
    half_closed = asyncio.Event()
    upstream.write_eof.side_effect = half_closed.set
    connect = AsyncMock(return_value=(remote, upstream))
    monkeypatch.setattr(asyncio, "open_connection", connect)
    task = asyncio.create_task(relay(incoming, client, 1111, io.DEFAULT_BUFFER_SIZE))
    incoming.feed_eof()
    await half_closed.wait()
    client.close.assert_not_called()
    assert not task.done()
    remote.feed_data(b"reply after client FIN\x00\xff")
    remote.feed_eof()
    await task
    client.write.assert_called_once_with(b"reply after client FIN\x00\xff")
    client.write_eof.assert_called_once()
    client.close.assert_called_once()
    upstream.close.assert_called_once()
    connect.assert_awaited_once()

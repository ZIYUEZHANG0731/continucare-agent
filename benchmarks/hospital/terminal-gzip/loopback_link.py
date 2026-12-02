"""Local TCP relay with symmetric egress/ingress rate and propagation delay."""

import asyncio
from contextlib import contextmanager, suppress
from dataclasses import dataclass
from socket import socket
from threading import Event, Thread


@dataclass(frozen=True)
class Profile:
    name: str
    mbps: int | None
    rtt_ms: int


PROFILES = (Profile("unlimited", None, 0), Profile("20mbps-40ms", 20, 40), Profile("5mbps-80ms", 5, 80))


class Direction:
    def __init__(self, profile):
        self.bytes_per_second = profile.mbps * 1_000_000 / 8 if profile.mbps else None
        self.one_way = profile.rtt_ms / 2000
        self.available = 0.0
        self.bytes_forwarded = 0

    def schedule(self, now, size):
        if not self.bytes_per_second:
            return now + self.one_way
        self.available = max(now, self.available) + size / self.bytes_per_second
        return self.available + self.one_way


async def pipe(reader, writer, direction):
    loop = asyncio.get_running_loop()
    if not direction.bytes_per_second and not direction.one_way:
        while data := await reader.read(64 * 1024):
            writer.write(data)
            direction.bytes_forwarded += len(data)
            await writer.drain()
        if writer.can_write_eof():
            writer.write_eof()
        return

    queue = asyncio.Queue(maxsize=24)

    async def enqueue():
        while data := await reader.read(16 * 1024):
            await queue.put((direction.schedule(loop.time(), len(data)), data))
        await queue.put(None)

    async def relay():
        while (entry := await queue.get()) is not None:
            deadline, data = entry
            await asyncio.sleep(max(0, deadline - loop.time()))
            writer.write(data)
            direction.bytes_forwarded += len(data)
            await writer.drain()
        if writer.can_write_eof():
            writer.write_eof()

    async with asyncio.TaskGroup() as group:
        group.create_task(enqueue())
        group.create_task(relay())


@contextmanager
def linked_socket(listener: socket, peer_port: int, profile: Profile):
    """Forward unmodified HTTP bytes. Each direction is shared by all connections."""
    up, down = Direction(profile), Direction(profile)
    ready, stopped = Event(), Event()

    async def run():
        connections = set()

        async def connected(client_reader, client_writer):
            task = asyncio.current_task()
            connections.add(task)
            upstream_writer = None
            try:
                upstream_reader, upstream_writer = await asyncio.open_connection("127.0.0.1", peer_port)
                async with asyncio.TaskGroup() as group:
                    group.create_task(pipe(client_reader, upstream_writer, up))
                    group.create_task(pipe(upstream_reader, client_writer, down))
            except* OSError:
                pass
            finally:
                connections.discard(task)
                for writer in (client_writer, upstream_writer):
                    if writer:
                        writer.close()
                        with suppress(OSError):
                            await writer.wait_closed()

        relay = await asyncio.start_server(connected, sock=listener)
        ready.set()
        try:
            await asyncio.to_thread(stopped.wait)
        finally:
            relay.close()
            await relay.wait_closed()
            for task in tuple(connections):
                task.cancel()
            await asyncio.gather(*connections, return_exceptions=True)

    worker = Thread(target=lambda: asyncio.run(run()), daemon=True)
    worker.start()
    if not ready.wait(5):
        stopped.set()
        raise RuntimeError("Local link relay did not start")
    try:
        yield up, down
    finally:
        stopped.set()
        worker.join(8)
        if worker.is_alive():
            raise RuntimeError("Local link relay did not stop")

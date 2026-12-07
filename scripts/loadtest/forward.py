"""Loopback forwarder from 127.0.0.1:8099 to the fake nanoColab, run inside a stack container.

LavBench accepts plain http for nanoColab only to a local host (NANOCOLAB_ALLOW_INSECURE_HTTP),
so the stack calls http://127.0.0.1:8099 and this relays each connection to fake-nanocolab:8099.
fake.sh starts it with ``python3 -c`` in every container that calls nanoColab.
"""

from __future__ import annotations

import asyncio

TARGET = ("fake-nanocolab", 8099)


async def pipe(reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
    try:
        while chunk := await reader.read(65536):
            writer.write(chunk)
            await writer.drain()
    except OSError:
        pass
    finally:
        writer.close()


async def relay(client_r: asyncio.StreamReader, client_w: asyncio.StreamWriter) -> None:
    try:
        server_r, server_w = await asyncio.open_connection(*TARGET)
    except OSError:
        client_w.close()
        return
    await asyncio.gather(pipe(client_r, server_w), pipe(server_r, client_w))


async def main() -> None:
    server = await asyncio.start_server(relay, "127.0.0.1", 8099)
    async with server:
        await server.serve_forever()


asyncio.run(main())

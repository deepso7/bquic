"""Usage: `aioquic_client.py ADDRESS ROOT.PEM [update | follow | resume | TASK BYTES]`. It does what `client/` does: see
there."""

import asyncio
import sys
import time

from aioquic.asyncio import connect
from aioquic.quic.configuration import QuicConfiguration


def pattern(size):
    block = bytes((i ^ i >> 8) & 255 for i in range(65536))
    blocks = (block.translate(bytes(b ^ n & 255 for b in range(256))) for n in range(size // 65536 + 1))
    return b"".join(blocks)[:size]


async def work(client, kind, size):
    request = kind.encode() + (size.to_bytes(8, "big") if kind == "d" else pattern(size))
    reply = {"e": request, "d": pattern(size) if kind == "d" else b"", "u": size.to_bytes(8, "big")}[kind]
    reader, writer = await client.create_stream()
    writer.write(request)
    writer.write_eof()
    got = await reader.read()
    if got != reply:
        raise SystemExit(f"a wrong reply of {len(got)} bytes")


async def main(address, root, mode="", size=5):
    ticket = await visit(address, root, mode, size, None)
    if mode == "resume":
        await visit(address, root, mode, size, ticket)


async def visit(address, root, mode, size, ticket):
    """One connection. With `resume` it returns a ticket to come back with."""
    host, port = address.rsplit(":", 1)
    configuration = QuicConfiguration(alpn_protocols=["echo"], server_name="localhost", session_ticket=ticket)
    tickets = asyncio.Queue()
    configuration.load_verify_locations(root)
    async with asyncio.timeout(60), connect(host, int(port), configuration=configuration, session_ticket_handler=tickets.put_nowait) as client:
        if client._quic.tls.session_resumed != (ticket is not None):
            raise SystemExit("the wrong connection was resumed")
        if mode in ("update", "follow"):
            await work(client, "e", 5)
            await client.ping()
            if mode == "update":
                client.request_key_update()
        task = mode if mode in ("echo", "download", "upload") else "echo"
        start = time.monotonic()
        await work(client, task[0], int(size))
        us = max(1, int((time.monotonic() - start) * 1e6))
        print(f"{task} of {size} bytes done in {us // 1000} ms, {int(size) / us:.1f} MB/s")
        if mode == "resume" and ticket is None:
            ticket = await tickets.get()
            client.close(0, "until later")
            return ticket
        client.close(0, "done")


asyncio.run(main(*sys.argv[1:]))

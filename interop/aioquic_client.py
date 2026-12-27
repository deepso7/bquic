"""Usage: `aioquic_client.py ADDRESS ROOT.PEM [update | follow | resume | TASK BYTES | messages COUNT]`. It does what `client/` does: see
there."""

import asyncio
import sys
import time

from aioquic.asyncio import QuicConnectionProtocol, connect
from aioquic.quic.configuration import QuicConfiguration
from aioquic.quic.events import DatagramFrameReceived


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


class Client(QuicConnectionProtocol):
    """Has messages sent back."""

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.messages = []

    def quic_event_received(self, event):
        super().quic_event_received(event)
        if isinstance(event, DatagramFrameReceived):
            self.messages.append(event.data)

    async def exchange(self, count):
        # 1158 bytes are the most that aioquic puts in a datagram of 1200.
        sizes = [4 + i * 97 % 1154 for i in range(count - 1)] + [1158]
        missing = {i.to_bytes(4, "big") + pattern(size)[4:] for i, size in enumerate(sizes)}
        sent = set(missing)
        for round in range(1, 100):
            for message in missing:
                self._quic.send_datagram_frame(message)
            self.transmit()
            for _ in range(20):
                await asyncio.sleep(0.01)
                if not sent.issuperset(self.messages):
                    raise SystemExit("a wrong message")
                missing.difference_update(self.messages)
                if not missing:
                    return round
        raise SystemExit(f"{len(missing)} messages never came back")


async def main(address, root, mode="", size=5):
    ticket = await visit(address, root, mode, size, None)
    if mode == "resume":
        await visit(address, root, mode, size, ticket)


async def visit(address, root, mode, size, ticket):
    """One connection. With `resume` it returns a ticket to come back with."""
    host, port = address.rsplit(":", 1)
    configuration = QuicConfiguration(alpn_protocols=["echo"], server_name="localhost", session_ticket=ticket, max_datagram_frame_size=65536)
    tickets = asyncio.Queue()
    configuration.load_verify_locations(root)
    async with asyncio.timeout(60), connect(host, int(port), configuration=configuration, session_ticket_handler=tickets.put_nowait, create_protocol=Client) as client:
        if client._quic.tls.session_resumed != (ticket is not None):
            raise SystemExit("the wrong connection was resumed")
        if mode in ("update", "follow"):
            await work(client, "e", 5)
            await client.ping()
            if mode == "update":
                client.request_key_update()
        if mode == "messages":
            print(f"{size} messages came back after {await client.exchange(int(size))} rounds")
            return client.close(0, "done")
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

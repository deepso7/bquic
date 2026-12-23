# /// script
# requires-python = ">=3.11"
# dependencies = ["aioquic==1.10.0", "cryptography"]
# ///
"""Runs the interop client against real servers. See README.md."""

import argparse
import asyncio
import datetime
import ipaddress
import itertools
import pathlib
import random
import re
import subprocess
import tempfile

import aioquic
from aioquic.asyncio import QuicConnectionProtocol, serve
from aioquic.quic.configuration import QuicConfiguration
from aioquic.quic.events import ConnectionTerminated, HandshakeCompleted, PingAcknowledged, StreamDataReceived
from cryptography import x509
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import ec
from cryptography.x509.oid import NameOID


QUINN_VERSION = re.search(r'name = "quinn"\nversion = "(.*)"', (pathlib.Path(__file__).parent / "quinn/Cargo.lock").read_text())[1]


def write_certificates(folder):
    """A root, and a certificate from it for localhost."""
    now = datetime.datetime.now(datetime.timezone.utc)
    name = lambda text: x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, text)])
    root_key, key = ec.generate_private_key(ec.SECP256R1()), ec.generate_private_key(ec.SECP256R1())

    def certificate(subject, public_key, extensions):
        builder = x509.CertificateBuilder().subject_name(name(subject)).issuer_name(name("bquic interop"))
        builder = builder.public_key(public_key).serial_number(x509.random_serial_number())
        builder = builder.not_valid_before(now - datetime.timedelta(days=1)).not_valid_after(now + datetime.timedelta(days=30))
        for extension, critical in extensions:
            builder = builder.add_extension(extension, critical)
        return builder.sign(root_key, hashes.SHA256()).public_bytes(serialization.Encoding.PEM)

    names = [x509.DNSName("localhost"), x509.IPAddress(ipaddress.ip_address("127.0.0.1"))]
    (folder / "root.pem").write_bytes(
        certificate("bquic interop", root_key.public_key(), [(x509.BasicConstraints(ca=True, path_length=None), True)])
    )
    (folder / "cert.pem").write_bytes(certificate("localhost", key.public_key(), [(x509.SubjectAlternativeName(names), False)]))
    (folder / "key.pem").write_bytes(
        key.private_bytes(serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8, serialization.NoEncryption())
    )


def pattern(size):
    """What every task sends: byte `i` is `i ^ i >> 8 ^ i >> 16`."""
    block = bytes((i ^ i >> 8) & 255 for i in range(65536))
    blocks = (block.translate(bytes(b ^ n & 255 for b in range(256))) for n in range(size // 65536 + 1))
    return b"".join(blocks)[:size]


class Streams:
    """Serves the tasks of `client/main.blood` on the streams of one aioquic connection."""

    def __init__(self, quic):
        self.quic, self.requests = quic, {}

    def take(self, event):
        request = self.requests.setdefault(event.stream_id, bytearray())
        request += event.data
        if request[:1] == b"e":
            self.quic.send_stream_data(event.stream_id, event.data, event.end_stream)
        elif event.end_stream:
            body = bytes(request[1:])
            if request[:1] == b"d":
                reply = pattern(int.from_bytes(body, "big"))
            else:
                reply = (len(body) if body == pattern(len(body)) else 0).to_bytes(8, "big")
            self.quic.send_stream_data(event.stream_id, reply, True)


class Proxy(asyncio.DatagramProtocol):
    """Passes datagrams between one client and a server, except those whose number, counting both ways,
    `is_lost`."""

    def __init__(self, server, is_lost):
        self.server, self.is_lost, self.count, self.client = server, is_lost, 0, None
        self.lost_last = False  # Whether the client's last datagram, which is its close, was lost.

    def connection_made(self, transport):
        self.transport = transport

    def datagram_received(self, data, address):
        if address != self.server:
            self.client = address
        nth, self.count = self.count, self.count + 1
        is_lost = self.is_lost(nth)
        if address != self.server:
            self.lost_last = is_lost
        if not is_lost:
            self.transport.sendto(data, self.client if address == self.server else self.server)


async def run_client(client, root, server, is_lost, mode):
    """Returns whether it worked, how many datagrams there were, what it said, and whether its close was lost."""
    transport, proxy = await asyncio.get_running_loop().create_datagram_endpoint(
        lambda: Proxy(server, is_lost), local_addr=("127.0.0.1", 0)
    )
    host, port = transport.get_extra_info("sockname")
    process = await asyncio.create_subprocess_exec(
        client, f"{host}:{port}", root, *mode, stdout=subprocess.PIPE, stderr=subprocess.STDOUT
    )
    output, _ = await process.communicate()
    transport.close()
    return process.returncode == 0, proxy.count, output.decode().strip(), proxy.lost_last


async def check_server(name, client, root, server, closes, mode=()):
    """Runs without loss, then once for each datagram of that run. `closes` counts clean closes."""
    ok, count, output, _ = await run_client(client, root, server, lambda nth: False, mode)
    print(f"{name}: {'ok' if ok else 'FAILED'}, {count} datagrams\n  " + output.replace("\n", "\n  "), flush=True)
    if not ok:
        return False
    gate = asyncio.Semaphore(4)

    async def one(drop):
        async with gate:
            return drop, *(await run_client(client, root, server, lambda nth: nth == drop, mode))

    results = await asyncio.gather(*(one(drop) for drop in range(count)))
    for drop, good, _, output, _ in results:
        print(f"  without datagram {drop}: {'ok' if good else 'FAILED'}, {output.splitlines()[-1]}", flush=True)
    await asyncio.sleep(1)
    sent = count + 1 - sum(lost for *_, lost in results)
    print(f"  the server saw {closes()} of {sent} clean closes that weren't lost", flush=True)
    return all(good for _, good, *_ in results) and closes() == sent


async def check_transfers(name, client, root, server):
    """10 MB each way, and both at once with `Client.request`: straight to the server, and with one datagram
    in a hundred lost."""
    good = True
    for task in ("download", "upload", "request"):
        process = await asyncio.create_subprocess_exec(
            client, "%s:%s" % server, root, task, "10000000", stdout=subprocess.PIPE, stderr=subprocess.STDOUT
        )
        output = (await process.communicate())[0].decode().strip()
        dice = random.Random(1)
        ok, count, lossy, _ = await run_client(client, root, server, lambda nth: dice.random() < 0.01, (task, "10000000"))
        for how, fine, text in (("direct", process.returncode == 0, output), (f"1% of {count} datagrams lost", ok, lossy)):
            result = next((line for line in text.splitlines() if task in line), text.splitlines()[-1])
            print(f"{name}, {how}: {'ok' if fine else 'FAILED'}, {result}", flush=True)
            good = good and fine
    return good


async def check_example(name, example, root, port):
    """Finds the server by name. `localhost` is often an IPv6 address first, where nobody listens."""
    process = await asyncio.create_subprocess_exec(
        example, f"localhost:{port}", "echo this", root, stdout=subprocess.PIPE, stderr=subprocess.STDOUT
    )
    output = (await process.communicate())[0].decode().strip()
    good = process.returncode == 0 and output == "echo this"
    print(f"{name}, the example: {'ok' if good else 'FAILED'}, {output}", flush=True)
    return good


def describe(mode):
    names = {"update": ", the client updates keys", "follow": ", the server updates keys", "echo": ", an echo", "transfer": ""}
    return names[mode[0]] if mode else ""


async def check_aioquic(client, folder, port, retry=False, mode=(), example=None):
    log = []

    class Protocol(QuicConnectionProtocol):
        def quic_event_received(self, event):
            if isinstance(event, StreamDataReceived):
                self.streams = getattr(self, "streams", None) or Streams(self._quic)
                return self.streams.take(event)
            log.append(event)
            if isinstance(event, HandshakeCompleted):
                self._quic.send_ping(1)
            if isinstance(event, PingAcknowledged) and event.uid == 1 and "follow" in mode:
                self._quic.request_key_update()
                self._quic.send_ping(2)

    configuration = QuicConfiguration(is_client=False, alpn_protocols=["echo"])
    configuration.load_cert_chain(folder / "cert.pem", folder / "key.pem")
    server = await serve("127.0.0.1", port, configuration=configuration, create_protocol=Protocol, retry=retry)
    closes = lambda: sum(isinstance(e, ConnectionTerminated) and (e.error_code, e.reason_phrase) == (0, "done") for e in log)
    name = f"aioquic {aioquic.__version__}{' with Retry' if retry else ''}{describe(mode)}"
    if example:
        ok = await check_example(name, example, folder / "root.pem", port)
    elif "transfer" in mode:
        ok = await check_transfers(name, client, folder / "root.pem", ("127.0.0.1", port))
    else:
        ok = await check_server(name, client, folder / "root.pem", ("127.0.0.1", port), closes, mode)
        print(f"  the server had {sum(isinstance(e, PingAcknowledged) for e in log)} PINGs acknowledged", flush=True)
    server.close()
    return ok


async def check_ngtcp2(client, folder, port, image, mode=()):
    run = lambda *args: subprocess.run(["docker", *args], check=True, capture_output=True, text=True).stdout.strip()
    container = run("run", "-d", "--rm", "-v", f"{folder}:/certs:ro", "-p", f"127.0.0.1:{port}:4433/udp", image)
    try:
        for _ in range(50):
            if "listening" in run("logs", container):
                break
            await asyncio.sleep(0.1)
        closes = lambda: run("logs", container).count("is_application: true, code: 0")
        version = run("exec", container, "dpkg-query", "-W", "-f", "${Version}", "libngtcp2-16")
        name = f"ngtcp2 {version} (Blood's pkg/quic){describe(mode)}"
        if "transfer" in mode:
            return await check_transfers(name, client, folder / "root.pem", ("127.0.0.1", port))
        return await check_server(name, client, folder / "root.pem", ("127.0.0.1", port), closes, mode)
    finally:
        run("rm", "-f", container)


async def check_quinn(client, folder, port, server, mode=(), example=None):
    with open(folder / f"quinn-{port}.log", "w+") as log:
        process = subprocess.Popen(
            [server, f"127.0.0.1:{port}", folder / "cert.pem", folder / "key.pem"], stdout=log, stderr=subprocess.STDOUT
        )
        said = lambda: pathlib.Path(log.name).read_text()
        try:
            for _ in range(50):
                if "listening" in said():
                    break
                await asyncio.sleep(0.1)
            name = f"quinn {QUINN_VERSION}{describe(mode)}"
            if example:
                return await check_example(name, example, folder / "root.pem", port)
            if "transfer" in mode:
                return await check_transfers(name, client, folder / "root.pem", ("127.0.0.1", port))
            closes = lambda: said().count("closed: code 0, done")
            return await check_server(name, client, folder / "root.pem", ("127.0.0.1", port), closes, mode)
        finally:
            process.kill()
            process.wait()


async def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("client", help="the built interop client")
    parser.add_argument("servers", nargs="*", help="which checks to run; all if none is named")
    parser.add_argument("--port", type=int, default=44330, help="the first of the ports the servers use")
    parser.add_argument("--image", default="bquic-interop-ngtcp2", help="the image built from ngtcp2/")
    parser.add_argument("--quinn", help="the server built from quinn/; without it, quinn isn't checked")
    parser.add_argument("--example", help="the built example client; without it, it isn't checked")
    args = parser.parse_args()
    ports = itertools.count(args.port)
    with tempfile.TemporaryDirectory(prefix="bquic-interop-") as name:
        folder = pathlib.Path(name).resolve()
        write_certificates(folder)
        aioquic_with = lambda **options: lambda port: check_aioquic(args.client, folder, port, **options)
        ngtcp2_with = lambda **options: lambda port: check_ngtcp2(args.client, folder, port, args.image, **options)
        quinn_with = lambda **options: lambda port: check_quinn(args.client, folder, port, args.quinn, **options)
        checks = {
            "aioquic": aioquic_with(),
            "aioquic-retry": aioquic_with(retry=True),
            "aioquic-update": aioquic_with(mode=["update"]),
            "aioquic-follow": aioquic_with(mode=["follow"]),
            "aioquic-echo": aioquic_with(mode=["echo", "20000"]),
            "aioquic-transfer": aioquic_with(mode=["transfer"]),
            "ngtcp2": ngtcp2_with(),
            "ngtcp2-update": ngtcp2_with(mode=["update"]),
            "ngtcp2-echo": ngtcp2_with(mode=["echo", "20000"]),
            "ngtcp2-transfer": ngtcp2_with(mode=["transfer"]),
        }
        if args.quinn:
            checks |= {
                "quinn": quinn_with(),
                "quinn-update": quinn_with(mode=["update"]),
                "quinn-echo": quinn_with(mode=["echo", "20000"]),
                "quinn-transfer": quinn_with(mode=["transfer"]),
            }
        if args.example:
            checks["aioquic-example"] = aioquic_with(example=args.example)
            if args.quinn:
                checks["quinn-example"] = quinn_with(example=args.example)
        # Not in parallel: they would share this process's time.
        results = [await checks[server](next(ports)) for server in args.servers or checks]
    raise SystemExit(0 if all(results) else 1)


asyncio.run(main())

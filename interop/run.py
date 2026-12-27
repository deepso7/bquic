# /// script
# requires-python = ">=3.11"
# dependencies = ["aioquic==1.10.0", "cryptography"]
# ///
"""Runs the interop client against real servers, and real clients against the interop server. See README.md."""

import argparse
import asyncio
import datetime
import ipaddress
import itertools
import pathlib
import random
import re
import subprocess
import sys
import tempfile

import aioquic
from aioquic.asyncio import QuicConnectionProtocol, serve
from aioquic.quic.configuration import QuicConfiguration
from aioquic.quic.events import ConnectionTerminated, DatagramFrameReceived, HandshakeCompleted, PingAcknowledged, StreamDataReceived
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
    """Runs a client, given as the start of a command, through a proxy. Returns whether it worked, how many datagrams there were, what it said, and whether its close was lost."""
    transport, proxy = await asyncio.get_running_loop().create_datagram_endpoint(
        lambda: Proxy(server, is_lost), local_addr=("127.0.0.1", 0)
    )
    host, port = transport.get_extra_info("sockname")
    process = await start_client(client, host, port, root, mode)
    output, _ = await process.communicate()
    await asyncio.sleep(0.1)  # The client's close may still wait to be passed on.
    transport.close()
    return process.returncode == 0, proxy.count, output.decode().strip(), proxy.lost_last


def start_client(client, host, port, root, mode):
    if client[0] == "docker":  # Where this machine and the certificates have other names.
        host, root = DOCKER_HOST, "/certs/root.pem"
    return asyncio.create_subprocess_exec(*client, f"{host}:{port}", root, *mode, stdout=subprocess.PIPE, stderr=subprocess.STDOUT)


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


async def check_transfers(name, client, root, server, both="request"):
    """10 MB each way, and both at once, for which our client uses `Client.request`: straight to the server, and
    with one datagram in a hundred lost."""
    good = True
    for task in ("download", "upload", both):
        process = await start_client(client, *server, root, (task, "10000000"))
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


async def check_own_server(name, client, folder, port, server, mode=(), updates=False, retry=False, both="echo"):
    """Runs a client against the interop server, or the example client against the example server."""
    with open(folder / f"server-{port}.log", "w+") as log:
        command = [*server, f"127.0.0.1:{port}", folder / "cert.pem", folder / "key.pem", *(["update"] if updates else []), *(["retry"] if retry else [])]
        process = subprocess.Popen(command, stdout=log, stderr=subprocess.STDOUT)
        said = lambda: pathlib.Path(log.name).read_text()
        try:
            for _ in range(50):
                if "listening" in said():
                    break
                await asyncio.sleep(0.1)
            name = f"{name} to our server{' with Retry' if retry else ''}{describe(mode)}"
            if "example" in mode:
                return await check_example(name, client[0], folder / "root.pem", port)
            if "transfer" in mode:
                return await check_transfers(name, client, folder / "root.pem", ("127.0.0.1", port), both)
            closes = lambda: said().count("closed: code 0, done")
            good = await check_server(name, client, folder / "root.pem", ("127.0.0.1", port), closes, mode)
            if mode and mode[0] in ("update", "follow"):
                changed = len(re.findall(r"done, [1-9]\d* key updates", said()))
                print(f"  {changed} of them after a key update", flush=True)
                # If it takes a resent datagram to allow our update, the client can be done before that.
                good = good and changed > closes() // 2
            if "resume" in mode:
                resumed = said().count("resumed\n")
                print(f"  {resumed} connections were resumed", flush=True)
                good = good and resumed >= closes()
            if retry:
                sent = max(map(int, re.findall(r"(\d+) Retries", said())), default=0)
                print(f"  it sent {sent} Retries", flush=True)
                good = good and sent >= closes()
            return good
        finally:
            process.kill()
            process.wait()


def describe(mode):
    names = {"update": ", the client updates keys", "follow": ", the server updates keys", "echo": ", an echo", "messages": ", messages", "resume": ", resumed", "transfer": "", "example": ""}
    return names[mode[0]] if mode else ""


async def check_aioquic(client, folder, port, retry=False, mode=(), example=None):
    log = []

    class Protocol(QuicConnectionProtocol):
        def quic_event_received(self, event):
            if isinstance(event, StreamDataReceived):
                self.streams = getattr(self, "streams", None) or Streams(self._quic)
                return self.streams.take(event)
            if isinstance(event, DatagramFrameReceived):
                return self._quic.send_datagram_frame(event.data)
            log.append(event)
            if isinstance(event, HandshakeCompleted):
                self._quic.send_ping(1)
            if isinstance(event, PingAcknowledged) and event.uid == 1 and "follow" in mode:
                self._quic.request_key_update()
                self._quic.send_ping(2)

    tickets = {}
    keep = lambda ticket: tickets.__setitem__(ticket.ticket, ticket)
    configuration = QuicConfiguration(is_client=False, alpn_protocols=["echo"], max_datagram_frame_size=65536)
    configuration.load_cert_chain(folder / "cert.pem", folder / "key.pem")
    server = await serve("127.0.0.1", port, configuration=configuration, create_protocol=Protocol, retry=retry, session_ticket_fetcher=tickets.get, session_ticket_handler=keep)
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
        # The library's package has its ABI version in its name, which changes. This one doesn't.
        version = run("exec", container, "dpkg-query", "-W", "-f", "${Version}", "libngtcp2-dev")
        name = f"ngtcp2 {version} (Blood's pkg/quic){describe(mode)}"
        if "transfer" in mode:
            return await check_transfers(name, client, folder / "root.pem", ("127.0.0.1", port))
        return await check_server(name, client, folder / "root.pem", ("127.0.0.1", port), closes, mode)
    finally:
        run("rm", "-f", container)


def start_container(image, folder):
    """One in which the ngtcp2 client can be run. It takes this machine for `host.docker.internal`."""
    global DOCKER_HOST
    run = lambda *args: subprocess.run(["docker", *args], check=True, capture_output=True, text=True).stdout
    add_host = "--add-host=host.docker.internal:host-gateway"
    container = run("run", "-d", "--rm", add_host, "-v", f"{folder}:/certs:ro", image, "sleep", "3600").strip()
    DOCKER_HOST = run("exec", container, "getent", "ahostsv4", "host.docker.internal").split()[0]
    return container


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
    # Below the ports that Linux gives out, which OrbStack also takes on this side for what its containers send.
    parser.add_argument("--port", type=int, default=24330, help="the first of the ports the servers use")
    parser.add_argument("--image", default="bquic-interop-ngtcp2", help="the image built from ngtcp2/")
    parser.add_argument("--quinn", type=pathlib.Path, help="the folder with what was built from quinn/; without it, quinn isn't checked")
    parser.add_argument("--example", help="the built example client; without it, it isn't checked")
    parser.add_argument("--server", help="the built interop server; without it, only our client is checked")
    parser.add_argument("--example-server", help="the built example server; without it, it isn't checked")
    args = parser.parse_args()
    own = [args.client]
    ports = itertools.count(args.port)
    container = None
    with tempfile.TemporaryDirectory(prefix="bquic-interop-") as name:
        folder = pathlib.Path(name).resolve()
        write_certificates(folder)
        aioquic_with = lambda **options: lambda port: check_aioquic(own, folder, port, **options)
        ngtcp2_with = lambda **options: lambda port: check_ngtcp2(own, folder, port, args.image, **options)
        quinn_with = lambda **options: lambda port: check_quinn(own, folder, port, args.quinn / "quinn-server", **options)
        checks = {
            "aioquic": aioquic_with(),
            "aioquic-retry": aioquic_with(retry=True),
            "aioquic-update": aioquic_with(mode=["update"]),
            "aioquic-follow": aioquic_with(mode=["follow"]),
            "aioquic-resume": aioquic_with(mode=["resume"]),
            "aioquic-resume-retry": aioquic_with(mode=["resume"], retry=True),
            "aioquic-echo": aioquic_with(mode=["echo", "20000"]),
            "aioquic-messages": aioquic_with(mode=["messages", "40"]),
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
                "quinn-resume": quinn_with(mode=["resume"]),
                "quinn-echo": quinn_with(mode=["echo", "20000"]),
                "quinn-transfer": quinn_with(mode=["transfer"]),
            }
        if args.example:
            checks["aioquic-example"] = aioquic_with(example=args.example)
            if args.quinn:
                checks["quinn-example"] = quinn_with(example=args.example)
        if args.server:
            own_with = lambda name, client, **options: lambda port: check_own_server(name, client, folder, port, [args.server], **options)
            clients = {"bquic": ("our client", own, "request")}
            clients["aioquic"] = (f"aioquic {aioquic.__version__}", [sys.executable, pathlib.Path(__file__).parent / "aioquic_client.py"], "echo")
            if args.quinn:
                clients["quinn"] = (f"quinn {QUINN_VERSION}", [args.quinn / "quinn-client"], "echo")
            wants_ngtcp2 = not args.servers or any(s.startswith("to-us-ngtcp2") for s in args.servers)
            container = start_container(args.image, folder) if wants_ngtcp2 else None
            clients["ngtcp2"] = ("ngtcp2 (Blood's pkg/quic)", ["docker", "exec", container, "client"], "echo")
            for key, (name, client, both) in clients.items():
                checks |= {
                    f"to-us-{key}": own_with(name, client),
                    f"to-us-{key}-retry": own_with(name, client, mode=["echo", "20000"], retry=True),
                    f"to-us-{key}-update": own_with(name, client, mode=["update"]),
                    f"to-us-{key}-follow": own_with(name, client, mode=["follow"], updates=True),
                    f"to-us-{key}-resume": own_with(name, client, mode=["resume"]),
                    f"to-us-{key}-echo": own_with(name, client, mode=["echo", "20000"]),
                    f"to-us-{key}-transfer": own_with(name, client, mode=["transfer"], both=both),
                }
                if key in ("bquic", "aioquic"):
                    checks[f"to-us-{key}-messages"] = own_with(name, client, mode=["messages", "40"])
            # `pkg/quic` has no way to.
            del checks["to-us-ngtcp2-resume"]
            if args.example and args.example_server:
                example = lambda port: check_own_server("the example client", [args.example], folder, port, [args.example_server], mode=["example"])
                checks["to-us-example"] = example
        try:
            if unknown := [name for name in args.servers if name not in checks]:
                parser.error(f"no such check: {', '.join(unknown)}. With these options there are: {', '.join(checks)}. See README.md for the options that add more.")
            # Not in parallel: they would share this process's time.
            results = [await checks[server](next(ports)) for server in args.servers or checks]
        finally:
            if container:
                subprocess.run(["docker", "rm", "-f", container], check=True, capture_output=True)
    raise SystemExit(0 if all(results) else 1)


asyncio.run(main())

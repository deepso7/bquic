<h1>
  <picture>
    <source media="(prefers-color-scheme: dark)" srcset="assets/logo/bquic-3d-dark.png">
    <img alt="bquic" src="assets/logo/bquic-3d-light.png" width="400">
  </picture>
</h1>

QUIC v1 (RFC 9000, 9001, 9002), HTTP/3 (RFC 9114), and WebTransport in pure [Blood](https://github.com/anomalyco/blood): sans-I/O protocol engines paired with small UDP drivers and a multi-core server runner.

> [!WARNING]
> **Experimental, unaudited, and not ready for production.** The QUIC v1 client and server interoperate with [quinn, ngtcp2, and aioquic](interop/README.md) and have been tuned for performance. HTTP/3 and WebTransport are only tested against themselves so far, in memory and over loopback UDP, not yet against other implementations or browsers. Neither `bquic` nor Blood's pre-alpha cryptography has been externally reviewed or audited.

## Overview

### Packages

| Package | Path | Description |
|---|---|---|
| `bquic` | [`pkg/bquic`](pkg/bquic) | Sans-I/O QUIC engine (`needs {}`: no sockets, clock, or randomness) and RFC 9000 section 16 helpers `varint_len`, `encode_varint`, `decode_varint` |
| `bquic.io` | [`pkg/bquic/io`](pkg/bquic/io) | UDP `Client`, `Server`, and `Listener` |
| `bquic.cores` | [`pkg/bquic/cores`](pkg/bquic/cores) | Multi-core server runner (one `Server` per CPU core on Linux) |
| `bquic.h3` | [`pkg/bquic/h3`](pkg/bquic/h3) | Sans-I/O HTTP/3: `Session`, codecs, and message validation |
| `bquic.h3.io` | [`pkg/bquic/h3/io`](pkg/bquic/h3/io) | HTTP/3 over UDP: a `Client`, and a `Server` that borrows a `bquic.io.Server` |
| `bquic.wt` | [`pkg/bquic/wt`](pkg/bquic/wt) | Sans-I/O WebTransport over HTTP/3: `Transport` |

### Scope

- **QUIC v1:** Client and server handshakes, session resumption, streams, unreliable messages (RFC 9221), flow control, CUBIC loss recovery, key updates, path validation, Retry & per-address handshake limits, PMTU probing, Linux UDP GSO/GRO batching, and multi-core serving. All v1 milestones are complete — see [PLAN.md](PLAN.md) for the full design.
- **HTTP/3:** RFC 9114 with static-only QPACK (RFC 9204), extensible priorities (RFC 9218), Extended CONNECT (RFC 9220), and HTTP/3 datagrams (RFC 9297). `bquic.h3.io` adds a pull-based client and a server that works on one or many cores and can share its port with other ALPNs.
- **WebTransport over HTTP/3:** Drafts 02 and 07, one session at a time per connection, with capsules, datagrams, 32-bit application error codes, and streams handed over without an extra copy.
- **Not implemented:** Dynamic QPACK, HTTP/3 server push, `RESET_STREAM_AT` (which WebTransport draft 13 and later need), 0-RTT, client certificates, active connection migration, QUIC v2, and Windows. See [Later](PLAN.md#later).

## Performance

<picture>
  <source media="(prefers-color-scheme: dark)" srcset="interop/speed/perf-dark.svg">
  <img alt="Bar charts of the numbers in the table below" src="interop/speed/perf-light.svg">
</picture>

### Single-core server (`secnetperf` over loopback)

| Benchmark | bquic | msquic | quinn | s2n-quic | quic-go | TCP + TLS 1.3 |
|---|---:|---:|---:|---:|---:|---:|
| Download, 1 stream (Gbit/s) | 14.4 | 13.0 | 7.8 | 12.1 | 8.5 | 27.4 |
| Upload, 1 stream (Gbit/s) | 13.7 | 13.7 | 13.3 | 12.9 | 7.2 | 28.5 |
| New connections (k/s) | 8.4 | 4.9 | 6.0 | 6.7 | 5.7 | 1.2 |
| Requests, 40 concurrent (k/s) | 181 | 81 | 159 | 128 | 53 | 114 |
| Requests, 400 concurrent (k/s) | 291 | 282 | 257 | 217 | 103 | 266 |
| Single request latency, median (µs, lower is better) | 65 | 72 | 73 | 70 | 84 | 102 |
| Server CPU per request, 40 concurrent (µs, lower is better) | 10.9 | 24.5 | 12.1 | 13.6 | 37.3 | 16.8 |

- **Setup:** bquic (`77b0fa4`), msquic 2.6.5, quinn 0.11.12, s2n-quic 1.93.0, quic-go 0.67.0, and `secnetperf`'s TCP + TLS 1.3 server on AWS EC2 `c8i-flex.2xlarge` (Intel Xeon 6975P-C, 4 physical cores, Linux 7.0). All servers ran against msquic's `secnetperf` client over loopback: 1 physical core (2 hardware threads) for the server, 3 cores for the client. Medians of 9 two-second rounds (27 Dec 2026); requests send 512 B and receive 4,000 B.
- **Ahead or level:** Ahead of the other QUIC libraries on single-stream downloads (14.4 Gbit/s), new connections (8.4k/s), 40 concurrent requests (181k/s), single-request latency (65 µs), and server CPU per request (10.9 µs). Level with msquic on single-stream uploads (both 13.7 Gbit/s). On 400 concurrent requests, bquic is slightly ahead of msquic in median (291k/s vs 282k/s), but the ranges overlap (274k to 299k vs 278k to 286k).
- **Behind:** Only TCP + TLS 1.3 on loopback transfers (27.4 Gbit/s download, 28.5 Gbit/s upload). On loopback, TCP uses 64 kB packets offloaded to the kernel, which does not reflect real networks.

### Simulated latency (20 MB download, lossless)

Each library uses its own client on the same machine, measured 27 Dec 2026 with bquic `v0.2.0` (median of 15 rounds, MB/s):

| Round trip | bquic | quinn | s2n-quic | quic-go | ngtcp2 |
|---|---:|---:|---:|---:|---:|
| 40 ms | 34.4 | 17.9 | 26.4 | 39.6 | 36.0 |
| 100 ms | 14.1 | 8.2 | 13.5 | 17.8 | 14.8 |

### Multi-core scaling (2 physical cores)

With two physical cores for the server and two for the client, 400 concurrent requests (10 connections x 40 streams) reach a median of 503k requests/s for bquic (range 435k to 568k). TCP reaches 431k (396k to 527k), msquic 370k (214k to 459k), quinn 309k, quic-go 197k, and s2n-quic 160k. The msquic result varies a lot between rounds and runs. In an earlier run its median was 561k. In most other 2-core cases the client became CPU-bound first. A single connection always runs on one core, and with few connections load across cores can be uneven.

### Reproducing

Requires `uv` and Docker:

```sh
uv run interop/speed/run.py --linux --cores 1,2 perf
```

See [interop/speed/README.md](interop/speed/README.md) for all benchmark cases and methodology caveats.

## Installation

The API may still change between releases, so depend on a tag (latest: `v0.4.1`) in your `package.blood`, then run `blood pkg lock`. Workspaces place `grants` in `workspace.blood`.

### Client (`bquic.io`)

```blood
caps: [.Clock, .Fs, .Net, .Random, .Stdio]
deps: [
    Dep {
        name: "bquic.io"
        source: .Git { url: "https://github.com/deepso7/bquic", tag: "v0.4.1", path: "pkg/bquic/io" }
        caps: [.Clock, .Fs, .Net, .Random]
        allow_ffi: true
    }
]
grants: [
    Grant { via: ["bquic.io", "bquic"], source: .Git { url: "https://github.com/deepso7/bquic", path: "pkg/bquic" }, caps: [.Fs] }
    Grant { via: ["bquic.io", "tls"], source: .Blood, caps: [.Fs] }
]
```

- **Capabilities:** `.Net` (sockets & DNS), `.Clock` (timers & certificate validity), `.Random` (keys), `.Fs` (system root certificates), plus whatever your package uses itself (`.Stdio` above).
- **`allow_ffi: true`:** Required for the four libc functions behind `bquic.io.Native` (see [Socket tuning](#socket-tuning)).
- **Direct `tls` types:** If you use `tls.TrustStore` (for `ClientConfig.trust`) or `tls.ServerIdentity` (such as for a single-core `bquic.io` server), add `Dep { name: "tls", source: .Blood, caps: [.Fs] }` and remove the `Grant` for `tls`.

### Multi-core server (`bquic.cores` + `bquic.io`)

Servers using `bquic.cores` depend on both `bquic.cores` and `bquic.io` (with `allow_ffi: true`), `tls`, and the `.Scheduler` capability for spawning tasks:

```blood
caps: [.Clock, .Fs, .Net, .Random, .Scheduler]
deps: [
    Dep {
        name: "bquic.cores"
        source: .Git { url: "https://github.com/deepso7/bquic", tag: "v0.4.1", path: "pkg/bquic/cores" }
        caps: [.Clock, .Fs, .Net, .Random, .Scheduler]
        allow_ffi: true
    }
    Dep {
        name: "bquic.io"
        source: .Git { url: "https://github.com/deepso7/bquic", tag: "v0.4.1", path: "pkg/bquic/io" }
        caps: [.Clock, .Fs, .Net, .Random]
        allow_ffi: true
    }
    Dep { name: "tls", source: .Blood, caps: [.Fs] }
]
grants: [Grant { via: ["bquic.cores", "bquic"], source: .Git { url: "https://github.com/deepso7/bquic", path: "pkg/bquic" }, caps: [.Fs] }]
```

### HTTP/3 (`bquic.h3.io`)

`bquic.h3`, `bquic.h3.io`, and `bquic.wt` are new in `v0.4.0`. Use the same tag for every bquic package:

```blood
caps: [.Clock, .Fs, .Net, .Random, .Stdio]
deps: [
    Dep { name: "bquic.h3", source: .Git { url: "https://github.com/deepso7/bquic", tag: "v0.4.1", path: "pkg/bquic/h3" }, caps: [.Fs] }
    Dep {
        name: "bquic.h3.io"
        source: .Git { url: "https://github.com/deepso7/bquic", tag: "v0.4.1", path: "pkg/bquic/h3/io" }
        caps: [.Clock, .Fs, .Net, .Random]
        allow_ffi: true
    }
    Dep {
        name: "bquic.io"
        source: .Git { url: "https://github.com/deepso7/bquic", tag: "v0.4.1", path: "pkg/bquic/io" }
        caps: [.Clock, .Fs, .Net, .Random]
        allow_ffi: true
    }
]
grants: [
    Grant { via: ["bquic.h3", "bquic"], source: .Git { url: "https://github.com/deepso7/bquic", path: "pkg/bquic" }, caps: [.Fs] }
    Grant { via: ["bquic.io", "tls"], source: .Blood, caps: [.Fs] }
]
```

### Engine only (`bquic`)

The sans-I/O engine requires no network access and no `allow_ffi` (`.Fs` is declared only because `tls` requires it):

```blood
deps: [Dep { name: "bquic", source: .Git { url: "https://github.com/deepso7/bquic", tag: "v0.4.1", path: "pkg/bquic" }, caps: [.Fs] }]
grants: [Grant { via: ["bquic", "tls"], source: .Blood, caps: [.Fs] }]
```

## Quick Start

### Client

```blood
namespace app

pub fn main()
    needs { std.sys.Net, std.sys.Dns, std.sys.Poll, std.sys.Clock, std.sys.Random, std.sys.TlsRoots, std.sys.Stdio }
    fails { bquic.io.Error, std.sys.IoError } {
    provide { bquic.io.Native } {
        let c = bquic.io.connect("example.com:443", .{ alpn: ["echo"] })?
        defer c.close()
        std.sys.Stdio.write_out(c.request("hello", 65536)?)?
    }
}
```

This connects to the server, verifies its certificate against the system root store, sends `"hello"` on a new stream, and reads up to 64 KiB of the reply.

- Full example with error reporting: [examples/client/main.blood](examples/client/main.blood)
- Working with streams and events directly: top of [client.blood](pkg/bquic/io/client.blood)

### Server

```blood
provide { std.tasks.PoolTasks, bquic.io.Native } {
    let identity = tls.ServerIdentity.from_pem(chain, key, [])?
    let config = bquic.ServerConfig { identities: [move identity], alpn: ["echo"], limits: .{ uni_streams: 0 } }
    bquic.cores.serve(address, move config) { mut server => try work(mut server) }?
}

fn work(mut server: bquic.io.Server) needs { std.sys.Net, std.sys.Poll, std.sys.Clock, std.sys.Random, bquic.io.Native } fails { bquic.io.Error } {
    let buf = std.bytes.Bytes.new()
    while server.next()? is .Some(e) {
        match e {
            .Readable(s) | .Writable(s) => echo(mut server, s, mut buf) catch { _ => server.abandon(s, 1) }
            _ => {}
        }
    }
}
```

Here `chain` and `key` are PEM file contents, `address` is a `std.sys.SocketAddr`, and `echo` is your stream handler (setting `uni_streams: 0` disables client-only unidirectional streams since an echo server has nothing to reply on them).

- **Multi-core scaling:** On Linux, `work` runs once per CPU core, each with its own `Server`. Connections stay pinned to their core even if the client's address changes. Elsewhere (e.g. macOS), the server runs on a single core.
- **Limits & lifecycle:** `ServerConfig` limits apply across all cores combined. If any handler returns or fails, all cores stop and `serve` returns the first failure. Share state across handlers with `std.sync.Atomic` or `std.sync.Mutex`.
- **Single-core or custom control:** Use `bquic.io.listen` for a single-core `Server` without tasks or `.Scheduler`, or `bquic.io.Listener` ([listener.blood](pkg/bquic/io/listener.blood)) to start tasks yourself, inspect the bound port first, or stop from another task.
- **References:** Complete echo server in [examples/server/main.blood](examples/server/main.blood); event handling in [server.blood](pkg/bquic/io/server.blood); shared state & custom errors in [serve.blood](pkg/bquic/cores/serve.blood).

### HTTP/3

```blood
let c = bquic.h3.io.Client.connect("example.com", 443, .{ alpn: [] }, .{})?
defer c.close()
let response = c.request("GET", "/", [], [], 1_048_576)?   // extra headers, body, reply limit
```

`response` has `head.status`, `headers`, `body`, and `trailers`. The client always offers only `h3`, whatever `alpn` says. For streaming or concurrent requests, use `send_request`, `write_body`, `read_body`, and `next`.

On a server, put `bquic.h3.ALPN` in `ServerConfig.alpn`, and make one `bquic.h3.io.Server` for each `bquic.io.Server`, so one per `work` with `bquic.cores`:

```blood
let h3 = bquic.h3.io.Server.new(.{})?
while h3.next(mut server)? is .Some(e) {
    if !h3.handle(mut server, e)? {
        raw(mut server, e)   // a wake-up, or a connection with another ALPN
        continue
    }
    while h3.event() is .Some(event) {
        if event is .Request { stream, .. } {
            h3.send_response(mut server, stream, [bquic.h3.Header.new(":status", "204")], true) ?? ()
        }
    }
}
```

With `alpn: [bquic.h3.ALPN, "echo"]`, one port serves HTTP/3 and your own protocol. Handlers of `bquic.cores.serve` can only fail with `bquic.io.Error`, so handle HTTP/3's errors inside `work`.

### WebTransport

`bquic.wt.Transport` works on a `bquic.io` client or server directly, not through `bquic.h3.io`. Lend it the connection with `with`, give it every event with `handle`, then take all that `event` has. A client calls `start` once, right after `connect`. Streams are ordinary `bquic` streams, read and written on the connection.

Both sides need `alpn: [bquic.h3.ALPN]` and a nonzero `limits.message_buffer`. A server should check the `origin` of each `SessionRequest`.

- API: top of [session.blood](pkg/bquic/wt/session.blood)
- Client and server that share a port with raw QUIC by ALPN, with a [certificate trusted by its hash](#trust-a-certificate-by-its-hash): [loopback_tests.blood](pkg/bquic/wt/io/loopback_tests.blood)

### Reconnecting faster

```blood
let session = c.take_session()   // .None until the server has sent one
c.close()
let c = bquic.io.connect(address, move config, move session)?
```

A returning client passes its last session to `connect`. The server sends no certificates and signs nothing, using about a quarter less CPU time across both ends. This saves no round trip. The client checks the server's certificates again each time. `Peer.resumed` tells whether it worked; if not, the handshake is a normal one.

Servers do this by default. `ServerConfig.ticket_lifetime` is 1 day by default, at most 7 days, and 0 turns it off.

### Unreliable messages

```blood
// both sides: limits: .{ message_buffer: 262_144 }
c.send_message(text)?

.MessagesReadable => {
    while c.read_message(mut buf) is .Some(_) {
        handle(buf)
        buf.clear()
    }
}
```

Unreliable messages (datagrams in RFC 9221) suit live media and games, where late data is useless. They are sent once, never resent if lost, and may arrive out of order. Messages and streams share the connection fairly.

They are off by default; both sides set `limits.message_buffer` in bytes. A message must fit in one packet. `max_message()` gives the limit: 1,170 bytes at first, 1,422 once datagrams reach 1,452. `send_message` returns `false` when the queue is full, and `MessagesWritable` signals when there is room. If the reader is too slow, the oldest are dropped. On a `Server`, these calls also take the connection id.

### Trust a certificate by its hash

To reach a server whose certificate no CA has signed, give the SHA-256 hash of its DER, as with [`serverCertificateHashes`](https://www.w3.org/TR/webtransport/#dom-webtransportoptions-servercertificatehashes) in WebTransport: `trust: .CertificateHashes([hash])`, where each `hash` is a `[u8; 32]`. Any one of them will do, so list the old and the new while you replace a certificate.

The certificate must be valid now, for no more than 14 days in all, and have a P-256 or Ed25519 key. RSA is refused. Its issuer and names aren't checked, and system roots aren't loaded. An empty list is a `BadClientConfig`, and a wrong hash fails with `CertificateHashMismatch`.

To get a hash, for example of a certificate made as below but with `-days 14`:

```sh
openssl x509 -in cert.pem -outform der | openssl dgst -sha256
```

### Try the examples

In v0.3, `bquic.io.ClientConfig.trust` defaults to `.System`. To use only the certificates in a PEM file, set `trust: .Roots(tls.TrustStore.from_pem(pem)?)`. The sans-I/O configs (`bquic.ClientConfig` and `bquic.tls.ClientConfig`) require an explicit `bquic.tls.Trust`.

For local testing, pin a single self-signed leaf by putting only that certificate in the PEM file. The client still checks the server name and validity dates. Use `CA:FALSE` because a leaf with `CA:TRUE` fails with `CaAsLeaf`. This OpenSSL command generates a certificate for `localhost`.

```sh
openssl req -x509 -sha256 -nodes -days 30 -keyout key.pem -out cert.pem \
    -newkey ec -pkeyopt ec_paramgen_curve:prime256v1 -pkeyopt ec_param_enc:named_curve \
    -subj /CN=localhost -addext subjectAltName=DNS:localhost -addext basicConstraints=critical,CA:FALSE
```

Then run the server and client in separate terminals (the client prints `hello`):

```sh
blood run bquic_example_server.main -- 127.0.0.1:4433 cert.pem key.pem
blood run bquic_example_client.main -- localhost:4433 "hello" cert.pem
```

[examples/h3](examples/h3/main.blood) fetches a path over HTTP/3 from port 443 of a public server. It trusts the system roots, prints the status to stderr, and the body to stdout:

```sh
blood run bquic_example_h3.main -- cloudflare-quic.com /
```

## Deployment and Tuning

### Public-internet limits and DoS protection

- **Send buffers.** `Limits.connection_send_buffer` bounds the bytes held for sending across all streams on one connection. It defaults to 16 MiB and may be smaller than `Limits.stream_send_buffer`. Finished streams still count until acknowledged or reset. After a short write, wait for `Writable` before retrying.
- **Handshake budget & Retry:** A server permits 1,000 concurrent handshakes by default. Once half are taken, new clients receive a Retry and must return its token to use the remaining slots, preventing spoofed-source floods from starving legitimate clients. Configure via `ServerConfig.retry` and monitor with `Server.wants_retry` and `Server.retry_count`.
- **Per-address limits:** Each address (an IPv4 address or IPv6 `/64`) is limited to 64 concurrent handshakes (`ServerConfig.max_handshakes_per_address`). Most of those slots are reserved for address-validated clients so spoofing cannot lock out a victim. If you lower the global totals, lower this too.
- **Public servers vs. proxies:** Completed handshakes stop counting against the handshake limit, so set `max_connections_per_address` on public servers. It is off by default because proxies and load balancers can funnel all clients through one address (in that setup, raise `max_handshakes_per_address` as well). Track rejections with `Server.turned_away_count`.
- **What still needs a firewall or front-end:**
  - *Many addresses:* Under default settings, spoofed sources can fill half the handshake slots and 9 real addresses (or a single IPv6 `/48`, which holds 65,536 `/64`s) can fill the rest.
  - *Raw packet volume:* Traffic exceeding link, socket, or CPU capacity will crowd out real clients regardless of server logic.

See [PLAN.md](PLAN.md#limits-for-each-address) for full details.

### Socket tuning

`listen` and `connect` automatically tune sockets for large buffers, Don't Fragment, and (on Linux) batched sends and receives — roughly 2x faster loopback downloads and up to 1.7x faster uploads on Linux. Any option the OS refuses is skipped gracefully; inspect `tuning` on a client or server to see what took effect. For larger buffers on Linux, raise `net.core.rmem_max` and `net.core.wmem_max`.

Because Blood's `std` cannot configure these socket options or call `recvmsg`, `bquic.io` calls four libc functions directly (`setsockopt`, `getsockopt`, `recvmsg`, `memset`; there is no C code — see [PLAN.md](PLAN.md#runs)). Blood enforces explicit opt-in via `bquic.io.Native`:

- `main` wraps driver calls in `provide { bquic.io.Native }`.
- Helper functions calling `listen`, `connect`, `next`, or `request` declare `needs { bquic.io.Native }`.
- Simulated networks (such as `std.sim.NetEnv`) work the same way; OS calls are never made on non-native sockets.

### Datagram size (PMTU)

Datagrams start at 1,200 bytes and probe up to 1,452 bytes if the path supports it. Override the cap with `max_datagram` in client or server config:

- Only raise above 1,452 on loopback or networks where every hop supports jumbo frames (e.g. `8952` for 9,000-byte MTU; maximum UDP payload is `65,527`).
- If the OS cannot guarantee Don't Fragment, datagrams remain at 1,200 bytes.

See [PLAN.md](PLAN.md#datagram-size) for how probing works.

## Development and Testing

Requires Blood and Clang 16+ on macOS 15+ (Apple Silicon) or Linux. `workspace.blood` pins the Blood version, and `blood` downloads it automatically if needed.

```sh
blood pkg fetch       # once, to download dependencies
blood check
blood lint pkg
blood test            # debug
blood test --release
```

### Further documentation

- [PLAN.md](PLAN.md) — architecture, protocol rules, performance notes, and milestones
- [interop/README.md](interop/README.md) — interop tests against quinn, ngtcp2, and aioquic
- [interop/speed/README.md](interop/speed/README.md) — benchmark suite and caveats

## License

[MIT](LICENSE). Some files are adapted from Blood, also under MIT — see [THIRD-PARTY-NOTICES.md](THIRD-PARTY-NOTICES.md).

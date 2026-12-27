<h1>
  <picture>
    <source media="(prefers-color-scheme: dark)" srcset="assets/logo/bquic-3d-dark.png">
    <img alt="bquic" src="assets/logo/bquic-3d-light.png" width="400">
  </picture>
</h1>

QUIC v1 (RFC 9000, 9001, 9002) in pure [Blood](https://github.com/anomalyco/blood): a sans-I/O engine and a small UDP driver.

**Experimental, unaudited and not ready for use.** The client and the server work against other implementations and have been tuned, but nobody outside this project has reviewed or attacked them yet. Blood is pre-alpha and its own cryptography is unaudited too.

Not in v1: 0-RTT, resumption, client certificates, active migration, datagrams, HTTP/3, QUIC v2 and Windows. [PLAN.md](PLAN.md#goals) has the whole list.

| Package | Folder | What it is |
|---|---|---|
| `bquic` | `pkg/bquic` | The engine. No sockets, clock or randomness |
| `bquic.io` | `pkg/bquic/io` | A client and a server, over UDP |
| `bquic.cores` | `pkg/bquic/cores` | Runs a server on every CPU core, in one call |

[interop/](interop/README.md) tries both against quinn, ngtcp2 and aioquic.

## Using it

### A client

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

This opens a connection, checks the server's certificate against the system's roots, sends `hello` on a new stream and reads the reply, up to 64 KiB. [examples/client](examples/client/main.blood) also says what went wrong if it fails. The top of [client.blood](pkg/bquic/io/client.blood) shows how to use streams and events.

### A server

```blood
provide { std.tasks.PoolTasks, bquic.io.Native } {
    let identity = tls.ServerIdentity.from_pem(chain, key, [])?
    let config = bquic.ServerConfig { identities: [move identity], alpn: ["echo"], limits: .{ uni_streams: 0 } }
    bquic.cores.serve(address, move config) { mut server => try work(mut server) }?
}

fn work(mut server: bquic.io.Server) needs { std.sys.Net, std.sys.Poll, std.sys.Clock, bquic.io.Native } fails { bquic.io.Error } {
    let buf = std.bytes.Bytes.new()
    while server.next()? is .Some(e) {
        match e {
            .Readable(s) | .Writable(s) => echo(mut server, s, mut buf) catch { _ => server.abandon(s, 1) }
            _ => {}
        }
    }
}
```

`work` runs once on each CPU core, with a `Server` of its own. Each gets some of the clients, and a connection stays on its core even if the client's address changes. The limits in `ServerConfig` are for all cores together. If one handler returns or fails, all stop, and the call returns the first failure. Handlers can share a `std.sync.Atomic` or a `std.sync.Mutex`. Only Linux spreads clients over cores. Elsewhere the server has one.

`chain` and `key` are the contents of PEM files, `address` is a `std.sys.SocketAddr`, and `echo` is a dozen lines of yours that read and write. It has no answer for a stream that only the client can write to, so `uni_streams` is 0. [examples/server](examples/server/main.blood) is the whole program. The top of [server.blood](pkg/bquic/io/server.blood) says what to know about events, `bquic.ServerConfig` what can be set, and the top of [serve.blood](pkg/bquic/cores/serve.blood) how to share state and return errors of your own.

For one core, `bquic.io.listen` makes a single `Server` without tasks and needs no `.Scheduler`. To start the tasks yourself, learn the port first or stop from another task, use `bquic.io.Listener` ([listener.blood](pkg/bquic/io/listener.blood)).

### Trying the examples

The top of [examples/server](examples/server/main.blood) has the command that makes `cert.pem` and `key.pem` for `localhost`. Then run these in two terminals, and the client prints `hello`:

```sh
blood run bquic_example_server.main -- 127.0.0.1:4433 cert.pem key.pem
blood run bquic_example_client.main -- localhost:4433 "hello" cert.pem
```

### On the open internet

A server has places for 1000 handshakes at once. Once at least half of them are taken, by whatever clients, new ones are sent a Retry, and only those that come back with its token get one of the others. So a flood of packets with forged addresses doesn't keep real clients out. `ServerConfig.retry` can make that the rule or turn it off, and `Server.wants_retry` and `Server.retry_count` show whether it is in use.

One machine can't take every place either. An address, which is an IPv4 address or an IPv6 /64, has at most 64 of the 1000 handshakes: `ServerConfig.max_handshakes_per_address`. Most of those are only for clients that have shown that they are where they say, so nobody is shut out because someone forges their address. If you lower the totals, lower this too. Handshakes that are complete no longer count there, so on a public server also set `max_connections_per_address`. It is off by default, because behind a proxy or load balancer all clients can have the same address. In that case raise the first limit too. `Server.turned_away_count` says how often a client was turned away for either.

What is left needs something in front, such as a firewall:

- **Many addresses.** With the defaults, forged addresses can take half of the places for handshakes, and 9 real ones the other half. A botnet has more than that, and so does anyone with an IPv6 /48, which is 65,536 times a /64.
- **Plain volume.** More packets than the link, the socket or the CPU takes keep real clients out, whatever the server does with them.

[PLAN.md](PLAN.md#limits-for-each-address) has the details.

### The socket

`listen` and `connect` get the most out of the socket: large buffers, no splitting of datagrams by IP and, on Linux, many datagrams in one system call. There a download over loopback is twice as fast with that, and an upload up to 1.7 times. What the system refuses is done without, and `tuning`, on both a client and a server, says what it granted. For larger buffers than Linux allows, raise `net.core.rmem_max` and `net.core.wmem_max`.

`std` can't do all of that. So `bquic.io` calls four functions of the C library, `setsockopt`, `getsockopt`, `recvmsg` and `memset`, and Blood wants `main` to agree to that with `provide { bquic.io.Native }`. Whatever opens a socket or waits for one needs it, such as `listen`, `connect`, `next` and `request`. A function that calls them for `main` has `needs { bquic.io.Native }`. [PLAN.md](PLAN.md#runs) says what the last two are for. There is no C code.

In tests it is the same, also on a simulated network such as `std.sim.NetEnv`: the system is never asked about sockets that aren't its own.

### Datagram size

Datagrams start at 1200 bytes and grow to 1452 if the path carries that. `max_datagram`, in both configs, changes the limit. Raise it only on loopback or where every link carries jumbo frames: 8952 fits links that take 9000 bytes. The cap is 65,527, the most that UDP can carry. If the system doesn't promise to keep datagrams whole, they stay at 1200. [PLAN.md](PLAN.md#datagram-size) says how the search works.

### In your package

The API may still change between versions, so depend on a tag (the latest is `v0.1.0`). In your `package.blood`:

```blood
caps: [.Clock, .Fs, .Net, .Random, .Stdio]
deps: [
    Dep {
        name: "bquic.io"
        source: .Git { url: "https://github.com/deepso7/bquic", tag: "v0.1.0", path: "pkg/bquic/io" }
        caps: [.Clock, .Fs, .Net, .Random]
        allow_ffi: true
    }
]
grants: [
    Grant { via: ["bquic.io", "bquic"], caps: [.Fs] }
    Grant { via: ["bquic.io", "tls"], caps: [.Fs] }
]
```

Then run `blood pkg lock`. The first `caps` are your own package's: the four that `bquic.io` needs, and what you use yourself, here `.Stdio` to print. `.Net` is for sockets and DNS, `.Clock` for timers and to judge certificates by, `.Random` for keys, and `.Fs` only for the system's root certificates. `allow_ffi` is for the four C functions behind `bquic.io.Native`. To name `tls.TrustStore`, for `ClientConfig.roots`, or `tls.ServerIdentity`, add `Dep { name: "tls", source: .Blood, caps: [.Fs] }` and leave out the grant for it. Workspaces keep `grants` in `workspace.blood`.

A server that uses `bquic.cores` depends on it as well as on `bquic.io`, both with `allow_ffi: true`, and needs the `.Scheduler` capability, which is for starting tasks. A client doesn't need either.

```blood
caps: [.Clock, .Fs, .Net, .Random, .Scheduler]
deps: [
    Dep {
        name: "bquic.cores"
        source: .Git { url: "https://github.com/deepso7/bquic", tag: "v0.1.0", path: "pkg/bquic/cores" }
        caps: [.Clock, .Fs, .Net, .Random, .Scheduler]
        allow_ffi: true
    }
    Dep {
        name: "bquic.io"
        source: .Git { url: "https://github.com/deepso7/bquic", tag: "v0.1.0", path: "pkg/bquic/io" }
        caps: [.Clock, .Fs, .Net, .Random]
        allow_ffi: true
    }
    Dep { name: "tls", source: .Blood, caps: [.Fs] }
]
grants: [Grant { via: ["bquic.cores", "bquic"], caps: [.Fs] }]
```

The engine alone needs no network and no `allow_ffi`. Its `path` is `pkg/bquic`, and `.Fs` is there only because `tls` declares it:

```blood
deps: [Dep { name: "bquic", source: .Git { url: "https://github.com/deepso7/bquic", tag: "v0.1.0", path: "pkg/bquic" }, caps: [.Fs] }]
grants: [Grant { via: ["bquic", "tls"], caps: [.Fs] }]
```

## Speed

These numbers compare bquic (commit `dcd9f3e`) with msquic 2.6.5, quinn 0.11.12, s2n-quic 1.93.0, quic-go 0.67.0 and `secnetperf`'s own TCP + TLS 1.3 server. Every server ran against the same client, `secnetperf` from msquic, over loopback on one machine with no real network in between. The server had one physical core and the client the other three (AWS EC2 c8i-flex.2xlarge, Intel Xeon 6975P-C, 4 physical cores, Linux 7.0). Each server may use both hardware threads of that core, and bquic runs one worker on each. Values are medians of 9 two-second rounds on 27 December 2026. Requests send 512 bytes and get 4000 back. Higher is better, except for response time and CPU time.

<picture>
  <source media="(prefers-color-scheme: dark)" srcset="interop/speed/perf-dark.svg">
  <img alt="Bar charts of the numbers in the table below" src="interop/speed/perf-light.svg">
</picture>

| | bquic | msquic | quinn | s2n-quic | quic-go | TCP + TLS 1.3 |
|---|---|---|---|---|---|---|
| Download, one stream, Gbit/s | 10.9 | 13.3 | 7.8 | 11.9 | 8.5 | 27.5 |
| Upload, one stream, Gbit/s | 13.9 | 13.9 | 13.4 | 13.4 | 7.5 | 28.6 |
| New connections, thousand/s | 8.8 | 4.9 | 6.2 | 7.0 | 5.8 | 1.2 |
| Requests, 40 at a time, thousand/s | 175 | 81 | 160 | 130 | 53 | 118 |
| Requests, 400 at a time, thousand/s | 291 | 279 | 259 | 219 | 104 | 262 |
| One request, lower is better, µs, median | 65 | 70 | 72 | 69 | 84 | 101 |
| CPU time for each of 40 at a time, µs | 11.3 | 24.4 | 12.0 | 13.4 | 36.9 | 16.4 |

- Ahead or level: most new connections (8.8 thousand/s), most requests at 40 at a time (175 thousand/s, ahead of quinn at 160), shortest median response time for one request at a time (65 microseconds) and least server CPU time per request in the 40-at-a-time test (11.3 microseconds, close to quinn at 12.0). At 400 requests at a time, bquic has the highest median (291 thousand/s), though the lead over msquic (279) is small and their ranges overlap (276 to 301 against 264 to 287). One-stream uploads (13.9 Gbit/s) are level with msquic (13.9).
- Behind: slower than msquic (13.3) and s2n-quic (11.9) on one-stream downloads (10.9 Gbit/s), and behind TCP in both transfers (27.5 Gbit/s download, 28.6 upload).

A separate test on the same machine downloads 20 MB over a simulated path without packet loss, with each library using its own client (median of 15 rounds, MB/s). Here quic-go is fastest and bquic is close behind ngtcp2.

| Round trip | bquic | quinn | s2n-quic | quic-go | ngtcp2 |
|---|---|---|---|---|---|
| 40 ms | 34.5 | 18.8 | 28.2 | 40.1 | 36.1 |
| 100 ms | 14.1 | 8.2 | 13.4 | 17.9 | 14.8 |

With two physical cores for the server, two for the client and 400 requests at a time (10 connections with 40 each), bquic answers 496 thousand/s, msquic 561, TCP 372, quinn 331, quic-go 201 and s2n-quic 161. The results varied a lot between rounds: 424 to 575 for bquic and 312 to 575 for msquic. In most other two-core tests the client ran out of CPU first, so they say little about the servers. One connection always uses one core, so a single download doesn't get faster with more cores. With few connections the load can be uneven. Over loopback, TCP sends 64 kB packets and the kernel does much of the work, so its transfer speed there says little about a real network.

Repeat the first test (needs `uv` and Docker):

```sh
uv run interop/speed/run.py --linux --cores 1,2 perf
```

See [interop/speed](interop/speed/README.md) for all cases and what isn't fair.

## Status

[PLAN.md](PLAN.md) has the design and what "done" means for each milestone.

| # | Milestone | Status |
|---|---|---|
| 1 | Packet and frame codecs, Initial keys, packet protection | Done |
| 2 | Client handshake | Done |
| 3 | Streams, flow control, loss recovery, congestion control, key updates, close | Done |
| 4 | `bquic.io` client | Done |
| 5 | Server | Done |
| 6 | Speed | Done |

## Running the checks

You need Blood and Clang 16 or later, on macOS 15+ (Apple Silicon) or Linux. `workspace.blood` pins the Blood version, and `blood` downloads it if you have another one.

```sh
blood pkg fetch       # once, to download dependencies
blood check
blood lint pkg
blood test            # debug
blood test --release
```

## License

[MIT](LICENSE). Some files are adapted from Blood, also under MIT: see [THIRD-PARTY-NOTICES.md](THIRD-PARTY-NOTICES.md).

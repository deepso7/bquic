# bquic

QUIC v1 (RFC 9000, 9001, 9002) in pure [Blood](https://github.com/anomalyco/blood): a sans-I/O engine and a small UDP driver.

**Experimental, unaudited and not ready for use.** The client and the server work against other implementations and have been tuned, but nobody outside this project has reviewed or attacked them yet. Blood is pre-alpha and its own cryptography is unaudited too.

Not in v1: 0-RTT, resumption, client certificates, active migration, datagrams, HTTP/3, QUIC v2 and Windows. [PLAN.md](PLAN.md#goals) has the whole list.

| Package | Folder | What it is |
|---|---|---|
| `bquic` | `pkg/bquic` | The engine. No sockets, clock or randomness |
| `bquic.io` | `pkg/bquic/io` | A client and a server, over UDP |

[interop/](interop/README.md) tries both against quinn, ngtcp2 and aioquic.

## Using it

### A client

```blood
namespace app

pub fn main()
    needs { std.sys.Net, std.sys.Dns, std.sys.Poll, std.sys.Clock, std.sys.Random, std.sys.TlsRoots, std.sys.Stdio }
    fails { bquic.io.Error, std.sys.IoError } {
    let c = provide { bquic.io.Native } { bquic.io.connect("example.com:443", .{ alpn: ["echo"] })? }
    defer c.close()
    std.sys.Stdio.write_out(c.request("hello", 65536)?)?
}
```

This opens a connection, checks the server's certificate against the system's roots, sends `hello` on a new stream and reads the reply, up to 64 KiB. [examples/client](examples/client/main.blood) also says what went wrong if it fails. The top of [client.blood](pkg/bquic/io/client.blood) shows how to use streams and events.

### A server

```blood
let identity = tls.ServerIdentity.from_pem(chain, key, [])?
let server = provide { bquic.io.Native } { bquic.io.listen(address, .{ identities: [move identity], alpn: ["echo"], limits: .{ uni_streams: 0 } })? }
defer server.close()

let buf = std.bytes.Bytes.new()
while server.next()? is .Some(e) {
    match e {
        .Readable(s) | .Writable(s) => echo(mut server, s, mut buf) catch { _ => server.abandon(s, 1) }
        _ => {}
    }
}
```

This serves any number of clients from one task. `chain` and `key` are the contents of PEM files, `address` is a `std.sys.SocketAddr`, and `echo` is a dozen lines of yours that read and write. It has no answer for a stream that only the client can write to, so `uni_streams` is 0. [examples/server](examples/server/main.blood) is the whole program. The top of [server.blood](pkg/bquic/io/server.blood) says what to know about events, and `bquic.ServerConfig` what can be set, such as how many clients there may be.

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

`listen` and `connect` get the most out of the socket: large buffers, no splitting of datagrams by IP and, on Linux, many datagrams in one system call. There a download over loopback is twice as fast with that. What the system refuses is done without, and `tuning`, on both a client and a server, says what it granted. For larger buffers than Linux allows, raise `net.core.rmem_max` and `net.core.wmem_max`.

`std` can't set those options. So `bquic.io` calls two functions of the C library, `setsockopt` and `getsockopt`, and Blood wants `main` to agree to that with `provide { bquic.io.Native }`. Only `listen`, `connect` and `connect_addr` need it. A function that calls them for `main` has `needs { bquic.io.Native }`. There is no C code.

In tests it is the same, also on a simulated network such as `std.sim.NetEnv`: the system is never asked about sockets that aren't its own.

### Datagram size

Datagrams start at 1200 bytes and grow to 1452 if the path carries that. `max_datagram`, in both configs, changes the limit. Raise it only on loopback or where every link carries jumbo frames: 8952 fits links that take 9000 bytes. The cap is 65,527, the most that UDP can carry. If the system doesn't promise to keep datagrams whole, they stay at 1200. [PLAN.md](PLAN.md#datagram-size) says how the search works.

### In your package

`bquic` isn't released, so depend on a commit. In your `package.blood`:

```blood
caps: [.Clock, .Fs, .Net, .Random, .Stdio]
deps: [
    Dep {
        name: "bquic.io"
        source: .Git { url: "https://github.com/deepso7/bquic", rev: "<commit>", path: "pkg/bquic/io" }
        caps: [.Clock, .Fs, .Net, .Random]
        allow_ffi: true
    }
]
grants: [
    Grant { via: ["bquic.io", "bquic"], caps: [.Fs] }
    Grant { via: ["bquic.io", "tls"], caps: [.Fs] }
]
```

Then run `blood pkg lock`. The first `caps` are your own package's: the four that `bquic.io` needs, and what you use yourself, here `.Stdio` to print. `.Net` is for sockets and DNS, `.Clock` for timers and to judge certificates by, `.Random` for keys, and `.Fs` only for the system's root certificates. `allow_ffi` is for the two C functions behind `bquic.io.Native`. To name `tls.TrustStore`, for `Config.roots`, or `tls.ServerIdentity`, add `Dep { name: "tls", source: .Blood, caps: [.Fs] }` and leave out the grant for it. Workspaces keep `grants` in `workspace.blood`.

The engine alone needs no network and no `allow_ffi`. Its `path` is `pkg/bquic`, and `.Fs` is there only because `tls` declares it:

```blood
deps: [Dep { name: "bquic", source: .Git { url: "https://github.com/deepso7/bquic", rev: "<commit>", path: "pkg/bquic" }, caps: [.Fs] }]
grants: [Grant { via: ["bquic", "tls"], caps: [.Fs] }]
```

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

You need Blood and Clang 16 or later, on macOS 15+ (Apple Silicon) or Linux. On Linux also install LLD: with GNU ld, Blood 0.0.19 fails to link some debug tests. `workspace.blood` pins the Blood version, and `blood` downloads it if you have another one.

```sh
blood pkg fetch       # once, to download dependencies
blood check
blood lint pkg
blood test            # debug
blood test --release
```

## License

[MIT](LICENSE). Some files are adapted from Blood, also under MIT: see [THIRD-PARTY-NOTICES.md](THIRD-PARTY-NOTICES.md).

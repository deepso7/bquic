# bquic

QUIC v1 (RFC 9000, 9001, 9002) in pure [Blood](https://github.com/anomalyco/blood): a sans-I/O engine and a small UDP driver.

**Experimental, unaudited and not ready for use.** The client and the server work against other implementations and have been tuned, but nobody outside this project has reviewed or attacked them yet. Blood is pre-alpha and its own cryptography is unaudited too.

| Package | Folder | What it is |
|---|---|---|
| `bquic` | `pkg/bquic` | The engine. No sockets, clock or randomness |
| `bquic.io` | `pkg/bquic/io` | A client and a server, over UDP |
| `bquic.io.tune` | `pkg/bquic/io/tune` | Makes their sockets faster |

[interop/](interop/README.md) tries both against quinn, ngtcp2 and aioquic.

## Using it

### A client

```blood
let c = bquic.io.connect("example.com:443", .{ alpn: ["echo"] })?
defer c.close()
let reply = c.request("hello", 65536)?
```

This opens a connection, checks the server's certificate against the system's roots, sends `hello` on a new stream and reads the reply, up to 64 KiB. [examples/client](examples/client/main.blood) is a whole program. The top of [client.blood](pkg/bquic/io/client.blood) shows how to use streams and events.

### A server

```blood
let identity = tls.ServerIdentity.from_pem(chain, key, [])?
let server = bquic.io.listen(address, .{ identities: [move identity], alpn: ["echo"], limits: .{ uni_streams: 0 } })?
defer server.close()
while server.next()? is .Some(e) {
    match e {
        .Readable(s) | .Writable(s) => echo(mut server, s, mut buf) catch { _ => server.abandon(s, 1) }
        _ => {}
    }
}
```

This serves any number of clients from one task. `chain` and `key` are the contents of PEM files, `address` is a `std.sys.SocketAddr`, and `echo` is a dozen lines of yours that read and write. It has no answer for a stream that only the client can write to, so the server allows none: [examples/server](examples/server/main.blood) has them. The top of [server.blood](pkg/bquic/io/server.blood) says what to know about events, and `bquic.ServerConfig` what can be set, such as how many clients there may be.

### On the open internet

While half of the places for handshakes are taken, new clients are sent a Retry, and only those that come back with its token get one of the others. So a flood of packets with forged addresses doesn't keep real clients out. `ServerConfig.retry` can make that the rule or turn it off, and `Server.wants_retry` and `Server.retry_count` show whether it is in use.

What a public server would still need is a limit for each address: whoever has real ones can take every place. Put something in front that does that, such as a firewall. [PLAN.md](PLAN.md#retry) has the details.

### Speed

`bquic.io.tune` gets more out of the socket: larger buffers, no splitting of datagrams by IP and, on Linux, many datagrams in one system call. There a download over loopback is twice as fast with it. It is one call, right after `listen` or `connect`:

```blood
provide { std.os.Libc } { bquic.io.tune.server(mut server) }   // or .client(mut c)
```

It never fails, and returns what the system granted. It has no C code, but Blood wants to be asked for access to the C library. So it is a package of its own, and your `package.blood` needs two more things:

```blood
ffi: Ffi {}
deps: [
    // next to bquic.io, with the same commit
    Dep {
        name: "bquic.io.tune"
        source: .Git { url: "https://github.com/deepso7/bquic", rev: "<commit>", path: "pkg/bquic/io/tune" }
        caps: [.Clock, .Fs, .Net, .Random]
        allow_ffi: true
    }
]
```

Only `main` can `provide { std.os.Libc }`. A function that it calls has `needs { std.os.Libc }` instead. For larger buffers than Linux allows, raise `net.core.rmem_max` and `net.core.wmem_max`.

### Datagram size

Datagrams start at 1200 bytes and grow to 1452 if the path carries that. `max_datagram`, in both configs, changes the limit. Set it to 1200 if this machine reaches its peers through a VPN or another link that takes less than 1500 bytes: IP may split larger datagrams, which works but is slower. With `bquic.io.tune` it doesn't, and there is no need for that. Raise it, up to 8952, only on loopback or where every link carries jumbo frames. [PLAN.md](PLAN.md#datagram-size) says how the search works.

### In your package

`bquic` isn't released, so depend on a commit. In your `package.blood`:

```blood
deps: [
    Dep {
        name: "bquic.io"
        source: .Git { url: "https://github.com/deepso7/bquic", rev: "<commit>", path: "pkg/bquic/io" }
        caps: [.Clock, .Fs, .Net, .Random]
    }
]
grants: [
    Grant { via: ["bquic.io", "bquic"], caps: [.Fs] }
    Grant { via: ["bquic.io", "tls"], caps: [.Fs] }
]
```

Then run `blood pkg lock`. `.Net` is for sockets and DNS, `.Clock` for timers and to judge certificates by, `.Random` for keys, and `.Fs` only for the system's root certificates. To name `tls.TrustStore`, for `Config.roots`, or `tls.ServerIdentity`, add `Dep { name: "tls", source: .Blood, caps: [.Fs] }` and leave out the grant for it. Workspaces keep `grants` in `workspace.blood`.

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

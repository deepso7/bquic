# bquic's design

QUIC v1, HTTP/3 and WebTransport in pure Blood: sans-I/O engines, plus small UDP drivers so ordinary programs never see the engine's loop.

Status: all [milestones](#milestones) are done. Blood 0.0.28 is pre-alpha and its crypto is unaudited, so bquic is experimental too.

## Goals

1. **Sans-I/O.** Engine functions have `needs {}`: no sockets, clock or randomness. Time and a seed are arguments, so a run can be replayed exactly.
2. **Easy to use.** A client is a few lines, and the obvious code is correct under backpressure. Certificates are always verified by default, and ALPN is required.
3. **Fast.** Batched packets, no heap allocation per packet once warm, and stream data encrypted straight from its buffer.
4. **Small.** One way to do each thing. No C code: `bquic.io` calls four functions of the C library, and the rest none.

**Not in v1:** 0-RTT, client certificates, active migration, NEW_TOKEN, QUIC v2, Windows. See [Later](#later).

## Layers

| Namespace | Job | Needs |
|---|---|---|
| `bquic` | `Connection`, `Endpoint`, streams, recovery, packets | nothing |
| `bquic.tls` | TLS 1.3 handshake over CRYPTO frames | nothing |
| `bquic.io` | `Client`, `Server` and `Listener` on real UDP | `Net`, `Dns`, `Clock`, `Poll`, `Random`, `TlsRoots`, and `Native` for four C functions |
| `bquic.h3` | HTTP/3's codecs, message rules, and pull-based sans-I/O `Session` & stream router (with WebTransport handoff hooks) | nothing |
| `bquic.h3.io` | HTTP/3 over UDP: `Client`, and a `Server` that borrows a `bquic.io.Server` and leaves other ALPNs to the caller | the same as `bquic.io` |
| `bquic.wt` | WebTransport over HTTP/3: `Transport`, one session at a time on each connection | nothing |
| `bquic.cores` | `serve`: a handler on every CPU core | the same without `Dns` and `TlsRoots`, and `Tasks` |

`bquic` and `bquic.tls` are namespaces of one package. In Blood `priv` hides an item from other namespaces, also of the same package, but not from its own file. So the few functions that one keeps from everybody but the other are passed on by a file with a part in both, such as `keys.blood`.

`bquic` and `bquic.io` are separate packages, like `tls` and `tls.io`, so using only the engine never means granting network access or `allow_ffi`. Both manifests must allow `.Fs`, because `pkg/tls` declares it and a `caps: []` package can't depend on it. Engine functions still need nothing.

## Using it

### Client

```blood
let c = bquic.io.connect("example.com:443", .{ alpn: ["echo"] })?
defer c.close()
let reply = c.request("hello", 65536)?
```

`connect` resolves the host, checks the certificate against the same name, and returns once the handshake is complete. If the name has several addresses, it tries them in turn, taking IPv6 and IPv4 alternately. One that refuses is dropped at once. One that doesn't answer gets a second, then two in the next round, and so on. Racing them would save that second, but takes several connections at once. The first server to answer decides, even if its certificate is wrong. If nobody does, the error is `Timeout`. A config that can't work is refused before any of this.

`request` opens a stream, sends everything, finishes, and reads the reply up to a limit. It reads while it writes: sending it all first can deadlock against a peer that is waiting for us to read. The rules:

- One deadline, `ClientConfig.timeout`, covers everything, including waiting for the peer to allow another stream. `request_within` takes another one.
- It never takes events out of the queue, so other streams' events keep their place whether it succeeds or fails. Its own stream's events are removed.
- If the reply ends before everything has gone out, it returns the reply and resets our half.
- If the peer asks us to stop sending, it stops and keeps reading, since a full reply may still be coming.
- A reply over the limit fails with `TooLarge`. On any failure both halves are abandoned.

For anything else, use streams and events, which work the same on client and server. All of this, and the server's part too, goes inside `provide { bquic.io.Native }` in `main`: see [Runs](#runs).

### Server

```blood
let identity = tls.ServerIdentity.from_pem(chain, key, [])?
let server = bquic.io.listen(address, .{ identities: [move identity], alpn: ["echo"], limits: .{ uni_streams: 0 } })?
defer server.close()

let buf = std.bytes.Bytes.new()
while server.next()? is .Some(e) {
    match e {
        .Readable(s) | .Writable(s) => echo(mut server, s, mut buf) catch { _ => server.abandon(s, 1) }
        _ => {}
    }
}

fn echo(mut server: bquic.io.Server, s: bquic.io.Stream, mut buf: std.bytes.Bytes) fails { bquic.io.Error } {
    loop {
        buf.clear()
        let room = server.writable(s)?
        let r = server.read(s, mut buf, room)?   // take only what we can send
        server.write(s, buf)?
        if r.fin { server.finish(s); return }
        if r.len == 0 { return }                 // an event will bring us back
    }
}
```

An echo needs streams that go both ways, so `uni_streams` is 0. A server that allows others has to read or stop them, because `writable` is always 0 there and nothing would ever be read. Reading only what can be written means there is never leftover data to keep. Unread bytes stay in the stream, and flow control slows the peer. If one stream fails, the handler abandons it and the server carries on.

`listen` takes a `std.sys.SocketAddr` and the engine's own `bquic.ServerConfig`: unlike a client's, it has nothing that only a driver could supply. `chain` and `key` are the bytes of PEM files.

An application hears of a connection when its handshake is complete. Those that fail before that are never mentioned, or anyone could fill the log.

With one identity, the server uses it whatever name the client asks for. With several, it picks by name and refuses unknown ones.

### Streams

Protocol adapters can borrow the engine with `Client.with(f)` or `Server.with(id, f)`. Leave `receive`, `transmit`, `sent`, `expire` and `event` to the driver. Convert handles with `Stream.engine()`, `Stream.for_client(s)` and `Stream.for_server(id, s)` on the original connection.

| Call | Behaviour |
|---|---|
| `open(.Bidi)`, `open(.Uni)` | Fails with `StreamLimit` when the peer allows no more |
| `open_with(dir, prefix)` | Queues up to 16 header bytes in full, even with both send buffers full. Useful for HTTP/3 stream types and WebTransport session IDs |
| `write(s, data) -> u64` | Bytes accepted. Less than asked, including 0, means it's full |
| `writable(s) -> u64` | How much `write` accepts now. 0 after `finish` |
| `send_buffered(s) -> Option<u64>` | Bytes held for sending: written, and not acknowledged up to the first gap. `.None` once nothing is left to send, whether it was delivered or reset, and once the connection has ended |
| `read(s, mut out, max) -> Read` | Appends up to `max` bytes. `Read { len, fin }`. With `max` 0 it still reports `fin`, and keeps reporting it |
| `finish(s)` | No more data from us. Never fails, and calling it again does nothing |
| `set_priority(s, priority)` | An `i64`, at first 0. The highest goes first, and equal ones take turns. At any time, also after `finish`. Does nothing if the stream is gone: see [Priorities](#priorities) |
| `reset(s, code)`, `stop(s, code)` | Abandon sending, or ask the peer to stop. Never fail: they do nothing if the stream is gone. As in `disconnect`, a code over 2^62 - 1 traps |
| `abandon(s, code)` | Both of those |

A blocked write is never an error. Errors are typed: `StreamReset { code }`, `StreamStopped { code }`, `Closed { .. }`, `StreamLimit`, `TooLarge`, `MessageTooLarge { max }`, `Timeout`, `Cancelled`, `Tls { .. }`, `Io { .. }`, for `connect` also `BadAddress`, `BadClientConfig`, `Dns` and `Roots`, for `listen` also `BadServerConfig`, for `Listener.server` also `NoCoreLeft`, and on a server `Gone` for a connection that ended so long ago that nobody remembers why. `Gone` is also what a client says of a server's stream, and a server of a client's. A stream error never means the connection failed.

Once the connection has ended, `open`, `write` and `writable` fail with `Closed`, so that a loop that ignores events ends too. So does `read`, once what had arrived is read.

Nothing moves between calls: only `next`, `next_within`, `request` and `shutdown` send and receive.

#### Priorities

`set_priority` is strict: while a stream has data that flow control lets out, those with a lower priority send none, for as long as that takes. So a low one can starve, by design. Whoever wants to share the path gives streams the same priority, and they take turns, a frame each. The peer isn't told (RFC 9000 section 2.3 leaves it to the application).

A new priority holds for all that isn't in a packet yet, and for what has to be sent again. Packets on their way, or in the batch that waits for the socket, stay as they are.

A stream with something to send stands in one of three lines:

- `URGENT`: a RESET_STREAM, STOP_SENDING, MAX_STREAM_DATA or STREAM_DATA_BLOCKED. First come, first served, before all data, since they are small and the peer may wait for them. Only those frames go out then. Data of the same stream waits for its own turn, or it would overtake a higher priority.
- `LOST`: data to send again, or only the end of the stream. It takes no credit for the connection.
- `FRESH`: new data, which does.

The last two are heaps, by priority and then by turn. Between their first streams the higher priority wins, and what was lost if they are equal, so without priorities it goes first. If there is no credit for new data, what was lost goes whatever its priority: the peer may need it before it can give more. A turn is a number that goes up with each frame of data. A stream gets one when it has data that its own limit lets out, and keeps it while it is in `URGENT` or its priority changes. The heaps cost more than the list that was there before, even if nobody sets a priority: about 5% more time for a full datagram with 10,000 streams that all have data to send, and 10 to 15% for small requests, 100 or 10,000 at once. One stream alone takes as long as ever. The shortcut for long transfers, `build_alike`, also serves a stream that others wait for, if its priority is higher than theirs.

**Events.** `Connected` (only on a server, since `connect` waits for it), `Opened`, `StreamsAvailable`, `Wake` and `Closed` each report something that happened. Two are about readiness, and fire once per change:

- `Readable(s)`: new in-order data or the end of the stream arrived, or the peer reset it. After a reset, `read` fails with `StreamReset`.
- `Writable(s)`: there's room again, sent only if `write` came up short or `writable` returned 0 since the last one. It also fires if the peer asks us to stop, and then `write` and `writable` fail with `StreamStopped`.

When several streams are waiting for connection send room, only the first has a queued `Writable`. Taking that event or ending the stream queues the next one immediately if room remains. A stream whose own buffer gets room while others wait goes behind them. A write that fills the connection takes the event back and leaves that writer first in line. A peer's STOP_SENDING always gets through (RFC 9000 section 3.5).

There are no separate reset or stop events, so a handler that only knows how to read and write still finds out and cleans up. Queued readiness is dropped once it's stale: `Writable` on `finish` or `reset`, `Readable` once everything is read. Handling an event for a finished stream does nothing.

`StreamsAvailable(dir)` fires only after `open` failed with `StreamLimit`, not when `request` was the one waiting. On a server, it, `Connected` and `Closed` carry a `ConnId`.

So handlers loop until they make no progress, as `echo` does. Nothing fires repeatedly while nothing changes, and idle streams aren't woken. At most one of each is queued per stream, so the queue is bounded.

A `Stream` is a small `Copy` ID, not a borrowed handle: Blood has no lifetime parameters. Closures can't be stored, so events are pulled. In `bquic.io` a server's also carries its `bquic.ConnId`. There, whatever is about one connection and not one stream takes that, such as `open` and `disconnect`.

### Messages

Messages are for what is of no use if it comes late, such as positions in a game. Each goes out whole and at most once, in a DATAGRAM frame (RFC 9221), and can be lost. They are off until `limits: .{ message_buffer: 262_144 }` turns them on, and both sides have to.

| Call | Notes |
|---|---|
| `send_message(data) -> bool` | False means that too many wait, and that nothing was taken. Fails with `MessageTooLarge` |
| `send_message_prefixed(prefix, data)` | Queues both slices as one message without a temporary copy. Both count toward `max_message()` (RFC 9297 section 2.1) |
| `read_message(mut out) -> Option<u64>` | Appends the oldest message and returns its length, which can be 0. `.None` if there is none |
| `max_message() -> Option<u64>` | The longest that can be sent now, or `.None` if none can |

On a server each also takes the `ConnId`. `MessagesReadable` and `MessagesWritable` work like the two events about streams. [How they work](#how-messages-work) has the limits.

### Time, cancellation, closing

- `next()` waits. A connection ending is a `Closed` event with its cause, on client and server alike: `Application { code, reason }`, `Transport { error, reason, by_peer }`, `Tls { error }`, `VersionNegotiation`, `IdleTimeout`, `StatelessReset` or `Local`. Its text goes after "the connection ended: ". Application and transport codes are separate number spaces, so they're never mixed. After that a client returns `.None`; a server does so only when it's shut down itself.
- `next_within(std.time.millis(50))` fails with `Timeout`. Every public wait takes a `std.time.Duration`, so units can't be mixed up. Time and cancellation are checked even while events keep coming.
- `idle_timeout()` gives the negotiated timeout before the three-PTO floor (RFC 9000 section 10.1). Send keepalives well before it expires. On a server, `idle_timeout(id)` returns `.None` if the connection is gone.
- `request` and `connect` use `ClientConfig.timeout`. One exception: the system DNS lookup can't be interrupted, so a slow resolver can make `connect` overrun. Then it fails as soon as the resolver is done. `connect_addr(addr, name, config)` skips DNS.
- A `Client` or `Server` belongs to the task that creates it: Blood won't move a linear value into a `fork`. Other tasks send work over a bounded `Channel` and call `wake()` on a waker, which arrives as a `Wake` event:

```blood
let stop = server.waker()?
defer stop.release()
scope {
    let t = fork { defer stop.wake(); run_client(port) }
    let served = try serve(mut server)   // on .Wake: drain the channel, or server.shutdown(..)
    t.join_ok()
    served?
}
```

- The waker is a type of `bquic.io`, not `std.sys.Waker`, because the servers of a [`Listener`](#several-cores) also wake each other, and a poller can have only one waker. That way the application hears only of its own.
- `wake()` doesn't interrupt `request` or `shutdown`: the event comes after them.
- If the task's scope is cancelled, waits fail with `Cancelled`. `Poll.wait` returns silently in that case, so the driver checks.
- `disconnect(code, reason)` closes with an application error. On a server it takes a `ConnId`.
- `shutdown(std.time.seconds(5))` refuses new clients, waits for sent data to be acknowledged and for messages to be on their way, then closes. It fails with `Timeout` if time runs out first, having closed anyway. Either way `close()` is still what frees it, so a deferred `close()` is always right.
- `close()` consumes the client or server without waiting, so it's safe in `defer`. It tries once to send CONNECTION_CLOSE, which a blocked socket can prevent.

## Engine interface

`Connection` and `Endpoint` share the same loop:

| Call | Purpose |
|---|---|
| `receive(mut batch, now)` | Datagrams in. Header protection is removed in place, and the batch is empty afterwards |
| `transmit(mut batch, now) -> bool` | Datagrams out |
| `sent(mut batch, n, now)` | The first `n` went out, or failed for good |
| `deadline() -> Option<Instant>` | Next wake-up, including pacing |
| `expire(now)` | Run timers |

On an `Endpoint`, `event()` also says which connection it is about, and `with(id) { mut c => .. }` lends that `Connection` to a closure, so that everything a connection can do is written once. Blood can't return a reference that is good for writing.

```blood
pub struct Batch { pub bytes: Bytes, pub items: Vec<Datagram> }
pub struct Datagram { pub at: u64, pub len: u64, pub peer: SocketAddr }
```

- **`Batch.push`** adds a datagram, and copies it. `bquic.io` reads from the socket right into `bytes` instead, and adds to `items` itself.
- **No ECN.** `std.sys.Net` can't tell the marks on what arrives, so there is nowhere to say them.
- **`Endpoint` owns** the connections and server identities. It routes by connection ID and sends the packets that belong to no connection: Version Negotiation, Retry and Stateless Reset. Our connection IDs have a fixed length, because short headers don't carry one. It also routes a client's repeated Initials by the ID the client chose, which can be any length from 8 to 20. Routes last until draining ends, and `max_connections` caps the total: clients past it are refused. There are [limits for each address](#limits-for-each-address) too.
- **`Endpoint.split` makes one server of several endpoints**, each for a thread and a core of its own. It returns `EndpointPart`s, since an `Endpoint` can't move to another thread: `start` one where it is to stay. All take each other's Retry tokens and make the same Stateless Reset tokens. Nothing is locked between them: each has a copy of the private keys, and its share of `max_growth`.
- **Strays.** A client whose address changes can reach another part of a split server than the one with its connection. So a connection ID says which part made it. Its first byte is that number, XORed with a keyed hash of the other seven, so that others see only random bytes. A part that gets a 1-RTT packet for another keeps it for `Endpoint.stray` instead of answering with a Stateless Reset, and the driver takes it there. Nothing is handed over twice. The connection stays where it is, so all that comes from the new address takes this way. At most 256 datagrams and 512 KiB wait at a time, and the rest is dropped, since a stranger can cause this too.
- **Storage.** Connections sit in a linear `Vec` of slots, found through `SecureMap<bquic.tls.ConnectionId, u64>`, since maps can't hold linear values. Slots are reused, and a `ConnId` also has a serial number, so that an old one never means a new connection.
- **Cost.** Work follows what happens, not how many connections there are. Their deadlines are in a heap, and in another the times at which `transmit` can go on without `expire`. Those with something to send or with events stand in two lines, where they take turns: up to 16 datagrams or one event each, or if nobody else waits, as many datagrams as one call to the system takes. The buffers for reading and building packets are lent to one connection at a time.
- **Strangers.** Until its handshake is complete, a connection also counts towards `max_handshakes`, and has `handshake_timeout` to get there. At that limit first packets are dropped unanswered, since the client tries again. From half of it on, only clients that come back after a [Retry](#retry) get a place. So a flood of forged addresses costs at most half of `max_handshakes` key exchanges and signatures per `handshake_timeout`, and as many connections' worth of memory, and leaves the other half to real clients. Of all places one address can have no more than 64 by default: see [Limits for each address](#limits-for-each-address). Whoever gets none of these places costs little: a packet is only looked into if there is room, and only gets a connection if it can be opened. Other answers to strangers are no longer than what they answer, and at most 64 wait to be sent, of which no more than 32 are Stateless Resets, since those cost a stranger the least.
- **Two clocks, two types.** `now` is a monotonic `std.time.Instant`. Certificate checks take a wall-clock `std.time.Timestamp`, passed once at creation.
- **Packets count as sent when they are.** `transmit` uses up packet numbers and reserves congestion and amplification budget. `sent` starts their recovery clocks and removes them from the batch. A packet number is never reused.
- **Stale packets.** `sent` also drops anything no longer allowed out: packets whose keys are gone, everything if draining, and everything but the close packet if closing. Their data is requeued without counting as loss.
- **A blocked socket.** The driver keeps the rest of the batch, polls for writability, and doesn't call `transmit` again until the batch is empty. Before each retry it calls `sent` with 0, so a peer's close is respected. If nothing waits it doesn't, because the engine then derives the keys for the next update, and the answer to a peer's update would be late by as much (RFC 9001 section 9.5).
- **A send that fails for one peer,** such as an unreachable host, counts as sent and is treated as lost in the network. The usual timers then back off, instead of retrying in a loop, and other peers carry on. Errors in our own socket are different: they fail the client or server. While a client has never had an answer, "refused" and "unreachable" fail the attempt to connect, as they would with TCP. A datagram that the system refuses as too large is lost in the same way, which is what a size probe needs. An oversized incoming datagram is dropped.
- **What the driver can see** without taking events: `close_cause`, `has_unsent` and `is_all_delivered` for `request` and `shutdown`, and `has_events`. The streams keep count of what they all hold for sending, `Stats.send_buffered`, so while there is any, `is_all_delivered` needn't look at each. Sending can bring about an event too, `MessagesWritable`, and then the driver doesn't wait for a packet before it hands that over.
- **Send buffers.** `Limits.connection_send_buffer` limits ordinary writes to 16 MiB by default. `Stats.send_buffered` includes opening prefixes even when they take the total over that limit. It can be as small as one byte, even below `Limits.stream_send_buffer`. Finishing a stream leaves its bytes in the total until the peer acknowledges them or the stream is reset (RFC 9000 section 3.1). An ACK beyond a gap releases no room until the gap closes.
- **Windows** start at 1 MiB for a stream and 4 MiB for a connection, and the buffer for sending on a stream, `Limits.stream_send_buffer`, at 1 MiB. A window doubles when all of it is read in less than two round trips, counting the shortest seen, so that a queue which the window itself causes doesn't make it grow. The clock starts when the first data comes, not when it is read, or a slow application would look like a fast path. A send buffer grows to twice what may be in flight, and shrinks when it is empty. `Limits.max_window`, 8 MiB, ends this for a stream, and one and a half times that for a connection. A peer can bring about growth by acknowledging late, so all connections of a server share `ServerConfig.max_growth`, 256 MiB. Without any of that left, they work as at the start.
- **The socket** is tuned before anything is sent: large buffers, Don't Fragment, and on Linux runs and more sockets for batches. `std` can't set those options, so `bquic.io` has an `extern service` of its own, `Native`, with `setsockopt` and `getsockopt`, and two functions for [runs](#runs). Whatever opens a socket or waits for one needs it. Whoever depends on `bquic.io` has to write `allow_ffi: true`, and `provide { bquic.io.Native }` in `main`, around all that it does with a client or server. It was a package of its own once, `bquic.io.tune`, so that nobody had to. But then the call is easy to forget, and without it datagrams can't safely grow. Nothing here fails: `tuning` says what was granted. Linux can allow smaller buffers than it gives by itself, and then asking makes them smaller for good. So a throwaway socket asks first, one for all those of a client or server, since the limits are the same for each.
- **Simulated networks** make up the numbers of their sockets, which the system may have given to files. `std.sys.Net.native_fd` knows which sockets are the system's, and options are only set on those. Others count as not splitting anything, so that datagrams grow there as on a real network.
- **Batches.** Linux splits a long write into datagrams of a size that is set for the socket (UDP_SEGMENT). So `bquic.io` opens another socket on the same port for each size in use: 1200, 1232, 1452 and `max_datagram`. Everything else goes through the first one, which has no such size, because one would harm it: longer datagrams would be split, Linux before 6.14 refuses even short ones to a peer whose link is smaller than the size, unless that was fixed later as in Debian's 6.1 and 6.12, and 6.1 and 6.8 refuse all of them on a device that can't compute checksums. If a batch is refused, its datagrams go out one by one, and the driver remembers the last 16 peers and sizes for which that was so. Linux gives what arrives to one of the sockets, so all are read. So with the default `max_datagram` a client on Linux has four sockets, and with a larger one five. The poller takes one more file descriptor, and another once there is a waker or a wait inside a `scope`. A server takes as many, however many clients it has. If the process has no more to give, the client does with fewer.
- **Datagram size.** It starts at 1200 bytes, and grows to what the path carries, the peer takes and `max_datagram` allows, which is 1452 unless it is set. See [Datagram size](#datagram-size).
- **Fairness.** The driver reads until the socket is empty or it hits a per-turn limit, then sends.
- `Connection` is `linear`, because the TLS key types in `pkg/tls` are. Hash keys come from the seed through `SecureMap.with_key`.

## WebTransport

`bquic.wt.Transport` gets every event of a connection whose ALPN is `h3`, and borrows the connection for each call. A server can serve browsers and native clients on one port by looking at the ALPN: `pkg/bquic/wt/io` tests that.

- **Streams are `bquic`'s own.** Only the prefix is read, so nothing is copied or held. `Readable` for the packet with the prefix is used up by then, so `StreamReadable` comes with `StreamOpened` if `Connection.has_readable` says that there is more, or if the stream has ended.
- **Early streams** wait unread in `bquic` for their session, up to `Config.max_buffered_streams`. A request that comes before the client's SETTINGS waits for them too.
- **Drafts.** Drafts 02 and 07 are spoken, the later if the peer knows both. Draft 13 and later need RESET_STREAM_AT, which bquic doesn't have, so their setting isn't sent, nor accepted alone. Without it the peer may never hear of a stream that is reset right after it was opened.
- **Ends.** STOP_SENDING on the CONNECT stream ends only our side of it, since the peer's reason may still be on its way. `connect` waits until the server knows of the end of the session before (`can_connect`), and `has_pending_writes` says when `bquic` has the reason for the end, so that the connection can be shut down.

## Several cores

`listen` serves from one task. `bquic.cores.serve` runs a handler on every core, all on one port:

```blood
provide { std.tasks.PoolTasks, bquic.io.Native } {
    bquic.cores.serve(address, move config) { mut server => try work(mut server, cache) }?
}
```

Each handler has a `Server` of its own. Under it is `bquic.io.Listener`, which makes one server for each core and leaves it to the caller to start tasks. The code is in [serve.blood](pkg/bquic/cores/serve.blood), [listener.blood](pkg/bquic/io/listener.blood) and [cores.blood](pkg/bquic/io/cores.blood).

- **Its own package.** Whatever `needs { std.tasks.Tasks }` needs `.Scheduler` too once it is installed, though not within a workspace. In `bquic.io` every client would have to grant that. An installed package can only declare names that start with its own, so `bquic.serve` isn't possible.
- **One ends all.** Nobody answers the clients of a core whose handler is gone. So when one returns or fails, the others are stopped and have a second to deliver, unless `stop` was called before: then its limit holds. The first failure comes out, or else what the first handler returned.
- **Errors.** Blood lets no callback's own `fails` out of a `fork`, and a type parameter can't be in `fails`. So a handler returns `Result<T, bquic.io.Error>`, and an application's error is its `T`.
- **One server, several parts.** `Endpoint.split` makes the engines, so limits hold for all together, and any part takes another's Retry tokens and session tickets. A connection stays on its core.
- **Who gets a client.** Linux picks one of the sockets with SO_REUSEPORT by a hash of the addresses. Each socket that joins or leaves changes that, so all are opened in `Listener.new`, those for batches too. What arrived before the last was there is dropped: a handshake that began at one part couldn't go on at another, and the client tries again.
- **Moved clients.** Their datagrams reach any core. That one puts them into the inbox of the right one, and wakes it. An inbox holds 1024 datagrams and 1 MiB, and what comes on top is lost. It is locked only while they are copied, or to swap it for an empty one. Only a wake makes a server look, so without such datagrams there is no lock and no atomic, and with `listen` nothing but a check whether there are other cores.
- **The port.** The first socket is bound without SO_REUSEPORT, so a port that someone has is refused, also if it is a second copy of the same server. Only then is the option set. It has to stay on, or Linux gives everything to one socket. So a program of the same user that sets it too can join, and gets a share of the clients. `listen`, and a `Listener` with one core, turn it off again.
- **Every server must be started.** Nobody reads the sockets of one that isn't, but Linux gives it clients all the same. If one is closed, its clients are told, its sockets leave, and the others get all new clients. Then Linux picks anew for everyone: connections go on, by way of the inboxes, but handshakes may have to begin again.
- **`stop(limit)`**, from any thread, has each server do in `next` what `shutdown` does, and then return `.None`.
- **Files.** Each core has the sockets that a server has, four on Linux, and a poller with its waker. If a first socket can't be opened, `new` fails and closes the others. Without those for batches it goes on.
- **Not on Linux,** or if it refuses the option, there is one core, and `cores()` says so. macOS gives all clients to one socket.
- **What it gains.** Thousand requests in a second, with msquic's client. The server may use two physical cores of a Xeon 6975P-C, which are four CPUs, and the client the other two:

  | Servers | 1 | 2 | 4 |
  |---|---|---|---|
  | 400 at a time on 10 connections | 192 | 442 | 483 |
  | One at a time on each of 400 connections | 111 | 173 | 176 |

  From two on the client is at its limit too. On a single physical core two servers answer 290 of the first kind, and one 188. One connection gains nothing, and with few of them chance can give most to one server.

## Runs

Linux can hand over datagrams that came from one sender, one after the other, as one piece (UDP_GRO). `bquic.io` calls that a run. All its datagrams have the same size but for the last, which may be shorter. Only `recvmsg` says which size that is, in a control message, and `std` has no such call. The code is in [run.blood](pkg/bquic/io/run.blood).

- **What Blood can't check.** `recvmsg` takes the addresses of its buffers in a struct. `std.Unsafe`, which can turn a slice into an address, is refused to every dependency from outside, so whoever uses `bquic.io` couldn't build it. But C's `memset` returns the address it was given, and with a length of 0 it does nothing else. So `Native` has that too, as `address_of`. The addresses of two buffers are taken right before the call, each goes with the length of its slice, and none is kept. That these are right is up to `receive_run`, and it is the only place where memory is at stake.
- **What a peer can do.** It chooses what is in a datagram, how long it is and when it comes. The size of a run comes from the system, which puts no more than 128 datagrams or 64 KB in one. Still nothing traps if it makes no sense: without a size, or with one that is larger than the run, it is one datagram, and that fails to decrypt. A run or a control message that was cut off is dropped whole, like datagrams lost on the way.
- **Addresses.** All datagrams of a run have the same sender, or the system wouldn't have put them together. Each is listed with it, so the engine sees no difference.
- **Memory.** A client or server has one buffer of 64 KB for this. From there datagrams are copied to those of the turn, because making room for 64 KB there would mean to fill it with zeros each time. A turn ends after 64 calls, or as soon as it has 64 datagrams, so it takes up to 127 more than before.
- **ACKs** go out once per turn, as before (RFC 9000 section 13.2.2).
- **If the system refuses,** which it does before Linux 5.0 and on macOS, or if `recvmsg` fails, such as under a filter for system calls, datagrams come one at a time through `std.sys.Net`. That is tried once, before the first socket is asked for runs. From then on all sockets of a client or server are read with `recvmsg`, also one that gives no runs. `Tuning.runs` tells. A filter that kills the program for a call it doesn't know, as systemd's does by default, has to allow `recvmsg`. In systemd's groups it is beside `recvfrom`, in `@network-io`.

## How messages work

- **The name.** RFC 9221 says datagram. Here that is always a UDP datagram, as in `Batch` and `max_datagram`, and one of those can carry several messages, or messages and streams.
- **One limit.** `Limits.message_buffer` is how many bytes may wait to be read, and as many to be sent. Of each there are also at most 1024, since empty ones have no bytes. The peer hears that frames may be as long as the buffer, up to 65,535 bytes, so any that it may send fits. A longer one, or any if they are off, is a PROTOCOL_VIOLATION. A connection without messages keeps one empty `Vec` for them, and one with them allocates when the first comes.
- **Too many.** If the application doesn't read, the oldest are dropped: what is new is worth more. If it sends too fast it is told, and decides. `Stats.messages_dropped` counts what was dropped on this side.
- **Length.** A message has to fit in one packet, so `max_message` follows the [size of datagrams](#datagram-size): 1170 bytes at first, and 1422 once they have 1452. A message that fills a datagram, or was refused as too long, makes the search start as a full stream does. If datagrams shrink, those in the queue that no longer fit are dropped. Those that are only kept small for a moment, such as after two probe timeouts, make long messages wait.
- **Taking turns.** If streams have something to send too, packets start with one and the other in turn, and the rest of a packet goes to whoever fits. So each gets at least about half of the path.
- **Loss.** Messages count towards the congestion window and are acknowledged like anything else, but nobody sends them again. The application isn't told of losses: RFC 9221 leaves that open, and whoever needs to know can number them.

## Datagram size

Once the handshake is confirmed and there is enough to send to fill datagrams, a packet of PING and PADDING tries a larger size (RFC 9000 section 14.3, RFC 8899). It tries 1452 bytes first, and then more if `max_datagram` allows that. If 1452 is lost it tries 1232, which fits in the 1280 bytes that every IPv6 link and most tunnels carry. So a search takes one probe on most paths, and two on others. It is repeated after ten minutes if it found less than is allowed.

- **A lost probe changes nothing else:** not the window, nor persistent congestion, nor the thresholds for loss.
- **Black holes.** If three large packets in a row are lost while a small one arrives, we go back to 1200 and search again. From the second probe timeout in a row on, packets are small, so that something gets through. An overflowing queue can look the same, which costs a round trip at 1200. If probes arrive but then no data of that size, the next search waits a minute.
- **A new path** starts from 1200, and so does everything sent to an address that isn't validated yet. Datagrams with PATH_CHALLENGE or PATH_RESPONSE are always 1200.
- **Don't Fragment.** The search only makes sense if IP drops what is too large. Left alone, macOS splits what is larger than the interface's MTU, as routers may do later. Linux doesn't at first, but once a router says that a datagram was too large, it splits all that is larger for ten minutes. Then a probe arrives in pieces and proves nothing. So `bquic.io` forbids it on every socket, and if the system refuses, `max_datagram` is 1200 for that client or server. quinn does the same.
- **What that costs if it is missing.** Over a tunnel with an MTU of 1280 and heavy reordering, a client without it uploaded at 42 Mbit/s, and one with it at 198. The search had raised datagrams to 1452 bytes, and this machine's own IP layer split each in two. So splitting took four fifths of the speed, and nothing in the engine could see it. With `max_datagram` 1200 the first also got 201.
- **Why each size is tried once,** and why 1232 comes after a loss, not something in between: a few bytes more aren't worth more probes. The exception is a probe that was lost along with packets near it, as when a socket's buffer overflows: that says nothing about the size, so it is sent again, twice at most.
- **More than 1452** is only for loopback and networks known to carry jumbo frames. Anywhere else it costs a few probes that are lost. Loopback on macOS takes 16 kB, and Linux sends 65,507 bytes over IPv4.

## Retry

A server can answer a client's first packet with a Retry: a token to come back with, which only someone who receives at that address can do (RFC 9000 section 8.1.2). It keeps nothing until then. `ServerConfig.retry` says when:

- **`WhenBusy`**, the default: while the handshakes that aren't complete take half of the places there are for them, or more. There are `max_handshakes`, or fewer if `max_connections` leaves less room. Without load nobody pays the extra round trip, and under a flood the other half is only for clients with a token.
- **`Always`**, so that no key is ever computed for a forged address, or **`Never`**.

There is one threshold, not one to start and one to stop, since going back and forth does no harm: a token counts whether or not the server still asks for one, and a client whose Retry was lost gets in without it once the load is gone. `Endpoint.wants_retry` and `retry_count`, also on `bquic.io.Server`, show what is going on.

**The token** has 67 bytes: the time, the client's address and port, and the connection ID its first Initial went to, sealed with ChaCha20-Poly1305. The key is HMAC-SHA256 of the 16 random bytes that the Retry chose as the new connection ID, under a secret from the endpoint's seed. So each token has a key of its own, and there are no nonces to keep apart. Only the same endpoint can open it, and only along with that connection ID. It is good for 30 seconds. A client without an answer tries again after about 1, 3, 7 and 15 seconds, and the last may be the first to find room, since a client that never finishes its handshake has its place for ten.

**When it comes back:**

| Token | Server asks for one | It doesn't |
|---|---|---|
| Good | Connection, without amplification limit | The same |
| Ours, but too old or from another address | INVALID_TOKEN, since a client takes only one Retry | Connection, with the limit |
| Anything else, such as another server's | As if there was none: a Retry | As if there was none: connection, with the limit |

In the second row the server still learns both connection IDs from the token, which it has to repeat in its transport parameters (RFC 9000 section 7.3).

**Replays.** The connection ID in a token is also the route to the connection that it started. So copies go there, and a token stands for one connection at a time. When that is over, it can start another from the same address until the 30 seconds are up, which is no more than asking for a new one gives.

**Late copies.** Since nothing is kept of a client that was sent a Retry, a copy of its first packet can still start a connection, if it comes just after the server stopped asking for tokens. The client gets in with its token all the same, but the other connection has a place until `handshake_timeout`.

**What it doesn't protect from:**

- Attackers with addresses of their own, each of which gets tokens. The limits below are for them.
- Someone on the path, who sees the tokens of others. While no Retry is asked for, they can also send a copy of a client's first packet from another address, before the client's own arrives. The connection then belongs to that address, and the client's attempt fails. `Always` prevents that.
- More packets than the socket or the CPU takes. A Retry costs about 0.7 us, and as much again for the system calls or more.
- A restart: tokens from before mean nothing afterwards. A client that was just sent one fails or times out, and has to connect again. The same goes for several servers behind one address, unless each client always reaches the same one.

## Limits for each address

A Retry only stops those who forge addresses. A machine with one of its own gets a token for each connection it starts, so `ServerConfig` also has limits for that:

| Setting | Default | Past it |
|---|---|---|
| `max_handshakes_per_address` | 64 | After an eighth of them a Retry, also when the server is idle. When those with a token have the rest, first packets are ignored, as at `max_handshakes` |
| `max_connections_per_address` | none | A Retry, and then CONNECTION_REFUSED, as at `max_connections` |

**Nobody is shut out because someone else forges their address.** That is why there are two counts. A connection is proven if its client came back with a token or completed the handshake, either of which takes receiving what we send to the address. Only proven ones turn clients away. The others, which anyone can start in anyone's name, just bring about the Retry. So a forger costs a victim a round trip. A crowd behind one address also loses the eighth that is for clients without a token, so of 64 that start at once 56 get in at once instead of all. That is why it is only an eighth: any place given without proof can be taken by a forger.

**One address** is an IPv4 address, also if it is written as `::ffff:a.b.c.d`, or the /64 of an IPv6 one, since one machine usually has all of that. Link-local ones count for each link. Ports don't matter. A connection counts for the address it started from until it is gone, late packets included. If it moves, that changes nothing, and nobody is refused for moving.

**What one address can have,** with a limit of `h` handshakes and `c` connections:

| `retry` | Handshakes | Connections past the handshake |
|---|---|---|
| `WhenBusy` | `h`, of which an eighth without a token. By default 64 of 1000 | `c` |
| `Always` | seven eighths of `h` | `c` |
| `Never` | `max_handshakes` | `c` |

- **`c` is exact.** Clients without a token could start together while there is room, and then all complete the handshake. So it is looked at again at that moment, and those that are too many are refused then. The application never hears of them.
- **With `Never`** the server never learns who forges, so `h` does nothing: to count all would let a few packets a second keep a chosen victim out. `c` still holds, by those that completed the handshake, and the others are refused without a Retry.
- **All together.** Without tokens nobody gets more than half of `max_handshakes`, by default 500, whether they forge or not. With tokens it takes 9 addresses to have the other half, 56 each.
- **On a small server** `h` has to be lowered along with the totals. With 64 places in all, one address could have them all. That isn't done by itself, because behind a proxy one address should have them all.

**Why 64.** Thousands of people can share an IPv4 address behind a carrier's NAT, but each has a place only until the handshake is complete, a round trip or two. With 100 ms for that, over 500 a second get in, and those that find no room try again after about 1, 3, 7 and 15 seconds, with a token that is good for 30. In simulation, with round trips of 40 to 160 ms, all of 400 clients behind one address got in within 1.3 seconds if they came spread over one. If they come in the same instant it takes longer: all of 200 got in within four seconds, and of 400 all but two, which found no room before their token ran out, and had to connect again. A smaller number would make crowds wait more, and a larger one lets fewer machines fill the server.

**Why there is no limit for connections by default.** Behind a proxy, a load balancer or a translator from IPv4 to IPv6, all clients can come from one address, or one /64. There `max_handshakes_per_address` should be raised to `max_handshakes` too.

**On several cores** the limits are for the whole server. The parts that `Endpoint.split` makes share the map and the two totals behind one lock, and a client's place is decided and counted while it is held, so they can't let in one too many together. It is taken four times for a connection from its first packet to its end, never for the packets of one that is there, and never while anything is encrypted or signed. In a flood, packets that are answered with a Retry because the server is busy only read an atomic. To split the numbers instead would turn clients away while there is room in another part, and a limit of 4 for an address can't be split between 16.

**What it costs.** A map from addresses to three counts, with a key from the seed since clients choose the addresses. It has an entry for each address with a connection, and none for one that was sent a Retry. It is only looked at for first packets, unless everyone is sent a Retry, and when a handshake completes or a connection is gone. A first packet takes as long as before, 74 us to answer in full, also with 10,000 addresses in the map. `Endpoint.turned_away_count`, also on `bquic.io.Server`, says how often a client was ignored or refused for these limits.

**What it doesn't protect from:**

- Many addresses. 9 are enough to take the half of the places that is for clients with a token. A botnet has more, and so does one IPv6 /48, with 65,536 times a /64. That needs something in front that judges by network or by behaviour.
- One machine that completes handshakes, if `max_connections_per_address` isn't set: it can take all of `max_connections`.
- Neighbours. Whoever shares an address with an attacker, behind the same NAT or in the same /64, shares its limits.
- Volume, which fills the link or the CPU whatever the answer is.

## Performance

`blood bench` measures all of this in memory. On an M2 Pro, with AES-128-GCM and 1200-byte datagrams (1452 bytes take a tenth longer each, and 1 MB takes 5 to 8% less):

| What | Time |
|---|---|
| Send / receive a full datagram, 16 at a time | 490 / 650 ns |
| of which AES-GCM, and header protection | 240 to 270, 30 ns |
| The same with ChaCha20: build a packet | 1025 ns |
| 1 MB from one engine to another, both ends | 0.89 ms |
| A handshake, both ends: full / [resumed](#resumption) | 276 / 201 us |
| A client's first packet, on the server: answered in full / with a Retry / with a Retry, after a wrong token / with a refusal / ignored | 73 / 0.66 / 1.0 / 1.9 / 0.06 us |
| A packet that only looks like a client's first | 2.0 us |
| A request of 100 bytes and its answer, both ends: alone / each of 100 at once | 4.3 / 1.0 us |
| A PING and its ACK, with 1 or 10,000 streams that wait to send | 3.3 us |

An idle server connection takes 10 KB, and 10.7 after a small request. Nothing is allocated for a packet once a connection is warm.

- **What is left:** 5.1 KB for `Connection` itself, 1.8 for four packet keys, and 0.4 each for the header keys, the table of keys, and what the client is. The rest is a handful of small buffers. A fifth of it all is rounding: Blood's allocator rounds up to sizes such as 384, 512 and 768 bytes, and that of macOS again.
- **What goes with the handshake:** Initial and Handshake keys and all that was sent, received or still to be said at those levels, as soon as RFC 9001 section 4.9 allows, and TLS once it is complete. A client keeps its TLS, for the tickets it has to read, and the server's certificates, for the [session](#resumption) made from one.
- **What stays, though it could go:** the arrays for the Initial and Handshake spaces, 1.1 KB of `Connection`. They are empty, but everything finds its space by index, and an index that a late packet could make wrong would trap. And the next key to seal with, 0.4 KB. Making it only when a key update needs it takes 0.6 us, as long as reading a packet, so anyone could see when keys change (RFC 9001 section 9.5).
- **How to measure it:** ask the allocator what is in use before and after wiping an endpoint with 1000 connections. `malloc_zone_statistics` tells on macOS.

**Against `pkg/quic`** (ngtcp2 and OpenSSL), both in one Linux container on that machine, with 1200-byte datagrams, and NewReno in bquic, which had no CUBIC yet:

| | bquic | `pkg/quic` |
|---|---|---|
| Engine: 1 MB, both ends | 0.93 ms | 0.96 ms |
| Engine: one request / 100 at once | 4.7 / 91 us | 5.5 / 80 us |
| Engine: handshake | 0.28 ms | 0.59 ms, with a post-quantum key exchange |
| UDP loopback: download / upload | 240 / 190 MB/s | 370 / 210 MB/s |
| The same with 4 MB socket buffers for both | 340 / 240 MB/s | 400 / 210 MB/s |

- **The socket is what costs most.** With one system call for each datagram, and room for about 100 of them, Linux drops some whenever the program is away for a moment. `bquic.io` changes both. In a container on that machine, over loopback, in MB/s, with quinn in the same run:

  | | bquic without that | bquic | quinn |
  |---|---|---|---|
  | 200 MB down | 591 | 1148 | 843 |
  | 200 MB up | 665 | 876 | 817 |
  | 20 MB down, 40 ms, no loss but in full sockets | 14 | 31 | 12 |

- **A client seals as many datagrams as one call takes** before the first goes out, 45 of 1452 bytes, as a server does with one connection. When it sealed all that the window allowed, uploads on Linux were 7% slower: 855 MB/s instead of 921, in another run than the table's.
- **Many clients.** With 300 that ask as fast as they are answered, over loopback on Linux, a server on one core answers 209,000 requests of 100 bytes in a second: `crowd` in `interop/speed`. Each takes 4.8 us of CPU time, and its one thread is always busy, so one core is the limit. quinn's server answers 190,000 with 2.1 cores. The application gets up to 64 events before the socket has its turn: with 16 it was 192,000. After 16 a turn ends once it has taken 1 ms, so that answers don't wait for a slow application. The engine's part grows with the number of clients, since less and less of what it needs is in the CPU's caches: 1.8 us with 100, 2.9 with 1000 and 5.8 with 10,000, of which the timers take no more than 0.1.
- **One datagram** takes Linux 530 ns to send with `sendto` and 420 with `sendmmsg` (blood#1132), but 140 in a batch of 16. To receive one takes 200 ns, 110 with `recvmmsg`, and 40 if it comes in one [run](#runs) with others.
- **What an upload costs a server** without [runs](#runs) is above all the system call for each datagram. msquic's client sends on one stream over loopback, and our thread is always busy. Time for each datagram of 1452 bytes, on Linux:

  | | Xeon 6975P-C | M2 Pro, in a virtual machine |
  |---|---|---|
  | `recvfrom`, which also copies the data to us | 625 ns, 49% | 230 ns, 27% |
  | AES-GCM | 260, 20% | 270, 32% |
  | The engine and the driver | 210, 17% | 180, 21% |
  | Sending ACKs, one for up to 64 datagrams | 45, 4% | 25, 3% |
  | Header protection | 40, 3% | 60, 7% |
  | Copies of ours | 40, 3% | 45, 6% |
  | Around `recvfrom`, in `std` and `bquic.io` | 35, 3% | 20, 2% |
  | The rest: building ACKs, polling, the application | 15, 1% | 10, 1% |
  | All | 1270 | 840 |

- **Runs** make that 800 ns on the Xeon and 675 on the M2 Pro, of which receiving takes 105 and 65. With one physical core and msquic's client, in Gbit/s:

  | One stream up | One call for each datagram | Runs | msquic |
  |---|---|---|---|
  | Xeon 6975P-C | 8.2 | 13.6 | 13.8 |
  | M2 Pro, in a virtual machine | 12.4 | 15.0 | 15.3 |

  The Xeon pays for that elsewhere: a download is 3% slower, 40 requests at a time are 3%, and 400 at a time 2%. ACKs and requests mostly come alone, and `recvmsg` takes a little longer than `recvfrom`. Reading straight into the datagrams of the turn, without the copy, gained nothing. What is left is mostly AES-GCM, a third of the time.
- **What a download costs a server.** Again one stream to msquic's client over loopback, on the Xeon. Time for each datagram of 1452 bytes, of which reading the clock for this takes a part:

  | | Before | Now |
  |---|---|---|
  | AES-GCM | 395 ns, 35% | 375 ns, 43% |
  | `sendto` | 325, 28% | 250, 29% |
  | Building packets, and what is noted about them | 225, 20% | 90, 10% |
  | Reading and taking in ACKs | 90, 8% | 60, 7% |
  | Header protection | 35, 3% | 35, 4% |
  | Copying the data into the stream's buffer | 35, 3% | 35, 4% |
  | The rest: polling, timers, the application | 35, 3% | 20, 2% |
  | All | 1140 | 865 |

  Three changes did that. In Gbit/s, each on top of the one before, and measured in turns:

  | One stream down | |
  |---|---|
  | 16 datagrams per call | 10.7 |
  | As many as one call takes, 45, if no other connection waits | 12.0 |
  | Small functions behind each packet are inlined | 13.0 |
  | Once a datagram is full of one stream, the next ones skip the checks that can't change in between: `build_alike` | 14.7 |

  The window, the pacer, flow control and the limit of the key are still checked for each datagram. In 9 rounds against others it is 14.3, where msquic has 13.2 and s2n-quic 12.1. The client's one thread is busy all the time by then too, so it may be part of the limit. Uploads, requests, handshakes and downloads over 40 and 100 ms stay as they were.
- **Long paths.** Over 40 ms 20 MB come at 32 MB/s, and over 100 ms at 14, where windows of a fixed 1 MiB gave 16 and 6. Most of that time is slow start. Later streams start with a small window again, but the congestion window is large by then: in simulation, at 1 Gbit/s, the third 20 MB on a connection take 0.29 s over 40 ms and 0.60 s over 100. If the socket drops datagrams, that limits it instead.
- **On macOS system calls are nearly everything.** `send` takes 5 us, `send_to` 8 us and `recv_from` 2 us, so a server spends 80% of its time in `send_to`. Loopback gives 184 MB/s down and 421 up, and 160 and 340 with the socket as the system makes it. On Linux they take 0.4, 0.5 and 0.2 us.
- **A client doesn't ask who sent a datagram,** since its sockets are connected. With `recv_upto` instead of `recv_from` Linux takes 142 ns for a short one, not 178, and a client needs 6% less CPU time for a download.
- **Larger datagrams** help everywhere: 1452 bytes instead of 1200 gain 15 to 21% over loopback, on macOS and Linux. With 8952, which has to be allowed, macOS downloads are 6 times as fast and Linux ones 2.8 times. Over 40 ms with random loss they gain a fifth or more on top of CUBIC, since the window counts datagrams: in simulation, 10 MB with 0.1% lost take 2.0 s instead of 2.4.
- **Header protection** goes through a software AES that does 8 blocks at once, because Blood's hardware block isn't public. So 8 packets cost what one does. We never wait to fill a group.
- **Loss.** CUBIC (RFC 9438) cuts the window to 0.7 where NewReno halves it. In the long run that makes no difference on short or lossy paths: both keep about sqrt(1.5 / loss) datagrams in flight, 12 with 1% lost and 39 with 0.1%. But most transfers end long before that, and live on what slow start gained. Over 40 ms with 0.1% lost, 10 MB take 1.7 s instead of 4.3, and with 1% lost 3 MB come about a quarter sooner. Only with less loss, or over longer paths, does the cubic curve itself matter.
- **Slow start** ends when the RTT grows (HyStart++, RFC 9406). In simulation, at 100 Mbit/s and 40 ms, that saves 3700 dropped datagrams if the queue holds 4 MB, and half of 1200 if it holds 500 kB. It costs 10% on a path whose delay jumps by 30 ms.
- **Reordering.** Packets that turn out to be late rather than lost raise the thresholds for loss, up to 1000 packets and two RTTs, and undo the cut of the window (RFC 9002 section 6.1).
- **Empty buffers.** A stream that reads or sends keeps its buffer, up to 128 KiB: a new one for each burst would cost up to 0.2 us per packet. But only the 16 buffers used last are kept, so idle streams hold at most 4 KiB each way. Keeping larger ones would save 40 us per MB, and only if more than 128 KiB wait at once.
- **Large buffers.** One with more than 128 KiB in it shrinks as soon as it is at most a quarter full, to between two and four times what is in it. One that is read from does so only with the next `transmit`, or when another stream is read: an application that empties 4 MiB in small reads would otherwise have what is left copied each time that it halves, which cost 1% of an upload. So a stream that once was busy doesn't hold up to eight times what it needs, and the rest leaves room to grow without another copy.

What didn't help: pacing at twice the window per RTT in slow start instead of 5/4, which in simulation gains 2% without loss and costs a quarter where the queue is short, or at 3/2, which gains 1% and costs up to 7% there; a `max_window` of 16 MiB for transfers of 20 MB; letting ACKs end a pause when the window and not the pacer stopped us, which gains 7% over short queues but sends a datagram or two at a time and takes more than its share beside Reno, 1.7 times as much instead of 1.2; allowing a late timer less than 1 ms on short paths; reading 16, 32 or 128 datagrams per turn instead of 64, remembering which connection the last datagram was for, sending ACKs before the application has its turn, building batches of 16 or 64, and an ACK for every ten packets instead of two: they arrive in batches, each of which gets one ACK already. Nor would reading the clock less often: it is read 8 to 12 times per turn, for 10 to 13 ns each, which all together is under 2% of the time for a small request, and less for others. For downloads, neither did 64 datagrams for one connection, which take a full call and a short one and are 4% slower than 45, one or two batches per turn instead of four, which cost 2 to 3%, joining header and data so that AES-GCM gets one piece, or a stream buffer that starts larger or follows what is in flight. Nor did leaving a timer where it is when its deadline is put off, until it comes first: most then move twice.

## Protocol rules that are easy to miss

- Client Initials padded to 1200 bytes; servers drop smaller ones before anything else, including Version Negotiation.
- Handshake complete and handshake confirmed are different. Keys are discarded at the points RFC 9001 §4.9 gives, which differ by role: a client drops Initial keys when it first sends a Handshake packet, a server only when it first processes one. Any earlier and a server can't resend a lost first flight.
- Connection IDs in transport parameters must match the ones used on the wire (RFC 9000 §7.3).
- 3x amplification limit until the address is validated, by a Handshake packet or a token, again after every move to a new one, and for CONNECTION_CLOSE too. A server that it stops has no probe timer either.
- Peer key updates, and AEAD usage limits, from the first 1-RTT packet.
- Answer PATH_CHALLENGE and survive a NAT rebinding, even without active migration. The server follows the newest packet that isn't a probe, asks the new address and the old, and goes back if there's no answer. While the limit leaves less than a datagram, only ACK and path frames go out: otherwise stream data would use it up, and a lost PATH_CHALLENGE could never be sent again.
- Closing and draining last three PTOs, and nothing is sent while draining. Detect Stateless Resets; only send one in reply to a short header, and shorter than what triggered it.
- No application CONNECTION_CLOSE in Initial or Handshake packets.
- Bursts are limited from the start (RFC 9002 section 7.7). Pacing uses `deadline()`.
- Every peer-driven buffer is capped: CRYPTO data, reassembly gaps, ACK ranges, connection IDs, streams, events.

## TLS

We depend on `pkg/tls` for its public parts: key schedule, hashes, certificate checks, identities and signing. The handshake is our own, `bquic.tls`, with message code adapted from `pkg/tls` under its MIT license. `pkg/tls` can't be used directly: it only speaks TLS records, keeps traffic secrets private and rejects the transport parameters extension.

The client checks the server certificate under `ClientConfig.trust` (RFC 8446 section 4.4.2). Only `bquic.io.Trust` offers `.System`, the default. The driver validates settings before DNS and loads system roots once after resolution, before trying any address. Both sans-I/O configs require an explicit `bquic.tls.Trust`.

`.CertificateHashes(sha256)` follows [`serverCertificateHashes`](https://www.w3.org/TR/webtransport/#custom-certificate-requirements) in WebTransport. The SHA-256 of the server's own certificate must be in the list. It must be X.509v3, valid now, valid for at most 14 days in all, and have a P-256 or Ed25519 key: the specification forbids RSA and leaves other kinds to us. The chain and the names aren't checked, but the name still goes out as SNI, and CertificateVerify and Finished are checked as always. An empty list is a `BadClientConfig`, found before DNS, and never means the system's roots. A session's certificate goes through the same checks before it is offered. `HandshakeError` tells a wrong hash, a long validity and a refused key apart, and `Certificate { fault, depth }` says the rest.

For local testing, `.Roots(tls.TrustStore.from_pem(pem)?)` pins a single self-signed leaf when the PEM contains only that certificate. Give OpenSSL `-addext subjectAltName=DNS:localhost -addext basicConstraints=critical,CA:FALSE` as in the [echo example](README.md#try-the-examples). A leaf with `CA:TRUE` fails with `CaAsLeaf`.

What differs in QUIC: the legacy session ID is empty, there is no ChangeCipherSpec, a TLS KeyUpdate is an error, session tickets can't allow early data, and the handshake fails if no ALPN is agreed.

If Blood gets a QUIC mode in `pkg/tls` and a public AES block, our copies can go.

## Resumption

A client that comes back can do without the server's certificates and signature (RFC 8446 section 2.2). It passes what `take_session` gave it to the next `connect`:

```blood
let c = bquic.io.connect(address, move config, move session)?
```

It saves most of the server's first flight and some CPU time, but no round trip. With a P-256 certificate TLS takes a server 39 us instead of 63: what is left is mostly the key exchange. A server gives out tickets by default, since nothing gets weaker: there is always a new key exchange (`psk_dhe_ke`), so a stolen ticket secret opens no recorded connection, and without early data there is nothing to replay. `ServerConfig.ticket_lifetime` is a day, at most 7, and 0 turns it off. `resumed` in `Peer` and `ClientInfo` tells how a connection came about. The code is in [session_ticket.blood](pkg/bquic/tls/session_ticket.blood) and [session.blood](pkg/bquic/tls/session.blood).

- **A ticket holds all there is to know,** sealed with ChaCha20-Poly1305 and a key of its own, which comes from the endpoint's seed and 16 random bytes in the ticket. So a server stores nothing, and the parts of a split one take each other's. After a restart the seed is another, and clients get full handshakes. An application can't set the key: a ticket's age goes by the monotonic clock, which says nothing on another machine or after a reboot, and a key that outlives the process would have to be stored and changed.
- **What it is bound to:** the hash of the cipher suite, the certificates the server would send now, the name the client asked for, and the protocol. If any of it differs, or the ticket is too old, damaged or somebody else's, the handshake is a full one. Only a wrong binder on a ticket that fits ends the connection, as RFC 8446 section 4.2.11 wants. It is compared in constant time, before any other key is made.
- **Its time counts from the last full handshake.** Each resumed connection brings a new ticket but not more time. Otherwise a client could go on for ever without seeing a new certificate.
- **The ticket key isn't changed** while a server runs. Whoever could read it from memory would find the certificate's private key there too, and recorded connections are safe because of the key exchange. Early data would change that.
- **A client trusts nothing it wouldn't trust now.** A session keeps the server's certificates, and they are checked again for the name, under the current trust policy and at the time of the new connection. If that fails, or the protocol isn't wanted any more, or the last signature is over 7 days old, the session isn't offered.
- **Used once.** `Session` is `linear` and `connect` takes it, so an observer can't link two connections by their ticket (RFC 8446 section C.4). If there are several addresses to try, each is offered it until one answers. It can't be written to a file, which would leave the secret there.
- **Limits.** A client keeps the last 4 tickets of up to 2048 bytes, and certificates of up to 16 KiB. A server sends one ticket of 121 bytes, once the client's Finished is verified, and looks at the first 4 a client offers.

## Milestones

| # | Build | Done when |
|---|---|---|
| 1 | Varints, headers, frames, coalesced packets, Initial keys, packet and header protection | RFC 9001 Appendix A vectors pass; codecs survive generated input |
| 2 | Client handshake, with what it needs: CRYPTO reassembly, three packet number spaces, ACKs, PTO, key discard, transport parameters, received Retry | It completes against `pkg/quic`, and when any single handshake datagram is dropped, including the server's first. A socket blocked through a PTO or a peer close behaves. Bad certificate, wrong ALPN, bad parameters and mismatched connection IDs are refused |
| 3 | Streams, flow control, loss recovery, CUBIC with pacing, key updates, path validation, close and drain | 10 MB crosses a simulated network with loss, reordering and duplication, and replays exactly from its seed |
| 4 | `bquic.io` client | The client example runs against quinn |
| 5 | Server handshake, `Endpoint`, Version Negotiation, amplification limit | bquic talks to itself, `pkg/quic` and quinn in both roles, and passes milestone 2's drop tests as a server; the echo example passes with slow readers |
| 6 | Speed: allocations, batching, copies | Engine benchmarked against `pkg/quic`'s engine, and separately over UDP, with 1 to 16 packets per group and many connections |

## Later

In rough order: 0-RTT on top of [resumption](#resumption), the official [QUIC interop runner](https://github.com/quic-interop/quic-interop-runner).

HTTP/3 and WebTransport are built, but only tested against themselves, in memory and over loopback UDP. Still to come are interop tests with other stacks and browsers, dynamic QPACK, and RESET_STREAM_AT, which [WebTransport](#webtransport) needs from draft 13 on.

## Testing

- **Vectors:** RFC 9001 Appendix A, and FIPS 197 and SP 800-38A single-block vectors for the vendored AES, which only does header protection.
- **Simulation:** `std.sim.NetEnv` for drop, delay, jitter and partitions. Our harness adds duplication and corruption.
- **Models:** `pkg/verify` for the stream state machine and ACK ranges.
- **Other stacks:** `pkg/quic` from milestone 2, quinn from milestone 4.

# bquic

QUIC v1 (RFC 9000, 9001, 9002) in pure [Blood](https://github.com/anomalyco/blood): a sans-I/O engine and a small UDP driver.

**Experimental, unaudited and not ready for use.** A client can exchange data with real servers over streams, but there is no UDP driver yet, so you would have to write the loop around it yourself. Blood is pre-alpha and its own cryptography is unaudited too.

| Package | Folder | What it is |
|---|---|---|
| `bquic` | `pkg/bquic` | The engine. No sockets, clock or randomness |
| `bquic.io` | `pkg/bquic/io` | The UDP driver. Empty for now |

[interop/](interop/README.md) tries the client against ngtcp2 and aioquic.

## Status

[PLAN.md](PLAN.md) has the design and what "done" means for each milestone.

| # | Milestone | Status |
|---|---|---|
| 1 | Packet and frame codecs, Initial keys, packet protection | Done |
| 2 | Client handshake | Done |
| 3 | Streams, flow control, loss recovery, congestion control, key updates, close | Done |
| 4 | `bquic.io` client | Not started |
| 5 | Server | Not started |
| 6 | Speed | Not started |

## Running the checks

You need Blood and Clang 16 or later, on macOS 15+ (Apple Silicon) or Linux. On Linux also install LLD: with GNU ld, Blood 0.0.19 fails to link some debug tests. `workspace.blood` pins the Blood version, and `blood` downloads it if you have another one.

```sh
blood pkg fetch       # once, to download dependencies
blood check
blood lint pkg
blood test            # debug
blood test --release
```

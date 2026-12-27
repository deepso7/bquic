# Interop

Runs small programs on `bquic.io` against other implementations on this machine. [speed/](speed/README.md) compares how fast they are.

## Our client

It shakes hands, waits for HANDSHAKE_DONE, has a PING acknowledged and closes. Then it does so again through a proxy that drops one datagram, once for each datagram of the first run.

- `-update` and `-follow` also change to new keys, started by the client or the server. Only aioquic has `-follow`: quinn's server here never starts it, and `pkg/quic` has no way to.
- `-resume` connects again with a ticket from the first connection, which the server has to take. `ngtcp2` has none, since `pkg/quic` has no way to.
- `-echo` also has 20 kB echoed on a stream.
- `-messages` also has 40 messages (RFC 9221) sent back, one of them as long as aioquic allows in a datagram of 1200 bytes. The client sends again what doesn't come. Only aioquic has it: the programs on quinn and `pkg/quic` have no messages.
- `-transfer` downloads and uploads 10 MB instead, and has 10 MB echoed with `Client.request`, straight from the server and then through a proxy that loses 1% of the datagrams.
- In `aioquic-retry` the server sends a Retry first.
- `-example` runs [examples/client](../examples/client/main.blood), which looks up `localhost`.

## Our server

The checks whose names start with `to-us-` run a client against our server, and need `--server`. After `to-us-` comes the client: `bquic`, which is ours, `aioquic`, `quinn` or `ngtcp2`. Each connects, has something echoed and closes, and then again without each of the datagrams. `-update`, `-follow`, `-resume`, `-echo`, `-messages` and `-transfer` are as above, but `quinn` and `ngtcp2` have no `-messages`, and in `-follow` it is our server that starts the key update. In `-retry` our server sends every client a Retry first, and the client then has 20 kB echoed. The check fails if there were fewer Retries than connections. `to-us-example` runs [examples/client](../examples/client/main.blood) against [examples/server](../examples/server/main.blood). It needs `--example` and `--example-server` too.

## Running it

You need [uv](https://docs.astral.sh/uv/), Docker for ngtcp2, and Rust for quinn. From the root of the repo:

```sh
docker build -t bquic-interop-ngtcp2 interop/ngtcp2
CARGO_TARGET_DIR=/tmp/bquic-quinn cargo build --release --manifest-path interop/quinn/Cargo.toml
blood build bquic_interop.main -o /tmp/bquic-client
blood build bquic_example_client.main -o /tmp/bquic-example
blood build bquic_interop_server.main -o /tmp/bquic-server
blood build bquic_example_server.main -o /tmp/bquic-example-server
# Or name some, such as: aioquic aioquic-retry quinn-echo to-us-quinn-transfer
uv run interop/run.py /tmp/bquic-client --quinn /tmp/bquic-quinn/release --example /tmp/bquic-example \
    --server /tmp/bquic-server --example-server /tmp/bquic-example-server
docker image rm bquic-interop-ngtcp2
rm -r /tmp/bquic-quinn
```

- `client/` and `server/` are ours.
- `quinn/` is a server and a client on quinn. The server's echo reads no more until all it read was taken, so a client that writes everything before it reads gets stuck.
- `ngtcp2/` is a server and a client on Blood's `pkg/quic`, which is ngtcp2 with OpenSSL. It runs in Docker, because it needs `libngtcp2`. As a client it has to reach servers on this machine's loopback address, which works with Docker Desktop and OrbStack but not with plain Docker on Linux. Its `engine CERT KEY ROOT` times that engine as `blood bench -k bench_engine` does ours, so run both in this container to compare them. Its `server` is a debug build, and no measure of speed.
- `aioquic_client.py` is a client on aioquic. The server on it runs inside `run.py`.
- `run.py` makes certificates, starts the servers and is the proxy.

Our sockets send batches only on Linux, so run our client and server there too.

`--port` and `--image` let two copies run at once.

In some runs the dropped datagram is the close itself, and those aren't counted. CI doesn't run any of this.

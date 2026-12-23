# Interop

Runs a small `bquic.io` client against real servers on this machine: it shakes hands, waits for HANDSHAKE_DONE, has a PING acknowledged and closes. Then it does so again through a proxy that drops one datagram, once for each datagram of the first run.

- `-update` and `-follow` also change to new keys, started by the client or the server. `pkg/quic` has no way to start it.
- `-echo` also has 20 kB echoed on a stream.
- `-transfer` downloads and uploads 10 MB instead, and has 10 MB echoed with `Client.request`, straight from the server and then through a proxy that loses 1% of the datagrams.
- `-example` runs [examples/client](../examples/client/main.blood), which looks up `localhost`.

You need [uv](https://docs.astral.sh/uv/), Docker for ngtcp2, and Rust for quinn. From the root of the repo:

```sh
docker build -t bquic-interop-ngtcp2 interop/ngtcp2
CARGO_TARGET_DIR=/tmp/bquic-quinn cargo build --release --manifest-path interop/quinn/Cargo.toml
blood build bquic_interop.main -o /tmp/bquic-client
blood build bquic_example_client.main -o /tmp/bquic-example
# Or name some, such as: aioquic aioquic-retry quinn-echo
uv run interop/run.py /tmp/bquic-client --quinn /tmp/bquic-quinn/release/quinn-server --example /tmp/bquic-example
docker image rm bquic-interop-ngtcp2
rm -r /tmp/bquic-quinn
```

- `client/` is the client.
- `quinn/` is a server on quinn. Its echo reads no more until all it read was taken, so a client that writes everything before it reads gets stuck.
- `ngtcp2/` is a server on Blood's `pkg/quic`, which is ngtcp2 with OpenSSL. It runs in Docker, because it needs `libngtcp2`.
- `run.py` makes certificates, starts the servers and is the proxy. The aioquic server runs inside it.

`--port` and `--image` let two copies run at once.

In some runs the dropped datagram is the close itself, and those aren't counted. CI doesn't run any of this.

# Interop

Runs a small `bquic` client against real servers on this machine: it shakes hands, waits for HANDSHAKE_DONE, has a PING acknowledged and closes. Some runs also change to new keys, started by the client (`-update`) or the server (`-follow`; `pkg/quic` has no way to). Then it does so again through a proxy that drops one datagram, once for each datagram of the first run.

You need [uv](https://docs.astral.sh/uv/), and Docker for ngtcp2. From the root of the repo:

```sh
docker build -t bquic-interop-ngtcp2 interop/ngtcp2
blood build bquic_interop.main -o /tmp/bquic-client
uv run interop/run.py /tmp/bquic-client                 # or name some: aioquic aioquic-retry aioquic-update aioquic-follow ngtcp2 ngtcp2-update
docker image rm bquic-interop-ngtcp2
```

- `client/` is the client. It isn't the `bquic.io` API.
- `ngtcp2/` is a server on Blood's `pkg/quic`, which is ngtcp2 with OpenSSL. It runs in Docker, because it needs `libngtcp2`.
- `run.py` makes certificates, starts the servers and is the proxy. The aioquic server runs inside it.

`--port` and `--image` let two copies run at once.

One close too few is normal: in one run, the dropped datagram is the close itself. CI doesn't run any of this.

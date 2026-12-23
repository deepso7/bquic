# Interop

Runs a small `bquic` client against real servers on this machine: it shakes hands, waits for HANDSHAKE_DONE, has a PING acknowledged and closes. Then it does so again through a proxy that drops one datagram, once for each datagram of the first run.

You need [uv](https://docs.astral.sh/uv/), and Docker for ngtcp2. From the root of the repo:

```sh
docker build -t bquic-interop-ngtcp2 interop/ngtcp2
blood build bquic_interop.main -o /tmp/bquic-client
uv run interop/run.py /tmp/bquic-client                 # or name some: aioquic aioquic-retry ngtcp2
docker image rm bquic-interop-ngtcp2
```

- `client/` is the client. It isn't the `bquic.io` API.
- `ngtcp2/` is a server on Blood's `pkg/quic`, which is ngtcp2 with OpenSSL. It runs in Docker, because it needs `libngtcp2`.
- `run.py` makes certificates, starts the servers and is the proxy. The aioquic server runs inside it.

One close too few is normal: in one run, the dropped datagram is the close itself. CI doesn't run any of this.

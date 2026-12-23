# Speed

Compares bquic with quinn, s2n-quic, quic-go and ngtcp2 (through Blood's `pkg/quic`), or two builds of bquic with each other. Each library's own client talks to its own server, with the library's defaults.

You need [uv](https://docs.astral.sh/uv/), Go and Rust, or only uv and Docker with `--linux`, which runs everything in a container. ngtcp2 is only there. From the root of the repo:

```sh
uv run interop/speed/run.py                                        # everything, on this machine
uv run interop/speed/run.py --linux                                # everything, in a container
uv run interop/speed/run.py --linux --libraries bquic,quinn download loss-1
uv run interop/speed/run.py --libraries bquic --bquic main --bquic . clean   # this checkout against main
docker image rm bquic-speed
rm -r /tmp/bquic-speed
```

| Case | What it is |
|---|---|
| `download`, `upload` | 200 MB on one stream, over loopback |
| `many` | 5000 echoes of 100 bytes, one after another, each on a new stream, over loopback |
| `clean` | 20 MB down, with a round trip of 40 ms |
| `loss-0.1`, `loss-1` | 10 MB and 3 MB down, 40 ms, with 0.1% and 1% of the datagrams lost each way |
| `long` | 20 MB down, 100 ms |
| `narrow` | 20 MB down, 40 ms, 100 Mbit/s and a queue of 250 kB, which is half of what is on the way |
| `small` | 10 MB down, 40 ms, but no UDP payload above 1400 bytes gets through |

It prints the median and the range of `--rounds` runs, and the CPU time of the server. Each run has a new server, and a small echo before the clock starts. Over loopback, runs go one after another, with the libraries in turn, and a first round doesn't count. The others go through a relay, `--parallel` at a time, and each round has another seed for what is lost. MB is a million bytes.

- Numbers are only worth something on a quiet machine. It says how much CPU other programs used, the kernel's own work included, and warns if that is much.
- `/tmp/bquic-bench.lock` exists during each round, so that copies of this take turns. If one was killed, remove it with `rmdir`.
- Nothing that arrives is checked but its length. `interop/run.py` does that.
- On Linux it also says how many datagrams were dropped because a socket's buffer was full, by the relay's sockets too.
- A bquic commit is built with the program from this checkout, so its API has to fit.

`bquic/`, `ngtcp2/`, `go/` and `rust/` are the programs, and `go/` has the relay. `run.py` builds and compares, and `measure.py` runs one round. CI doesn't run any of this.

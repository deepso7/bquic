# Speed

Compares bquic with quinn, s2n-quic, quic-go and ngtcp2 (through Blood's `pkg/quic`), or two builds of bquic with each other. Each library's own client talks to its own server, with the library's defaults. Only in `crowd` all clients are quinn's, and in the cases of [perf](#one-client-for-all-servers) all are msquic's.

You need [uv](https://docs.astral.sh/uv/), Go and Rust, or only uv and Docker with `--linux`, which runs everything in a container. ngtcp2 is only there. From the root of the repo:

```sh
uv run interop/speed/run.py                                        # everything, on this machine
uv run interop/speed/run.py --linux                                # everything, in a container
uv run interop/speed/run.py --linux --libraries bquic,quinn download loss-1
uv run interop/speed/run.py --libraries bquic --bquic main --bquic . clean   # this checkout against main
uv run interop/speed/run.py --linux --cores 2 --workers 1,2,4 --libraries bquic requests latency-400   # bquic with 1, 2 and 4 threads
uv run interop/speed/run.py --linux --cores 1,2 --quiet 0.1 --patience 3600 --json perf.json perf   # what other libraries publish
docker image rm bquic-speed
rm -r /tmp/bquic-speed
```

These run if you name none:

| Case | What it is |
|---|---|
| `download`, `upload` | 200 MB on one stream, over loopback |
| `many` | 5000 echoes of 100 bytes, one after another, each on a new stream, over loopback |
| `crowd` | 300,000 of these echoes from 300 clients at once, each of which waits for one before it asks for the next, over loopback |
| `clean` | 20 MB down, with a round trip of 40 ms |
| `loss-0.1`, `loss-1` | 10 MB and 3 MB down, 40 ms, with 0.1% and 1% of the datagrams lost each way |
| `long` | 20 MB down, 100 ms |
| `narrow` | 20 MB down, 40 ms, 100 Mbit/s and a queue of 250 kB, which is half of what is on the way |
| `small` | 10 MB down, 40 ms, but no UDP payload above 1400 bytes gets through |

It prints the median and the range of `--rounds` runs, and the CPU time of the server. Each run has a new server, and a small echo before the clock starts. Over loopback, runs go one after another, with the libraries in turn, and a first round doesn't count. The others go through a relay, `--parallel` at a time, and each round has another seed for what is lost. MB is a million bytes.

- Numbers are only worth something on a quiet machine. It waits for one, and repeats rounds in which others used more than `--quiet` of the CPU, 0.35 if not given, for `--patience` seconds in all. Then it takes what it gets, and warns. The kernel's own work counts as others'.
- `crowd` is about the server alone: how many requests it answers in a second, the CPU time for each, and how many cores it kept busy. bquic's server has a thread for each CPU on Linux, and one on macOS, where 1.00 cores is the most it can use. If it has CPUs to spare, the clients are the limit, which have six threads with 50 connections each, every one from a port of its own. Their share is in brackets. The CPU times are for the requests alone, without the handshakes, and good to 10 ms.
- `/tmp/bquic-bench.lock` exists during each round, so that copies of this take turns. If one was killed with `kill -9`, remove it with `rmdir`.
- Nothing that arrives is checked but its length. `interop/run.py` does that.
- On Linux it also says how many datagrams were dropped because a socket's buffer was full. With the relay, some of those sockets are the relay's.
- A bquic commit is built with the program from this checkout, so its API has to fit. Those from before `bquic.io.Listener` get the last program without it, from this repository's history, and serve with one thread. Those from before `bquic.io` tuned its sockets are measured without that, though some could with `bquic.io.tune`. Blood refuses commits that pin an older version than it allows, unless `BLOOD_TOOLCHAIN` names that version. The container has only the version in `Dockerfile`, so change it there for such commits.

## One client for all servers

msquic, quic-go, picoquic and s2n-quic measure themselves with [draft-banks-quic-performance](https://datatracker.ietf.org/doc/html/draft-banks-quic-performance): on each stream the client says how many bytes it wants, and sends its own. These cases do the same, with msquic's client, `secnetperf`, for every server. They need `--linux`, and only run if you name them. `perf` is all of them.

| Case | What it is | Arguments of `secnetperf` |
|---|---|---|
| `perf-download`, `perf-upload` | One stream for `--seconds` | `-exec:maxtput -down:2s -ptput:1`, or `-up:2s` |
| `latency-1`, `latency-40`, `latency-400` | 512 bytes up and 4000 down, again and again on new streams, with 1 connection, 40 or 400, and one request at a time on each | `-conns:40 -rstream:1 -run:2s -up:512 -down:4000 -plat:1` |
| `requests` | The same with 10 connections and 40 requests at a time on each, for the most that a server can do | `-conns:10 -streams:40 -rstream:1 -run:2s -up:512 -down:4000 -plat:1` |
| `handshakes` | Connect and close, again and again, 40 at a time, by two clients | `-conns:20 -rconn:1 -run:2s -prate:1` |
| `share` | 25 MB down beside a TCP download with CUBIC, through 10 Mbit/s, 40 ms and a queue of 50 kB. It says how much of what arrived was the library's | `-down:25000000 -ptput:1` |

The servers are bquic, msquic (`secnetperf` too), quinn, s2n-quic, quic-go, and `tcp`: `secnetperf` over TCP with TLS 1.3. Those for quinn, s2n-quic and quic-go are in `rust/` and `go/`, since quic-go's own `perf` changes its windows.

`--cores 1,2` runs each case but `share` twice: with a server that may use one physical core, and one that may use two. The client gets all others. A core's two threads stay together, so one physical core is two CPUs. bquic's server has one thread for each CPU that it may use: two with `--cores 1`, and four with `--cores 2`. `--workers 1,2` gives it one and two instead, in the cases of perf, and shows them as `bquic-w1` and `bquic-w2`. Without `--cores`, both have the whole machine and get in each other's way.

For each case it prints what `secnetperf` says, the CPU time of the server while the clock ran, and how many CPUs both kept busy. `limit` is who had none left: 90% of all it may use, or of one CPU in its busiest thread, or with one connection of one CPU in all. If that is the client, the server could do more. `neither` means that they waited for each other. s2n-quic's server has one task for all connections, one that receives and one that sends, which move between threads. So it can be at its limit with CPUs to spare, and still show `neither`.

What differs from the defaults:

- `secnetperf.patch` changes `secnetperf`. It counts failed connections. The key of its certificate is P-256 like that of the others, and not RSA, which would take most of a handshake's time. Its client and its server only know AES-128-GCM, because otherwise quinn and msquic would use AES-256-GCM and others wouldn't.
- msquic sends a Retry to everyone once unfinished handshakes take 0.1% of the memory, and then only 100 in 100 ms, which left it at 130 handshakes a second. In `handshakes` it gets `-retrymemory:65535`, another addition of the patch, so that it never does.
- msquic starts a thread for each CPU of the machine, even if it may not use them. With one core it gets `-cpu:` with the two that it has. With two it answers a quarter fewer requests in `latency-40` with that, and goes without.
- Nothing is changed for bquic. It sends a Retry to clients whose address has 8 unfinished handshakes, which costs them a round trip, and the others here never do. An address can have 64, so 40 at a time all get in.

What isn't fair:

- The client is msquic's, and was tuned with its server.
- Over loopback TCP has packets of 64 kB, and the kernel does the work that QUIC libraries do themselves. The TCP server is the simple one of `secnetperf`, slow at handshakes, and starts a thread for each CPU of the machine. The TCP client sometimes ends before it says its result. Such a run counts as FAILED, and is left out of the median.
- With one connection only one of bquic's threads has anything to do, since each connection stays on one.

In `share` all libraries run at once, each with a bottleneck and a TCP connection of its own. `tc` makes them on the loopback interface of the container, which has `NET_ADMIN` for that. The host's interfaces are left alone, but its kernel needs `sch_netem`, `sch_tbf`, `sch_prio` and `cls_u32`. `tcp` is what TCP gets beside TCP.

With `--json FILE` the results of every round are also written to a file, with the versions, the CPU, the kernel and the settings. That works for all cases.

## The files

`bquic/`, `ngtcp2/`, `go/` and `rust/` are the programs, and `go/` has the relay. `run.py` builds and compares, and `measure.py` runs one round. `chart.py` draws the chart of the main README from what `--json` wrote. CI doesn't run any of this.

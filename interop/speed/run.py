# /// script
# requires-python = ">=3.11"
# dependencies = ["psutil==7.1.0"]
# ///
"""Compares the speed of bquic with other libraries, or with itself. See README.md."""

import argparse
import contextlib
import fcntl
import json
import os
import pathlib
import re
import shutil
import signal
import statistics
import subprocess
import sys
import time
import urllib.parse

import psutil

HERE = pathlib.Path(__file__).resolve().parent
ROOT = HERE.parent.parent
IMAGE = "bquic-speed"
# How much of its CPUs, or how much of one in its busiest thread, a program uses if that is what limits it.
FULL = 0.9
# The last commit of bquic without `bquic.io.Listener`. Its program is for all older ones too.
BEFORE_WORKERS = "89a083e"
LOCK = pathlib.Path("/tmp/bquic-bench.lock")
OTHERS = {"quinn": ["speed-rust", "quinn"], "s2n-quic": ["speed-rust", "s2n"], "quic-go": ["speed-go"], "ngtcp2": ["speed-ngtcp2"]}
# These have only the server of the cases in PERF. The second is TCP with TLS.
SECNETPERF = {"msquic": ["secnetperf"], "tcp": ["secnetperf"]}

# The task, its count, and the relay's options. Without a relay, runs go one after another. In a crowd all clients
# are quinn's, whatever the server.
CASES = {
    "download": ("download", 200_000_000, None),
    "upload": ("upload", 200_000_000, None),
    "many": ("many", 5_000, None),
    "crowd": ("crowd", 300_000, None),
    "clean": ("download", 20_000_000, ["-rtt", "40ms"]),
    "loss-0.1": ("download", 10_000_000, ["-rtt", "40ms", "-loss", "0.1"]),
    "loss-1": ("download", 3_000_000, ["-rtt", "40ms", "-loss", "1"]),
    "long": ("download", 20_000_000, ["-rtt", "100ms"]),
    "narrow": ("download", 20_000_000, ["-rtt", "40ms", "-mbit", "100", "-queue", "250000"]),
    "small": ("download", 10_000_000, ["-rtt", "40ms", "-size", "1400"]),
}

# What the client, msquic's `secnetperf`, is told. All but `share` go one after another.
PERF = {
    "perf-download": "-exec:maxtput -down:{seconds}s -ptput:1",
    "perf-upload": "-exec:maxtput -up:{seconds}s -ptput:1",
    "latency-1": "-conns:1 -rstream:1 -run:{seconds}s -up:512 -down:4000 -plat:1",
    "latency-40": "-conns:40 -rstream:1 -run:{seconds}s -up:512 -down:4000 -plat:1",
    "latency-400": "-conns:400 -rstream:1 -run:{seconds}s -up:512 -down:4000 -plat:1",
    "requests": "-conns:10 -streams:40 -rstream:1 -run:{seconds}s -up:512 -down:4000 -plat:1",
    "handshakes": "-conns:20 -rconn:1 -run:{seconds}s -prate:1",
    "share": "-down:25000000 -ptput:1",
}
SHARE_BYTES = 25_000_000
# How many clients there are at once, if not one. One can't start more than about 5000 connections in a second.
CLIENTS = {"handshakes": 2}
# In `share` each library has a server at 127.0.1.1 or one after it, from which 10 Mbit/s get through, behind a queue of 50 kB, which is
# what 40 ms hold. Both ways take 20 ms. The container has this network for itself.
SHARE_ON = """set -e
ip link set lo mtu 1500
tc qdisc add dev lo root handle 1: prio bands 16 priomap 15 15 15 15 15 15 15 15 15 15 15 15 15 15 15 15
tc qdisc add dev lo parent 1:f netem delay 20ms limit 10000
for i in $(seq {count}); do
    n=$(printf %x $i)
    tc qdisc add dev lo parent 1:$n handle 1$n: netem delay 20ms limit 10000
    tc qdisc add dev lo parent 1$n:1 tbf rate 10mbit burst 6056 limit 50000
    tc filter add dev lo parent 1: protocol ip prio 1 u32 match ip src 127.0.1.$i/32 flowid 1:$n
done
tc filter add dev lo parent 1: protocol ip prio 2 u32 match ip dst 127.0.1.0/24 flowid 1:f"""
SHARE_OFF = "tc qdisc del dev lo root; ip link set lo mtu 65536"


def say(text):
    print(text, flush=True)


def quietly(command, **options):
    """Runs a command, and shows what it said only if it failed."""
    done = subprocess.run(command, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True, **options)
    if done.returncode != 0:
        raise SystemExit(f"{' '.join(map(str, command))}\n{done.stdout}")
    return done.stdout.strip()


def has_workers(source):
    """Older commits of bquic have no `bquic.io.Listener`, and serve with one thread."""
    return (source / "pkg/bquic/io/listener.blood").exists()


def tunes_itself(source):
    """Older commits of bquic leave the socket as it is, and have no `bquic.io.Native`."""
    return (source / "pkg/bquic/io/tuning.blood").exists()


def copy_source(revision, to):
    """bquic as it is in a commit or, for `.`, in this checkout, with the program from here, or an older one if need be."""
    to.mkdir(parents=True, exist_ok=True)
    for name in ("pkg", "speed"):
        shutil.rmtree(to / name, ignore_errors=True)
    if revision == ".":
        shutil.copytree(ROOT / "pkg", to / "pkg")
        for name in ("workspace.blood", "package.lock"):
            shutil.copy(ROOT / name, to)
    else:
        archive = subprocess.run(["git", "-C", ROOT, "archive", revision, "pkg", "workspace.blood", "package.lock"], check=True, capture_output=True)
        subprocess.run(["tar", "-x", "-C", to], input=archive.stdout, check=True)
    if has_workers(to):
        shutil.copytree(HERE / "bquic", to / "speed")
    else:
        (to / "speed").mkdir()
        archive = subprocess.run(["git", "-C", ROOT, "archive", f"{BEFORE_WORKERS}:interop/speed/bquic"], check=True, capture_output=True)
        subprocess.run(["tar", "-x", "-C", to / "speed"], input=archive.stdout, check=True)
    if not tunes_itself(to):
        native = r"provide \{ bquic\.io\.Native \}|, bquic\.io\.Native\b"
        for name, pattern in (("main", native), ("perf", native), ("package", r", allow_ffi: true")):
            program = to / f"speed/{name}.blood"
            program.write_text(re.sub(pattern, "", program.read_text()))
    workspace = to / "workspace.blood"
    workspace.write_text(re.sub(r"members: \[.*?\]", 'members: ["pkg/**", "speed"]', workspace.read_text(), flags=re.DOTALL))


def can_run(case, name):
    return name != "ngtcp2" if case in PERF else name not in SECNETPERF


def with_workers(args, programs):
    """With `--workers`, bquic is there once for each number. The name says which, and the command ends in it."""
    out = {}
    for name, program in programs.items():
        can = args.workers and name.startswith("bquic") and has_workers(pathlib.Path(program[0]).parent)
        out |= {f"{name}-w{count}": (program, [str(count)]) for count in args.workers} if can else {name: (program, [])}
    return out


def perf_run(args, case, name, program, options, cores, nth, folder):
    """A run of a case in PERF, for `measure.py`. `nth` is the place of the library in `share`."""
    # msquic takes the port on every address, so each has another.
    ip, port = (f"127.0.1.{nth + 1}", args.port + 2 * nth) if case == "share" else ("127.0.0.1", args.port)
    if name in SECNETPERF:
        server = [*program, f"-bind:{ip}:{port}"]
        # It starts a thread for each CPU of the machine, whatever it may use. On two cores that is better than one for each it has.
        server += ["-cpu:{cpus}"] if name == "msquic" and cores == 1 else []
        # Otherwise it sends a Retry to all once unfinished handshakes take 0.1% of the memory, and only 100 of these in 100 ms.
        server += ["-retrymemory:65535"] if case == "handshakes" else []
    else:
        server = [*program, "perf", f"{ip}:{port}", f"{folder}/cert.pem", f"{folder}/key.pem", *options]
    client = ["secnetperf", f"-target:{ip}", "-inctarget:0", f"-port:{port}", *PERF[case].format(seconds=args.seconds).split()]
    client += ["-tcp:1"] if name == "tcp" else []
    return {"program": server, "client": client, "task": "share" if case == "share" else "perf", "clients": CLIENTS.get(case, 1), "limit_s": 240 if case == "share" else 60 + args.seconds, "ip": ip, "port": port, "cores": cores}


def client_of(case, program):
    return OTHERS["quinn"] if CASES[case][0] == "crowd" else program


def build(args, folder, inside):
    """Builds what is needed, and returns the start of each library's command."""
    programs = {}
    for revision in args.bquic if "bquic" in args.libraries else []:
        name = "bquic" if revision == "." else f"bquic@{revision}"
        source = folder / urllib.parse.quote(name, safe="@")
        copy_source(revision, source)
        quietly([*inside, "sh", "-c", 'cd "$0" && blood pkg fetch && blood build bquic_speed.main -o speed-bquic', source])
        programs[name] = [str(source / "speed-bquic")]
    programs |= {name: (OTHERS | SECNETPERF)[name] for name in args.libraries if name != "bquic"}
    if not args.linux:
        quietly(["go", "build", "-o", folder / "speed-go", "."], cwd=HERE / "go")
        if {"quinn", "s2n-quic"} & programs.keys() or "crowd" in args.cases:
            quietly(["cargo", "build", "--release", "--locked"], cwd=HERE / "rust", env=os.environ | {"CARGO_TARGET_DIR": str(folder / "rust")})
            shutil.copy(folder / "rust/release/speed-rust", folder)
    quietly([*inside, *(["speed-go"] if args.linux else [folder / "speed-go"]), "certificates", folder])
    return programs


@contextlib.contextmanager
def container(folder):
    """The start of a command that runs in the container, where `folder` has the same name."""
    quietly(["docker", "build", "-t", IMAGE, HERE])
    user = ["--user", f"{os.getuid()}:{os.getgid()}", "-e", f"HOME={folder}"]
    name = quietly(["docker", "run", "-d", "--rm", "--init", "--cap-add", "NET_ADMIN", *user, "-v", f"{folder}:{folder}", "-v", f"{HERE}:/speed:ro", IMAGE, "sleep", "7200"])
    try:
        yield ["docker", "exec", name], ["docker", "exec", "--user", "0", name, "sh", "-c"]
    finally:
        quietly(["docker", "rm", "-f", name])


@contextlib.contextmanager
def narrow_network(as_root, count):
    """The network of `share`, inside the container."""
    try:
        quietly([*as_root, SHARE_ON.replace("{count}", str(count))])
        yield
    finally:
        quietly([*as_root, SHARE_OFF])


@contextlib.contextmanager
def turn():
    """Waits until nobody else measures on this machine."""
    waited = False
    while True:
        try:
            LOCK.mkdir()
            break
        except FileExistsError:
            if not waited:
                say(f"waiting for {LOCK}")
            waited = True
            time.sleep(0.1)
    try:
        yield
    finally:
        LOCK.rmdir()
        time.sleep(0.5)  # For whoever else waits.


def run_group(command):
    """Runs a command and returns what it prints. If we are stopped, so is all that it started."""
    process = subprocess.Popen(command, stdout=subprocess.PIPE, text=True, start_new_session=True)
    try:
        output = process.communicate()[0]
    except BaseException:
        os.killpg(process.pid, signal.SIGKILL)
        raise
    if process.returncode != 0:
        raise SystemExit("measure.py failed")
    return output


class Meter:
    """Runs batches while the machine is quiet, if it is in time, and keeps account of what else went on."""

    def __init__(self, folder, inside, patience, quiet):
        self.folder, self.inside, self.patience, self.quiet = folder, inside, patience, quiet
        self.cores = psutil.cpu_count()
        self.shares, self.repeated = [], 0

    def measure(self, runs, parallel, counts):
        """Runs a batch in `measure.py`, and returns its results and how many datagrams the kernel dropped. If it
        doesn't count, it matters less what else goes on."""
        batch = {"folder": str(self.folder), "parallel": parallel, "runs": runs}
        script = ["python3", "/speed/measure.py"] if self.inside else [sys.executable, HERE / "measure.py"]
        while True:
            if counts:
                self.wait()
            with turn():
                busy, started = self.busy(), time.monotonic()
                output = run_group([*self.inside, *script, json.dumps(batch)])
                busy, passed = self.busy() - busy, time.monotonic() - started
            output = json.loads(output)
            if not counts:
                return output["results"], output["dropped"]
            share = max(0, busy - output["cpu"]) / passed / self.cores
            if share < self.quiet or self.patience <= passed:
                self.patience -= passed if share >= self.quiet else 0
                self.shares.append(share)
                return output["results"], output["dropped"]
            self.patience -= passed
            self.repeated += 1

    def wait(self):
        """Until others use little of the CPU, or the patience is gone."""
        while self.patience > 0:
            busy, started = self.busy(), time.monotonic()
            time.sleep(0.5)
            passed = time.monotonic() - started
            if (self.busy() - busy) / passed / self.cores < self.quiet:
                return
            self.patience -= passed

    def busy(self):
        times = psutil.cpu_times()
        return sum(times) - times.idle - getattr(times, "iowait", 0)

    def report(self):
        say(f"\nOther programs and the system used {statistics.median(self.shares):.0%} of {self.cores} cores, at most {max(self.shares):.0%}.")
        if self.repeated:
            say(f"{self.repeated} rounds were run again, because it was more than {self.quiet:.0%}.")
        if noisy := sum(share >= self.quiet for share in self.shares):
            say(f"WARNING: it was more in {noisy} of the {len(self.shares)} rounds that count, so don't trust the numbers.")


def show(case, results, dropped):
    task, count, relay = CASES[case]
    say(f"\n{case}: {task} {count:,}{'' if relay is None else ' ' + ' '.join(relay)}")
    for name, runs in results.items():
        good = [run for run in runs if "us" in run]
        text = ""
        if good:
            each = [run["us"] / count for run in good]
            speeds, unit = (each, "us each") if task == "many" else ([1 / us for us in each], "MB/s")
            if task == "crowd":
                speeds, unit = [1000 / us for us in each], "thousand/s"
            cpu = statistics.median(run["server_cpu"] for run in good)
            text = f"{statistics.median(speeds):8.1f} {unit}  ({min(speeds):.1f} to {max(speeds):.1f})  server CPU {cpu * 1000:.0f} ms"
            if task == "crowd":
                cores = [statistics.median(run[who] / run["us"] * 1e6 for run in good) for who in ("server_cpu", "client_cpu")]
                text += f", {cpu * 1e6 / count:.1f} us each, {cores[0]:.2f} cores (clients {cores[1]:.1f})"
        failed = [run["error"] for run in runs if "us" not in run]
        say(f"  {name:20}{text}{f'  {len(failed)} FAILED: {failed[0]}' if failed else ''}")
    if dropped:
        say(f"  full sockets dropped {dropped} datagrams")


def show_perf(args, case, cores, results):
    """Also says who had no CPU time left, and so kept it from being faster."""
    where = "" if cores is None else f", server on {cores} physical core{'s' if cores > 1 else ''}, client on the others"
    clients = f", {CLIENTS[case]} clients" if case in CLIENTS else ""
    say(f"\n{case}: secnetperf {PERF[case].format(seconds=args.seconds)}{clients}{where}")
    streaming = "-ptput" in PERF[case]
    per, unit, thing = (1e6, "Gbit/s", "MB") if streaming else (1e3, "thousand/s", "handshake" if case == "handshakes" else "request")
    for name, runs in results.items():
        good = [run for run in runs if "rate" in run]
        text = ""
        if good:
            def middle(key, scale=lambda run: 1):
                return statistics.median(run[key] / scale(run) for run in good)

            speeds = [run["rate"] / per for run in good]
            text = f"{statistics.median(speeds):7.2f} {unit} ({min(speeds):.2f} to {max(speeds):.2f})"
            if "latency_us" in good[0]:
                text += "  P50/P90/P99 " + "/".join(f"{statistics.median(times):.0f}" for times in zip(*(run["latency_us"] for run in good))) + " us"
            each = middle("server_cpu", lambda run: 1e-6 * max(1, done_in(case, run)))
            text += f"  server CPU {middle('server_cpu') * 1000:.0f} ms, {each:.1f} us per {thing}, "
            used, full = [], []
            for who in ("server", "client"):
                busy, one = (middle(f"{who}_{what}", lambda run: run["us"] / 1e6) for what in ("cpu", "busiest_thread"))
                cpus = good[0][f"{who}_cpus"]
                used.append(f"{who} {busy:.2f} of {cpus} CPUs")
                # The work for one connection hardly spreads, but it may move between threads.
                full += [who] if max(busy / cpus, busy if streaming else one) >= FULL else []
            text += f"{', '.join(used)}, limit: {' and '.join(full) or 'neither'}"
            if failed := sum(failures(case, run) for run in good):
                text += f"  {failed} connections FAILED"
            if lost := sum(run["dropped"] for run in good):
                text += f"  full sockets dropped {lost} datagrams"
        say(f"  {name:20}{text}{failed_runs(runs)}")


def show_share(results):
    say(f"\nshare: secnetperf {PERF['share']}, beside a download over TCP with CUBIC, 10 Mbit/s, 40 ms, a queue of 50 kB")
    for name, runs in results.items():
        good = [run for run in runs if "rate" in run]
        text = ""
        if good:
            ours, tcp = ([size * 8 / run["us"] for run, size in zip(good, sizes)] for sizes in ([SHARE_BYTES] * len(good), [run["tcp_bytes"] for run in good]))
            shares = [SHARE_BYTES / (SHARE_BYTES + run["tcp_bytes"]) for run in good]
            text = f"{statistics.median(shares):4.0%} ({min(shares):.0%} to {max(shares):.0%})  {statistics.median(ours):.1f} Mbit/s, the other {statistics.median(tcp):.1f}"
        say(f"  {name:20}{text}{failed_runs(runs)}")


def done_in(case, run):
    """How many megabytes, requests or handshakes there were in a run."""
    if case in ("perf-download", "perf-upload"):
        return run["rate"] * run["us"] / 8e9
    return run["connected" if case == "handshakes" else "streams"]


def failures(case, run):
    """How many connections failed. Only in `handshakes` there are more than those of the start."""
    if case == "handshakes":
        return run["ended"] - run["connected"]
    return int((re.search(r"-conns:(\d+)", PERF[case]) or [0, 1])[1]) - run["connected"]


def failed_runs(runs):
    failed = [run["error"] for run in runs if "error" in run]
    return f"  {len(failed)} FAILED: {failed[0]}" if failed else ""


def compare_perf(args, folder, meter, programs, as_root):
    """Returns the results of the cases in PERF, by the case and the cores of the server, and then by library."""
    views = [(case, cores) for case in args.cases if case in PERF for cores in ([None] if case == "share" else args.cores)]
    programs = with_workers(args, {name: program for name, program in programs.items() if can_run("perf-download", name)})
    names = list(programs)
    results = {view: {name: [] for name in names} for view in views}
    for _ in range(args.rounds):
        for (case, cores), so_far in results.items():
            runs = [perf_run(args, case, name, *programs[name], cores, nth, folder) for nth, name in enumerate(names)]
            sharing = case == "share"
            with narrow_network(as_root, len(runs)) if sharing else contextlib.nullcontext():
                batch, _ = meter.measure(runs, len(runs) if sharing else 1, counts=True)
            for name, result in zip(names, batch):
                so_far[name].append(result)
    for (case, cores), found in results.items():
        show_share(found) if case == "share" else show_perf(args, case, cores, found)
    return results


def versions(args, inside):
    """What was compared. The Dockerfile and the lock files pin most of it."""
    here = ["describe", "--always", "--dirty", "--abbrev=12"]
    found = {"bquic": {one: quietly(["git", "-C", ROOT, *(here if one == "." else ["rev-parse", "--short=12", one])]) for one in args.bquic}}
    for name, file, pattern in (
        ("blood", "Dockerfile", r"BLOOD=(\S+)"), ("go", "Dockerfile", r"golang:(\S+)"), ("rust", "Dockerfile", r"rust:(\S+)"), ("msquic", "Dockerfile", r"MSQUIC=(\S+)"),
        ("quic-go", "go/go.mod", r"quic-go (\S+)"), ("quinn", "rust/Cargo.toml", r'quinn = "=(\S+)"'), ("s2n-quic", "rust/Cargo.toml", r's2n-quic = "=(\S+)"'),
    ):
        found[name] = re.search(pattern, (HERE / file).read_text())[1]
    if inside:
        found["openssl of msquic"] = quietly([*inside, "sh", "-c", "grep -aom1 'OpenSSL 3[0-9.]* [0-9]* [A-Z][a-z]* 20..' /usr/local/bin/secnetperf | head -1"])
    else:  # The programs are built with what is installed here.
        found = {name: version for name, version in found.items() if name != "msquic"}
        found |= {name: quietly(command) for name, command in (("blood", ["blood", "--version"]), ("go", ["go", "version"]), ("rust", ["rustc", "--version"])) if shutil.which(command[0])}
    return found


def machine(inside):
    says = quietly([*inside, "lscpu"]) if inside or sys.platform == "linux" else ""
    model = re.search(r"Model name: *(.*)", says)
    name = model[1] if model and model[1] != "-" else quietly(["sysctl", "-n", "machdep.cpu.brand_string"]) if sys.platform == "darwin" else "unknown"
    return {"cpu": name, "cpus": int(quietly([*inside, "nproc"])) if inside else os.cpu_count(), "kernel": quietly([*inside, "uname", "-srm"])}


def write_json(args, inside, meter, results, perf_results):
    """The numbers are as `measure.py` has them: `us` how long it took, `*_cpu` seconds, and `rate` kbit/s, requests/s or handshakes/s."""
    cases = [{"case": case, "libraries": found} | dict(zip(("task", "count", "relay"), CASES[case])) for case, found in results.items()]
    for (case, cores), found in perf_results.items():
        cases.append({"case": case, "server_cores": cores, "secnetperf": PERF[case].format(seconds=args.seconds), "clients": CLIENTS.get(case, 1), "libraries": found})
    settings = {"rounds": args.rounds, "seconds": args.seconds, "linux": args.linux, "quiet": args.quiet, "workers": args.workers, "msquic_retry_memory_in_handshakes": 65535}
    others = {"median": statistics.median(meter.shares), "most": max(meter.shares)}
    about = {"date": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()), "machine": machine(inside), "versions": versions(args, inside)}
    args.json.write_text(json.dumps(about | {"settings": settings, "cpu_share_of_others": others, "cases": cases}, indent=1) + "\n")


def compare(args, folder, inside, as_root):
    programs = build(args, folder, inside)
    meter = Meter(folder, inside, args.patience, args.quiet)
    cases = [case for case in args.cases if case in CASES]
    results = {case: {name: [] for name in programs if can_run(case, name)} for case in cases}
    dropped = dict.fromkeys(cases, 0)
    relayed = [case for case in cases if CASES[case][2] is not None]
    # The runs through the relay share a batch, since they mostly wait.
    batches = [[case] for case in cases if case not in relayed] + ([relayed] if relayed else [])
    relay_dropped = 0
    for nth in range(args.rounds + 1):
        for batched in batches:
            if nth == 0 and batched == relayed:
                continue
            keys = [(case, name) for case in batched for name in results[case]]
            runs = []
            for i, (case, name) in enumerate(keys):
                task, count, relay = CASES[case]
                relay = relay and [*relay, "-seed", str(nth)]
                runs.append({"program": programs[name], "client": client_of(case, programs[name]), "task": task, "count": count, "port": args.port + 2 * i, "relay": relay})
            batch, lost = meter.measure(runs, args.parallel if batched == relayed else 1, counts=nth > 0)
            if nth == 0:  # It only warms up.
                continue
            for (case, name), result in zip(keys, batch):
                results[case][name].append(result)
            if batched == relayed:
                relay_dropped += lost or 0
            else:
                dropped[batched[0]] += lost or 0
    for case in cases:
        show(case, results[case], dropped[case])
    if relay_dropped:
        say(f"\nWith the relay, full sockets dropped {relay_dropped} datagrams.")
    perf_results = compare_perf(args, folder, meter, programs, as_root)
    meter.report()
    if args.json:
        write_json(args, inside, meter, results, perf_results)


def positive(text):
    if int(text) < 1:
        raise ValueError
    return int(text)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("cases", nargs="*", help=f"some of: {' '.join(CASES)}, which are all if none is named; or of: {' '.join(PERF)}, which are all in perf")
    parser.add_argument("--linux", action="store_true", help="run in a container, which also has ngtcp2 and what perf needs")
    parser.add_argument("--libraries", type=lambda text: text.split(","), help=f"such as bquic,quinn; all are bquic,{','.join([*SECNETPERF, *OTHERS])}")
    parser.add_argument("--bquic", action="append", help="a commit or branch to build bquic from, or . for this checkout, which is the default; can be repeated")
    parser.add_argument("--rounds", type=positive, default=5, help="how many runs count of each, with other seeds")
    parser.add_argument("--seconds", type=positive, default=2, help="how long each run in perf takes, but for share")
    parser.add_argument("--cores", type=lambda text: [positive(part) for part in text.split(",")], default=[None],
                        help="how many physical cores the server has in perf, while the client has the others; 1,2 does both; if not given, they share all")
    parser.add_argument("--workers", type=lambda text: [positive(part) for part in text.split(",")], default=[],
                        help="how many threads bquic's server has in perf; 1,2 does both, as bquic-w1 and bquic-w2; if not given, one for each CPU it may use")
    parser.add_argument("--json", type=pathlib.Path, metavar="FILE", help="also write the results there")
    parser.add_argument("--parallel", type=positive, default=6, help="how many runs through the relay go side by side")
    parser.add_argument("--patience", type=float, default=60, help="how many seconds to spend on waiting for a quiet machine and on rounds that others disturbed")
    parser.add_argument("--quiet", type=float, default=0.35, help="how much of all CPUs others may use during a round, or it is run again")
    # Below the ports that Linux gives out, which OrbStack also takes on this side for what its containers send.
    parser.add_argument("--port", type=int, default=25000, help="the first of the ports to use")
    parser.add_argument("--folder", type=pathlib.Path, default=pathlib.Path("/tmp/bquic-speed") / ROOT.name, help="where to build")
    args = parser.parse_args()
    signal.signal(signal.SIGTERM, lambda *_: sys.exit(1))  # So that the lock and the container go.
    args.cases, args.bquic = args.cases or list(CASES), args.bquic or ["."]
    args.cases = [case for named in args.cases for case in (PERF if named == "perf" else [named])]
    if not args.libraries:
        args.libraries = [name for name in ("bquic", *SECNETPERF, *OTHERS) if any(can_run(case, name) for case in args.cases) and (name != "ngtcp2" or args.linux)]
    if unknown := {*args.cases} - CASES.keys() - PERF.keys() | {*args.libraries} - {"bquic", *SECNETPERF, *OTHERS}:
        parser.error(f"unknown: {' '.join(unknown)}")
    if {*args.cases} & PERF.keys() and not args.linux:
        parser.error("the cases of perf need --linux")
    if useless := [case for case in args.cases if not any(can_run(case, name) for name in args.libraries)]:
        parser.error(f"none of {','.join(args.libraries)} can run {' '.join(useless)}")
    if "ngtcp2" in args.libraries and not args.linux:
        parser.error("ngtcp2 needs --linux")
    folder = args.folder.resolve() / ("linux" if args.linux else "host")
    folder.mkdir(parents=True, exist_ok=True)
    in_use = open(folder / "in-use", "w")
    try:
        fcntl.flock(in_use, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except BlockingIOError:
        raise SystemExit(f"Something else runs in {folder}. Name another with --folder.")
    with container(folder) if args.linux else contextlib.nullcontext(([], [])) as (inside, as_root):
        compare(args, folder, inside, as_root)


main()

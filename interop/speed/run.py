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
# How much of the CPU others may use while we measure.
QUIET = 0.35
LOCK = pathlib.Path("/tmp/bquic-bench.lock")
OTHERS = {"quinn": ["speed-rust", "quinn"], "s2n-quic": ["speed-rust", "s2n"], "quic-go": ["speed-go"], "ngtcp2": ["speed-ngtcp2"]}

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


def say(text):
    print(text, flush=True)


def quietly(command, **options):
    """Runs a command, and shows what it said only if it failed."""
    done = subprocess.run(command, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True, **options)
    if done.returncode != 0:
        raise SystemExit(f"{' '.join(map(str, command))}\n{done.stdout}")
    return done.stdout.strip()


def tunes_itself(source):
    """Older commits of bquic leave the socket as it is, and have no `bquic.io.Native`."""
    return (source / "pkg/bquic/io/tuning.blood").exists()


def copy_source(revision, to):
    """bquic as it is in a commit or, for `.`, in this checkout, with the program from here."""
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
    shutil.copytree(HERE / "bquic", to / "speed")
    if not tunes_itself(to):
        for name, pattern in (("main", r"provide \{ bquic\.io\.Native \}|, bquic\.io\.Native\b"), ("package", r", allow_ffi: true")):
            program = to / f"speed/{name}.blood"
            program.write_text(re.sub(pattern, "", program.read_text()))
    workspace = to / "workspace.blood"
    workspace.write_text(re.sub(r"members: \[.*?\]", 'members: ["pkg/**", "speed"]', workspace.read_text(), flags=re.DOTALL))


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
    programs |= {name: OTHERS[name] for name in args.libraries if name != "bquic"}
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
    name = quietly(["docker", "run", "-d", "--rm", "--init", *user, "-v", f"{folder}:{folder}", "-v", f"{HERE}:/speed:ro", IMAGE, "sleep", "7200"])
    try:
        yield ["docker", "exec", name]
    finally:
        quietly(["docker", "rm", "-f", name])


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

    def __init__(self, folder, inside, patience):
        self.folder, self.inside, self.patience = folder, inside, patience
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
            if share < QUIET or self.patience <= passed:
                self.patience -= passed if share >= QUIET else 0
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
            if (self.busy() - busy) / passed / self.cores < QUIET:
                return
            self.patience -= passed

    def busy(self):
        times = psutil.cpu_times()
        return sum(times) - times.idle - getattr(times, "iowait", 0)

    def report(self):
        say(f"\nOther programs and the system used {statistics.median(self.shares):.0%} of {self.cores} cores, at most {max(self.shares):.0%}.")
        if self.repeated:
            say(f"{self.repeated} rounds were run again, because it was more than {QUIET:.0%}.")
        if noisy := sum(share >= QUIET for share in self.shares):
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


def compare(args, folder, inside):
    programs = build(args, folder, inside)
    meter = Meter(folder, inside, args.patience)
    results = {case: {name: [] for name in programs} for case in args.cases}
    dropped = dict.fromkeys(args.cases, 0)
    relayed = [case for case in args.cases if CASES[case][2] is not None]
    # The runs through the relay share a batch, since they mostly wait.
    batches = [[case] for case in args.cases if case not in relayed] + ([relayed] if relayed else [])
    relay_dropped = 0
    for nth in range(args.rounds + 1):
        for cases in batches:
            if nth == 0 and cases == relayed:
                continue
            keys = [(case, name) for case in cases for name in programs]
            runs = []
            for i, (case, name) in enumerate(keys):
                task, count, relay = CASES[case]
                relay = relay and [*relay, "-seed", str(nth)]
                runs.append({"program": programs[name], "client": client_of(case, programs[name]), "task": task, "count": count, "port": args.port + 2 * i, "relay": relay})
            batch, lost = meter.measure(runs, args.parallel if cases == relayed else 1, counts=nth > 0)
            if nth == 0:  # It only warms up.
                continue
            for (case, name), result in zip(keys, batch):
                results[case][name].append(result)
            if cases == relayed:
                relay_dropped += lost or 0
            else:
                dropped[cases[0]] += lost or 0
    for case in args.cases:
        show(case, results[case], dropped[case])
    if relay_dropped:
        say(f"\nWith the relay, full sockets dropped {relay_dropped} datagrams.")
    meter.report()


def positive(text):
    if int(text) < 1:
        raise ValueError
    return int(text)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("cases", nargs="*", help=f"some of: {' '.join(CASES)}; all if none is named")
    parser.add_argument("--linux", action="store_true", help="run in a container, which also has ngtcp2")
    parser.add_argument("--libraries", type=lambda text: text.split(","), help=f"such as bquic,quinn; all are bquic,{','.join(OTHERS)}")
    parser.add_argument("--bquic", action="append", help="a commit or branch to build bquic from, or . for this checkout, which is the default; can be repeated")
    parser.add_argument("--rounds", type=positive, default=5, help="how many runs count of each, with other seeds")
    parser.add_argument("--parallel", type=positive, default=6, help="how many runs through the relay go side by side")
    parser.add_argument("--patience", type=float, default=60, help="how many seconds to spend on waiting for a quiet machine and on rounds that others disturbed")
    # Below the ports that Linux gives out, which OrbStack also takes on this side for what its containers send.
    parser.add_argument("--port", type=int, default=25000, help="the first of the ports to use")
    parser.add_argument("--folder", type=pathlib.Path, default=pathlib.Path("/tmp/bquic-speed") / ROOT.name, help="where to build")
    args = parser.parse_args()
    signal.signal(signal.SIGTERM, lambda *_: sys.exit(1))  # So that the lock and the container go.
    args.cases, args.bquic = args.cases or list(CASES), args.bquic or ["."]
    args.libraries = args.libraries or ["bquic", *(name for name in OTHERS if name != "ngtcp2" or args.linux)]
    if unknown := {*args.cases} - CASES.keys() | {*args.libraries} - {"bquic", *OTHERS}:
        parser.error(f"unknown: {' '.join(unknown)}")
    if "ngtcp2" in args.libraries and not args.linux:
        parser.error("ngtcp2 needs --linux")
    folder = args.folder.resolve() / ("linux" if args.linux else "host")
    folder.mkdir(parents=True, exist_ok=True)
    in_use = open(folder / "in-use", "w")
    try:
        fcntl.flock(in_use, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except BlockingIOError:
        raise SystemExit(f"Something else runs in {folder}. Name another with --folder.")
    with container(folder) if args.linux else contextlib.nullcontext([]) as inside:
        compare(args, folder, inside)


main()

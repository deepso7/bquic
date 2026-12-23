# /// script
# requires-python = ">=3.11"
# dependencies = ["psutil==7.1.0"]
# ///
"""Compares the speed of bquic with other libraries, or with itself. See README.md."""

import argparse
import contextlib
import json
import os
import pathlib
import re
import shutil
import statistics
import subprocess
import sys
import time

import psutil

HERE = pathlib.Path(__file__).resolve().parent
ROOT = HERE.parent.parent
IMAGE = "bquic-speed"
LOCK = pathlib.Path("/tmp/bquic-bench.lock")
OTHERS = {"quinn": ["speed-rust", "quinn"], "s2n-quic": ["speed-rust", "s2n"], "quic-go": ["speed-go"], "ngtcp2": ["speed-ngtcp2"]}

# The task, its count, and the relay's options. Without a relay, runs go one after another.
CASES = {
    "download": ("download", 200_000_000, None),
    "upload": ("upload", 200_000_000, None),
    "many": ("many", 5_000, None),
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
    workspace = to / "workspace.blood"
    workspace.write_text(re.sub(r"members: \[.*?\]", 'members: ["pkg/**", "speed"]', workspace.read_text(), flags=re.DOTALL))


def build(args, folder, inside):
    """Builds what is needed, and returns the start of each library's command."""
    programs = {}
    for revision in args.bquic if "bquic" in args.libraries else []:
        name = "bquic" if revision == "." else f"bquic@{revision}"
        source = folder / name.replace("/", "-")
        copy_source(revision, source)
        quietly([*inside, "sh", "-c", 'cd "$0" && blood pkg fetch && blood build bquic_speed.main -o speed-bquic', source])
        programs[name] = [str(source / "speed-bquic")]
    programs |= {name: OTHERS[name] for name in args.libraries if name != "bquic"}
    if not args.linux:
        quietly(["go", "build", "-o", folder / "speed-go", "."], cwd=HERE / "go")
        if {"quinn", "s2n-quic"} & programs.keys():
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
            time.sleep(1)
    try:
        yield
    finally:
        LOCK.rmdir()


class Load:
    """What else the machine did while we measured."""

    def __init__(self):
        self.shares, self.dropped = [], 0

    def measure(self, batch, inside):
        """Runs a batch in `measure.py`, and returns its results."""
        script = ["python3", "/speed/measure.py"] if inside else [sys.executable, HERE / "measure.py"]
        with turn():
            busy, started = self.busy(), time.monotonic()
            output = subprocess.run([*inside, *script, json.dumps(batch)], check=True, stdout=subprocess.PIPE, text=True).stdout
            busy, passed = self.busy() - busy, time.monotonic() - started
        output = json.loads(output)
        self.shares.append(max(0, busy - output["cpu"]) / passed)
        self.dropped = None if output["dropped"] is None else self.dropped + output["dropped"]
        return output["results"]

    def busy(self):
        times = psutil.cpu_times()
        return sum(times) - times.idle - getattr(times, "iowait", 0)

    def report(self):
        cores = psutil.cpu_count()
        say(f"\nOther programs used {statistics.median(self.shares):.1f} of {cores} cores, at most {max(self.shares):.1f}.")
        if max(self.shares) > cores / 5:
            say("WARNING: that is much, so don't trust the numbers.")
        if self.dropped is not None:
            say(f"The kernel dropped {self.dropped} datagrams for lack of room in a socket's buffer.")


def show(case, results):
    task, count, relay = CASES[case]
    say(f"\n{case}: {task} {count:,}{'' if relay is None else ' ' + ' '.join(relay)}")
    for name, runs in results.items():
        good = [run for run in runs if "us" in run]
        text = ""
        if good:
            each = [run["us"] / count for run in good]
            speeds, unit = (each, "us each") if task == "many" else ([1 / us for us in each], "MB/s")
            cpu = statistics.median(run["server_cpu"] for run in good)
            text = f"{statistics.median(speeds):8.1f} {unit}  ({min(speeds):.1f} to {max(speeds):.1f})  server CPU {cpu * 1000:.0f} ms"
        failed = [run["error"] for run in runs if "us" not in run]
        say(f"  {name:20}{text}{f'  {len(failed)} FAILED: {failed[0]}' if failed else ''}")


def compare(args, folder, inside):
    programs = build(args, folder, inside)
    load = Load()
    run = lambda name, case, port, more=(): dict(
        program=programs[name], task=CASES[case][0], count=CASES[case][1], port=port, relay=None if CASES[case][2] is None else [*CASES[case][2], *more]
    )
    results = {case: {name: [] for name in programs} for case in args.cases}
    direct = [(case, name) for case in args.cases if CASES[case][2] is None for name in programs]
    relayed = [(case, name) for case in args.cases if CASES[case][2] is not None for name in programs]
    for nth in range(args.rounds + 1):
        if direct:
            batch = {"folder": str(folder), "parallel": 1, "runs": [run(name, case, args.port) for case, name in direct]}
            for (case, name), result in zip(direct, load.measure(batch, inside)):
                if nth > 0:  # The first round only warms up.
                    results[case][name].append(result)
        if relayed and nth > 0:
            runs = [run(name, case, args.port + 2 * i, ("-seed", str(nth))) for i, (case, name) in enumerate(relayed)]
            batch = {"folder": str(folder), "parallel": args.parallel, "runs": runs}
            for (case, name), result in zip(relayed, load.measure(batch, inside)):
                results[case][name].append(result)
    for case in args.cases:
        show(case, results[case])
    load.report()


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("cases", nargs="*", help=f"some of: {' '.join(CASES)}; all if none is named")
    parser.add_argument("--linux", action="store_true", help="run in a container, which also has ngtcp2")
    parser.add_argument("--libraries", type=lambda text: text.split(","), help=f"such as bquic,quinn; all are bquic,{','.join(OTHERS)}")
    parser.add_argument("--bquic", action="append", help="a commit or branch to build bquic from, or . for this checkout, which is the default; can be repeated")
    parser.add_argument("--rounds", type=int, default=5, help="how many runs count of each, with other seeds")
    parser.add_argument("--parallel", type=int, default=6, help="how many runs through the relay go side by side")
    # Below the ports that Linux gives out, which OrbStack also takes on this side for what its containers send.
    parser.add_argument("--port", type=int, default=25000, help="the first of the ports to use")
    parser.add_argument("--folder", type=pathlib.Path, default=pathlib.Path("/tmp/bquic-speed") / ROOT.name, help="where to build")
    args = parser.parse_args()
    args.cases, args.bquic = args.cases or list(CASES), args.bquic or ["."]
    args.libraries = args.libraries or ["bquic", *(name for name in OTHERS if name != "ngtcp2" or args.linux)]
    if unknown := {*args.cases} - CASES.keys() | {*args.libraries} - {"bquic", *OTHERS}:
        parser.error(f"unknown: {' '.join(unknown)}")
    if "ngtcp2" in args.libraries and not args.linux:
        parser.error("ngtcp2 needs --linux")
    folder = args.folder.resolve() / ("linux" if args.linux else "host")
    folder.mkdir(parents=True, exist_ok=True)
    with container(folder) if args.linux else contextlib.nullcontext([]) as inside:
        compare(args, folder, inside)


main()

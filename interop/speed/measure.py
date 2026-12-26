"""Runs a batch of transfers and prints what each took. `run.py` starts it, on this machine or in the container.

The argument is JSON: `folder` with the certificates, `parallel`, and `runs`. Each run has a `program`, the start of the
server's command, and a `client`, that of the client's, a `task`, a `count`, a `port` with a free one after it, and the options of a `relay` or null.

If the `task` is `perf` or `share`, `program` and `client` are whole commands, and the client is msquic's `secnetperf`, of which `clients` run
at once, for at most `limit_s` seconds. If `cores` isn't null, the server has that many physical ones, and the clients the others. `{cpus}` in `program` becomes the server's CPUs.
In `share`, a TCP connection from `ip` runs beside it.
"""

import concurrent.futures
import contextlib
import json
import os
import pathlib
import re
import resource
import signal
import socket
import subprocess
import sys
import threading
import time

LIMIT_S = 60
START_LIMIT_S = 10
# A crowd has more sockets than macOS lets a program open unless asked.
OPEN_FILES = 4096


def start(command):
    """Starts a server or the relay, and waits until it listens."""
    process = subprocess.Popen(command, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True)
    limit = threading.Timer(START_LIMIT_S, os.kill, (process.pid, signal.SIGKILL))
    limit.start()
    said = []  # Such as a warning about the size of a buffer.
    for line in process.stdout:
        if line in ("listening\n", "Started!\n"):
            limit.cancel()
            return process
        said.append(line.strip())
    limit.cancel()
    stop(process)
    raise RuntimeError(f"{command[0]} didn't start: {' '.join(said)}")


def stop(process):
    """Returns the CPU time it took, in seconds."""
    os.kill(process.pid, signal.SIGKILL)  # `Popen.kill` might reap it, and its CPU time would be gone.
    _, status, usage = os.wait4(process.pid, 0)
    process.returncode = os.waitstatus_to_exitcode(status)
    process.stdout.close()
    return usage.ru_utime + usage.ru_stime


def cpu_so_far(process):
    """The CPU time that a running process has taken, in seconds, to 10 ms."""
    try:
        stat = pathlib.Path(f"/proc/{process.pid}/stat").read_text()
    except FileNotFoundError:  # macOS.
        minutes, seconds = subprocess.check_output(["ps", "-o", "cputime=", "-p", str(process.pid)], text=True).split(":")
        return int(minutes) * 60 + float(seconds)
    user, system = stat.rpartition(")")[2].split()[11:13]
    return (int(user) + int(system)) / os.sysconf("SC_CLK_TCK")


def cpu_of_threads(process):
    """The CPU time that each thread of a running process has taken, in seconds. Only on Linux."""
    taken = {}
    for stat in pathlib.Path(f"/proc/{process.pid}/task").glob("*/stat"):
        try:
            user, system = stat.read_text().rpartition(")")[2].split()[11:13]
        except (FileNotFoundError, ProcessLookupError):  # It has just ended.
            continue
        taken[stat.parent.name] = (int(user) + int(system)) / os.sysconf("SC_CLK_TCK")
    return taken


def split_cpus(cores):
    """The CPUs of the first physical cores, and all others. A core's threads stay together."""
    def siblings(cpu):
        text = pathlib.Path(f"/sys/devices/system/cpu/cpu{cpu}/topology/thread_siblings_list").read_text()
        ends = [[int(end) for end in part.split("-")] for part in text.split(",")]
        return tuple(cpu for part in ends for cpu in range(part[0], part[-1] + 1))

    allowed = os.sched_getaffinity(0)
    groups = sorted({tuple(cpu for cpu in siblings(one) if cpu in allowed) for one in allowed})
    if len(groups) <= cores:
        raise ValueError(f"there are only {len(groups)} physical cores")
    return [cpu for group in groups[:cores] for cpu in group], [cpu for group in groups[cores:] for cpu in group]


def pin(cpus, command):
    if cpus is None:
        return command
    text = ",".join(map(str, cpus))
    return ["taskset", "-c", text, *(part.replace("{cpus}", text) for part in command)]


class TcpFlow:
    """A download over TCP with CUBIC, until it is closed."""

    def __init__(self, address):
        listener = socket.create_server(address)
        listener.setsockopt(socket.IPPROTO_TCP, socket.TCP_CONGESTION, b"cubic")
        self.got = 0
        self.client = socket.create_connection(address)
        self.server = listener.accept()[0]
        listener.close()
        for work in (self.send, self.receive):
            threading.Thread(target=work, daemon=True).start()

    def send(self):
        with contextlib.suppress(OSError):
            while True:
                self.server.sendall(bytes(65536))

    def receive(self):
        with contextlib.suppress(OSError):
            while data := self.client.recv(65536):
                self.got += len(data)

    def close(self):
        for end in (self.client, self.server):
            with contextlib.suppress(OSError):
                end.shutdown(socket.SHUT_RDWR)


def secnetperf(command, server, limit_s, beside=None):
    """Runs msquic's client. It says when it starts and when it is done, and the CPU times are for what is in between."""
    process = subprocess.Popen(command, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True)
    limit = threading.Timer(limit_s, process.kill)
    limit.start()

    def now():
        both = (server, process)
        return time.monotonic(), [cpu_so_far(p) for p in both], [cpu_of_threads(p) for p in both], dropped(), beside.got if beside else 0

    said, before, after = "", None, None
    with process:
        for line in process.stdout:
            if line == "Started!\n":
                before = now()
            elif line.startswith("Counts: "):
                after = now()
            said += line
    limit.cancel()
    counts = re.search(r"Counts: (\d+) connected, (\d+) ended, (\d+) streams", said)
    rate = re.search(r"Result: (?:Download |Upload )?(\d+) (?:kbps|RPS|HPS)", said)
    if not (before and after and counts and rate):
        return {"error": f"no result, exit code {process.returncode} (-9 is after {limit_s} s): {' '.join(said.split())}"}
    busiest = [max(cpu - was.get(thread, 0) for thread, cpu in threads.items()) for was, threads in zip(before[2], after[2])]
    connected, ended, streams = map(int, counts.groups())
    result = {"rate": int(rate[1]), "connected": connected, "ended": ended, "streams": streams, "client_cpu": after[1][1] - before[1][1]}
    result["window"] = [(at[0], at[1][0]) for at in (before, after)]
    result |= {f"{who}_busiest_thread": busiest[i] for i, who in enumerate(("server", "client"))}
    if latency := re.search(r"50th: (\d+), 90th: (\d+), 99th: (\d+)", said):
        result["latency_us"] = list(map(int, latency.groups()))
    if beside:
        result["tcp_bytes"] = after[4] - before[4]
    return result | {"dropped": after[3] - before[3]}


def together(results):
    """Several clients of one server as one, from when the first started until the last was done."""
    if failed := [result for result in results if "error" in result]:
        return failed[0]
    sums = ("rate", "connected", "ended", "streams", "client_cpu")
    windows = [result.pop("window") for result in results]
    (began, cpu_before), (ended, cpu_after) = min(w[0] for w in windows), max(w[1] for w in windows)
    result = {"us": round((ended - began) * 1e6), "server_cpu": cpu_after - cpu_before}
    return result | {key: (sum if key in sums else max)(result[key] for result in results) for key in results[0]}


def perf(run):
    server = None
    try:
        cpus = split_cpus(run["cores"]) if run["cores"] else (None, None)
        server = start(pin(cpus[0], run["program"]))
        command = pin(cpus[1], run["client"])
        if run["task"] == "share":
            with contextlib.closing(TcpFlow((run["ip"], run["port"] + 1))) as beside:
                return together([secnetperf(command, server, run["limit_s"], beside)])
        with concurrent.futures.ThreadPoolExecutor(run["clients"]) as pool:
            result = together(list(pool.map(lambda _: secnetperf(command, server, run["limit_s"]), range(run["clients"]))))
        return result | {f"{who}_cpus": len(c) if c else os.cpu_count() for who, c in zip(("server", "client"), cpus)}
    except (OSError, RuntimeError, ValueError) as error:
        return {"error": str(error)}
    finally:
        if server:
            stop(server)


def crowd(command, server):
    """Runs a client that waits for us twice: when all are connected, and when they have all their answers. So the CPU
    times are only for what is in between."""
    process = subprocess.Popen(command, stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True)
    limit = threading.Timer(LIMIT_S, process.kill)
    limit.start()
    with process:
        said = process.stdout.readline()
        if said == "connected\n":
            before = [cpu_so_far(p) for p in (server, process)]
            process.stdin.write("\n")
            process.stdin.flush()
            said = process.stdout.readline()
            if said.strip().isdecimal():
                server_cpu, client_cpu = (cpu_so_far(p) - b for p, b in zip((server, process), before))
                limit.cancel()
                return {"us": int(said), "server_cpu": server_cpu, "client_cpu": client_cpu}
    limit.cancel()
    return {"error": said.strip() or f"ended early, or took over {LIMIT_S} s"}


def transfer(folder, run):
    if run["task"] in ("perf", "share"):
        return perf(run)
    server, relay = f"127.0.0.1:{run['port']}", f"127.0.0.1:{run['port'] + 1}"
    started, cpu = [], []
    try:
        started.append(start([*run["program"], "server", server, f"{folder}/cert.pem", f"{folder}/key.pem"]))
        if run["relay"] is not None:
            started.append(start(["speed-go", "relay", "-from", relay, "-to", server, *run["relay"]]))
        address = server if run["relay"] is None else relay
        client = [*run["client"], "client", address, f"{folder}/root.pem", run["task"], str(run["count"])]
        if run["task"] == "crowd":
            result = crowd(client, started[0])
        else:
            done = subprocess.run(client, capture_output=True, text=True, timeout=LIMIT_S)
            result = {"us": int(done.stdout)} if done.returncode == 0 else {"error": done.stderr.strip()}
    except subprocess.TimeoutExpired:
        result = {"error": f"took over {LIMIT_S} s"}
    except (OSError, RuntimeError, ValueError) as error:
        result = {"error": str(error)}
    finally:
        cpu = [stop(process) for process in started]
    return {"server_cpu": cpu[0] if cpu else 0} | result


def dropped():
    """How many datagrams the kernel dropped because a socket's buffer was full. Only Linux says."""
    try:
        names, values = (line.split() for line in pathlib.Path("/proc/net/snmp").read_text().splitlines() if line.startswith("Udp:"))
    except FileNotFoundError:
        return None
    return int(values[names.index("RcvbufErrors")])


def main():
    batch = json.loads(sys.argv[1])
    os.environ["PATH"] = f"{batch['folder']}:{os.environ['PATH']}"
    soft, hard = resource.getrlimit(resource.RLIMIT_NOFILE)
    if soft != resource.RLIM_INFINITY and soft < OPEN_FILES:
        resource.setrlimit(resource.RLIMIT_NOFILE, (OPEN_FILES if hard == resource.RLIM_INFINITY else min(OPEN_FILES, hard), hard))
    before = dropped()
    with concurrent.futures.ThreadPoolExecutor(batch["parallel"]) as pool:
        results = list(pool.map(lambda run: transfer(batch["folder"], run), batch["runs"]))
    usage = [resource.getrusage(who) for who in (resource.RUSAGE_SELF, resource.RUSAGE_CHILDREN)]
    lost = None if before is None else dropped() - before
    print(json.dumps({"results": results, "cpu": sum(u.ru_utime + u.ru_stime for u in usage), "dropped": lost}))


main()

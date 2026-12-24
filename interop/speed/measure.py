"""Runs a batch of transfers and prints what each took. `run.py` starts it, on this machine or in the container.

The argument is JSON: `folder` with the certificates, `parallel`, and `runs`. Each run has a `program`, the start of the
server's command, and a `client`, that of the client's, a `task`, a `count`, a `port` with a free one after it, and the options of a `relay` or null.
"""

import concurrent.futures
import json
import os
import pathlib
import resource
import signal
import subprocess
import sys
import threading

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
        if line == "listening\n":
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

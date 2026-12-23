"""Runs a batch of transfers and prints what each took. `run.py` starts it, on this machine or in the container.

The argument is JSON: `folder` with the certificates, `parallel`, and `runs`. Each run has a `program`, the start of a
command, a `task`, a `count`, a `port` with a free one after it, and the options of a `relay` or null.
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


def transfer(folder, run):
    server, relay = f"127.0.0.1:{run['port']}", f"127.0.0.1:{run['port'] + 1}"
    started, cpu = [], []
    try:
        started.append(start([*run["program"], "server", server, f"{folder}/cert.pem", f"{folder}/key.pem"]))
        if run["relay"] is not None:
            started.append(start(["speed-go", "relay", "-from", relay, "-to", server, *run["relay"]]))
        address = server if run["relay"] is None else relay
        client = [*run["program"], "client", address, f"{folder}/root.pem", run["task"], str(run["count"])]
        done = subprocess.run(client, capture_output=True, text=True, timeout=LIMIT_S)
        result = {"us": int(done.stdout)} if done.returncode == 0 else {"error": done.stderr.strip()}
    except subprocess.TimeoutExpired:
        result = {"error": f"took over {LIMIT_S} s"}
    except (OSError, RuntimeError, ValueError) as error:
        result = {"error": str(error)}
    finally:
        cpu = [stop(process) for process in started]
    return result | {"server_cpu": cpu[0] if cpu else 0}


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
    before = dropped()
    with concurrent.futures.ThreadPoolExecutor(batch["parallel"]) as pool:
        results = list(pool.map(lambda run: transfer(batch["folder"], run), batch["runs"]))
    usage = [resource.getrusage(who) for who in (resource.RUSAGE_SELF, resource.RUSAGE_CHILDREN)]
    lost = None if before is None else dropped() - before
    print(json.dumps({"results": results, "cpu": sum(u.ru_utime + u.ru_stime for u in usage), "dropped": lost}))


main()

"""Check the memory and CPU values of running apps against what their processes really use."""

import ctypes
import json
import os
import shutil
import subprocess
import sys
import time
from contextlib import suppress
from pathlib import Path
from tempfile import TemporaryDirectory

MIB = 1 << 20
VALUES = ("memory_bytes", "cpu_ns", "cpu_percent")
# The app starts a helper that starts a worker in a session of its own and ends. The worker holds
# 80 MiB before the app serves, and works about a third of the time. The app itself is idle.
# The worker ends by itself after three minutes, whatever happens to this script.
APP = """
import http.server, os, socketserver, subprocess, sys
WORKER = '''
import time
held = bytearray(b"x") * (80 << 20)
print("ready", flush=True)
limit = time.monotonic() + 180
while time.monotonic() < limit:
    end = time.process_time() + 0.1
    while time.process_time() < end: pass
    time.sleep(0.2)
'''
HELPER = '''
import subprocess, sys
worker = subprocess.Popen([sys.executable, "-c", sys.argv[1]], start_new_session=True, stdout=subprocess.PIPE)
assert worker.stdout.readline().strip() == b"ready"
print(worker.pid)
'''
subprocess.run([sys.executable, "-c", HELPER, WORKER], stdout=open("worker.pid", "w"), check=True)
class App(http.server.BaseHTTPRequestHandler):
    def do_GET(self):
        self.send_response(200); self.send_header("Content-Length", "0"); self.end_headers()
    def log_message(self, *args): pass
http.server.HTTPServer.server_bind = socketserver.TCPServer.server_bind
http.server.HTTPServer(("127.0.0.1", int(os.environ["PORT"])), App).serve_forever()
"""


def linux_memory(pid):
    lines = Path(f"/proc/{pid}/smaps_rollup").read_text().splitlines()
    found = {line.split(":")[0]: int(line.split()[1]) * 1024 for line in lines[1:]}
    return found["Pss"] + found["SwapPss"], found["Rss"]


def macos_memory(pid):
    lib = ctypes.CDLL("/usr/lib/libproc.dylib", use_errno=True)
    info = (ctypes.c_uint64 * 18)()
    if lib.proc_pid_rusage(pid, 1, ctypes.byref(info)) != 0:
        raise OSError(ctypes.get_errno(), "proc_pid_rusage")
    return info[9], info[8]


def linux_cpu(pid):
    ticks = [int(t) for t in Path(f"/proc/{pid}/stat").read_text().rsplit(")", 1)[1].split()[11:15]]
    return sum(ticks) / os.sysconf("SC_CLK_TCK")


def macos_cpu(pid):
    lib = ctypes.CDLL("/usr/lib/libproc.dylib", use_errno=True)
    info, base = (ctypes.c_uint64 * 18)(), (ctypes.c_uint32 * 2)()
    if lib.proc_pid_rusage(pid, 1, ctypes.byref(info)) != 0:
        raise OSError(ctypes.get_errno(), "proc_pid_rusage")
    ctypes.CDLL(None).mach_timebase_info(ctypes.byref(base))
    return (info[2] + info[3] + info[12] + info[13]) * base[0] / base[1] / 1e9


def ps(*args):  # A foreign process may show bytes that are not UTF-8.
    return subprocess.run(["ps", "-ww", *args], text=True, errors="replace", capture_output=True, timeout=10)


def identity(pid):
    """Start time and command, to tell this process from a later one with the same PID. None if it has ended."""
    if sys.platform == "linux":
        try:
            fields = Path(f"/proc/{pid}/stat").read_text().rsplit(")", 1)[1].split()
            command = Path(f"/proc/{pid}/cmdline").read_text(errors="replace").replace("\0", " ")
        except (FileNotFoundError, ProcessLookupError):
            return None
        return None if fields[0] in "ZX" else f"{fields[19]} {command}"
    seen = ps("-o", "lstart=,command=", "-p", str(pid))
    # An ended process and a failing ps have the same exit code, but only the second one says something.
    assert seen.returncode == 0 or (seen.returncode == 1 and not seen.stderr), seen
    return seen.stdout.strip() or None


def daemon_and_writers(state):
    """This run's daemon and log writers, told by this run's folder in their command: PID to identity()."""
    marks = f" daemon start --foreground --state-dir {state} ", f" __log-writer --dir {state}/logs/"
    seen = ps("-ax", "-o", "pid=,command=")
    seen.check_returncode()
    pids = [int(line.split()[0]) for line in seen.stdout.splitlines() if any(mark in line for mark in marks)]
    # A PID can get a new owner in between, so the identity must show the command as well.
    return {pid: was for pid in pids if (was := identity(pid)) and any(mark in was for mark in marks)}


def wait_for_end(processes, seconds=10):
    """The folder can go when nobody writes there. A log writer still does until the app's last process has ended."""
    end, left = time.monotonic() + seconds, {**processes}
    while left:
        assert time.monotonic() < end, f"still running after {seconds} seconds and writing into this run's folder: {left}"
        time.sleep(0.02)
        for pid in processes.keys() & left:
            with suppress(Exception):  # If it cannot be read, look again.
                if identity(pid) != left[pid]:
                    del left[pid]


def report(what, pids, read_memory):
    """Not a check: shows how memory_bytes compares to the resident size and what one read costs."""
    real = [read_memory(pid) for pid in pids]
    took = []
    for _ in range(200):
        begin = time.perf_counter()
        for pid in pids:
            read_memory(pid)
        took.append((time.perf_counter() - begin) / len(pids) * 1e6)
    took.sort()
    print(f"INFO {sys.platform}, {what}: memory {sum(r[0] for r in real) / MIB:.1f} MiB, resident "
          f"{sum(r[1] for r in real) / MIB:.1f} MiB, one read takes {took[100]:.0f} us (99%: {took[198]:.0f} us)")


def verify(binary, root):
    repo, state = root / "repo", root / "state"
    read_memory, read_cpu = (macos_memory, macos_cpu) if sys.platform == "darwin" else (linux_memory, linux_cpu)

    def git(*args):
        subprocess.run(["git", *args], cwd=root, check=True, timeout=10)

    def cli(*args, command=()):
        result = subprocess.run([binary, *args, "--state-dir", state, "--json", *command],
                                cwd=repo, text=True, capture_output=True, timeout=30)
        assert result.returncode == 0, result
        return json.loads(result.stdout)

    def service():
        return cli("list")["services"][0]

    def wait_for(what, ready, seconds=60):
        """The first snapshot that is ready, when the last one that was not was asked for, and when this one came."""
        end, asked = time.monotonic() + seconds, time.monotonic()
        while True:
            now = time.monotonic()
            snap = service()
            if ready(snap["metrics"]):
                return snap, asked, time.monotonic()
            asked = now
            assert now < end, f"no {what}: {snap['metrics']}"
            time.sleep(0.1)

    def first_values():
        snap, asked, came = wait_for("values", lambda m: any(m[k] is not None for k in VALUES))
        # Scans are five seconds apart, so what appeared within two seconds is the first one.
        if came - asked < 2:
            assert snap["metrics"]["cpu_percent"] is None, snap["metrics"]
        return wait_for("memory and CPU time", lambda m: None not in (m["memory_bytes"], m["cpu_ns"]))[0]

    def remember(snap):
        """The app's root and worker, ended here if still there. Not a check yet: a stop can miss such a worker."""
        pids = [int((repo / "worker.pid").read_text()), snap["process"]["pid"]]
        started.update((pid, identity(pid)) for pid in pids)
        assert all(started.values()), f"a process has ended: {started}"
        return pids[::-1]

    git("init", "-q", "-b", "main", repo)
    (repo / "app.py").write_text(APP)
    git("-C", repo, "add", "app.py")
    git("-C", repo, "-c", "user.name=Fixture", "-c", "user.email=test@example.invalid", "commit", "-qm", "Add app")
    started, found, idle, errors = {}, {}, [], []
    try:
        cli("daemon", "start")
        started_at = time.monotonic()
        cli("run", "--cwd", ".", "--adapter", "custom", command=("--", "python3", "-u", "app.py"))
        pids = remember(service())
        first = first_values()
        print("PASS the first scan gives memory and CPU time, and no percentage yet")

        # The worker's own CPU time, as the system reports it, brackets what the daemon may say.
        worker_before = read_cpu(pids[1])
        snap, asked, came = wait_for("percentage", lambda m: m["cpu_percent"] is not None and m["cpu_ns"] is not None
                                     and m["cpu_ns"] != first["metrics"]["cpu_ns"])
        worker_after, total_after = read_cpu(pids[1]), sum(read_cpu(pid) for pid in pids)
        got = snap["metrics"]
        real = [read_memory(pid) for pid in pids]
        memory = sum(r[0] for r in real)
        assert memory > 80 * MIB and abs(got["memory_bytes"] - memory) < 8 * MIB, (got, real)
        used = (got["cpu_ns"] - first["metrics"]["cpu_ns"]) / 1e9
        # The last scan is at most this old, and one busy process cannot use more than that meanwhile.
        unseen = time.monotonic() - asked
        facts = (first["metrics"], got, worker_before, worker_after, total_after, unseen)
        assert worker_after > worker_before, facts
        assert used > worker_after - worker_before - unseen - 0.2, facts
        assert worker_before - 0.2 < got["cpu_ns"] / 1e9 < total_after + 0.2, facts
        # The two scans are about five seconds apart, and no further than this script saw.
        assert used / (came - started_at) * 100 - 5 < got["cpu_percent"] < used / 4 * 100 + 5, facts
        print("PASS a worker in another session, whose parent has ended, is part of the app's memory and CPU use")

        report("app", pids, read_memory)
        if shutil.which("node"):
            node = ["node", "-e", "require('http'); setTimeout(() => {}, 60000)"]
            idle.extend(subprocess.Popen(node) for _ in range(3))
            time.sleep(1)
            report("three idle node processes", [p.pid for p in idle], read_memory)

        cli("stop", snap["preview_id"])
        stopped = service()["metrics"]
        assert all(stopped[k] is None for k in VALUES), stopped
        cli("start", snap["preview_id"])
        assert service()["process"]["pid"] != pids[0]
        pids = remember(service())
        found.update(daemon_and_writers(state))
        assert all(f" {part} " in str(found) for part in ("daemon start", "__log-writer")), found
        # Whatever is shown first for the new process must not contain the old one.
        again = first_values()["metrics"]
        assert again["cpu_ns"] / 1e9 < sum(read_cpu(pid) for pid in pids) + 0.2, again
        assert again["memory_bytes"] < sum(read_memory(pid)[0] for pid in pids) + 40 * MIB, again
        print("PASS a stopped app has no values and a new process starts without the old one's")
    finally:  # Every step runs, whatever failed before. The first error of this run is the one it ends with.
        def attempt(step, *args):
            try:
                step(*args)
            except Exception as error:
                print(f"NOTE the cleanup failed: {error!r}")
                errors.append(error)

        def end(pid, was):
            if was and " __log-writer " not in was and identity(pid) == was:
                print(f"NOTE process {pid} still ran when `daemon stop` was over, so this script ends it: {was[:99]!r}")
                with suppress(ProcessLookupError):
                    os.kill(pid, 9)

        for p in idle:
            attempt(p.kill)
        attempt(lambda: found.update(daemon_and_writers(state)))
        attempt(cli, "daemon", "stop")
        attempt(lambda: found.update(daemon_and_writers(state)))
        for pid, was in {**found, **started}.items():
            attempt(end, pid, was)
        attempt(wait_for_end, found)
        if errors and sys.exc_info()[0] is None:
            raise errors[0]


if __name__ == "__main__":
    with TemporaryDirectory(prefix="bdev-tree-", dir="/tmp") as directory:
        verify(Path(sys.argv[1]).resolve(), Path(directory).resolve())

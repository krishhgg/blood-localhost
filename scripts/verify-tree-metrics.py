"""Check the memory and CPU values of running apps against what their processes really use."""

import ctypes
import json
import os
import shutil
import subprocess
import sys
import time
from pathlib import Path
from tempfile import TemporaryDirectory

MIB = 1 << 20
# The app starts a helper that starts a worker in a session of its own and ends. The worker holds
# 80 MiB and works about a third of the time. The app itself is idle.
APP = """
import http.server, os, socketserver, subprocess, sys
WORKER = '''
import time
held = bytearray(b"x") * (80 << 20)
while True:
    end = time.process_time() + 0.1
    while time.process_time() < end: pass
    time.sleep(0.2)
'''
HELPER = "import subprocess, sys; print(subprocess.Popen([sys.executable, '-c', sys.argv[1]], start_new_session=True).pid)"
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
    read_memory = macos_memory if sys.platform == "darwin" else linux_memory

    def git(*args):
        subprocess.run(["git", *args], cwd=root, check=True, timeout=10)

    def cli(*args, command=()):
        result = subprocess.run([binary, *args, "--state-dir", state, "--json", *command],
                                cwd=repo, text=True, capture_output=True, timeout=30)
        assert result.returncode == 0, result
        return json.loads(result.stdout)

    def service():
        return cli("list")["services"][0]

    def wait_for(what, ready, seconds=20):
        end = time.monotonic() + seconds
        while True:
            snap = service()
            if ready(snap["metrics"]):
                return snap
            assert time.monotonic() < end, f"no {what}: {snap['metrics']}"
            time.sleep(0.1)

    git("init", "-q", "-b", "main", repo)
    (repo / "app.py").write_text(APP)
    git("-C", repo, "add", "app.py")
    git("-C", repo, "-c", "user.name=Fixture", "-c", "user.email=test@example.invalid", "commit", "-qm", "Add app")
    workers = []
    cli("daemon", "start")
    try:
        launch = ("--", "python3", "-u", "app.py")
        cli("run", "--cwd", ".", "--adapter", "custom", command=launch)
        workers.append(int((repo / "worker.pid").read_text()))
        first = wait_for("memory", lambda m: m["memory_bytes"] is not None)
        assert first["metrics"]["cpu_percent"] is None, first["metrics"]
        print("PASS the first scan gives memory and CPU time, and no percentage yet")

        snap = wait_for("percentage", lambda m: m["cpu_percent"] is not None)
        got, pids = snap["metrics"], [snap["process"]["pid"], workers[0]]
        real = [read_memory(pid) for pid in pids]
        memory = sum(r[0] for r in real)
        assert memory > 80 * MIB and abs(got["memory_bytes"] - memory) < 8 * MIB, (got, real)
        assert 10 < got["cpu_percent"] < 70, got
        print("PASS a worker in another session, whose parent has ended, is part of the app's memory and CPU use")

        report("app", pids, read_memory)
        if shutil.which("node"):
            idle = [subprocess.Popen(["node", "-e", "require('http'); setTimeout(() => {}, 60000)"]) for _ in range(3)]
            time.sleep(1)
            report("three idle node processes", [p.pid for p in idle], read_memory)
            for p in idle:
                p.kill()
                p.wait()

        cli("stop", snap["preview_id"])
        stopped = service()["metrics"]
        assert all(stopped[k] is None for k in ("memory_bytes", "cpu_ns", "cpu_percent")), stopped
        cli("start", snap["preview_id"])
        workers.append(int((repo / "worker.pid").read_text()))
        # Whatever is shown first for the new process must not contain the old one.
        again = wait_for("memory after a restart", lambda m: m["memory_bytes"] is not None)
        assert again["process"]["pid"] != snap["process"]["pid"]
        assert again["metrics"]["cpu_percent"] is None and again["metrics"]["cpu_ns"] < got["cpu_ns"] + 10**9, again
        print("PASS a stopped app has no values and a new process starts without the old one's")
    finally:
        cli("daemon", "stop")
        for pid in workers:
            try:
                os.kill(pid, 9)
            except ProcessLookupError:
                pass


if __name__ == "__main__":
    with TemporaryDirectory(prefix="bdev-tree-", dir="/tmp") as directory:
        verify(Path(sys.argv[1]).resolve(), Path(directory).resolve())

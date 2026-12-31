#!/usr/bin/env python3
"""Checks with the real binary that `bdev list` and `bdev status` say what an app is in use for, and that a new daemon
starts to count at 0 for an app that survived the old one. Takes a few seconds.

Usage: verify-in-use.py <bdev>
"""

import fcntl
import http.client
import json
import os
import signal
import subprocess
import sys
import tempfile
import time
from pathlib import Path

APP = """import http.server, os, socketserver, sys, time
class App(http.server.BaseHTTPRequestHandler):
    def do_GET(self):
        self.send_response(200)
        if self.path == "/events":
            self.send_header("Content-Type", "text/event-stream")
        self.end_headers()
        while self.path != "/" and os.path.isdir(sys.argv[1]):
            self.wfile.write(b"data: x\\n\\n")
            self.wfile.flush()
            time.sleep(0.05)
    def log_message(self, *args):
        pass
class Server(socketserver.ThreadingMixIn, socketserver.TCPServer):
    allow_reuse_address = daemon_threads = True
    def handle_error(self, *args):
        pass
Server(("127.0.0.1", int(os.environ["PORT"])), App).serve_forever()
"""


def main(bdev, home):
    state, repo = home / "state", home / "app"

    def cli(*args):
        done = subprocess.run([bdev, *map(str, args), "--state-dir", state], text=True, capture_output=True, timeout=60)
        assert done.returncode == 0, (args, done.stderr)
        return done.stdout

    def seen():
        """The words of both commands and the reasons in the JSON of both. These are four readings, one after the other."""
        got = {}
        for name in ("list", "status"):
            line = next(line for line in cli(name).splitlines() if target in line)
            got[name] = line.partition("\tin use: ")[2]
        for name in ("list", "status"):
            got[f"{name} --json"] = json.loads(cli(name, "--json"))["services"][0]["eviction"]["blockers"]
        return got

    def expect(step, words, reasons):
        """A request can begin or end between two readings, so all four are read again until they say what is wanted."""
        want = {"list": words, "status": words, "list --json": reasons, "status --json": reasons}
        end = time.monotonic() + 10
        while (got := seen()) != want:
            assert time.monotonic() < end, f"{step}: {got}, not {want}"
            time.sleep(0.05)
        print(f"PASS {step}: {words or 'nothing'}", flush=True)

    def visit(path):
        conn = http.client.HTTPConnection("127.0.0.1", port, timeout=20)
        conn.request("GET", path, headers={"Host": f"{snap['host']}:{port}"})
        reply = conn.getresponse()
        assert reply.status == 200 and reply.read(4) == b"data", (path, reply.status)
        return conn, reply

    def leave(visits):
        for conn, reply in visits:
            reply.close()
            conn.close()

    repo.mkdir()
    (repo / "app.py").write_text(APP)
    subprocess.run(["git", "init", "-q", "-b", "main", repo], check=True)
    subprocess.run(["git", "-C", repo, "-c", "user.name=t", "-c", "user.email=t@example.invalid", "commit", "-q",
                    "--allow-empty", "-m", "x"], check=True)
    ran = subprocess.run([bdev, "run", "--cwd", repo, "--adapter", "custom", "--state-dir", state, "--json", "--",
                          "python3", "app.py", home], text=True, capture_output=True, timeout=60)
    try:
        assert ran.returncode == 0, ran.stdout + ran.stderr
        snap = json.loads(ran.stdout)
        target, port = snap["preview_id"], int(snap["url"].rstrip("/").rpartition(":")[2])
        expect("a ready app that nobody uses", "", [])
        visits = [visit("/page"), visit("/page"), visit("/events")]
        expect("open pages and an event stream", "2 requests, 1 event stream", ["active_http", "active_sse"])
        os.kill(json.loads((state / "daemon.lock").read_text())["pid"], signal.SIGKILL)
        with open(state / "daemon.lock") as lock:
            fcntl.flock(lock, fcntl.LOCK_EX)  # The killed daemon holds it until all its files are closed.
        leave(visits)
        cli("daemon", "start")
        end = time.monotonic() + 20
        while not json.loads(cli("list", "--json"))["services"][0]["ready"]:
            assert time.monotonic() < end, "the app did not come back after the new daemon started"
            time.sleep(0.1)
        now = json.loads(cli("list", "--json"))["services"][0]
        assert now["process"] == snap["process"], (now["process"], snap["process"])
        port = int(now["url"].rstrip("/").rpartition(":")[2])
        expect("the same app under a new daemon", "", [])
        visits = [visit("/page")]
        expect("a page after that", "1 request", ["active_http"])
        leave(visits)
        expect("the client left", "", [])
    finally:
        stopped = subprocess.run([bdev, "daemon", "stop", "--state-dir", state], text=True, capture_output=True, timeout=60)
    assert stopped.returncode == 0, stopped.stderr
    return 0


if __name__ == "__main__":
    signal.signal(signal.SIGTERM, lambda *_: sys.exit(143))
    with tempfile.TemporaryDirectory(prefix="bdev-in-use-", dir="/tmp") as tmp:
        sys.exit(main(str(Path(sys.argv[1]).resolve()), Path(tmp).resolve()))

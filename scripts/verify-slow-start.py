#!/usr/bin/env python3
"""Checks that a start waits as long as the limit that the last run saved, also over a minute, by command line and
over HTTP. Takes a little over a minute, and nearly all of it is waiting.

Usage: verify-slow-start.py <bdev>
"""

import http.client
import json
import signal
import subprocess
import sys
import tempfile
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from urllib.parse import urlsplit

LIMIT_MS, READY_AFTER = 90_000, 62
APP = """import http.server, os, pathlib, sys, time
time.sleep(float(pathlib.Path(sys.argv[1]).read_text()))
class App(http.server.BaseHTTPRequestHandler):
    def do_GET(self):
        self.send_response(200)
        self.end_headers()
    def log_message(self, *args):
        pass
http.server.HTTPServer.server_bind = __import__("socketserver").TCPServer.server_bind
http.server.HTTPServer(("127.0.0.1", int(os.environ["PORT"])), App).serve_forever()
"""


def main(bdev, home):
    state, delay = home / "state", home / "delay"

    def cli(*args):
        return subprocess.run([bdev, *map(str, args)], text=True, capture_output=True, timeout=110)

    def preview(name):
        repo = home / name
        repo.mkdir()
        (repo / "app.py").write_text(APP)
        subprocess.run(["git", "init", "-q", "-b", "main", repo], check=True)
        subprocess.run(["git", "-C", repo, "-c", "user.name=t", "-c", "user.email=t@example.invalid", "commit", "-q",
                        "--allow-empty", "-m", "x"], check=True)
        ran = cli("run", "--cwd", repo, "--adapter", "custom", "--ready-timeout-ms", LIMIT_MS, "--state-dir", state,
                  "--json", "--", "python3", "app.py", delay)
        assert ran.returncode == 0, ran.stderr
        target = json.loads(ran.stdout)["preview_id"]
        stopped = cli("stop", target, "--state-dir", state)
        assert stopped.returncode == 0, stopped.stderr
        return target

    def by_cli(target):
        done = cli("start", target, "--state-dir", state, "--json")
        assert done.returncode == 0, done.stderr
        return json.loads(done.stdout)

    def by_http(target):
        host = urlsplit(json.loads((state / "discovery.json").read_text())["ui_url"]).netloc
        conn = http.client.HTTPConnection("127.0.0.1", int(host.split(":")[1]), timeout=110)
        conn.request("POST", "/v1/services/start", json.dumps({"target": target}), {
            "Host": host, "Origin": f"http://{host}", "Content-Type": "application/json",
            "X-Bdev-Control-Token": (state / "control.token").read_text().strip()})
        reply = conn.getresponse()
        body = reply.read().decode()
        assert reply.status == 200, (reply.status, body)
        return json.loads(body)

    def timed(name, start, target):
        began = time.monotonic()
        try:
            snap = start(target)
            took = time.monotonic() - began
            assert snap["ready"] and took > 60, (snap["state"], took)
            print(f"PASS {name} was ready after {took:.1f}s", flush=True)
            return True
        except Exception as err:  # Report both ways before failing.
            print(f"FAIL {name} after {time.monotonic() - began:.1f}s: {type(err).__name__} {err}", flush=True)
            return False

    try:
        delay.write_text("0")
        targets = [preview("first"), preview("second")]
        delay.write_text(str(READY_AFTER))
        with ThreadPoolExecutor() as pool:
            passed = list(pool.map(timed, ("bdev start", "HTTP start"), (by_cli, by_http), targets))
    finally:
        stopped = cli("daemon", "stop", "--state-dir", state)
    assert stopped.returncode == 0, stopped.stderr
    return 0 if all(passed) else 1


if __name__ == "__main__":
    signal.signal(signal.SIGTERM, lambda *_: sys.exit(143))
    with tempfile.TemporaryDirectory(prefix="bdev-slow-", dir="/tmp") as tmp:
        sys.exit(main(str(Path(sys.argv[1]).resolve()), Path(tmp).resolve()))

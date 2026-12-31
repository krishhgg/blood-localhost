#!/usr/bin/env python3
"""Checks that a start waits as long as the limit that the last run saved, also over a minute, by command line and
over HTTP, and that an app gets 30 seconds if no run gave a limit, and a Next.js app 45. Takes a little over a minute,
and nearly all of it is waiting.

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

    def checkout(name):
        repo = home / name
        repo.mkdir()
        (repo / "app.py").write_text(APP)
        subprocess.run(["git", "init", "-q", "-b", "main", repo], check=True)
        subprocess.run(["git", "-C", repo, "-c", "user.name=t", "-c", "user.email=t@example.invalid", "commit", "-q",
                        "--allow-empty", "-m", "x"], check=True)
        return repo

    def run(repo, *command, limit=(), adapter="custom"):
        began = time.monotonic()
        ran = cli("run", "--cwd", repo, "--adapter", adapter, *limit, "--state-dir", state, "--json", "--", *command)
        return ran, time.monotonic() - began

    def preview(name):
        ran, _ = run(checkout(name), "python3", "app.py", delay, limit=("--ready-timeout-ms", LIMIT_MS))
        assert ran.returncode == 0, ran.stdout + ran.stderr
        target = json.loads(ran.stdout)["preview_id"]
        stopped = cli("stop", target, "--state-dir", state)
        assert stopped.returncode == 0, stopped.stderr
        return target

    def by_cli(target):
        done = cli("start", target, "--state-dir", state, "--json")
        assert done.returncode == 0, done.stdout + done.stderr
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

    def slow_app():
        """Needs more than the 15 seconds that were the limit once."""
        (home / "slow").write_text("20")
        ran, took = run(checkout("slow-app"), "python3", "app.py", home / "slow")
        assert ran.returncode == 0 and json.loads(ran.stdout)["ready"] and took > 20, (took, ran)
        return f"an app that answers after 20 seconds is ready without a limit of its own ({took:.1f}s)"

    def next_app():
        """A stand-in for `next` that needs more than the 30 seconds of the other apps. `bdev run` finds the adapter itself."""
        (home / "cold").write_text("38")
        repo = checkout("next-app")
        program = repo / "next"
        program.write_text(f"#!{sys.executable}\nimport sys\nsys.argv[1:] = [{str(home / 'cold')!r}]\n{APP}")
        program.chmod(0o755)
        ran, took = run(repo, program, "dev", adapter="auto")
        assert ran.returncode == 0 and json.loads(ran.stdout)["ready"] and took > 38, (took, ran)
        return f"a Next.js app that answers after 38 seconds is ready without a limit of its own ({took:.1f}s)"

    def app_that_ends():
        ran, took = run(checkout("ends"), "python3", "-c", "import sys, time; time.sleep(1); sys.exit(4)")
        failure = json.loads(ran.stdout)["failure"]
        assert ran.returncode == 1 and failure["code"] == "PROCESS_EXITED_BEFORE_READY" and took < 10, (took, ran)
        return f"an app that ends by itself is reported at once ({took:.1f}s)"

    def app_without_answer():
        """A saved limit stays for `bdev start`, and the next run without a limit takes the default again."""
        (home / "never").write_text("1000")
        repo, command = checkout("deaf"), ("python3", "app.py", home / "never")

        def refused(ran, limit_ms):
            failure = json.loads(ran.stdout)["failure"]
            assert ran.returncode == 1 and failure["code"] == "READINESS_TIMEOUT", ran
            assert failure["message"].startswith(f"The service was not ready within {limit_ms}ms."), failure

        ran, _ = run(repo, *command, limit=("--ready-timeout-ms", 1500))
        refused(ran, 1500)
        refused(cli("start", json.loads(ran.stdout)["preview_id"], "--state-dir", state, "--json"), 1500)
        ran, took = run(repo, *command)
        refused(ran, 30000)
        assert 30 <= took < 45, took
        return f"an app that never listens is reported after 30 seconds, and a saved limit stays until the next run ({took:.1f}s)"

    def checked(case):
        try:
            print(f"PASS {case()}", flush=True)
            return True
        except Exception as err:  # Report all of them before failing.
            print(f"FAIL {case.__name__}: {type(err).__name__} {err}", flush=True)
            return False

    try:
        delay.write_text("0")
        targets = [preview("first"), preview("second")]
        delay.write_text(str(READY_AFTER))
        # The daemon starts four apps at a time. The two slow starts leave two of these places to the other cases.
        with ThreadPoolExecutor() as pool, ThreadPoolExecutor(2) as others:
            slow = pool.map(timed, ("bdev start", "HTTP start"), (by_cli, by_http), targets)
            default = others.map(checked, (next_app, app_without_answer, slow_app, app_that_ends))
            passed = [*slow, *default]
    finally:
        stopped = cli("daemon", "stop", "--state-dir", state)
    assert stopped.returncode == 0, stopped.stderr
    return 0 if all(passed) else 1


if __name__ == "__main__":
    signal.signal(signal.SIGTERM, lambda *_: sys.exit(143))
    with tempfile.TemporaryDirectory(prefix="bdev-slow-", dir="/tmp") as tmp:
        sys.exit(main(str(Path(sys.argv[1]).resolve()), Path(tmp).resolve()))

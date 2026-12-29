#!/usr/bin/env python3
"""Checks that slow starts and slow stops leave other previews, `bdev status`, `bdev stop` and `bdev daemon stop` alone,
that a checkout that takes seconds to look at holds up neither them nor `bdev list`, and that a client that gives up its HTTP
start leaves no connection behind.

Usage: verify-slow-launches.py <bdev>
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

AT_ONCE, LARGE = 6, 250
APP = """import http.server, os, pathlib, signal, sys, threading, time
home, mode = pathlib.Path(sys.argv[1]), sys.argv[2]
if mode == "holds":
    signal.signal(signal.SIGTERM, lambda *_: None)
if mode == "never":
    (home / f"up-{os.getpid()}").touch()
    time.sleep(600)
if mode == "later":
    time.sleep(float((home / "delay").read_text()))
class App(http.server.BaseHTTPRequestHandler):
    def do_GET(self):
        self.send_response(200)
        self.send_header("Content-Length", "2")
        self.end_headers()
        self.wfile.write(b"ok")
    def log_message(self, *args):
        pass
http.server.HTTPServer.server_bind = __import__("socketserver").TCPServer.server_bind
http.server.ThreadingHTTPServer(("127.0.0.1", int(os.environ["PORT"])), App).serve_forever()
"""


class Fixture:
    """One daemon with a ready preview. Leaving it ends the daemon and all apps."""

    def __init__(self, bdev, base, name):
        self.bdev, self.root = bdev, Path(base) / name
        self.state = self.root / "state"
        self.root.mkdir()
        self.jobs = []

    def __enter__(self):
        self.other = json.loads(self.done(self.run("other", "serves")))["url"]
        return self

    def __exit__(self, *_):
        done = self.cli("daemon", "stop").wait(80)
        for job in self.jobs:
            if job.poll() is None:
                job.kill()
            job.communicate()
        if done:
            # Every process of this fixture names its own folder on the command line.
            subprocess.run(["pkill", "-9", "-f", f"{self.root}/"], check=False)

    def cli(self, *args):
        if "--state-dir" not in args:
            args += ("--state-dir", self.state, "--json")
        job = subprocess.Popen([self.bdev, *map(str, args)], text=True, stdout=subprocess.PIPE, stderr=subprocess.PIPE)
        self.jobs.append(job)
        return job

    def done(self, job, limit=40):
        out, err = job.communicate(timeout=limit)
        assert job.returncode == 0, (job.args[1:3], job.returncode, " ".join(err.split())[-300:])
        return out

    def run(self, name, mode, limit_ms=60_000):
        repo = self.root / name
        if not repo.exists():
            repo.mkdir()
            (repo / "app.py").write_text(APP)
            subprocess.run(["git", "init", "-q", "-b", "main", repo], check=True)
            subprocess.run(["git", "-C", repo, "-c", "user.name=t", "-c", "user.email=t@example.invalid", "commit", "-q",
                            "--allow-empty", "-m", "x"], check=True)
        return self.cli("run", "--cwd", repo, "--adapter", "custom", "--ready-timeout-ms", limit_ms, "--state-dir",
                        self.state, "--json", "--", "python3", "app.py", f"{self.root}/", mode)

    def get(self, url, limit=5):
        conn = http.client.HTTPConnection("127.0.0.1", urlsplit(url).port, timeout=limit)
        try:
            conn.request("GET", "/", headers={"Host": urlsplit(url).netloc})
            return conn.getresponse().status
        except OSError as err:
            return type(err).__name__
        finally:
            conn.close()

    def undisturbed(self, seconds, what):
        """The other preview and the daemon keep answering while `what` is going on."""
        seen, slowest, until = {}, 0, time.monotonic() + seconds
        while time.monotonic() < until:
            began = time.monotonic()
            status = self.get(self.other)
            slowest = max(slowest, time.monotonic() - began)
            seen[status] = seen.get(status, 0) + 1
            time.sleep(.05)
        began = time.monotonic()
        self.done(self.cli("daemon", "status"))
        status_took = time.monotonic() - began
        print(f"     {what}: answers {seen}, slowest {slowest * 1000:.0f} ms, daemon status {status_took * 1000:.0f} ms", flush=True)
        assert set(seen) == {200} and slowest < 1.5 and status_took < 3, (seen, slowest, status_took)

    def slow_starts(self):
        for i in range(AT_ONCE):
            self.run(f"slow{i}", "never")
        self.wait(lambda: len(list(self.root.glob("up-*"))) >= 4, "four starts are running")

    def wait(self, ready, what, limit=15):
        until = time.monotonic() + limit
        while not ready():
            assert time.monotonic() < until, f"not in time: {what}"
            time.sleep(.02)


def starts(at):
    """More starts than places. None of them becomes ready."""
    at.slow_starts()
    at.undisturbed(4, "six starts")


def cancel(at):
    """A stop ends a start although other starts take all places."""
    at.slow_starts()
    began = time.monotonic()
    starting = [one for one in json.loads(at.done(at.cli("list"), 20))["services"] if one["state"] == "starting"]
    at.done(at.cli("stop", starting[0]["preview_id"]), 20)
    took = time.monotonic() - began
    print(f"     list and stop of a start: {took:.1f} s", flush=True)
    assert took < 6, took


def daemon_stop(at):
    at.slow_starts()
    began = time.monotonic()
    at.done(at.cli("daemon", "stop"), 60)
    took = time.monotonic() - began
    print(f"     daemon stop during six starts: {took:.1f} s", flush=True)
    assert took < 9, took


def stops(at):
    """More stops than places, each of an app that ignores the first signal."""
    apps = [json.loads(at.done(at.run(f"holds{i}", "holds")))["preview_id"] for i in range(AT_ONCE)]
    jobs = [at.cli("stop", app) for app in apps]
    at.undisturbed(4, "six stops")
    for job in jobs:
        at.done(job)


def hang_up(at):
    """The daemon lets go of a client that left, and the start it asked for goes on."""
    (at.root / "delay").write_text("0")
    later = json.loads(at.done(at.run("later", "later")))
    at.done(at.cli("stop", later["preview_id"]))
    (at.root / "delay").write_text("4")
    host = f"bdev.localhost:{urlsplit(at.other).port}"
    conn = http.client.HTTPConnection("127.0.0.1", urlsplit(at.other).port, timeout=5)
    conn.request("POST", "/v1/services/start", json.dumps({"target": later["preview_id"]}), {
        "Host": host, "Origin": f"http://{host}", "X-Bdev-Control-Token": (at.state / "control.token").read_text().strip()})
    time.sleep(1)
    port = conn.sock.getsockname()[1]
    assert held(port), "the request ended early"
    conn.close()
    began = time.monotonic()
    at.wait(lambda: not held(port), "the connection of the client that left is closed", 2)
    print(f"     closed after {(time.monotonic() - began) * 1000:.0f} ms", flush=True)
    at.wait(lambda: at.get(later["url"]) == 200, "the start went on", 20)


def slow_checkout(at):
    """Git needs seconds for the revision of one checkout, because it has to read gigabytes of files again."""
    slow = json.loads(at.done(at.run("slow", "serves")))["preview_id"]
    repo = at.root / "slow"
    git = ["git", "-C", repo]
    empty = subprocess.run([*git, "hash-object", "-w", "--stdin"], input="", text=True, capture_output=True, check=True).stdout.strip()
    for i in range(LARGE):
        with open(repo / f"large{i}", "wb") as large:
            large.truncate(32 << 20)
    subprocess.run([*git, "update-index", "--index-info"], text=True, check=True,
                   input="".join(f"100644 {empty}\tlarge{i}\n" for i in range(LARGE)))
    index = (repo / ".git" / "index").read_bytes()
    asked = [at.cli(*args) for args in (("list",), ("list",), ("status",), ("logs", slow))]
    at.undisturbed(4, "four requests that look at a slow checkout")
    for job in asked:
        answer = json.loads(at.done(job, 9))
        # It is there, so nothing is wrong with it, however long its revision takes.
        assert all(one["failure"] is None and one["ready"] for one in answer.get("services", [])), answer
    assert (repo / ".git" / "index").read_bytes() == index, "the index was written"


def held(port):
    """Whether the daemon still holds its end of the connection from `port`."""
    if sys.platform == "linux":
        rows = [line.split() for line in Path("/proc/net/tcp").read_text().splitlines()[1:]]
        return any(int(row[2].split(":")[1], 16) == port and row[3] in ("01", "08") for row in rows)
    rows = subprocess.run(["netstat", "-an", "-p", "tcp"], text=True, capture_output=True, check=True).stdout.splitlines()
    return any(f".{port} " in " ".join(row.split()[4:5]) + " " and row.split()[-1] in ("ESTABLISHED", "CLOSE_WAIT")
               for row in rows if row.startswith("tcp"))


def checked(bdev, base, case):
    try:
        with Fixture(bdev, base, case.__name__) as at:
            case(at)
        print("PASS", case.__name__, flush=True)
        return True
    except Exception as err:  # Report every case before failing.
        print("FAIL", case.__name__, type(err).__name__, err, flush=True)
        return False


def main(bdev, base):
    cases = [case for case in (starts, cancel, daemon_stop, stops, hang_up, slow_checkout) if len(sys.argv) < 3 or case.__name__ in sys.argv[2:]]
    with ThreadPoolExecutor() as pool:
        return 0 if all(list(pool.map(lambda case: checked(bdev, base, case), cases))) else 1


if __name__ == "__main__":
    signal.signal(signal.SIGTERM, lambda *_: sys.exit(143))
    with tempfile.TemporaryDirectory(prefix="bdev-launches-", dir="/tmp") as tmp:
        sys.exit(main(str(Path(sys.argv[1]).resolve()), str(Path(tmp).resolve())))

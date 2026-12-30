#!/usr/bin/env python3
"""Checks that eight idle apps are looked at rarely and that nobody who uses one of them notices.

Usage: verify-idle-looks.py <bdev> [case ...]
"""

from concurrent.futures import ThreadPoolExecutor
from contextlib import suppress
from http.client import HTTPConnection
import json
import os
from pathlib import Path
import signal
import socket
import subprocess
import sys
import tempfile
import threading
import time
from urllib.parse import urlsplit

APPS = 8
APP = """
import os, socket, subprocess, sys, threading, time
home = sys.argv[1]
server = socket.socket()
server.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
server.bind(("127.0.0.1", int(os.environ["PORT"])))
server.listen(16)
server.settimeout(.05)  # Linux keeps a closed listener open while an accept waits on it.
open(home + "/port", "w").write(os.environ["PORT"])
HELPER = "import os, sys, time; to = sys.argv[1] + '/' + sys.argv[2]; open(to + '.new', 'w').write(str(os.getpid())); os.replace(to + '.new', to); time.sleep(60)"
def start(name, **kind): subprocess.Popen([sys.executable, "-c", HELPER, home, name], **kind)
def orders():
    while True:
        time.sleep(.01)
        if os.path.exists(home + "/close"):
            os.dup2(os.open("/dev/null", os.O_RDWR), server.fileno())
            os.replace(home + "/close", home + "/closed")
        if os.path.exists(home + "/start-helpers"):
            os.remove(home + "/start-helpers")
            start("own-session", start_new_session=True)
            if os.fork() == 0:
                start("parent-ended")
                os._exit(0)
            os.wait()
threading.Thread(target=orders, daemon=True).start()
while True:
    try: conn, _ = server.accept()
    except TimeoutError: continue
    except OSError:
        time.sleep(.01)
        continue
    try:
        conn.settimeout(1)
        conn.recv(4096)
        conn.sendall(b"HTTP/1.1 200 OK\\r\\nContent-Length: 3\\r\\nConnection: close\\r\\n\\r\\napp")
    except OSError: pass
    conn.close()
"""


def until(done, seconds=10):
    end = time.monotonic() + seconds
    while not done():
        assert time.monotonic() < end, f"not within {seconds} seconds"
        time.sleep(.02)


class App:
    def __init__(self, fx, number):
        self.fx, self.home, self.repo = fx, fx.root / f"home{number}", fx.root / f"repo{number}"
        self.home.mkdir()
        subprocess.run(["git", "init", "-q", "-b", "main", self.repo], check=True)
        self.command = ("run", "--cwd", self.repo, "--adapter", "custom"), ("--", sys.executable, "-u", fx.root / "app.py", self.home)
        self.ready(self.run())
        self.preview, self.url = self.snap["preview_id"], urlsplit(self.snap["url"])

    def run(self):
        return self.fx.run(*self.command[0], "--json", command=self.command[1])

    def ready(self, done):
        assert done.returncode == 0, " ".join(done.stderr.split())[-400:]
        self.snap = json.loads(done.stdout)
        self.snap = self.snap.get("service", self.snap)
        assert self.snap["ready"], self.snap

    def request(self):
        client = HTTPConnection("127.0.0.1", self.url.port, timeout=10)
        client.request("GET", "/", headers={"Host": self.url.netloc, "Accept": "application/json"})
        answer = client.getresponse()
        text = answer.read().decode()
        client.close()
        return answer.status, text


class Fixture:
    """One daemon with its own state and eight apps. Leaving it ends everything it started."""

    def __init__(self, bdev, base):
        self.bdev, self.root, self.state = bdev, Path(base), Path(base) / "state"

    def __enter__(self):
        (self.root / "app.py").write_text(APP)
        try:
            assert self.run("daemon", "start").returncode == 0
            with ThreadPoolExecutor(4) as pool:
                self.apps = list(pool.map(lambda number: App(self, number), range(APPS)))
        except BaseException:
            self.__exit__()
            raise
        return self

    def __exit__(self, *_):
        for pid in self.left():
            with suppress(ProcessLookupError):
                os.kill(pid, signal.SIGKILL)
        until(lambda: not self.left())

    def left(self, folder=None):
        """The running processes whose command line names `folder`, or this fixture's own one."""
        lines = subprocess.run(["ps", "-axww", "-o", "pid=,stat=,command="], text=True, capture_output=True).stdout
        rows = [line.split(None, 2) for line in lines.splitlines() if str(folder or f"{self.root}/") in line]
        return [int(row[0]) for row in rows if not row[1].startswith("Z")]

    def run(self, *args, command=()):
        return subprocess.run([self.bdev, *map(str, args), "--state-dir", self.state, *map(str, command)],
                              text=True, capture_output=True, timeout=60)

    def state_of(self, app):
        rows = json.loads(self.run("list", "--json").stdout)["services"]
        return next(row["state"] for row in rows if row["preview_id"] == app.preview)


def crashed(fx):
    """Nobody asks for the apps, so only the start itself can find out that one has crashed."""
    for number, app in enumerate(fx.apps):
        old = app.snap["process"]["pid"]
        os.kill(old, signal.SIGKILL)
        until(lambda: old not in fx.left())  # A kill takes a moment. Until then the app still runs.
        app.ready(fx.run("start", app.preview, "--json") if number % 2 else app.run())
        assert app.snap["process"]["pid"] != old and app.request() == (200, "app"), app.snap
    refused = fx.run("start", fx.apps[0].preview, "--json")
    assert refused.returncode != 0 and "SERVICE_ALREADY_RUNNING" in refused.stderr, refused
    return f"{APPS} crashed apps were started again at the first try, and one that runs was not"


def foreign(fx):
    """Another program takes the port between two looks. No request may reach it, and the service is not ready soon."""
    asked, times = [], []
    for app in fx.apps:
        assert app.request() == (200, "app")
        (app.home / "close").touch()
        until(lambda: (app.home / "closed").exists())
        with socket.socket() as other:
            other.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
            address = ("127.0.0.1", int((app.home / "port").read_text()))

            def bound():
                with suppress(OSError):
                    other.bind(address)
                    return True
            until(bound)
            other.listen()
            other.settimeout(.2)

            def serve():
                with suppress(OSError):
                    while True:
                        conn, _ = other.accept()
                        asked.append(app.preview)
                        conn.sendall(b"HTTP/1.1 200 OK\r\nContent-Length: 7\r\nConnection: close\r\n\r\nforeign")
                        conn.close()
            thread = threading.Thread(target=serve)
            thread.start()
            begun = time.monotonic()
            status, text = app.request()
            assert status == 503 and "foreign" not in text, (status, text)
            until(lambda: fx.state_of(app) == "starting", 1.5)
            times.append(time.monotonic() - begun)
            thread.join()
    assert not asked, asked
    return f"{APPS} foreign listeners got no request, and each app was not ready within {max(times) * 1000:.0f} ms"


def helper(fx):
    """Processes that were started just before the stop have not been seen by any look yet."""
    for app in fx.apps:
        (app.home / "start-helpers").touch()
        helpers = [app.home / "own-session", app.home / "parent-ended"]
        until(lambda: all(one.exists() for one in helpers))
        assert {int(one.read_text()) for one in helpers} <= set(fx.left(app.home))
        done = fx.run("stop", app.preview, "--json")
        assert done.returncode == 0 and not fx.left(app.home), (done.stderr, fx.left(app.home))
    return f"{APPS} stopped apps left none of the two helpers behind that each had started just before"


CASES = {"crashed": crashed, "foreign": foreign, "helper": helper}


def main():
    bdev, failed = str(Path(sys.argv[1]).resolve()), 0
    for name in sys.argv[2:] or CASES:
        with tempfile.TemporaryDirectory(prefix="bdev-looks-") as base:
            try:
                with Fixture(bdev, os.path.realpath(base)) as fx:
                    print(f"PASS {name}: {CASES[name](fx)}", flush=True)
            except AssertionError as err:
                failed += 1
                print(f"FAIL {name}: {str(err)[:600]}", flush=True)
    sys.exit(1 if failed else 0)


if __name__ == "__main__":
    main()

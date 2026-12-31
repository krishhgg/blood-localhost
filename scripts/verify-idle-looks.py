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
# Outlives the main process for as long as its second argument says. Its threads make its own end slower.
# With "holds" it only writes down that it was asked to end.
CHILD = "import os, signal, sys, threading, time; main = os.getppid(); sys.argv[3] == 'holds' and signal.signal(signal.SIGTERM, lambda *_: open(sys.argv[1] + '/asked', 'w').close()); [threading.Thread(target=time.sleep, args=(60,), daemon=True).start() for _ in range(16)]\\nto = sys.argv[1] + '/child'; open(to + '.new', 'w').write(str(os.getpid())); os.replace(to + '.new', to)\\nwhile os.getppid() == main: time.sleep(.002)\\ntime.sleep(float(sys.argv[2])); os._exit(0)"
# Has the same listening socket, and takes requests from it once the main process has ended.
HEIR = '''import os, socket, sys, time
main, home, server = os.getppid(), sys.argv[1], socket.socket(fileno=int(sys.argv[2]))
server.settimeout(.05)
open(home + '/heir.new', 'w').write(str(os.getpid())); os.replace(home + '/heir.new', home + '/heir')
while os.getppid() == main: time.sleep(.002)
while True:
    try: conn, _ = server.accept()
    except OSError: continue
    open(home + '/forwarded', 'w').close()
    conn.sendall(b'HTTP/1.1 200 OK\\\\r\\\\nContent-Length: 4\\\\r\\\\nConnection: close\\\\r\\\\n\\\\r\\\\nheir')
    conn.close()
'''
def start(name, **kind): subprocess.Popen([sys.executable, "-c", HELPER, home, name], **kind)
def orders():
    while True:
        time.sleep(.01)
        if os.path.exists(home + "/close"):
            os.dup2(os.open("/dev/null", os.O_RDWR), server.fileno())
            os.replace(home + "/close", home + "/closed")
        if os.path.exists(home + "/start-child"):
            order = open(home + "/start-child").read().split()
            os.remove(home + "/start-child")
            subprocess.Popen([sys.executable, "-c", CHILD, home, *order])
        if os.path.exists(home + "/start-heir"):
            os.remove(home + "/start-heir")
            subprocess.Popen([sys.executable, "-c", HEIR, home, str(server.fileno())], pass_fds=[server.fileno()])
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

    def with_child(self, seconds, asked_to_end="ends"):
        """Starts a child that lives for `seconds` after the main process has ended. Returns both PIDs."""
        (self.home / "child").unlink(missing_ok=True)
        (self.home / "order").write_text(f"{seconds} {asked_to_end}")
        os.replace(self.home / "order", self.home / "start-child")
        until(lambda: (self.home / "child").exists())
        return self.snap["process"]["pid"], int((self.home / "child").read_text())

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


def ending(fx):
    """The child is still there when the start asks, and has ended a moment later. No second try is needed."""
    for number, app in enumerate(fx.apps):
        old, _ = app.with_child(.25)
        url = app.snap["url"]
        os.kill(old, signal.SIGKILL)
        until(lambda: old not in fx.left())
        assert app.request()[0] == 503
        app.ready(fx.run("start", app.preview, "--json") if number % 2 else app.run())
        assert app.snap["process"]["pid"] != old and app.snap["url"] == url and app.request() == (200, "app"), app.snap
    return f"{APPS} apps whose child ended 250 ms after the main process were started again at the first try"


def killed(fx):
    """All processes of an app are killed, a few ms apart, and somebody asks for it at once."""
    rounds = 40
    for number in range(rounds):
        app = fx.apps[number % APPS]
        pids, url = app.with_child(60), app.snap["url"]
        for pid in pids[::1 if number % 4 < 2 else -1]:
            os.kill(pid, signal.SIGKILL)
            time.sleep(.001 + number % 5 * .002)
        app.request()
        app.ready(fx.run("start", app.preview, "--json") if number % 2 else app.run())
        assert app.snap["process"]["pid"] != pids[0] and app.snap["url"] == url and app.request() == (200, "app"), app.snap
    return f"{rounds} times all processes of an app were killed and a request came at once: it always started at the first try"


def stays(fx):
    """The child does not end, so the start is refused. Two starts at once change nothing, and other apps do not wait."""
    app, other = fx.apps[:2]
    old, child = app.with_child(60)
    os.kill(old, signal.SIGKILL)
    until(lambda: old not in fx.left())
    slowest, begun = 0, time.monotonic()
    with ThreadPoolExecutor(2) as pool:
        starts = [pool.submit(fx.run, "start", app.preview, "--json"), pool.submit(app.run)]
        while not all(one.done() for one in starts):
            asked = time.monotonic()
            answer = other.request()
            assert answer == (200, "app"), answer
            slowest = max(slowest, time.monotonic() - asked)
    took = time.monotonic() - begun
    for done in (one.result() for one in starts):
        assert done.returncode != 0 and "SERVICE_PROCESS_EXITED" in done.stderr and f"process {child} " in done.stderr, done
    assert fx.left(app.home) == [child], (fx.left(app.home), child)
    assert took < 3 and slowest < .3, (took, slowest)
    done = fx.run("stop", app.preview, "--json")
    assert done.returncode == 0 and not fx.left(app.home), done
    app.ready(app.run())
    return f"two starts beside a child that stays were refused after {took:.1f} s and named it, another app answered within {slowest * 1000:.0f} ms"


def stopping(fx):
    """The child holds its SIGTERM, so a stop takes some seconds. No start may wait for the child then."""
    def refused(done, code):
        assert done.returncode != 0 and code in done.stderr, done

    def without_main(app):
        old, child = app.with_child(60, "holds")
        os.kill(old, signal.SIGKILL)
        until(lambda: old not in fx.left())
        return child

    def stopped(app, stop):
        done = stop.result()
        assert done.returncode == 0 and not fx.left(app.home) and fx.state_of(app) == "stopped", done
        app.ready(app.run())

    with ThreadPoolExecutor(2) as pool:
        app = fx.apps[0]
        child, times = without_main(app), []
        stop = pool.submit(fx.run, "stop", app.preview, "--json")
        until(lambda: (app.home / "asked").exists())
        for number in range(4):
            begun = time.monotonic()
            refused(fx.run("start", app.preview, "--json") if number % 2 else app.run(), "SERVICE_STOP_PENDING")
            times.append(time.monotonic() - begun)
        assert not stop.done() and fx.left(app.home) == [child], (stop.done(), fx.left(app.home), child)
        # A start that looks again needs half a second each time. One slow answer can be the machine.
        assert sorted(times)[1] < .3, f"starts during a stop took {[round(one, 2) for one in times]} s"
        stopped(app, stop)

        app = fx.apps[1]
        child = without_main(app)
        start = pool.submit(fx.run, "start", app.preview, "--json")
        time.sleep(.15)
        stop = pool.submit(fx.run, "stop", app.preview, "--json")
        refused(start.result(), "LAUNCH_CANCELLED")
        assert not stop.done() and fx.left(app.home) == [child], (stop.done(), fx.left(app.home), child)
        stopped(app, stop)
    return f"four starts during a stop were refused within {max(times) * 1000:.0f} ms, one that already waited was cancelled by it, and nothing was started"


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


def inherited(fx):
    """A verified child has the same listening socket and the main process ends. No request may reach the child."""
    for app in fx.apps:
        (app.home / "start-heir").touch()
    until(lambda: all((app.home / "heir").exists() for app in fx.apps))
    time.sleep(5)  # The daemon has looked at each app once by then, so it knows the child.
    times, longest = [], 0
    for app in fx.apps:
        assert app.request() == (200, "app")
        old = app.snap["process"]["pid"]
        os.kill(old, signal.SIGKILL)
        until(lambda: old not in fx.left(app.home))
        begun = time.monotonic()
        answer = app.request()
        longest = max(longest, time.monotonic() - begun)
        assert answer[0] == 503 and not (app.home / "forwarded").exists(), answer
        until(lambda: fx.state_of(app) == "starting", 1.5)
        times.append(time.monotonic() - begun)
        assert app.request()[0] == 503 and not (app.home / "forwarded").exists()
        assert fx.left(app.home) == [int((app.home / "heir").read_text())]
    return f"{APPS} children that kept the port got no request, their apps answered 503 within {longest * 1000:.0f} ms and were not ready within {max(times) * 1000:.0f} ms"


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


CASES = {"crashed": crashed, "ending": ending, "killed": killed, "stays": stays, "stopping": stopping, "foreign": foreign, "inherited": inherited, "helper": helper}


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

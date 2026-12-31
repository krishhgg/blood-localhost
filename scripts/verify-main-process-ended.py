#!/usr/bin/env python3
"""Checks what bdev does when the main process of a ready app has ended while a process that it started still runs.

Usage: verify-main-process-ended.py <bdev> [case ...]
"""

from contextlib import suppress
from http.client import HTTPConnection
import json
import os
from pathlib import Path
import signal
import subprocess
import sys
import tempfile
import time
from urllib.parse import urlsplit

ENDED = "SERVICE_PROCESS_EXITED"
KILLS = 8
APP = """
import os, socket, subprocess, sys, threading, time
home = sys.argv[1]
def asked(name): return os.path.exists(os.path.join(home, name))
WAITS = "import os, sys, time\\nwhile not os.path.exists(sys.argv[1] + '/end'): time.sleep(.02)"
HIDES = "import ctypes; ctypes.CDLL(None).prctl(4, 0, 0, 0, 0)\\n"  # Nobody may read its files or environment.
def start(env=None, first=""):
    child = subprocess.Popen([sys.executable, "-c", first + WAITS, home], env=env)
    with open(home + "/new", "w") as out: out.write(str(child.pid))
    os.replace(home + "/new", home + "/child")
    return child
def short(seconds):
    while True: subprocess.Popen([sys.executable, "-c", "import time; time.sleep(%s)" % seconds, home]).wait()
def leave():
    while not asked("leave"): time.sleep(.01)
    if mode == "unseen": start({})
    os._exit(7)
mode = sys.argv[2]
if mode == "stays": start()
elif mode == "hides": start(first=HIDES)
elif mode != "unseen": threading.Thread(target=short, args=(mode,), daemon=True).start()
threading.Thread(target=leave, daemon=True).start()
server = socket.socket()
server.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
server.bind(("127.0.0.1", int(os.environ["PORT"])))
server.listen(16)
while True:
    conn, _ = server.accept()
    try:
        conn.settimeout(1)
        conn.recv(4096)
        conn.sendall(b"HTTP/1.1 200 OK\\r\\nContent-Length: 2\\r\\nConnection: close\\r\\n\\r\\nok")
    except OSError: pass
    conn.close()
"""


class Fixture:
    """One daemon with its own state and one app. Leaving it ends everything it started."""

    def __init__(self, bdev, base):
        self.bdev, self.root = bdev, Path(base)
        self.state, self.home, self.repo = self.root / "state", self.root / "home", self.root / "repo"

    def __enter__(self):
        self.home.mkdir()
        subprocess.run(["git", "init", "-q", "-b", "main", self.repo], check=True)
        (self.root / "app.py").write_text(APP)
        self.json("daemon", "start")
        return self

    def __exit__(self, *_):
        for pid in self.left():
            with suppress(ProcessLookupError):
                os.kill(pid, signal.SIGKILL)
        until(lambda: not self.left())

    def left(self, pid=None):
        """The running processes whose command line names this fixture's own folder, or only `pid`."""
        lines = subprocess.run(["ps", "-axww", "-o", "pid=,stat=,command="], text=True, capture_output=True).stdout
        rows = [line.split(None, 2) for line in lines.splitlines() if f"{self.root}/" in line]
        return [int(row[0]) for row in rows if not row[1].startswith("Z") and pid in (None, int(row[0]))]

    def run(self, *args, command=()):
        return subprocess.run([self.bdev, *map(str, args), "--state-dir", self.state, *map(str, command)],
                              text=True, capture_output=True, timeout=60)

    def json(self, *args, command=()):
        done = self.run(*args, "--json", command=command)
        assert done.returncode == 0, (args[:2], done.returncode, " ".join(done.stderr.split())[-400:])
        return json.loads(done.stdout)

    def app(self, mode):
        self.launch = ("run", "--cwd", self.repo, "--adapter", "custom")
        self.command = ("--", sys.executable, "-u", self.root / "app.py", self.home, mode)
        snap = self.json(*self.launch, command=self.command)
        assert snap["ready"], snap
        self.preview, self.url = snap["preview_id"], urlsplit(snap["url"])
        return snap["process"]["pid"]

    def service(self):
        return self.json("list")["services"][0]

    def request(self):
        client = HTTPConnection("127.0.0.1", self.url.port, timeout=10)
        client.request("GET", "/", headers={"Host": self.url.netloc, "Accept": "application/json"})
        answer = client.getresponse()
        text = answer.read().decode()
        client.close()
        return answer.status, text

    def child(self):
        until(lambda: (self.home / "child").exists())
        return int((self.home / "child").read_text())

    def starts_again(self):
        for name in ("leave", "end", "child"):
            (self.home / name).unlink(missing_ok=True)
        snap = self.json("start", self.preview)
        snap = snap.get("service", snap)
        assert snap["ready"] and self.request()[0] == 200, snap
        return snap["process"]["pid"]

    def without_main(self, mode="stays"):
        """A ready app whose main process is killed while its child stays. Returns the child's PID."""
        root = self.app(mode)
        child = self.child()
        if mode == "hides":
            until(lambda: not readable(f"/proc/{child}/environ"))
            time.sleep(1.5)  # Once the main process has ended, bdev knows such a child only from an earlier look.
        os.kill(root, signal.SIGKILL)
        until(lambda: self.service()["state"] != "ready")
        until(lambda: (self.service()["failure"] or {}).get("code") != "SERVICE_IDENTITY_UNREADABLE")
        return child


def readable(path):
    try:
        Path(path).read_bytes()
        return True
    except PermissionError:
        return False


def until(predicate, seconds=10):
    deadline = time.monotonic() + seconds
    while not predicate():
        assert time.monotonic() < deadline, "timed out"
        time.sleep(.02)


def short(fx, seconds):
    """The app has a child nearly all the time, and none of them outlives the main process for long."""
    root, slowest = fx.app(seconds), 0
    for n in range(KILLS):
        time.sleep(.1 + n * .037)
        began = time.monotonic()
        os.kill(root, signal.SIGKILL)
        until(lambda: fx.service()["state"] in ("failed", "orphaned"))
        slowest = max(slowest, time.monotonic() - began)
        service = fx.service()
        assert service["state"] == "failed", f"kill {n + 1}: {service['state']}"
        assert service["failure"]["signal"] == signal.SIGKILL, service["failure"]
        root = fx.starts_again()
    return f"{KILLS} crashes with a child of {seconds} s: always failed, never orphaned, started again (slowest {slowest:.1f} s)"


def stays(fx, mode="stays"):
    child = fx.without_main(mode)
    def check():
        service = fx.service()
        assert service["state"] == "starting" and service["failure"]["code"] == ENDED, service
        assert f"process {child} " in service["failure"]["message"], service["failure"]
        status, text = fx.request()
        assert status == 503 and "SERVICE_NOT_READY" in text and f"process {child} " in text, (status, text)
        for args, command in ((("start", fx.preview), ()), (fx.launch, fx.command)):
            done = fx.run(*args, command=command)
            assert done.returncode != 0 and f"error [{ENDED}]: " in done.stderr, done
            assert f"process {child} " in done.stderr and "bdev stop" in done.stderr, done.stderr
            assert "already" not in done.stderr, done.stderr
    check()
    time.sleep(3)  # Longer than the longest pause between two looks.
    assert fx.left(child), "the child was signaled"
    check()
    assert fx.json("stop", fx.preview)["state"] == "stopped" and not fx.left(child)
    service = fx.service()  # The user ended it, so the crash before that is no failure any more.
    assert service["state"] == "stopped" and service["failure"] is None, service
    fx.starts_again()
    kind = "that stays" if mode == "stays" else "whose files nobody may read"
    return f"a child {kind}: 503 and a refused start name it, no signal, and a stop ends it"


def ends(fx):
    root = fx.app("stays")
    child = fx.child()
    (fx.home / "leave").touch()
    until(lambda: (fx.service()["failure"] or {}).get("code") == ENDED)
    assert not fx.left(root) and fx.left(child)
    (fx.home / "end").touch()
    until(lambda: fx.service()["state"] == "failed")
    failure = fx.service()["failure"]
    assert failure["code"] == "SERVICE_EXITED" and failure["exit_code"] == 7 and failure["signal"] is None, failure
    fx.starts_again()
    return "once the child has ended the app has failed with the exit code of its main process"


def removed(fx):
    child = fx.without_main()
    fx.json("remove", fx.preview)
    assert not fx.left(child)
    return "a removal ends the child"


def daemon_stop(fx):
    child = fx.without_main()
    done = fx.run("daemon", "stop")
    assert done.returncode == 0 and not done.stderr and not fx.left(child), done
    return "a daemon stop ends the child"


def unverified(fx):
    """The main process ends right after it started a process with an empty environment. Nothing shows
    that this one belongs to the app."""
    fx.app("unseen")
    (fx.home / "leave").touch()
    child = fx.child()
    until(lambda: fx.service()["state"] != "ready")
    def given_up():
        done = fx.run("stop", fx.preview)
        assert done.returncode != 0 and ENDED not in done.stderr, done
        return "SERVICE_ORPHANED" in done.stderr
    until(given_up, 30)
    assert fx.service()["state"] == "orphaned" and fx.left(child)
    return "a process that cannot be verified is not signaled, and the app is orphaned"


CASES = {
    "short-60ms": lambda fx: short(fx, "0.06"), "short-400ms": lambda fx: short(fx, "0.4"), "stays": stays, "ends": ends,
    **({"hides": lambda fx: stays(fx, "hides")} if sys.platform == "linux" else {}),
    "removed": removed, "daemon-stop": daemon_stop, "unverified": unverified,
}


def main():
    bdev, failed = str(Path(sys.argv[1]).resolve()), 0
    for name in sys.argv[2:] or CASES:
        with tempfile.TemporaryDirectory(prefix="bdev-main-") as base, Fixture(bdev, os.path.realpath(base)) as fx:
            try:
                print(f"PASS {name}: {CASES[name](fx)}", flush=True)
            except AssertionError as err:
                failed += 1
                print(f"FAIL {name}: {str(err)[:600]}", flush=True)
    sys.exit(1 if failed else 0)


if __name__ == "__main__":
    main()

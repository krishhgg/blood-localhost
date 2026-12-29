"""Check what `bdev stop` and `bdev daemon stop` claim against the processes that really run."""

from concurrent.futures import ThreadPoolExecutor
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

APP = """
import http.server, os, signal, sys, threading, time
mode, home = sys.argv[1], sys.argv[2]
def write(name, text):
    with open(os.path.join(home, name + ".part"), "w") as out:
        out.write(text)
    os.rename(os.path.join(home, name + ".part"), os.path.join(home, name))
def asked(name):
    return os.path.exists(os.path.join(home, name))
class App(http.server.BaseHTTPRequestHandler):
    def do_GET(self):
        self.send_response(200)
        self.send_header("Content-Length", "2")
        self.end_headers()
        self.wfile.write(b"ok")
    def log_message(self, *args):
        pass
if mode == "holds":
    signal.signal(signal.SIGTERM, lambda *_: write("term", "1"))
if mode == "wrapper" and os.fork():
    while not asked("leave"):
        time.sleep(.02)
    os._exit(0)
write("server", str(os.getpid()))
server = http.server.ThreadingHTTPServer(("127.0.0.1", int(os.environ["PORT"])), App)
if mode == "hides":
    def hide():
        while not asked("hide"):
            time.sleep(.02)
        env = {k: v for k, v in os.environ.items() if not k.startswith("BDEV_")}
        os.execve(sys.executable, [sys.executable, sys.argv[0], "hidden", home], env)
    threading.Thread(target=hide, daemon=True).start()
if mode == "hidden":
    write("hidden", "1")
server.serve_forever()
"""


class Fixture:
    """One daemon with its own state and apps. Leaving it ends everything it started."""

    def __init__(self, binary, base, name):
        self.binary, self.root = binary, Path(base) / name
        self.state, self.pids, self.daemon = self.root / "state", set(), 0
        self.root.mkdir()

    def __enter__(self):
        self.json("daemon", "start")
        self.daemon = json.loads((self.state / "daemon.lock").read_text())["pid"]
        return self

    def __exit__(self, *_):
        # `alive` checks that a PID still runs from this fixture before it is signaled.
        for pid in [self.daemon, *self.pids]:
            if self.alive(pid):
                os.kill(pid, signal.SIGKILL)

    def alive(self, pid):
        """True while `pid` runs and its command line names this fixture's own folder."""
        proc = subprocess.run(["ps", "-ww", "-o", "stat=,command=", "-p", str(pid)], text=True, capture_output=True)
        return bool(pid) and str(self.root) in proc.stdout and not proc.stdout.lstrip().startswith("Z")

    def run(self, *args, command=()):
        return subprocess.run([self.binary, *map(str, args), "--state-dir", str(self.state), *map(str, command)],
                              text=True, capture_output=True, timeout=90)

    def json(self, *args, command=()):
        proc = self.run(*args, "--json", command=command)
        assert proc.returncode == 0 and not proc.stderr, proc.stderr
        return json.loads(proc.stdout)

    def app(self, mode, name="app"):
        repo = self.root / name
        repo.mkdir()
        subprocess.run(["git", "init", "-q", "-b", name, repo], check=True)
        home = self.root / (name + "-home")
        home.mkdir()
        script = self.root / "app.py"
        script.write_text(APP)
        snap = self.json("run", "--cwd", repo, "--adapter", "custom",
                         command=("--", sys.executable, "-u", script, mode, home))
        assert snap["ready"], snap
        snap["home"], snap["server"] = home, int((home / "server").read_text())
        self.pids |= {snap["process"]["pid"], snap["server"]}
        return snap

    def status(self, snap):
        """The HTTP status the preview answers, or 0 when nothing listens."""
        url = urlsplit(snap["url"])
        client = HTTPConnection("127.0.0.1", url.port, timeout=10)
        try:
            client.request("GET", "/", headers={"Host": url.netloc})
            return client.getresponse().status
        except OSError:
            return 0
        finally:
            client.close()

    def refused(self, proc, code, *words):
        assert proc.returncode != 0 and not proc.stdout, (proc.returncode, proc.stdout, proc.stderr)
        assert f"error [{code}]: " in proc.stderr and "\nhint: " in proc.stderr, proc.stderr
        for word in words:
            assert str(word) in proc.stderr, (word, proc.stderr)

    def stopped(self, proc, *snaps):
        assert proc.returncode == 0 and proc.stdout.startswith("stopped daemon ") and not proc.stderr, proc
        assert not self.alive(self.daemon), "the daemon outlived its stop"
        for snap in snaps:
            assert not self.alive(snap["process"]["pid"]) and not self.alive(snap["server"]), snap["host"]


def until(predicate, seconds=10):
    deadline = time.monotonic() + seconds
    while not predicate():
        assert time.monotonic() < deadline, "timed out"
        time.sleep(.02)


def plain(fx):
    apps = [fx.app("plain", "one"), fx.app("plain", "two")]
    fx.stopped(fx.run("daemon", "stop"), *apps)
    return "a stop that succeeds has ended the daemon and both apps"


def slow(fx):
    apps = [fx.app("holds", name) for name in ("one", "two", "three")]
    began = time.monotonic()
    fx.stopped(fx.run("daemon", "stop"), *apps)
    assert time.monotonic() - began > 6, "the apps did not hold their SIGTERM"
    return "three apps that hold SIGTERM are gone before success is reported"


def pending(fx):
    snap = fx.app("holds")
    with ThreadPoolExecutor(1) as pool:
        first = pool.submit(fx.run, "stop", snap["preview_id"])
        until((snap["home"] / "term").exists)
        for command in ("stop", "start", "remove"):
            fx.refused(fx.run(command, snap["preview_id"]), "SERVICE_STOP_PENDING", snap["process"]["pid"])
        assert first.result().returncode == 0
    fx.stopped(fx.run("daemon", "stop"), snap)
    return "stop, start and remove name the process that is already being stopped"


def hidden(fx):
    snap, other = fx.app("hides"), fx.app("plain", "other")
    pid = snap["process"]["pid"]
    (snap["home"] / "hide").touch()
    until((snap["home"] / "hidden").exists)
    until(lambda: fx.status(snap) == 503)
    fx.refused(fx.run("stop", snap["preview_id"]), "SERVICE_STOP_UNCONFIRMED", pid)
    fx.refused(fx.run("daemon", "stop"), "DAEMON_STOP_INCOMPLETE", snap["host"], pid)
    assert fx.alive(pid) and not fx.alive(other["process"]["pid"]) and not fx.alive(fx.daemon)
    return "an app that cannot be verified is not signaled, and both commands name it"


def wrapper(fx):
    snap = fx.app("wrapper")
    root, child = snap["process"]["pid"], snap["server"]
    assert root != child
    (snap["home"] / "leave").touch()
    until(lambda: not fx.alive(root))
    until(lambda: fx.status(snap) != 200)
    fx.refused(fx.run("daemon", "stop"), "DAEMON_STOP_INCOMPLETE", snap["host"], child)
    assert fx.alive(child)
    return "a child that outlives its wrapper is named instead of a success"


def stuck(fx):
    snap = fx.app("holds")
    with ThreadPoolExecutor(1) as pool:
        stop = pool.submit(fx.run, "daemon", "stop")
        until((snap["home"] / "term").exists)
        os.kill(fx.daemon, signal.SIGSTOP)
        try:
            fx.refused(stop.result(), "DAEMON_STOP_TIMEOUT", fx.daemon, snap["host"], snap["process"]["pid"])
        finally:
            os.kill(fx.daemon, signal.SIGCONT)
    until(lambda: not fx.alive(fx.daemon))
    return "a daemon that does not end in time is reported with the app that still runs"


def crash(fx):
    snap = fx.app("holds")
    pid = snap["process"]["pid"]
    with ThreadPoolExecutor(1) as pool:
        first = pool.submit(fx.run, "stop", snap["preview_id"])
        until((snap["home"] / "term").exists)
        os.kill(fx.daemon, signal.SIGKILL)
        assert first.result().returncode != 0
    assert fx.alive(pid)
    with ThreadPoolExecutor(1) as pool:
        again = pool.submit(fx.json, "daemon", "start")
        while not again.done():
            assert fx.status(snap) != 200
        again.result()
    fx.daemon = json.loads((fx.state / "daemon.lock").read_text())["pid"]
    until(lambda: fx.status(snap) != 200 and not fx.alive(pid))
    fresh = fx.json("start", snap["preview_id"])
    fx.pids.add(fresh["process"]["pid"])
    assert fresh["process"]["pid"] != pid and fx.status(fresh) == 200
    assert fx.run("daemon", "stop").returncode == 0
    return "a daemon killed during a stop finishes it at the next start and never serves the old app"


def main():
    cases = [plain, slow, pending, hidden, wrapper, stuck, crash]
    chosen = [case for case in cases if case.__name__ in sys.argv[2:]] or cases
    binary = str(Path(sys.argv[1]).resolve())

    def run(case):
        with Fixture(binary, base, case.__name__) as fx:
            return case(fx)

    with tempfile.TemporaryDirectory(prefix="bdev-stop-", dir="/tmp") as base, ThreadPoolExecutor(4) as pool:
        base = os.path.realpath(base)
        failed = 0
        for case, job in [(case, pool.submit(run, case)) for case in chosen]:
            try:
                print("PASS", job.result(), flush=True)
            except Exception as err:  # Report every case before failing.
                failed += 1
                print("FAIL", case.__name__, type(err).__name__, err, flush=True)
    sys.exit(1 if failed else 0)


main()

"""Check what `bdev stop`, `bdev daemon stop` and a failed start claim against the processes that run."""

from concurrent.futures import ThreadPoolExecutor
from contextlib import suppress
from http.client import HTTPConnection
import ctypes
import errno
import fcntl
import json
import os
from pathlib import Path
import shutil
import signal
import subprocess
import sys
import tempfile
import time
from urllib.parse import urlsplit

APP = """
import http.server, os, signal, socketserver, sys, threading, time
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
# HTTPServer looks up its own name between bind and listen. That can outlast the readiness deadline.
http.server.HTTPServer.server_bind = socketserver.TCPServer.server_bind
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
if mode == "leaves":
    def leave():
        while not asked("leave"):
            time.sleep(.02)
        code = "import os, sys, time; open(sys.argv[1] + '/left', 'w').write(str(os.getpid())); time.sleep(60)"
        if os.fork() == 0:
            os.execve(sys.executable, [sys.executable, "-c", code, home], {})
        os._exit(0)
    threading.Thread(target=leave, daemon=True).start()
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
        # The slash keeps apart fixtures where one name starts with the other, such as `unidentified`.
        folder = f"{self.root}/"
        for pid in [self.daemon, *self.pids, *self.left(folder)]:
            if self.alive(pid):
                with suppress(ProcessLookupError):  # It ended after the look.
                    os.kill(pid, signal.SIGKILL)
        until(lambda: not self.left(folder))  # The folder is removed next.

    def alive(self, pid):
        """True while `pid` runs and its command line names this fixture's own folder."""
        proc = subprocess.run(["ps", "-ww", "-o", "stat=,command=", "-p", str(pid)], text=True, capture_output=True)
        return bool(pid) and f"{self.root}/" in proc.stdout and not proc.stdout.lstrip().startswith("Z")

    def unlocked(self):
        """True once the killed daemon holds its lock no more. Linux empties the command line of a
        dying process before it closes its files, so `alive` can be false too early."""
        with open(self.state / "daemon.lock") as lock:
            try:
                fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError:
                return False
            # Closing is not enough: a process that another case starts just now has a copy of the open file until its exec.
            fcntl.flock(lock, fcntl.LOCK_UN)
        return True

    def left(self, folder):
        """Every running process whose command line names `folder`, which lies in this fixture."""
        lines = subprocess.run(["ps", "-axww", "-o", "pid=,stat=,command="], text=True, capture_output=True).stdout
        rows = [line.split(None, 2) for line in lines.splitlines() if str(folder) in line]
        return [int(row[0]) for row in rows if not row[1].startswith("Z")]

    def run(self, *args, command=()):
        return subprocess.run([self.binary, *map(str, args), "--state-dir", str(self.state), *map(str, command)],
                              text=True, capture_output=True, timeout=90)

    def json(self, *args, command=()):
        proc = self.run(*args, "--json", command=command)
        assert proc.returncode == 0 and not proc.stderr, proc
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
    def failure():
        service = next(row for row in fx.json("list")["services"] if row["preview_id"] == snap["preview_id"])
        return (service["failure"] or {}).get("code")
    until(lambda: failure() == "SERVICE_PROCESS_EXITED")
    assert fx.status(snap) == 503 and fx.alive(child)
    done = fx.run("daemon", "stop")
    assert done.returncode == 0 and not done.stderr and not fx.alive(child) and not fx.alive(fx.daemon), done
    return "a child that outlives its wrapper is ended before the success"


def left_behind(fx):
    """The app ends right after it started a process with an empty environment. Nothing recorded that
    process, and it cannot be verified."""
    snap = fx.app("leaves")
    (snap["home"] / "leave").touch()
    left = snap["home"] / "left"
    until(lambda: left.exists() and left.read_text())
    child = int(left.read_text())
    until(lambda: not fx.alive(snap["process"]["pid"]) and fx.status(snap) != 200)
    fx.refused(fx.run("daemon", "stop"), "DAEMON_STOP_INCOMPLETE", snap["host"], child)
    assert fx.alive(child)
    return "a process that the app left behind unseen is named instead of a success"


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


class Skipped(Exception):
    """This machine cannot build the case."""


def system_hides_environment():
    """Whether this system hides the environment of some programs from the user who runs them.

    On macOS the kernel is asked for the flag it checks itself, 0x20 (CSR_ALLOW_UNRESTRICTED_DTRACE).
    System Integrity Protection hides the environment of the system's own programs, and hosted Macs
    have it switched off. Any answer but these two is an error."""
    if sys.platform != "darwin":
        return True
    libc = ctypes.CDLL(None, use_errno=True)
    answer = libc.csr_check(0x20)
    known = {(0, 0): False, (-1, errno.EPERM): True}
    key = (answer, ctypes.get_errno() if answer else 0)
    assert key in known, f"csr_check gave an unknown answer: {key}"
    return known[key]


def hidden_from_user(shell):
    """Whether bdev must refuse a root that runs `shell`. A shell somebody installed can be read."""
    if not system_hides_environment():
        return False
    return sys.platform != "darwin" or os.path.realpath(shutil.which(shell)).startswith(("/bin/", "/usr/bin/"))


def unreadable_shells(fx):
    """Shells whose environment the system hides from their own user."""
    if sys.platform == "darwin":
        return ["/bin/sh", "sh", "bash", "/bin/bash", "/bin/zsh"]
    # Linux hides it for a program that its user may run but not read.
    shell = fx.root / "unreadable-sh"
    shutil.copy("/bin/sh", shell)
    shell.chmod(0o111)
    return [shell]


# What a start says when bdev could not verify the process.
UNVERIFIED = "bdev could not confirm that the running process is the one it started, so it stops that process. " + (
    "On macOS this usually means that the command is a system program, such as /bin/sh or /bin/bash, whose environment macOS hides. "
    "Put exec in front of the server command in the script, or start the server without the shell. "
    "Run slow steps such as npm install before you start the app."
    if sys.platform == "darwin"
    else "The system does not let bdev read the environment of that process, or the command removes "
    "BDEV_LAUNCH_NONCE from it."
)


def unidentified(fx):
    """A root whose environment cannot be read fails the start. Its app must not stay behind.

    Where the system hides nothing, every start must work and be verified instead."""
    script = fx.root / "app.py"
    script.write_text(APP)
    shells = unreadable_shells(fx)
    refused = 0
    for number, (shell, mode, from_file) in enumerate(
        [(shell, "plain", False) for shell in shells] + [(shells[0], "holds", False), (shells[-1], "plain", True)]
    ):
        repo, home = fx.root / f"repo{number}", fx.root / f"home{number}"
        home.mkdir()
        subprocess.run(["git", "init", "-q", "-b", f"b{number}", repo], check=True)
        line = f"'{sys.executable}' -u '{script}' {mode} '{home}'; true"
        command = [shell, "-c", line]
        if from_file:
            start = home / "start"
            start.write_text(f"#!{'/bin/sh' if sys.platform == 'darwin' else shell}\n{line}\n")
            start.chmod(0o755)
            command = [start]
        proc = fx.run("run", "--cwd", repo, "--adapter", "custom", "--json", command=("--", *command))
        def service(repo=os.path.realpath(repo)):
            return next(row for row in fx.json("list")["services"] if row["worktree_path"] == repo)
        # The kernel's answer decides what must happen, never the outcome of the start.
        hidden = hidden_from_user("/bin/sh" if from_file and sys.platform == "darwin" else shell)
        if hidden:
            refused += 1
            assert proc.returncode != 0 and "LAUNCH_SPAWN_FAILED" in proc.stderr, proc
            assert UNVERIFIED in proc.stderr, proc
        else:
            assert proc.returncode == 0 and not proc.stderr, proc
            snap = json.loads(proc.stdout)
            assert snap["state"] == "ready" and snap["process_run_id"] and snap["readiness"]["process_verified"], snap
            assert fx.alive(snap["process"]["pid"]) and fx.left(home), "a verified start has no running app"
            fx.json("stop", snap["preview_id"])
        until(lambda: not fx.left(home), 15)
        until(lambda: service()["state"] == ("failed" if hidden else "stopped"))
        assert not hidden or service()["failure"]["message"] == UNVERIFIED, service()
    assert bool(refused) == system_hides_environment(), refused
    assert fx.run("daemon", "stop").returncode == 0
    if not refused:
        return "all starts through a shell were verified, because this system hides no environment"
    return f"{refused} starts that could not be verified left no process behind"


def unidentified_crash(fx):
    if not system_hides_environment():
        raise Skipped("System Integrity Protection is off, so every process can be verified")
    script, repo, home = fx.root / "app.py", fx.root / "repo", fx.root / "home"
    script.write_text(APP)
    home.mkdir()
    subprocess.run(["git", "init", "-q", "-b", "main", repo], check=True)
    line = f"trap '' TERM; '{sys.executable}' -u '{script}' holds '{home}'; true"
    proc = fx.run("run", "--cwd", repo, "--adapter", "custom", command=("--", unreadable_shells(fx)[0], "-c", line))
    assert proc.returncode != 0 and "LAUNCH_SPAWN_FAILED" in proc.stderr, proc
    assert fx.left(home), "the app ended before the daemon could be killed"
    os.kill(fx.daemon, signal.SIGKILL)
    until(lambda: not fx.alive(fx.daemon) and fx.unlocked())
    kept = fx.left(home)
    assert kept
    fx.json("daemon", "start")
    fx.daemon = json.loads((fx.state / "daemon.lock").read_text())["pid"]
    assert fx.json("list")["services"][0]["state"] == "orphaned"
    time.sleep(3)
    assert set(kept) <= set(fx.left(home)), "a process was signaled that only the earlier daemon could prove"
    proc = fx.run("daemon", "stop")
    assert proc.returncode != 0 and "DAEMON_STOP_INCOMPLETE" in proc.stderr, proc
    return "a daemon killed while it ends such a start leaves the app alone and names it"


def crash(fx):
    snap = fx.app("holds")
    pid = snap["process"]["pid"]
    with ThreadPoolExecutor(1) as pool:
        first = pool.submit(fx.run, "stop", snap["preview_id"])
        until((snap["home"] / "term").exists)
        os.kill(fx.daemon, signal.SIGKILL)
        assert first.result().returncode != 0
    until(fx.unlocked)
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
    cases = [plain, slow, pending, hidden, wrapper, left_behind, stuck, unidentified, unidentified_crash, crash]
    chosen = [case for case in cases if case.__name__ in sys.argv[2:]] or cases
    binary = str(Path(sys.argv[1]).resolve())

    def run(case):
        with Fixture(binary, base, case.__name__) as fx:
            return case(fx)

    with tempfile.TemporaryDirectory(prefix="bdev-stop-", dir="/tmp") as base, ThreadPoolExecutor(4) as pool:
        base = os.path.realpath(base)
        passed = failed = skipped = 0
        for case, job in [(case, pool.submit(run, case)) for case in chosen]:
            try:
                print("PASS", job.result(), flush=True)
                passed += 1
            except Skipped as why:
                # Only a Mac whose kernel says that it hides nothing may skip a case.
                allowed = sys.platform == "darwin" and not system_hides_environment()
                skipped, failed = skipped + allowed, failed + (not allowed)
                print("SKIP" if allowed else "FAIL skipped", case.__name__, why, flush=True)
            except Exception as err:  # Report every case before failing.
                failed += 1
                print("FAIL", case.__name__, type(err).__name__, err, flush=True)
        print(f"{passed} passed, {skipped} skipped, {failed} failed", flush=True)
    sys.exit(1 if failed else 0)


main()

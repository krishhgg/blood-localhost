#!/usr/bin/env python3
"""Checks that slow starts and slow stops leave other previews, `bdev status`, `bdev stop` and `bdev daemon stop` alone,
that a stop or removal wins over a start or run that is still waiting, that a crowd of clients locks nobody out, that
a checkout that takes seconds to look at holds up neither them nor `bdev list`, and that a client that gives up its HTTP start leaves no connection behind.

Usage: verify-slow-launches.py <bdev> [case ...]
"""

import http.client
import json
import os
import re
import select
import signal
import socket
import subprocess
import sys
import tempfile
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from urllib.parse import urlsplit

AT_ONCE, WORKERS, LARGE = 6, 4, 250
APP = """import http.server, os, pathlib, signal, sys, threading, time
home, mode = pathlib.Path(sys.argv[1]), sys.argv[2]
if mode == "holds":
    signal.signal(signal.SIGTERM, lambda *_: (home / f"asked-{os.getpid()}").touch())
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


def thread_seconds(pid):
    """The CPU time of each thread of `pid`."""
    tasks = Path(f"/proc/{pid}/task")
    if tasks.exists():
        return [sum(map(int, (task / "stat").read_text().rpartition(")")[2].split()[11:13])) / os.sysconf("SC_CLK_TCK")
                for task in sorted(tasks.iterdir(), key=lambda task: int(task.name))]
    rows = subprocess.run(["ps", "-M", "-p", str(pid)], text=True, capture_output=True, check=True).stdout.splitlines()[1:]
    times = [re.findall(r"(\d+):(\d+\.\d+)", row)[:2] for row in rows]  # System and user time.
    return [sum(int(minutes) * 60 + float(rest) for minutes, rest in one) for one in times]


class Fixture:
    """One daemon with a ready preview. Leaving it ends the daemon and all apps."""

    def __init__(self, bdev, base, name):
        self.bdev, self.root = bdev, Path(base) / name
        self.state = self.root / "state"
        self.root.mkdir()
        self.jobs, self.conns = [], []

    def __enter__(self):
        try:
            self.other = json.loads(self.done(self.run("other", "serves")))["url"]
        except BaseException:  # Without this, `__exit__` does not run.
            self.__exit__()
            raise
        return self

    def __exit__(self, *_):
        for conn in self.conns:
            conn.close()
        try:
            stopped = self.cli("daemon", "stop").wait(60) == 0
        except subprocess.TimeoutExpired:
            stopped = False
        for job in self.jobs:
            if job.poll() is None:
                job.kill()
            try:
                job.communicate(timeout=5)
            except subprocess.TimeoutExpired:  # An app may have inherited the pipe.
                stopped = False
        if not stopped:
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
        assert job.returncode == 0, (job.args[1:3], job.returncode, " ".join(f"{out} {err}".split())[-600:])
        return out

    def repo(self, name, branch="main"):
        repo = self.root / name
        if not repo.exists():
            repo.mkdir()
            (repo / "app.py").write_text(APP)
            subprocess.run(["git", "init", "-q", "-b", branch, repo], check=True)
            subprocess.run(["git", "-C", repo, "-c", "user.name=t", "-c", "user.email=t@example.invalid", "commit", "-q",
                            "--allow-empty", "-m", "x"], check=True)
        return repo

    def run(self, name, mode, limit_ms=60_000):
        repo = self.repo(name)
        return self.cli("run", "--cwd", repo, "--adapter", "custom", "--ready-timeout-ms", limit_ms, "--state-dir",
                        self.state, "--json", "--", "python3", "app.py", f"{self.root}/", mode)

    def connect(self, limit=10):
        """A connection to the control socket. Its queue is short, so a crowd can find it full: then macOS refuses the
        connection and Linux says that it would block."""
        path = json.loads((self.state / "discovery.json").read_text())["control_socket"]
        until = time.monotonic() + limit
        while True:
            conn = socket.socket(socket.AF_UNIX)
            conn.settimeout(5)
            try:
                conn.connect(path)
                self.conns.append(conn)
                return conn
            except (ConnectionRefusedError, BlockingIOError):
                conn.close()
                assert time.monotonic() < until, f"no connection, {len(self.conns)} others are open"
                time.sleep(.01)

    def send(self, path, body=None):
        """Sends one request over the control socket and leaves its answer for `answer`."""
        conn = self.connect()
        conn.settimeout(40)
        text = "" if body is None else json.dumps(body)
        conn.sendall(f"{'GET' if body is None else 'POST'} {path} HTTP/1.1\r\nHost: bdev.localhost\r\n"
                     f"Content-Length: {len(text)}\r\nConnection: close\r\n\r\n{text}".encode())
        return conn

    def send_run(self, repo, mode="serves"):
        return self.send("/v1/services/run", {"cwd": str(repo), "adapter": "custom", "ready_timeout_ms": 20_000,
                                              "command": ["python3", "app.py", f"{self.root}/", mode]})

    def arrived(self):
        """The daemon has read all requests sent before. One thread reads them, in the order in which they came."""
        assert self.answer(self.send("/v1/health"))[0] == 200

    @staticmethod
    def answer(conn):
        data = b""
        while more := conn.recv(65536):
            data += more
        head, _, body = data.partition(b"\r\n\r\n")
        assert body, "closed without an answer"
        return int(head.split()[1]), json.loads(body)

    def services(self):
        return self.answer(self.send("/v1/state"))[1]["services"]

    def daemon_cpu(self, seconds):
        """The share of one core that the daemon uses for the next `seconds`."""
        pid = json.loads((self.state / "daemon.lock").read_text())["pid"]
        before, began = cpu_seconds(pid), time.monotonic()
        time.sleep(seconds)
        return (cpu_seconds(pid) - before) / (time.monotonic() - began)

    def threads_cpu(self, seconds):
        """The same for each thread of the daemon, in a fixed order."""
        pid = json.loads((self.state / "daemon.lock").read_text())["pid"]
        before, began = thread_seconds(pid), time.monotonic()
        time.sleep(seconds)
        after, took = thread_seconds(pid), time.monotonic() - began
        assert len(before) == len(after), "the daemon started or ended a thread"
        return [(b - a) / took for a, b in zip(before, after)]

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
        self.running("up", "starts")

    def running(self, mark, what):
        """As many as there are workers, and no more than that."""
        self.wait(lambda: len(list(self.root.glob(f"{mark}-*"))) >= WORKERS, f"four {what} are running")
        time.sleep(.5)
        seen = len(list(self.root.glob(f"{mark}-*")))
        assert seen == WORKERS, f"{seen} {what} at once"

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
    at.running("asked", "stops")
    at.undisturbed(4, "six stops")
    for job in jobs:
        at.done(job)


def overtaken(at):
    """A stop or removal that comes after a waiting start or run cancels it. A start that comes after a stop runs."""
    # Every folder is on a branch with its own name.
    names = ("started", "ran", "removed", "gone", "branch", "again", "branch-again")
    for name in names:
        at.repo(name, name)
    known = {name: json.loads(at.done(at.run(name, "serves"))) for name in names}
    for one in known.values():
        at.done(at.cli("stop", one["preview_id"]))
    at.done(at.cli("remove", known["gone"]["preview_id"]))
    fresh = at.repo("fresh", "only-here")
    at.slow_starts()
    time.sleep(1)  # The two other slow starts wait in front.
    holders = [one for one in at.services() if one["state"] == "starting"]
    assert len(holders) == WORKERS, len(holders)
    first = {
        "started": at.send("/v1/services/start", {"target": known["started"]["preview_id"]}),
        "by worktree": at.send("/v1/services/start", {"target": known["ran"]["worktree_id"]}),
        "by branch": at.send("/v1/services/start", {"target": "branch"}),
        "branch again": at.send("/v1/services/start", {"target": "branch-again"}),
        "again": at.send_run(at.root / "again"),
        "ran": at.send_run(at.root / "ran"),
        "removed": at.send_run(at.root / "removed"),
        "gone": at.send_run(at.root / "gone"),
        "fresh": at.send_run(fresh),
        "other": at.send_run(at.repo("left-alone")),
    }
    at.arrived()
    said = {name: at.answer(at.send(f"/v1/{path}", {"target": target}))[0] for name, path, target in (
        ("started", "services/stop", known["started"]["preview_id"]), ("ran", "services/stop", known["ran"]["host"]),
        ("removed", "worktrees/remove", known["removed"]["preview_id"]),
        ("branch", "worktrees/remove", known["branch"]["preview_id"]), ("again", "worktrees/remove", known["again"]["host"]),
        ("branch-again", "worktrees/remove", "branch-again"),
        # These two name nothing that is registered now.
        ("gone", "worktrees/remove", known["gone"]["preview_id"]), ("fresh", "worktrees/remove", "only-here"))}
    assert said == {"started": 200, "ran": 200, "removed": 200, "branch": 200, "again": 200, "branch-again": 200,
                    "gone": 410, "fresh": 404}, said
    for name in ("again", "branch-again"):  # The same folder gets a new preview.
        status, made = at.answer(at.send("/v1/worktrees/register", {"path": str(at.root / name)}))
        assert status == 200 and made["preview_id"] != known[name]["preview_id"], made
    again = at.send("/v1/services/start", {"target": known["started"]["preview_id"]})
    at.arrived()
    for one in holders:
        assert at.answer(at.send("/v1/services/stop", {"target": one["preview_id"]}))[0] == 200
    at.wait(lambda: len(list(at.root.glob("up-*"))) == AT_ONCE, "the last two slow starts run")
    for one in at.services():
        if one["state"] == "starting" and "/slow" in one["worktree_path"]:
            at.answer(at.send("/v1/services/stop", {"target": one["preview_id"]}))
    got = {name: at.answer(conn) for name, conn in first.items()}
    got = {name: (status, body.get("error", {}).get("code", body.get("state"))) for name, (status, body) in got.items()}
    print(f"     {got}", flush=True)
    want = {name: (409, "LAUNCH_CANCELLED") for name in first} | {"other": (200, "ready")}
    assert got == want, got
    assert at.answer(again)[0] == 200, "the start after the stop did not run"
    states = sorted((one["worktree_path"].rsplit("/", 1)[1], one["state"]) for one in at.services())
    states = [one for one in states if not one[0].startswith("slow")]
    assert states == [("again", "removed"), ("again", "stopped"), ("branch", "removed"), ("branch-again", "removed"),
                      ("branch-again", "stopped"), ("gone", "removed"), ("left-alone", "ready"), ("other", "ready"), ("ran", "stopped"),
                      ("removed", "removed"), ("started", "ready")], states


def crowd(at):
    """More starts and stops over the control socket than it has places. The surplus is refused, and a quick request and
    `daemon stop` get their turn at once, all while the first four apps still take their time to end. Those that wait cost
    no CPU time: no thread uses more than while four starts and four stops run and nobody waits."""
    apps = [json.loads(at.done(at.run(f"holds{i}", "holds")))["preview_id"] for i in range(WORKERS)]
    for i in range(WORKERS):
        at.run(f"slow{i}", "never")
    at.running("up", "starts")
    began = time.monotonic()
    waiting = [at.send("/v1/services/stop", {"target": app}) for app in apps]
    at.wait(lambda: len(list(at.root.glob("asked-*"))) == WORKERS, "the first four stops run", 3)
    before = at.threads_cpu(.8)
    waiting += [at.send("/v1/services/start", {"target": "none"}) for _ in range(80)]
    waiting += [at.send("/v1/services/stop", {"target": apps[i % WORKERS]}) for i in range(80)]
    quick_began = time.monotonic()
    quick = at.send("/v1/health")
    quick.settimeout(1)
    status = at.answer(quick)[0]
    quick_took = time.monotonic() - quick_began
    # The daemon takes connections in turn, so with the last one refused all have arrived.
    at.wait(lambda: select.select(waiting[-1:], [], [], 0)[0], "the last one is refused", 1)
    used = at.threads_cpu(.8)
    more = max(b - a for a, b in zip(before, used))
    refused, waiting = answered(waiting)
    stop = at.cli("daemon", "stop")
    at.wait(lambda: select.select(waiting, [], [], 0)[0], "whoever waits hears of the end", 3)
    alive = [int(mark.name.split("-")[1]) for mark in at.root.glob("asked-*")]
    alive = [pid for pid in alive if subprocess.run(["ps", "-o", "stat=", "-p", str(pid)], capture_output=True).stdout.strip()]
    accepted = time.monotonic() - began
    at.done(stop, 20)
    print(f"     160 more, {len(refused)} refused, health after {quick_took * 1000:.0f} ms, daemon stop accepted {accepted:.1f} s after "
          f"the stops with {len(alive)} apps alive, {sum(before) * 100:.0f} % of a core before them and {sum(used) * 100:.0f} % with them, "
          f"{more * 100:.0f} points more in one thread at most", flush=True)
    assert status == 200 and quick_took < .5, (status, quick_took)
    # Four of each kind run already, and 25 more of each may wait.
    assert len(refused) == 160 - 2 * 25, len(refused)
    assert {(code, body["error"]["code"]) for code, body in refused} == {(503, "DAEMON_BUSY")}, refused[0]
    # A thread that keeps waking up shows in the first number, and a cost that many threads share in the second.
    assert len(alive) == WORKERS and more < .15 and sum(used) < sum(before) + .3, (alive, before, used)
    ended = []
    for conn in waiting:
        try:
            ended.append(at.answer(conn))
        except (AssertionError, ConnectionResetError):  # The daemon does not wait for the four stops that run.
            pass
    assert len(ended) >= len(waiting) - WORKERS, (len(ended), len(waiting))
    assert {(code, body["error"]["code"]) for code, body in ended if code != 200} == {(503, "DAEMON_BUSY")}, ended


def answered(conns):
    """The answers that are there, and the connections that still wait for one."""
    ready = select.select(conns, [], [], 0)[0]
    return [Fixture.answer(conn) for conn in ready], [conn for conn in conns if conn not in ready]


def silent(at):
    """Clients that say nothing take all places of the control socket. The next one waits, at no cost, and gets the first free one."""
    until = time.monotonic() + 10
    while len(at.conns) < 130:
        at.connect(until - time.monotonic())
    late = at.send("/v1/health")
    used = at.daemon_cpu(1.5)
    began = time.monotonic()
    for conn in at.conns[:-1]:
        conn.close()
    late.settimeout(5)
    status = at.answer(late)[0]
    took = time.monotonic() - began
    print(f"     130 silent clients: {used * 100:.0f} % of a core, answer after {took * 1000:.0f} ms", flush=True)
    assert used < .5 and status == 200 and took < 1, (used, status, took)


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


def large_checkout(at, name, files):
    """A ready preview whose files Git has to read again for every revision. They take no room on the disk."""
    made = json.loads(at.done(at.run(name, "serves")))
    git = ["git", "-C", at.root / name]
    empty = subprocess.run([*git, "hash-object", "-w", "--stdin"], input="", text=True, capture_output=True, check=True).stdout.strip()
    for i in range(files):
        with open(at.root / name / f"large{i}", "wb") as large:
            large.truncate(32 << 20)
    subprocess.run([*git, "update-index", "--index-info"], text=True, check=True,
                   input="".join(f"100644 {empty}\tlarge{i}\n" for i in range(files)))
    return made


def switch_unread(at, name):
    """Puts the checkout on the branch "unread". Only a reading that Git has finished since then can show that."""
    git = ["git", "-C", at.root / name]
    subprocess.run([*git, "branch", "unread"], check=True)
    subprocess.run([*git, "symbolic-ref", "HEAD", "refs/heads/unread"], check=True)


def is_reading(at, name):
    """Whether the daemon has one of the large files of the checkout open, which only the reading of its revision does."""
    daemon = json.loads((at.state / "daemon.lock").read_text())["pid"]
    if sys.platform == "linux":
        names = []
        for one in Path(f"/proc/{daemon}/fd").iterdir():
            try:
                names.append(os.readlink(one))
            except FileNotFoundError:  # Closed meanwhile.
                pass
    else:
        names = subprocess.run(["lsof", "-a", "-p", str(daemon), "-d", "0-1023", "-Fn"], text=True, capture_output=True).stdout.splitlines()
    return any(f"/{name}/large" in one for one in names)


def assert_still_read(answer, preview_id):
    """The checkout is there and nothing is wrong with it, but its new branch is not known yet."""
    seen = [(one["revision"]["branch"], one["failure"], one["ready"]) for one in answer["services"] if one["preview_id"] == preview_id]
    assert seen == [("main", None, True)], (seen, answer)


def slow_checkout(at):
    """Git needs seconds for the revision of one checkout, because it has to read gigabytes of files again."""
    # Git would write down what it learns about a file with a new time. A small checkout is read at once.
    small = json.loads(at.done(at.run("small", "serves")))["preview_id"]
    git = ["git", "-C", at.root / "small"]
    subprocess.run([*git, "add", "app.py"], check=True)
    subprocess.run([*git, "checkout", "-q", "-b", "looked"], check=True)
    os.utime(at.root / "small" / "app.py", (1, 1))
    untouched = (at.root / "small" / ".git" / "index").read_bytes()
    seen = [one for one in json.loads(at.done(at.cli("list"), 9))["services"] if one["preview_id"] == small]
    # Only a new reading knows the new branch.
    assert [(one["revision"]["branch"], one["failure"]) for one in seen] == [("looked", None)], seen
    assert (at.root / "small" / ".git" / "index").read_bytes() == untouched, "a look wrote the index of a small checkout"
    slow = large_checkout(at, "slow", LARGE)["preview_id"]
    index = at.root / "slow" / ".git" / "index"
    switch_unread(at, "slow")
    before = index.read_bytes()
    asked = [at.cli(*args) for args in (("list",), ("list",), ("status",))]
    logs = at.cli("logs", slow)
    at.wait(lambda: is_reading(at, "slow"), "Git reads the slow checkout", 2)
    at.undisturbed(4, "four requests that look at a slow checkout")
    for job in asked:
        answer = json.loads(at.done(job, 9))
        assert_still_read(answer, slow)
        assert len(answer["services"]) == 3 and all(one["failure"] is None and one["ready"] for one in answer["services"]), answer
    assert json.loads(at.done(logs, 9))["preview_id"] == slow
    assert index.read_bytes() == before, "the index was written"


def endless_checkout(at):
    """Git needs minutes for one checkout. The daemon ends its apps and itself without waiting for that."""
    made = large_checkout(at, "endless", 20 * LARGE)
    app = made["process"]["pid"]
    switch_unread(at, "endless")
    assert_still_read(json.loads(at.done(at.cli("list"), 9)), made["preview_id"])
    at.wait(lambda: is_reading(at, "endless"), "Git reads the endless checkout", 2)
    daemon = json.loads((at.state / "daemon.lock").read_text())["pid"]
    children = [(int(pid), name) for pid, parent, name in processes() if int(parent) == daemon]
    assert children and all("git" not in name for _, name in children), children
    store = lambda: {one.name: one.read_bytes() for one in at.state.iterdir() if one.is_file() and one.name != "daemon.lock"}
    began = time.monotonic()
    at.done(at.cli("daemon", "stop"), 20)
    took = time.monotonic() - began
    print(f"     daemon stop while Git reads: {took:.1f} s", flush=True)
    assert took < 9, took
    left = store()
    time.sleep(.5)
    assert store() == left, "something was written after the end"
    alive = {int(pid) for pid, _, _ in processes()} & {daemon, *(pid for pid, _ in children)}
    assert not alive, (alive, children)
    try:
        os.kill(app, 0)
    except ProcessLookupError:
        at.done(at.cli("daemon", "start"), 15)
        states = {one["state"] for one in at.services()}
        assert states == {"stopped"}, states
        return
    raise AssertionError("the app is still there")


def processes():
    """The id, the parent and the name of each process."""
    rows = subprocess.run(["ps", "-axo", "pid=,ppid=,comm="], text=True, capture_output=True, check=True).stdout.splitlines()
    return [row.split(None, 2) for row in rows if len(row.split(None, 2)) == 3]


def cpu_seconds(pid):
    stat = Path(f"/proc/{pid}/stat")
    if stat.exists():
        return sum(map(int, stat.read_text().rpartition(")")[2].split()[11:13])) / os.sysconf("SC_CLK_TCK")
    used = 0.0
    for part in subprocess.run(["ps", "-o", "time=", "-p", str(pid)], text=True, capture_output=True).stdout.strip().split(":"):
        used = used * 60 + float(part)
    return used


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
    passed = True
    # The apps of the crowd are killed 3 s after their stop, and it has to be done by then, so it runs alone.
    for together in ((starts, cancel, daemon_stop, stops, overtaken, silent, hang_up, slow_checkout, endless_checkout), (crowd,)):
        cases = [case for case in together if len(sys.argv) < 3 or case.__name__ in sys.argv[2:]]
        with ThreadPoolExecutor() as pool:
            passed = all(list(pool.map(lambda case: checked(bdev, base, case), cases))) and passed
    return 0 if passed else 1


if __name__ == "__main__":
    signal.signal(signal.SIGTERM, lambda *_: sys.exit(143))
    with tempfile.TemporaryDirectory(prefix="bdev-launches-", dir="/tmp") as tmp:
        sys.exit(main(str(Path(sys.argv[1]).resolve()), str(Path(tmp).resolve())))

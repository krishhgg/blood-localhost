#!/usr/bin/env python3
"""Checks that many connections never take the files that the daemon needs for its own work: it raises its own limit,
closes connections that only wait for their next request before it refuses new ones, says why it refused, goes on with
status, stops and starts meanwhile, keeps places free for apps that run while others start, does not spin when an accept fails, and recovers by itself.

Usage: verify-open-files.py <bdev> [case ...]
"""

import json
import os
import re
import resource
import select
import socket
import ssl
import struct
import subprocess
import sys
import tempfile
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from urllib.parse import urlsplit

NOFILE = resource.RLIMIT_NOFILE
SMALL, PLACES = 256, 80  # With 256 files the daemon keeps 96, and a proxied connection needs two.
APP = """import base64, hashlib, http.server, os, pathlib, resource, socketserver, sys, time
pathlib.Path(sys.argv[1], f"limit-{sys.argv[2]}").write_text(str(resource.getrlimit(resource.RLIMIT_NOFILE)[0]))
while pathlib.Path(sys.argv[1], f"hold-{sys.argv[2]}").exists():
    time.sleep(0.02)
class App(http.server.BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"
    def do_GET(self):
        if self.path == "/reset":
            self.close_connection = True
        elif self.path in ("/ws", "/deaf"):
            key = self.headers["Sec-WebSocket-Key"] + "258EAFA5-E914-47DA-95CA-C5AB0DC85B11"
            self.send_response(101)
            self.send_header("Upgrade", "websocket")
            self.send_header("Connection", "Upgrade")
            self.send_header("Sec-WebSocket-Accept", base64.b64encode(hashlib.sha1(key.encode()).digest()).decode())
            self.end_headers()
            self.close_connection = True
            while self.path == "/deaf" and os.path.isdir(sys.argv[1]):
                time.sleep(1)
            self.connection.recv(1)
        elif self.path == "/quiet":
            self.close_connection = True
            self.send_response(200)
            self.send_header("Content-Type", "text/event-stream")
            self.end_headers()
            while os.path.isdir(sys.argv[1]):
                time.sleep(1)
        elif self.path == "/stream":
            self.close_connection = True
            self.send_response(200)
            self.send_header("Connection", "close")
            self.end_headers()
            try:
                while True:
                    self.wfile.write(b"data: x\\n\\n")
                    time.sleep(0.25)
            except OSError:
                pass
        else:
            self.send_response(200)
            self.send_header("Content-Length", "2")
            self.end_headers()
            self.wfile.write(b"ok")
    def log_message(self, *args):
        pass
class Server(socketserver.ThreadingMixIn, socketserver.TCPServer):
    allow_reuse_address = daemon_threads = True
    request_queue_size = 128
    def handle_error(self, *args):
        pass
Server(("127.0.0.1", int(os.environ["PORT"])), App).serve_forever()
"""


class Skipped(Exception):
    """This system cannot build the case. `allowed` says whether that is no failure."""

    def __init__(self, why, allowed):
        super().__init__(why)
        self.allowed = allowed


def cpu_seconds(pid):
    """The CPU time of the whole process."""
    stat = Path(f"/proc/{pid}/stat")
    if stat.exists():
        return sum(map(int, stat.read_text().rpartition(")")[2].split()[11:13])) / os.sysconf("SC_CLK_TCK")
    rows = subprocess.run(["ps", "-M", "-p", str(pid)], text=True, capture_output=True, check=True).stdout.splitlines()[1:]
    return sum(int(m) * 60 + float(s) for row in rows for m, s in re.findall(r"(\d+):(\d+\.\d+)", row)[:2])


class Daemon:
    """One daemon with HTTP and HTTPS and one ready app. Leaving it ends the daemon and all apps."""

    def __init__(self, bdev, base, name, soft, hard=None):
        self.bdev, self.root, self.conns = bdev, Path(base) / name, []
        self.state, self.limits = self.root / "state", (soft, hard)

    def __enter__(self):
        try:
            self.begin()
        except BaseException:
            # Python does not call `__exit__` then, and the daemon may already run or still be on its way.
            self.close_all()
            self.end()
            self.kill()
            raise
        return self

    def begin(self):
        soft, hard = self.limits
        self.root.mkdir()
        self.done("tls", "init")
        self.done("daemon", "start", "--tls", limits=f"ulimit -Sn {soft}" + ("" if hard is None else f" && ulimit -Hn {hard}"))
        self.pid = json.loads((self.state / "daemon.lock").read_text())["pid"]
        self.tls = ssl.create_default_context(cafile=str(self.state / "tls/ca.pem"))
        self.app = self.run("app")

    def __exit__(self, *_):
        self.close_all()
        if not self.end():
            self.kill()

    def end(self):
        try:
            return self.cli("daemon", "stop").returncode == 0
        except subprocess.TimeoutExpired:
            return False

    def kill(self):
        # Every process of this check names its own folder on the command line.
        # `pkill` reads the folder as a pattern, and `TMPDIR` can hold any character.
        folder = re.sub(r"([][(){}.*+?^$|\\])", r"\\\1", f"{self.root}/")
        subprocess.run(["pkill", "-9", "-f", "--", folder], check=False)

    def cli(self, *args, limits=None, as_json=True, command=()):
        extra = ["--json"] if as_json else []
        # A shell sets the limits: Python code between fork and exec can hang in a program with threads.
        shell = ["sh", "-c", f'{limits} && exec "$@"', "sh"] if limits else []
        return subprocess.run([*shell, self.bdev, *map(str, args), "--state-dir", str(self.state) + "/", *extra, *command],
                              text=True, capture_output=True, timeout=30)

    def done(self, *args, **more):
        out = self.cli(*args, **more)
        assert out.returncode == 0, (args[:2], out.returncode, " ".join((out.stderr or out.stdout).split())[-300:])
        return out.stdout

    def run(self, name):
        repo = self.root / name
        repo.mkdir()
        (repo / "app.py").write_text(APP)
        subprocess.run(["git", "init", "-q", "-b", name, repo], check=True)
        subprocess.run(["git", "-C", repo, "-c", "user.name=t", "-c", "user.email=t@example.invalid", "commit", "-q",
                        "--allow-empty", "-m", "x"], check=True)
        return json.loads(self.done("run", "--cwd", repo, "--adapter", "custom",
                                    command=("--", "python3", "app.py", f"{self.root}/", name)))

    def limit_of(self, name):
        return int((self.root / f"limit-{name}").read_text())

    def service(self):
        return next(s for s in json.loads(self.done("status"))["services"] if s["service_id"] == self.app["service_id"])

    def open(self, path="/", kind="http", keep=False, limit=10):
        """Sends a request on a new connection. Returns the connection, and the status or how it ended."""
        url = urlsplit(self.app["https_url" if kind == "https" else "url"])
        conn = socket.create_connection(("127.0.0.1", url.port), timeout=limit)
        self.conns.append(conn)
        try:
            if kind == "https":
                conn = self.conns[-1] = self.tls.wrap_socket(conn, server_hostname=url.hostname)
            upgrade = ("Connection: Upgrade\r\nUpgrade: websocket\r\nSec-WebSocket-Version: 13\r\n"
                       "Sec-WebSocket-Key: dGhlIHNhbXBsZSBub25jZQ==\r\n")
            ask = upgrade if path in ("/ws", "/deaf") else "" if keep else "Connection: close\r\n"
            conn.sendall(f"GET {path} HTTP/1.1\r\nHost: {url.netloc}\r\n{ask}\r\n".encode())
            got = b""
            while b"\r\n\r\n" not in got or (path == "/" and not got.endswith(b"ok") and got[9:12] == b"200"):
                more = conn.recv(4096)
                if not more:
                    break
                got += more
            return conn, int(got[9:12]) if got else "closed"
        except (TimeoutError, socket.timeout):
            return conn, "no answer"
        except OSError:
            return conn, "closed"

    def close_all(self):
        for conn in self.conns:
            conn.close()
        self.conns.clear()

    def page(self, kind="http"):
        conn, got = self.open(kind=kind)
        conn.close()
        return got

    def fill(self, most):
        """Opens streams, half of them over HTTPS and some as WebSockets, until one is refused. Returns those that work."""
        streams = []
        while len(streams) < most:
            conn, got = self.open("/ws" if len(streams) % 5 == 4 else "/stream", "https" if len(streams) % 2 else "http")
            if got not in (200, 101):
                assert got == "closed", got
                break
            streams.append(conn)
        return streams

    def works(self, name):
        """Everything but new connections still works: status, a page's stream, and another app from run to start."""
        assert json.loads(self.done("status"))["services"], "no status"
        other = self.run(name)
        self.done("stop", other["preview_id"])
        self.done("start", other["preview_id"])
        now = self.service()
        assert now["ready"] and now["generation"] == self.app["generation"], (now["state"], now["failure"])

    def busy(self, seconds=2):
        """How much of one core the daemon takes."""
        begin, since = cpu_seconds(self.pid), time.monotonic()
        time.sleep(seconds)
        return (cpu_seconds(self.pid) - begin) / (time.monotonic() - since)

    def soon(self, what, limit=5):
        until = time.monotonic() + limit
        while (got := what()) != 200:
            assert time.monotonic() < until, got
            time.sleep(0.05)


def flows(conn):
    """Whether something new comes over a stream that has been open for a while."""
    conn.settimeout(5)
    conn.setblocking(False)
    try:
        while conn.recv(65536):
            pass
        return False
    except (BlockingIOError, ssl.SSLWantReadError):
        conn.settimeout(5)
        return len(conn.recv(10)) > 0


def ended(conn, limit=0.5):
    """Whether the daemon has closed this connection. Nothing else can come over it."""
    if not select.select([conn], [], [], limit)[0]:
        return False
    try:
        return conn.recv(1) == b""
    except OSError:
        return True


def raised(bdev, base):
    """A shell with 256 files: the daemon takes 1024, its apps see 1024, and far more than 119 connections work."""
    with Daemon(bdev, base, "raised", SMALL) as d:
        assert d.limit_of("app") == 1024, d.limit_of("app")
        streams = d.fill(1000)
        assert len(streams) == 416, len(streams)
        d.works("other")
        assert flows(streams[0])
        return f"the limit is 1024, {len(streams)} streams at once"


def kept(bdev, base):
    """A higher limit than 1024 stays as it is."""
    top = resource.getrlimit(NOFILE)[1]
    if top != resource.RLIM_INFINITY and top < 2000:
        raise Skipped(f"the hard limit here is {top}, and the case needs 2000", not os.environ.get("CI"))
    with Daemon(bdev, base, "kept", 2000) as d:
        assert d.limit_of("app") == 2000, d.limit_of("app")
        return "a limit of 2000 stays"


def endings(d):
    """Connections that end in every way a client or an app can end them."""
    url = urlsplit(d.app["url"])
    secure = urlsplit(d.app["https_url"])

    def raw(port, data, reset=False):
        with socket.create_connection(("127.0.0.1", port), timeout=5) as conn:
            if reset:
                conn.setsockopt(socket.SOL_SOCKET, socket.SO_LINGER, struct.pack("ii", 1, 0))
            conn.sendall(data)
            if not reset and data:
                conn.shutdown(socket.SHUT_WR)
                while conn.recv(4096):
                    pass

    def leave(path, kind, keep, reset=False):
        conn, got = d.open(path, kind, keep)
        if reset:
            conn.setsockopt(socket.SOL_SOCKET, socket.SO_LINGER, struct.pack("ii", 1, 0))
        conn.close()
        return got

    for kind in ("http", "https"):
        assert leave("/", kind, False) == 200
        assert leave("/", kind, True) == 200
        assert leave("/", kind, True, True) == 200
        assert leave("/stream", kind, False) == 200
        assert leave("/stream", kind, False, True) == 200
        assert leave("/ws", kind, False) == 101
        assert leave("/ws", kind, False, True) == 101
        assert leave("/reset", kind, False) == 502
    raw(url.port, b"")
    raw(url.port, b"GET / HTTP/1.1\r\nHo")
    raw(url.port, b"GET / HTTP/1.1\r\nHo", True)
    raw(url.port, b"nonsense\r\n\r\n")
    raw(url.port, b"GET / HTTP/1.1\r\nHost: nobody.bdev.localhost\r\n\r\n")
    raw(url.port, b"GET / HTTP/1.1\r\nHost: evil.example.com\r\n\r\n")
    raw(url.port, b"GET / HTTP/1.1\r\nX: " + b"x" * 70_000 + b"\r\n\r\n")
    raw(url.port, f"GET / HTTP/1.1\r\nHost: {url.netloc}\r\n\r\n".encode(), True)
    raw(url.port, f"GET /v1/health HTTP/1.1\r\nHost: bdev.localhost:{url.port}\r\n\r\n".encode())
    raw(url.port, f"POST /v1/services/run HTTP/1.1\r\nHost: bdev.localhost:{url.port}\r\nContent-Length: 9\r\n\r\n".encode())
    raw(secure.port, b"")
    raw(secure.port, b"GET / HTTP/1.1\r\n\r\n")
    raw(secure.port, bytes([22, 3, 1, 0, 200, 1]), True)


def full(bdev, base):
    """No limit to raise: 80 places, and after hundreds of ended connections still exactly 80."""
    with Daemon(bdev, base, "full", SMALL, SMALL) as d:
        assert d.limit_of("app") == SMALL
        for _ in range(8):
            endings(d)
        d.close_all()
        time.sleep(0.5)
        # Nothing holds a place now, except for what the daemon has not seen end yet.
        assert "OPEN_FILES_SHORT" not in d.done("status", as_json=False)
        streams = d.fill(1000)
        assert len(streams) == PLACES, len(streams)
        begin = time.monotonic()
        refused = [d.open(kind=kind)[1] for kind in ("http", "https") * 10]
        assert set(refused) == {"closed"} and time.monotonic() - begin < 5, refused
        said = d.done("status", as_json=False)
        assert "OPEN_FILES_SHORT" in said and "256 files" in said and ("open to '" + d.app["preview_id"]) in said, said
        inspected = json.loads(d.done("inspect", d.app["preview_id"]))["diagnostics"]
        assert [i["code"] for i in inspected] == ["OPEN_FILES_SHORT"], inspected
        assert set(json.loads(d.done("status"))) == {"schema", "daemon_id", "event_cursor", "services"}
        d.works("other")
        assert flows(streams[0])
        load = d.busy()
        assert load < 0.5, load
        d.close_all()
        d.soon(d.page)
        again = len(d.fill(1000))
        assert again == PLACES, again
        return f"{PLACES} places before and after, {load:.0%} of a core, status, run, stop and start work"


def reused(bdev, base):
    """Connections that wait for their next request make room, the one that has waited longest first. Closing one that
    uses TLS takes another way, and its place must be free at once too."""
    def one(kind):
        with Daemon(bdev, base, f"reused-{kind}", SMALL, SMALL) as d:
            idle = []
            for _ in range(PLACES):
                conn, got = d.open(kind=kind, keep=True)
                assert got == 200, (kind, got)
                idle.append(d.conns[-1])
            host = urlsplit(d.app["https_url" if kind == "https" else "url"]).netloc
            # The first one is used again, so the second has waited longest now.
            idle[0].sendall(f"GET / HTTP/1.1\r\nHost: {host}\r\n\r\n".encode())
            got = b""
            while not got.endswith(b"\r\n\r\nok"):
                more = idle[0].recv(4096)
                assert more, (kind, got)
                got += more
            assert not any(ended(conn, 0) for conn in idle), kind
            # A stream over a connection that was used before is no waiting connection.
            idle[4].sendall(f"GET /stream HTTP/1.1\r\nHost: {host}\r\n\r\n".encode())
            assert idle[4].recv(9) == b"HTTP/1.1 ", kind
            streams = [d.open("/stream", kind) for _ in range(3)]
            assert [got for _, got in streams] == [200] * 3, (kind, [got for _, got in streams])
            gone = [i for i, conn in enumerate(idle) if i != 4 and ended(conn, 0.02)]
            assert gone == [1, 2, 3], (kind, gone)
            assert "OPEN_FILES_SHORT" not in d.done("status", as_json=False), kind
            # Streams are never closed for others.
            streams += [d.open("/stream", kind) for _ in range(PLACES)]
            works = [conn for conn, got in streams if got == 200]
            assert len(works) == PLACES - 1 and flows(works[0]) and flows(idle[4]), (kind, len(works))
    with ThreadPoolExecutor(2) as pool:
        list(pool.map(one, ("http", "https")))
    return "1, 2 and 3 of 80 waiting connections made room for 3 streams, over HTTP and over HTTPS"


def silent(bdev, base):
    """Clients that never send anything can lose their places to others after 10 seconds."""
    with Daemon(bdev, base, "silent", SMALL, SMALL) as d:
        url = urlsplit(d.app["url"])
        quiet = [socket.create_connection(("127.0.0.1", url.port), timeout=5) for _ in range(PLACES)]
        d.conns += quiet
        time.sleep(0.3)
        assert d.page() == "closed"
        assert not ended(quiet[0], 0)
        time.sleep(10)
        assert d.page() == 200
        assert ended(quiet[0]) and not ended(quiet[-1], 0)
        return "80 silent clients made room after 10 seconds"


def left(bdev, base):
    """Silent streams of clients that have left make room for new connections. Nobody who is still there loses a place."""
    def one(kind):
        with Daemon(bdev, base, f"left-{kind}", SMALL, SMALL) as d:
            def quiet(how):
                conn, got = d.open("/quiet", kind)
                if got == "closed":
                    return conn, got
                if how == "reset":
                    conn.setsockopt(socket.SOL_SOCKET, socket.SO_LINGER, struct.pack("ii", 1, 0))
                elif how == "end":
                    # Only the sending side. For TLS this is what a client does that ends without a word.
                    socket.socket.shutdown(conn, socket.SHUT_WR)
                elif how == "tls end":
                    conn.settimeout(0)
                    try:
                        conn.unwrap()
                    except OSError:
                        pass  # It has sent its close message and does not wait for the other one.
                if how != "end" and how != "stay":
                    conn.close()
                return conn, got
            there = [d.open("/stream", kind)[0], d.open("/ws", kind)[0], quiet("stay")[0]]
            if kind == "http":
                # Its client has ended its side, and the app takes no notice. Over TLS an end without a word ends a WebSocket.
                there.append(d.open("/deaf")[0])
                there[-1].shutdown(socket.SHUT_WR)
            got = [quiet("reset")[1] for _ in range(PLACES + 40)]
            assert set(got) == {200}, (kind, "after a reset", got.index("closed"))
            begin = time.monotonic()
            waits = []
            for _ in range(2):
                waits.append(quiet("end")[0])
                time.sleep(0.1)
            # The rest of the resets make room for these. Then all places belong to clients that have only just ended.
            ways = ("leave", "tls end") if kind == "https" else ("leave",)
            got = [quiet(ways[i % len(ways)])[1] for i in range(PLACES)]
            assert got[-1] == "closed" and got.count(200) == PLACES - len(there) - len(waits), (kind, got.count(200))
            assert not any(ended(conn, 0) for conn in waits + there[2:]), (kind, "too early")
            assert time.monotonic() - begin < 9, (kind, "this machine is too slow for the case")
            time.sleep(10.5)
            more = [d.open("/stream", kind)]
            assert more[0][1] == 200 and ended(waits[0]) and not ended(waits[1], 0), (kind, "not the first one")
            more.append(d.open("/stream", kind))
            assert more[1][1] == 200 and ended(waits[1]), (kind, "not the second one")
            for i in range(20):
                assert quiet(ways[i % len(ways)])[1] == 200 and d.page(kind) == 200, (kind, i)
            assert flows(there[0]) and all(flows(conn) for conn, _ in more), kind
            assert not any(ended(conn, 0) for conn in there[1:]), (kind, "somebody who was there")
    with ThreadPoolExecutor(2) as pool:
        list(pool.map(one, ("http", "https")))
    return "streams that were left made room, over HTTP and over HTTPS, and nobody lost a place who was there"


def starting(bdev, base):
    """Requests that wait for a start take half of the places at most, over HTTP and HTTPS together. The others still serve
    an app that runs. A client that leaves and a start that ends make room for the next one."""
    with Daemon(bdev, base, "starting", SMALL, SMALL) as d, ThreadPoolExecutor(2) as pool:
        names = ("first", "second")
        for name in names:
            (d.root / f"hold-{name}").touch()
        runs = [pool.submit(d.run, name) for name in names]
        try:
            until, apps = time.monotonic() + 10, []
            while len(apps) < 2:
                assert time.monotonic() < until, "the apps do not start"
                time.sleep(0.05)
                now = json.loads(d.done("status"))["services"]
                apps = [s for name in names for s in now if s["state"] == "starting" and s["worktree_path"].endswith(f"/{name}")]

            def ask(app, kind):
                url = urlsplit(app["https_url" if kind == "https" else "url"])
                conn = socket.create_connection(("127.0.0.1", url.port), timeout=10)
                d.conns.append(conn)
                if kind == "https":
                    conn = d.conns[-1] = d.tls.wrap_socket(conn, server_hostname=url.hostname)
                conn.sendall(f"GET / HTTP/1.1\r\nHost: {url.netloc}\r\nConnection: close\r\n\r\n".encode())
                return conn

            def answer(conn):
                got = b""
                while more := conn.recv(4096):
                    got += more
                return got

            def answered(conns, limit=0.5):
                # `select` cannot take file numbers above 1023, and other cases run beside this one.
                poll = select.poll()
                for conn in conns:
                    poll.register(conn, select.POLLIN)
                return bool(poll.poll(limit * 1000))

            def refused(conn):
                assert answered([conn], 5), "it waits, but should be refused"
                got = answer(conn)
                assert got.startswith(b"HTTP/1.1 503 ") and b"DAEMON_BUSY" in got and b"Retry-After: 1\r\n" in got, got
                return True

            def next_waits():
                """A new request waits once there is room."""
                end = time.monotonic() + 5
                while answered([conn := ask(apps[1], "http")]):
                    assert refused(conn) and time.monotonic() < end, "no room"
                    conn.close()
                    time.sleep(0.02)
                return conn

            half = PLACES // 2
            asked = [(app, ask(app, kind)) for _ in range(half // 4) for kind in ("http", "https") for app in apps]
            waits = [conn for _, conn in asked]
            assert not answered(waits), "one of the first 40 does not wait"
            assert all(refused(ask(apps[0], kind)) for kind in ("http", "https"))
            pages = [d.page(kind) for kind in ("http", "https") * 10]
            assert set(pages) == {200}, pages
            # Not only one after the other: the other half of the places is free for apps that run.
            streams = [d.open("/stream", kind) for kind in ("http", "https") * (half // 2)]
            assert [got for _, got in streams] == [200] * half, [got for _, got in streams]
            for conn, _ in streams:
                conn.close()
            assert not answered(waits, 0), "one of the 40 no longer waits"
            waits[1].close()  # The first one that waits for the second app.
            again = next_waits()
            assert refused(ask(apps[1], "https"))
            (d.root / "hold-first").unlink()
            got = [answer(conn) for app, conn in asked if app is apps[0]]
            assert all(text.endswith(b"ok") for text in got), got
            more = next_waits()
        finally:
            for name in names:
                (d.root / f"hold-{name}").unlink(missing_ok=True)
        rest = [conn for app, conn in asked[2:] if app is apps[1]] + [again, more]
        got = [answer(conn) for conn in rest]
        assert all(text.endswith(b"ok") for text in got), got
        assert all(run.result()["ready"] for run in runs)
        return f"{half} of {PLACES} places wait at most, and an app that runs still has the others"


def failing(bdev, base):
    """Accepts fail while clients wait: nothing spins, and everything works again once files are free."""
    if not hasattr(resource, "prlimit"):
        raise Skipped("only Linux can take files away from a running daemon", sys.platform == "darwin")
    with Daemon(bdev, base, "failing", SMALL, SMALL) as d:
        before = resource.prlimit(d.pid, NOFILE, (3, SMALL))
        for name in ("url", "https_url"):
            d.conns.append(socket.create_connection(("127.0.0.1", urlsplit(d.app[name]).port), timeout=5))
        path = json.loads((d.state / "discovery.json").read_text())["control_socket"]
        control = socket.socket(socket.AF_UNIX)
        control.connect(path)
        d.conns.append(control)
        load = d.busy(3)
        resource.prlimit(d.pid, NOFILE, before)
        assert load < 0.5, load
        d.soon(d.page, 10)
        d.works("other")
        assert "OPEN_FILES_SHORT" in d.done("status", as_json=False)
        return f"{load:.0%} of a core while accepts failed"


def tiny(bdev, base):
    """The daemon starts and serves an app with very few files."""
    def one(limit):
        with Daemon(bdev, base, f"tiny{limit}", limit, limit) as d:
            assert (d.page(), d.page("https")) == (200, 200)
            open_at_once = len(d.fill(1000))
            assert open_at_once >= 1
            d.works("other")
            return f"{open_at_once} with {limit}"
    with ThreadPoolExecutor(3) as pool:
        return "connections at once: " + ", ".join(pool.map(one, (200, 128, 64)))


CASES = {case.__name__: case for case in (raised, kept, full, reused, silent, left, starting, failing, tiny)}


def main():
    if not ssl.HAS_TLSv1_3:
        sys.exit(f"error: this script needs a Python whose ssl module speaks TLS 1.3. {sys.executable} ({sys.version.split()[0]}, "
                 f"{ssl.OPENSSL_VERSION}) does not. Apple's own python3 is one of these. Use Python 3.7 or newer with OpenSSL 1.1.1 or newer.")
    bdev = str(Path(sys.argv[1]).resolve())
    top = resource.getrlimit(NOFILE)[1]
    resource.setrlimit(NOFILE, (8192 if top == resource.RLIM_INFINITY else min(8192, top), top))
    wanted = sys.argv[2:] or list(CASES)
    passed = skipped = failed = 0
    with tempfile.TemporaryDirectory(prefix="bdev-files-") as base, ThreadPoolExecutor(4) as pool:
        jobs = [(name, pool.submit(CASES[name], bdev, str(Path(base).resolve()))) for name in wanted]
        for name, job in jobs:
            try:
                print(f"PASS {name}: {job.result()}", flush=True)
                passed += 1
            except Skipped as why:
                skipped, failed = skipped + why.allowed, failed + (not why.allowed)
                print("SKIP" if why.allowed else "FAIL skipped", f"{name}: {why}", flush=True)
            except Exception as error:  # Every other case still counts.
                failed += 1
                print(f"FAIL {name}: {type(error).__name__}: {str(error)[:400]}", flush=True)
        print(f"{passed} passed, {skipped} skipped, {failed} failed", flush=True)
    sys.exit(1 if failed else 0)


if __name__ == "__main__":
    main()

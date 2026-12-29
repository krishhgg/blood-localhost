"""Exercise checkout identity with real Git metadata and an absolute-path server."""

from concurrent.futures import ThreadPoolExecutor
from http.client import HTTPConnection
import json
import os
from pathlib import Path
import signal
import socket
import subprocess
import sys
import time
from urllib.parse import urlsplit


def verify(binary, state, repo):
    def git(*args):
        subprocess.run(["git", "-C", repo, *args], check=True, timeout=10)

    def cli(*args, command=()):
        proc = subprocess.run([binary, *args, "--state-dir", state, "--json", *command],
                              text=True, capture_output=True, timeout=30)
        assert proc.returncode == 0 and not proc.stderr, proc
        return json.loads(proc.stdout)

    hits = repo.parent / "upstream-hits"
    hits.touch()
    (repo / "marker").write_text("main")
    (repo / "app.py").write_text("""
import http.server, json, os, socketserver, sys
from pathlib import Path
root = Path.cwd()
def record_pid(path):
    # Renamed into place, so a reader never sees the file before its content.
    part = path.with_name(path.name + ".part")
    part.write_text(str(os.getpid()))
    part.replace(path)
class App(http.server.BaseHTTPRequestHandler):
    def do_GET(self):
        if self.path == "/" and len(sys.argv) == 3:
            gate = Path(sys.argv[2])
            if gate.exists():
                record_pid(gate.with_suffix(".waiting"))
                self.send_error(503)
                return
            if gate.with_suffix(".waiting").exists():
                record_pid(gate.with_suffix(".released"))
        if self.path != "/":
            with open(sys.argv[1], "a") as out:
                print(os.getpid(), self.command, self.path, file=out)
        body = json.dumps([os.getpid(), (root / "marker").read_text()]).encode()
        self.send_response(200)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)
    do_POST = do_GET

# HTTPServer looks up its own name between bind and listen. That can outlast the readiness deadline.
http.server.HTTPServer.server_bind = socketserver.TCPServer.server_bind

if (root / "shared-port").exists():
    # Each child opens its own socket. The replacement listens before the old one exits.
    import signal, socket, time
    def worker():
        pid = os.fork()
        if pid:
            return pid
        server = http.server.HTTPServer(("127.0.0.1", int(os.environ["PORT"])), App, bind_and_activate=False)
        server.socket.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEPORT, 1)
        server.server_bind()
        server.server_activate()
        (root / f"listening-{os.getpid()}").touch()
        server.serve_forever()
    pid = worker()
    while not (root / "swap").exists():
        time.sleep(.01)
    replacement = worker()
    while not (root / f"listening-{replacement}").exists():
        time.sleep(.01)
    os.kill(pid, signal.SIGKILL)
    os.waitpid(pid, 0)
    (root / "swapped").write_text(str(replacement))
    os.waitpid(replacement, 0)
    sys.exit()

server = http.server.HTTPServer(("127.0.0.1", int(os.environ["PORT"])), App)
if (root / "workers").exists():
    # The parent only owns the socket. Short-lived children answer requests.
    import time
    while True:
        while len(alive := {p for p in globals().get("alive", set()) if os.waitpid(p, os.WNOHANG) == (0, 0)}) < 4:
            pid = os.fork()
            if not pid:
                for _ in range(4):
                    server.handle_request()
                os._exit(0)
            alive.add(pid)
        time.sleep(.005)
elif not (root / "handover").exists():
    server.serve_forever()
else:
    import time
    server.timeout = .005
    while not (root / "pause").exists():
        server.handle_request()
    server.server_close()
    (root / "paused").touch()
    deadline = time.monotonic() + 15
    while not (root / "finish").exists() and time.monotonic() < deadline:
        time.sleep(.01)
""")
    (repo / "app").mkdir()
    (repo / "app/marker").write_text("main")
    (repo / "app/app.py").write_bytes((repo / "app.py").read_bytes())
    git("add", "marker", "app.py", "app")
    git("commit", "-qm", "Add checkout fixture")

    def launch(path):
        return cli("run", "--cwd", path, "--adapter", "custom",
                   command=("--", "python3", "-u", "app.py", hits))

    def add(path, branch):
        git("worktree", "add", "-q", "-b", branch, path)
        (path / "marker").write_text(branch)
        (path / "app/marker").write_text(branch)

    def events_since(cursor):
        sock = json.loads((state / "discovery.json").read_text())["control_socket"]
        return subprocess.check_output([
            "curl", "--silent", "--show-error", "--fail", "--noproxy", "*", "--max-time", "5",
            "--unix-socket", sock, f"http://localhost/v1/events?follow=false&since={cursor}",
        ], text=True)

    def projection(service, path, ready, unavailable=False):
        def durable():
            return [(f.stat().st_mtime_ns, f.read_bytes()) for f in (state / "state.json", state / "journal.jsonl")]

        before = durable()
        cursor = None
        for command in ("list", "status"):
            view = cli(command)
            snap = next(s for s in view["services"] if s["preview_id"] == service["preview_id"])
            assert Path(snap["worktree_path"]) == path.resolve()
            assert snap["url"] == service["url"] and snap["host"] == service["host"]
            assert snap["process"]["pid"] == service["process"]["pid"]
            assert snap["ready"] is ready and (snap["state"] == "ready") is ready
            assert bool(snap["readiness"]) is ready
            if unavailable:
                assert snap["failure"]["code"] == "WORKTREE_METADATA_UNAVAILABLE"
            if cursor is None:
                cursor = view["event_cursor"]
            assert view["event_cursor"] == cursor, f"events after cursor {cursor}:\n{events_since(cursor)}"
        after = durable()
        if after != before:
            old, new = before[1][1], after[1][1]
            if new == old:
                change = "the journal has the same content, so state.json or only a file time changed"
            elif new.startswith(old):
                change = f"added to the journal: {new[len(old):].decode(errors='replace')!r}"
            else:
                change = "the journal was rewritten"
            raise AssertionError(f"read-only projection changed durable state: {change}")

    def get(svc, expected, method="GET", tls=False, upgrade=False):
        url = urlsplit(svc["https_url" if tls else "url"])
        before = hits.read_bytes()
        headers = {"Host": url.netloc}
        if upgrade:
            headers.update({"Connection": "Upgrade", "Upgrade": "websocket",
                            "Sec-WebSocket-Version": "13", "Sec-WebSocket-Key": "dGhlIHNhbXBsZSBub25jZQ=="})
        if tls:
            result = subprocess.check_output([
                "curl", "--silent", "--show-error", "--noproxy", "*", "--max-time", "5",
                "--resolve", f"{url.hostname}:{url.port}:[::1]", "--cacert", state / "tls/ca.pem",
                "--write-out", "%{http_code}", svc["https_url"] + "/content",
            ])
            status, body = int(result[-3:]), json.loads(result[:-3])
        else:
            client = HTTPConnection("127.0.0.1", url.port, timeout=5)
            try:
                client.request(method, "/content", headers=headers, body=b"once" if method == "POST" else None)
                response = client.getresponse()
                status, body = response.status, json.load(response)
            finally:
                client.close()
        assert status == expected, (status, body)
        if expected != 200:
            assert hits.read_bytes() == before, "unexpected upstream request"
            if expected == 410:
                assert body["error"]["code"] == "WORKTREE_REMOVED"
        return body

    def wait_until(predicate):
        deadline = time.monotonic() + 10
        while not predicate():
            assert time.monotonic() < deadline, "timed out waiting for lifecycle transition"
            time.sleep(0.05)

    def exited(pid):
        try:
            os.kill(pid, 0)
        except ProcessLookupError:
            return True
        return False

    def crash_restart():
        pid = json.loads((state / "daemon.lock").read_text())["pid"]
        assert pid > 1
        os.kill(pid, signal.SIGKILL)
        wait_until(lambda: exited(pid))
        cli("daemon", "start", "--tls")
        wait_until(lambda: any(s["preview_id"] == main["preview_id"] and s["ready"]
                               for s in cli("status")["services"]))
        assert get(main, 200) == [main["process"]["pid"], "main"]

    cli("daemon", "start", "--tls")
    main = launch(repo)
    # The process uses a nested cwd. Inspect the moved branch before any
    # mutating resolve or preview traffic has reconciled the durable registry.
    nested = repo.with_name("nested-original")
    relocated = repo.with_name("nested-relocated")
    add(nested, "nested")
    service = launch(nested / "app")
    projection(service, nested, True)
    git("worktree", "move", nested, relocated)
    add(nested, "different")
    projection(service, relocated, False)
    get(service, 503)
    restarted = cli("start", service["preview_id"])
    assert restarted["url"] == service["url"]
    assert get(service, 200) == [restarted["process"]["pid"], "nested"]
    projection(restarted, relocated, True)
    cli("stop", service["preview_id"])
    print("PASS read-only list and status follow the projected checkout and relative cwd")

    # Hold the surviving child's probe at 503 until its launch path has
    # been reused. The old child can still answer 200 from the wrong files.
    gate = repo.parent / "probe-gate"
    pending = repo.with_name("pending")
    destination = repo.with_name("after-probe")
    add(pending, "pending")
    adopted = cli("run", "--cwd", pending, "--adapter", "custom", "--ready-timeout-ms", "15000",
                  command=("--", "python3", "-u", "app.py", hits, gate))
    original_pid = adopted["process"]["pid"]
    assert get(adopted, 200) == [original_pid, "pending"]
    gate.touch()
    crash_restart()
    wait_until(lambda: gate.with_suffix(".waiting").exists())
    assert int(gate.with_suffix(".waiting").read_text()) == original_pid
    git("worktree", "move", pending, destination)
    add(pending, "pending-replacement")
    moved = cli("resolve", adopted["preview_id"])
    assert Path(moved["worktree_path"]) == destination.resolve() and not moved["ready"]
    gate.unlink()
    wait_until(lambda: gate.with_suffix(".released").exists())
    assert int(gate.with_suffix(".released").read_text()) == original_pid
    projection(adopted, destination, False)
    get(adopted, 503)
    get(adopted, 503, method="POST")
    get(adopted, 503, tls=True)

    def ready_events():
        return [json.loads(line[6:]) for frame in events_since(0).split("\n\n") if "event: service.ready\n" in frame
                for line in frame.splitlines() if line.startswith("data: ")]

    events = ready_events()
    assert any(e["service_id"] == main["service_id"] for e in events)
    assert not any(e["service_id"] == adopted["service_id"] for e in events)
    replacement = cli("start", adopted["preview_id"])
    assert replacement["url"] == adopted["url"] and replacement["process"]["pid"] != original_pid
    assert get(adopted, 200) == [replacement["process"]["pid"], "pending"]
    ready = [e for e in ready_events() if e["service_id"] == adopted["service_id"]]
    assert len(ready) == 1 and ready[0]["process"]["pid"] == replacement["process"]["pid"]
    wait_until(lambda: exited(original_pid))
    cli("stop", adopted["preview_id"])
    print("PASS move during adoption blocks stale events and traffic until a matching restart")

    # Transfer the port while both the original PID and checkout stay live.
    # Record raw traffic, including an incomplete HTTP request, at the new socket.
    handover = repo.with_name("handover")
    add(handover, "handover")
    (handover / "handover").touch()
    owner = launch(handover)
    original_pid = owner["process"]["pid"]
    assert get(owner, 200, method="POST") == [original_pid, "handover"]
    port = cli("inspect", owner["preview_id"])["endpoint"]["port"]
    try:
        with socket.socket() as other:
            other.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
            (handover / "pause").touch()
            wait_until((handover / "paused").exists)
            get(owner, 503)
            other.bind(("127.0.0.1", port))
            other.listen()
            assert not exited(original_pid)
            get(owner, 503, method="POST")
            get(owner, 503, tls=True)
            assert get(main, 200) == [main["process"]["pid"], "main"]
            assert not exited(original_pid)
            other.setblocking(False)
            while True:
                try:
                    conn, _ = other.accept()
                except BlockingIOError:
                    break
                with conn:
                    conn.settimeout(1)
                    assert conn.recv(1) == b"", "replacement received request bytes"
    finally:
        (handover / "finish").touch()
    # A quarantined child may stay a zombie until its daemon stops.
    wait_until(lambda: subprocess.run(["ps", "-o", "stat=", "-p", str(original_pid)],
                                      text=True, capture_output=True).stdout.strip()[:1] in ("", "Z"))
    print("PASS listener handover refuses stale writes while the original checkout and PID stay live")

    # Real dev servers sit behind a wrapper and recycle workers. Neither may
    # look like a lost listener or a new launch to requests already in flight.
    pool = repo.with_name("pool")
    add(pool, "pool")
    (pool / "workers").touch()
    workers = cli("run", "--cwd", pool, "--adapter", "custom",
                  command=("--", "python3", "-c",
                           "import subprocess, sys; sys.exit(subprocess.call([sys.executable, '-u', 'app.py', sys.argv[1]]))",
                           hits))
    with ThreadPoolExecutor(12) as threads:
        served = list(threads.map(lambda _: get(workers, 200), range(240)))
    pids = {pid for pid, _ in served}
    assert len(pids) > 8 and workers["process"]["pid"] not in pids
    cli("stop", workers["preview_id"])
    print(f"PASS 240 concurrent requests reach {len(pids)} recycled worker processes behind a wrapper")

    # Every listener change must send the request back through the full check.
    for family, address in ((socket.AF_INET, "127.0.0.1"), (socket.AF_INET6, "::1")):
        name = f"shared-port-{family.name[3:].lower()}"
        shared = repo.with_name(name)
        add(shared, name)
        (shared / "shared-port").touch()
        owner = launch(shared)
        port = cli("inspect", owner["preview_id"])["endpoint"]["port"]
        first = get(owner, 200)
        assert get(owner, 200) == first and first[0] != owner["process"]["pid"]
        (shared / "swap").touch()
        wait_until((shared / "swapped").exists)
        replacement_pid = int((shared / "swapped").read_text())
        assert replacement_pid != first[0]
        for _ in range(2):
            assert get(owner, 200, method="POST") == [replacement_pid, name]
        with socket.socket(family) as other:
            other.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEPORT, 1)
            if family == socket.AF_INET6:
                other.setsockopt(socket.IPPROTO_IPV6, socket.IPV6_V6ONLY, 1)
            other.bind((address, port))
            other.listen()
            get(owner, 503, method="POST")
            get(owner, 503, tls=True)
            assert get(main, 200) == [main["process"]["pid"], "main"]
            other.settimeout(.2)
            try:
                conn, _ = other.accept()
            except (TimeoutError, socket.timeout):
                pass
            else:
                with conn:
                    conn.settimeout(1)
                    assert conn.recv(1) == b"", "joined listener received request bytes"
        # Its recovery saves an event, so let it finish before the next part looks at the files.
        wait_until(lambda: any(snap["preview_id"] == owner["preview_id"] and snap["ready"]
                               for snap in cli("status")["services"]))
        # The next inspection also saves the replacement worker, which could fall into that part.
        cli("stop", owner["preview_id"])
    print("PASS a replaced worker socket is accepted and a listener joining the port is refused")

    linked = repo.with_name("live-linked")
    add(linked, "original")
    old = launch(linked)
    pid = old["process"]["pid"]
    assert get(old, 200) == [pid, "original"]
    admin = Path((linked / ".git").read_text().strip().split(": ", 1)[1])
    for path in (admin / "blood-localhost-worktree-id", admin / "gitdir", linked / ".git"):
        backup = path.with_name(path.name + ".backup")
        path.rename(backup)
        try:
            os.mkfifo(path)
            projection(old, linked, False, unavailable=True)
            error = get(old, 503)
            assert error["error"]["code"] == "WORKTREE_METADATA_UNAVAILABLE"
            path.unlink()
            path.write_bytes(b"x" * 8193)
            projection(old, linked, False, unavailable=True)
            get(old, 503, method="POST")
        finally:
            backup.replace(path)
        projection(old, linked, True)
        assert get(old, 200) == [pid, "original"]
    print("PASS nonregular and oversized metadata refuse traffic and recover on the same PID")

    resumed = old
    for index in range(2):
        moved = repo.with_name(f"moved-{index}")
        git("worktree", "move", linked, moved)
        add(linked, f"reused-{index}")
        projection(resumed, moved, False)
        if index == 0:
            get(old, 503)
        current = cli("resolve", old["preview_id"])
        assert Path(current["worktree_path"]) == moved.resolve() and not current["ready"]
        for key in ("preview_id", "worktree_id", "host", "url", "https_url"):
            assert current[key] == old[key]
        if index == 1:
            crash_restart()
        get(old, 503, method="POST")
        get(old, 503, tls=True)
        resumed = cli("start", old["preview_id"])
        assert resumed["url"] == old["url"] and resumed["process"]["pid"] != pid
        pid = resumed["process"]["pid"]
        assert get(old, 200) == [pid, "original"]
        linked = moved
    print("PASS proxy-first and resolve-first moves, path reuse, crash adoption and restart")

    port = cli("inspect", old["preview_id"])["endpoint"]["port"]
    git("worktree", "remove", "--force", linked)
    add(linked, "replacement")
    get(old, 410, method="POST")
    get(old, 410, upgrade=True)
    get(old, 410, tls=True)
    assert get(main, 200) == [main["process"]["pid"], "main"]
    wait_until(lambda: exited(pid))
    with socket.socket() as foreign:
        foreign.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        foreign.bind(("127.0.0.1", port))
        foreign.listen()
        get(old, 410)
        foreign.setblocking(False)
        try:
            foreign.accept()
        except BlockingIOError:
            pass
        else:
            raise AssertionError("old port received traffic")
    replacement = launch(linked)
    for key in ("worktree_id", "preview_id", "host"):
        assert old[key] != replacement[key]
    assert get(replacement, 200)[1] == "replacement"
    git("worktree", "remove", "--force", linked)
    get(replacement, 410, upgrade=True)
    crash_restart()
    get(old, 410)
    get(replacement, 410)
    wait_until(lambda: exited(replacement["process"]["pid"]))
    cli("daemon", "stop")
    print("PASS removed and replaced previews, writes, upgrades, foreign port reuse and durable tombstones")


def end(binary, state):
    """End the daemon and its apps, also after a failure or Ctrl-C."""
    # A daemon that was killed left its apps behind. A new one takes them over, and its stop ends them.
    for action in ("start", "stop"):
        subprocess.run([binary, "daemon", action, "--state-dir", state], capture_output=True, timeout=90)


if __name__ == "__main__":
    try:
        verify(sys.argv[1], Path(sys.argv[2]), Path(sys.argv[3]))
    finally:
        end(sys.argv[1], sys.argv[2])

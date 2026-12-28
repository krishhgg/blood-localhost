"""Exercise checkout identity with real Git metadata and an absolute-path server."""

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
        assert proc.returncode == 0 and not proc.stderr, proc.stderr
        return json.loads(proc.stdout)

    hits = repo.parent / "upstream-hits"
    hits.touch()
    (repo / "marker").write_text("main")
    (repo / "app.py").write_text("""
import http.server, json, os, sys
from pathlib import Path
root = Path.cwd()
class App(http.server.BaseHTTPRequestHandler):
    def do_GET(self):
        if self.path != "/":
            with open(sys.argv[1], "a") as out:
                print(os.getpid(), self.command, self.path, file=out)
        body = json.dumps([os.getpid(), (root / "marker").read_text()]).encode()
        self.send_response(200)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)
    do_POST = do_GET

http.server.HTTPServer(("127.0.0.1", int(os.environ["PORT"])), App).serve_forever()
""")
    git("add", "marker", "app.py")
    git("commit", "-qm", "Add checkout fixture")

    def launch(path):
        return cli("run", "--cwd", path, "--adapter", "custom",
                   command=("--", "python3", "-u", "app.py", hits))

    def add(path, branch):
        git("worktree", "add", "-q", "-b", branch, path)
        (path / "marker").write_text(branch)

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
            error = get(old, 503)
            assert error["error"]["code"] == "WORKTREE_METADATA_UNAVAILABLE"
            path.unlink()
            path.write_bytes(b"x" * 8193)
            get(old, 503, method="POST")
        finally:
            backup.replace(path)
        assert get(old, 200) == [pid, "original"]
    print("PASS nonregular and oversized metadata refuse traffic and recover on the same PID")

    for index in range(2):
        moved = repo.with_name(f"moved-{index}")
        git("worktree", "move", linked, moved)
        add(linked, f"reused-{index}")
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


if __name__ == "__main__":
    verify(sys.argv[1], Path(sys.argv[2]), Path(sys.argv[3]))

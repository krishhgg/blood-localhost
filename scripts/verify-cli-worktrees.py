"""Check caller-relative launches, guarded removal and nonmutating preview reads."""

import json
import os
import subprocess
import sys
from http.client import HTTPConnection
from pathlib import Path
from tempfile import TemporaryDirectory
from urllib.parse import urlsplit


def verify(binary, root):
    main = root / "main"
    feature = root / "feature"
    sibling = root / "sibling"
    state = root / "state"

    def git(*args):
        subprocess.run(["git", *args], cwd=root, check=True, timeout=10)

    def cli(cwd, *args, command=(), error=None):
        result = subprocess.run(
            [binary, *args, "--state-dir", state, "--json", *command],
            cwd=cwd, text=True, capture_output=True, timeout=30,
        )
        if error:
            assert result.returncode != 0, result.stdout
            assert json.loads(result.stderr or result.stdout)["error"]["code"] == error, result
            return
        assert result.returncode == 0 and not result.stderr, result
        return json.loads(result.stdout)

    def files():
        return [(f.stat().st_mtime_ns, f.read_bytes())
                for f in (state / "state.json", state / "journal.jsonl")]

    def launch(cwd):
        return cli(cwd, "run", "--cwd", ".", "--adapter", "custom",
                   command=("--", "python3", "-u", "app.py"))

    def check_preview(service, expected):
        assert Path(service["worktree_path"]) == expected
        url = urlsplit(service["url"])
        conn = HTTPConnection("127.0.0.1", url.port, timeout=5)
        try:
            conn.request("GET", "/view", headers={"Host": url.netloc})
            response = conn.getresponse()
            assert response.status == 200, response.status
            assert json.loads(response.read()) == [expected.name, service["process"]["pid"]]
        finally:
            conn.close()

    git("init", "-q", "-b", "main", main)
    (main / "app.py").write_text("""
import http.server, json, os, socketserver
from pathlib import Path

marker = Path.cwd().name

class App(http.server.BaseHTTPRequestHandler):
    def do_GET(self):
        body = json.dumps([marker, os.getpid()]).encode()
        self.send_response(200)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

# HTTPServer looks up its own name between bind and listen. That can outlast the readiness deadline.
http.server.HTTPServer.server_bind = socketserver.TCPServer.server_bind
http.server.HTTPServer(("127.0.0.1", int(os.environ["PORT"])), App).serve_forever()
""")
    git("-C", main, "add", "app.py")
    git("-C", main, "-c", "user.name=Fixture", "-c", "user.email=test@example.invalid",
        "commit", "-qm", "Add app")
    for branch in (feature, sibling):
        git("-C", main, "worktree", "add", "-q", "-b", branch.name, branch)

    offline = cli(main, "register", "--path", ".")
    target = offline["preview_id"]
    generation = int(offline["generation"])
    before = files()
    cli(main, "remove", target, "--generation", str(generation + 1), error="GENERATION_CONFLICT")
    assert files() == before
    cli(main, "remove", target, "--process-id", "999999", error="PROCESS_ID_CONFLICT")
    assert files() == before
    assert cli(main, "remove", target, "--generation", str(generation))["state"] == "removed"
    print("PASS standalone remove checks both guards before writing and accepts a matching generation")

    state = root / "live"
    cli(main, "daemon", "start")
    try:
        check_preview(launch(feature), feature)
        other = launch(sibling)
        check_preview(other, sibling)
        print("PASS relative run uses the invoking checkout and serves its own marker and PID")

        sock = json.loads((state / "discovery.json").read_text())["control_socket"]
        ident = other["preview_id"]
        git("-C", main, "worktree", "move", feature, root / "moved")
        before = files()
        cursor = cli(main, "list")["event_cursor"]
        assert cli(main, "inspect", ident)["service"]["preview_id"] == ident
        assert files() == before
        cli(main, "logs", ident)
        assert files() == before
        data = subprocess.check_output([
            "curl", "-fsS", "--max-time", "5", "--unix-socket", sock,
            "http://localhost/v1/diagnostics?target=" + ident,
        ])
        assert json.loads(data)["event_cursor"] == cursor
        assert cli(main, "list")["event_cursor"] == cursor and files() == before
        check_preview(other, sibling)
        print("PASS inspect, logs and targeted diagnostics preserve the journal, snapshot and cursor")
    finally:
        cli(main, "daemon", "stop")


if __name__ == "__main__":
    with TemporaryDirectory(prefix="bdev-cli-", dir="/tmp") as directory:
        verify(Path(sys.argv[1]).resolve(), Path(directory).resolve())

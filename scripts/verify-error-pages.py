#!/usr/bin/env python3
"""Checks what a browser and a program see when a real daemon cannot show a preview: the browser gets a short page, the
program the JSON with the same facts. Answers of the app itself stay as they are. Takes a few seconds.

Usage: verify-error-pages.py <bdev>
"""

import html
import http.client
import json
import signal
import subprocess
import sys
import tempfile
from pathlib import Path
from urllib.parse import urlsplit

BROWSER = "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8"
APP = """import http.server, os, sys
class App(http.server.BaseHTTPRequestHandler):
    def do_GET(self):
        body = b'{"from":"the app"}'
        self.send_response(500 if self.path == "/broken" else 200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)
    def log_message(self, *args):
        pass
if sys.argv[1] == "fails":
    sys.exit("no <database> here")
http.server.HTTPServer.server_bind = __import__("socketserver").TCPServer.server_bind
http.server.HTTPServer(("127.0.0.1", int(os.environ["PORT"])), App).serve_forever()
"""


def main(bdev, home):
    state = home / "state"

    def cli(*args):
        return subprocess.run([bdev, *map(str, args), "--state-dir", state], text=True, capture_output=True, timeout=60)

    def preview(name, kind):
        repo = home / name
        repo.mkdir()
        (repo / "app.py").write_text(APP)
        subprocess.run(["git", "init", "-q", "-b", "main", repo], check=True)
        subprocess.run(["git", "-C", repo, "-c", "user.name=t", "-c", "user.email=t@example.invalid", "commit", "-q",
                        "--allow-empty", "-m", "x"], check=True)
        ran = subprocess.run([bdev, "run", "--cwd", repo, "--adapter", "custom", "--state-dir", state, "--json", "--",
                              "python3", "app.py", kind], text=True, capture_output=True, timeout=60)
        assert ran.returncode == (1 if kind == "fails" else 0), (ran.stdout, ran.stderr)
        return json.loads(ran.stdout)

    def ask(host, accept, path="/", claimed=None):
        port = urlsplit(json.loads((state / "discovery.json").read_text())["ui_url"]).port
        conn = http.client.HTTPConnection("127.0.0.1", port, timeout=20)
        conn.request("GET", path, headers={"Host": f"{host}:{claimed or port}", **({"Accept": accept} if accept else {})})
        reply = conn.getresponse()
        return reply.status, reply.headers, reply.read().decode()

    def check(host, status, code, claimed=None):
        plain = ask(host, None, claimed=claimed)
        assert plain[0] == status and plain[1]["Content-Type"] == "application/json", plain
        facts = json.loads(plain[2])
        assert facts["error"]["code"] == code, facts
        for accept in ("*/*", "application/json, text/plain, */*"):
            assert json.loads(ask(host, accept, claimed=claimed)[2]) == facts, accept
        got, headers, page = ask(host, BROWSER, claimed=claimed)
        assert got == status and headers["Content-Type"] == "text/html; charset=utf-8", (got, headers.items(), page)
        assert "default-src 'none'" in headers["Content-Security-Policy"] and headers["Cache-Control"] == "no-store"
        texts = [facts["error"][key] for key in ("code", "message", "hint")]
        if facts.get("failure"):
            texts += [facts["failure"]["code"], facts["failure"]["message"]]
        for text in filter(None, texts):
            assert html.escape(text).replace("&#x27;", "&#39;") in page, (text, page)
        assert "<database>" not in page, page
        print(f"PASS {status} {code}: a page for a browser, the same JSON for the others", flush=True)

    try:
        app, failed = preview("app", "works"), preview("failed", "fails")
        assert app["ready"] and failed["state"] == "failed", (app, failed)
        for path, status in (("/", 200), ("/broken", 500)):
            got = ask(app["host"], BROWSER, path)
            assert (got[0], got[2]) == (status, '{"from":"the app"}'), got
        print("PASS the app's own answers stay as they are", flush=True)
        check(failed["host"], 503, "SERVICE_FAILED")
        assert cli("stop", app["preview_id"]).returncode == 0
        check(app["host"], 503, "SERVICE_NOT_READY")
        assert cli("remove", app["preview_id"]).returncode == 0
        check(app["host"], 410, "WORKTREE_REMOVED")
        check("p-nobody.bdev.localhost", 404, "ROUTE_NOT_FOUND")
        check("p-nobody.bdev.localhost", 400, "INVALID_HOST_PORT", claimed=1)
        # The control API answers programs only, also in a browser.
        for host, claimed in (("bdev.localhost", 1), ("BDEV.localhost", 1), ("bdev.localhost", None)):
            got, headers, body = ask(host, BROWSER, "/v1/state" if claimed is None else "/v1/health", claimed)
            assert got == 403 and headers["Content-Type"] == "application/json", (got, headers.items(), body)
            assert claimed is None or json.loads(body)["error"]["code"] == "INVALID_CONTROL_HOST", body
        print("PASS bdev.localhost answers a browser with JSON, also with a wrong port", flush=True)
    finally:
        stopped = cli("daemon", "stop")
    assert stopped.returncode == 0, stopped.stderr


if __name__ == "__main__":
    signal.signal(signal.SIGTERM, lambda *_: sys.exit(143))
    with tempfile.TemporaryDirectory(prefix="bdev-pages-", dir="/tmp") as tmp:
        main(str(Path(sys.argv[1]).resolve()), Path(tmp).resolve())

"""Verify upstream port preferences and stable bookmarks across daemon restarts."""

import concurrent.futures
from http.client import HTTPConnection
import json
from pathlib import Path
import socket
import subprocess
import sys
import threading
from urllib.parse import urlsplit


def verify(binary, state_dir, repo):
    feature = repo.with_name("port-feature")
    (repo / "app.py").write_text("""
import http.server
import json
import os
from pathlib import Path
import socketserver

port = int(os.environ["PORT"])

class App(http.server.BaseHTTPRequestHandler):
    def do_GET(self):
        data = json.dumps([Path("branch").read_text(), os.getpid(), port, self.path]).encode()
        self.send_response(200)
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

# HTTPServer looks up its own name between bind and listen. That can outlast the readiness deadline.
http.server.HTTPServer.server_bind = socketserver.TCPServer.server_bind
http.server.HTTPServer(("127.0.0.1", port), App).serve_forever()
""")
    (repo / "branch").write_text("main")
    subprocess.run(["git", "add", "branch", "app.py"], cwd=repo, check=True)
    subprocess.run(["git", "commit", "-qm", "Add preview fixture"], cwd=repo, check=True)
    subprocess.run(["git", "worktree", "add", "-q", "-b", "feature", feature], cwd=repo, check=True)
    (feature / "branch").write_text("feature")
    subprocess.run(["git", "commit", "-qam", "Identify feature checkout"], cwd=feature, check=True)

    def cli(*args, command=()):
        result = subprocess.run(
            [binary, *args, "--state-dir", state_dir, "--json", *command],
            capture_output=True, text=True, timeout=35,
        )
        assert result.returncode == 0 and not result.stderr, result
        return json.loads(result.stdout)

    def request(service):
        url = urlsplit(service["url"])
        assert url.hostname == service["host"] and url.port
        client = HTTPConnection("127.0.0.1", url.port, timeout=5)
        try:
            client.request("GET", "/same", headers={"Host": url.netloc})
            response = client.getresponse()
            return response.status, json.load(response)
        finally:
            client.close()

    def check_route(service, branch):
        status, data = request(service)
        endpoint = cli("inspect", service["preview_id"])["endpoint"]
        assert service["ready"] and status == 200
        assert data == [branch, service["process"]["pid"], endpoint["port"], "/same"]
        return endpoint["port"]

    def check_https(service, branch, pid):
        url = urlsplit(service["https_url"])
        body = subprocess.check_output([
            "curl", "--noproxy", "*", "--cacert", Path(state_dir) / "tls/ca.pem",
            "--fail", "--silent", "--show-error", "--max-time", "5",
            "--resolve", f"{url.hostname}:{url.port}:[::1]", service["https_url"] + "/same",
        ])
        assert json.loads(body)[:2] == [branch, pid]

    cli("daemon", "start", "--tls")
    with socket.socket() as foreign:
        foreign.bind(("127.0.0.1", 0))
        foreign.listen()
        foreign.settimeout(3)
        preferred = foreign.getsockname()[1]
        barrier = threading.Barrier(2, timeout=10)

        def launch(directory):
            barrier.wait()
            return cli("run", "--cwd", directory, "--adapter", "custom", "--port", str(preferred),
                       command=("--", "python3", "-u", "app.py"))

        with concurrent.futures.ThreadPoolExecutor(max_workers=2) as pool:
            main, sibling = pool.map(launch, (repo, feature))
        assert main["worktree_id"] != sibling["worktree_id"]
        assert main["host"] != sibling["host"] and main["url"] != sibling["url"]
        first = check_route(main, "main")
        second = check_route(sibling, "feature")
        assert len({first, second, preferred}) == 3
        target = main["preview_id"]
        cli("stop", target)
        restarted = cli("start", target)
        assert restarted["url"] == main["url"]
        assert check_route(restarted, "main") not in (preferred, second)
        cli("stop", target)
        # No readiness probe or proxied request should be queued on the unrelated listener.
        with socket.create_connection(foreign.getsockname(), timeout=3) as client:
            client.sendall(b"alive")
            client.shutdown(socket.SHUT_WR)
            with foreign.accept()[0] as peer:
                peer.settimeout(3)
                assert peer.recv(5, socket.MSG_WAITALL) == b"alive" and peer.recv(1) == b""

    # The preferred port, not the temporary fallback, must survive in the service spec.
    restored = cli("start", target)
    assert restored["url"] == main["url"] and check_route(restored, "main") == preferred
    cli("stop", target)
    cli("remove", target)
    assert request(main)[0] == 410
    assert check_route(sibling, "feature") == second
    check_https(sibling, "feature", sibling["process"]["pid"])
    cli("stop", sibling["preview_id"])
    cli("daemon", "stop")
    plain = cli("daemon", "start")
    assert "tls" not in plain["capabilities"]
    restarted = cli("start", sibling["preview_id"])
    assert restarted["url"] == sibling["url"] and restarted["https_url"] is None
    assert request(sibling)[1][:2] == ["feature", restarted["process"]["pid"]]
    assert request(main)[0] == 410
    cli("daemon", "stop")
    cli("daemon", "start", "--tls")
    restored = cli("start", sibling["preview_id"])
    assert restored["url"] == sibling["url"] and restored["https_url"] == sibling["https_url"]
    check_https(sibling, "feature", restored["process"]["pid"])
    assert request(main)[0] == 410
    cli("daemon", "stop")
    print("PASS original HTTP and HTTPS bookmarks, TLS opt-in and persistent tombstone")
    print("PASS linked worktrees, occupied port fallback, preferred port reuse and sibling continuity")

    # Use unused ports so the listener conflict tests never compete with TIME_WAIT.
    with socket.socket() as first, socket.socket() as second:
        first.bind(("127.0.0.1", 0))
        second.bind(("127.0.0.1", 0))
        http, https = first.getsockname()[1], second.getsockname()[1]
    explicit = cli("daemon", "start", "--http-port", str(http), "--https-port", str(https))
    assert urlsplit(explicit["ui_url"]).port == https
    cli("daemon", "stop")
    for family, address, port, code in (
        (socket.AF_INET, "127.0.0.1", http, "PROXY_BIND_FAILED"),
        (socket.AF_INET6, "::1", https, "TLS_PROXY_BIND_FAILED"),
    ):
        with socket.socket(family) as listener:
            listener.bind((address, port))
            listener.listen()
            listener.settimeout(3)
            result = subprocess.run([binary, "daemon", "start", "--tls", "--state-dir", state_dir, "--json"],
                                    text=True, capture_output=True, timeout=12)
            assert result.returncode and not result.stdout
            error = json.loads(result.stderr)["error"]
            assert error["code"] == code and str(port) in error["message"], error
            assert not (Path(state_dir) / "control.token").exists()
            assert not (Path(state_dir) / "discovery.json").exists()
            with socket.create_connection((address, port), timeout=3) as client:
                client.sendall(b"x")
                client.shutdown(socket.SHUT_WR)
                with listener.accept()[0] as peer:
                    peer.settimeout(3)
                    assert peer.recv(1) == b"x" and peer.recv(1) == b""
    assert urlsplit(cli("daemon", "start", "--tls")["ui_url"]).port == https
    cli("daemon", "stop")
    assert urlsplit(cli("daemon", "start")["ui_url"]).port == http
    cli("daemon", "stop")
    with socket.socket() as blocker:
        blocker.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        blocker.bind(("127.0.0.1", http))
        blocker.listen()
        changed = cli("daemon", "start", "--http-port", "0")
        assert urlsplit(changed["ui_url"]).port != http
        cli("daemon", "stop")
    assert cli("daemon", "start")["ui_url"] == changed["ui_url"]
    cli("daemon", "stop")
    print("PASS explicit overrides, IPv4 and IPv6 conflicts and explicit ephemeral selection")

    saved = Path(state_dir) / "proxy-ports.json"
    assert saved.stat().st_mode & 0o777 == 0o600
    valid = saved.read_bytes()

    def refused(code):
        result = subprocess.run([binary, "daemon", "start", "--state-dir", state_dir, "--json"],
                                text=True, capture_output=True, timeout=12)
        assert result.returncode and not result.stdout
        assert json.loads(result.stderr)["error"]["code"] == code, result.stderr
        assert not (Path(state_dir) / "discovery.json").exists()

    saved.write_text('{"http":0,"https":null}')
    refused("STORE_CORRUPT")
    saved.write_bytes(valid)
    saved.chmod(0o644)
    refused("INSECURE_STATE_LAYOUT")
    saved.chmod(0o600)
    original = saved.with_suffix(".original")
    saved.rename(original)
    saved.symlink_to(original)
    refused("INSECURE_STATE_LAYOUT")
    assert original.read_bytes() == valid
    original.replace(saved)
    print("PASS saved listener permissions, corrupt state and symlink refusal")


def end(binary, state):
    """End the daemon and its apps, also after a failure or Ctrl-C."""
    # A daemon that was killed left its apps behind. A new one takes them over, and its stop ends them.
    for action in ("start", "stop"):
        subprocess.run([binary, "daemon", action, "--state-dir", state], capture_output=True, timeout=90)


if __name__ == "__main__":
    try:
        verify(sys.argv[1], sys.argv[2], Path(sys.argv[3]))
    finally:
        end(sys.argv[1], sys.argv[2])

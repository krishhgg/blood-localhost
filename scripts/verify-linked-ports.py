"""Exercise preferred upstream ports in two linked worktrees on a running daemon."""

import concurrent.futures
import http.client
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

port = int(os.environ["PORT"])

class App(http.server.BaseHTTPRequestHandler):
    def do_GET(self):
        data = json.dumps([Path("branch").read_text(), os.getpid(), port, self.path]).encode()
        self.send_response(200)
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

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
        assert result.returncode == 0 and not result.stderr, result.stderr
        return json.loads(result.stdout)

    def request(service):
        url = urlsplit(service["url"])
        assert url.hostname == service["host"] and url.port
        client = http.client.HTTPConnection("127.0.0.1", url.port, timeout=5)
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
    cli("stop", sibling["preview_id"])
    print("PASS linked worktrees, occupied port fallback, preferred port reuse and sibling continuity")


if __name__ == "__main__":
    verify(sys.argv[1], sys.argv[2], Path(sys.argv[3]))

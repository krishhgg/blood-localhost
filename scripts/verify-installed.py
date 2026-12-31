"""Install the binary from a folder of archives and use it like a new user, on a system without Blood and Clang.

usage: verify-installed.py ARCHIVES_DIR   (with SHA256SUMS and install.sh)
"""

import http.client
import json
import os
from pathlib import Path
import re
import shutil
import signal
import subprocess
import sys
import tempfile
import time

SCRIPT = Path(__file__).resolve().parent / "install.sh"
NAME = re.search(r'^NAME="(.+)"$', SCRIPT.read_text(), re.M)[1]
PAGE = "hello from a new user"
SERVER = f"""
import http.server, os, socketserver
class Page(http.server.BaseHTTPRequestHandler):
    def do_GET(self):
        self.send_response(200)
        self.end_headers()
        self.wfile.write(b"{PAGE}")
# HTTPServer looks up its own name when it binds, which can take long without DNS.
http.server.HTTPServer.server_bind = socketserver.TCPServer.server_bind
http.server.HTTPServer(("127.0.0.1", int(os.environ["PORT"])), Page).serve_forever()
"""


def need(ok, text):
    if not ok:
        sys.exit(f"FAILED: {text}")


def runs(pid):
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    return True


def get(port, host):
    connection = http.client.HTTPConnection("127.0.0.1", port, timeout=10)
    connection.request("GET", "/", headers={"Host": f"{host}:{port}"})
    answer = connection.getresponse()
    return answer.status, answer.read().decode()


def main(archives):
    root = Path(tempfile.mkdtemp(prefix="new-user-")).resolve()
    try:
        use(archives, root)
    finally:
        clean_up(root)


def stop_daemon(binary, env):
    """Ends the daemon and waits until its process is gone, because it still writes to the state folder until then."""
    stopped = subprocess.run([binary, "daemon", "stop"], env=env, capture_output=True, text=True, timeout=90)
    need(stopped.returncode == 0, f"daemon stop failed: {stopped.stderr}")
    daemon = int(re.search(r"\(pid=(\d+)\)", stopped.stdout)[1])
    end = time.monotonic() + 10
    while runs(daemon):
        need(time.monotonic() < end, "the daemon still runs after its stop")
        time.sleep(.05)


def clean_up(root):
    home = root / "home"
    binary = home / ".local/bin" / NAME
    if binary.exists():
        try:
            stop_daemon(binary, {"HOME": str(home), "PATH": "/usr/bin:/bin"})
        except (SystemExit, OSError, subprocess.SubprocessError) as problem:
            if "DAEMON_NOT_RUNNING" not in str(problem):
                # Without its folder nobody could stop this daemon any more.
                print(f"The daemon may still run, so {root} was kept. {problem}", file=sys.stderr)
                return
    shutil.rmtree(root)


def use(archives, root):
    home, project = root / "home", root / "project"
    (project / ".git/objects").mkdir(parents=True)
    (project / ".git/refs/heads").mkdir(parents=True)
    # What `git init` writes. A clean system has no Git, and the binary needs none.
    (project / ".git/HEAD").write_text("ref: refs/heads/main\n")
    (project / ".git/config").write_text("[core]\n\trepositoryformatversion = 0\n\tbare = false\n")
    (project / "server.py").write_text(SERVER)
    home.mkdir()
    # DEVELOPER_DIR makes the compiler stubs of macOS fail as they do without the Command Line Tools.
    env = {"HOME": str(home), "PATH": "/usr/bin:/bin:/usr/sbin:/sbin", "DEVELOPER_DIR": "/nonexistent",
           "PYTHONDONTWRITEBYTECODE": "1"}
    binary = home / ".local/bin" / NAME

    def call(*args, cwd=project):
        done = subprocess.run(args, cwd=cwd, env=env, capture_output=True, text=True, timeout=60)
        need(done.returncode == 0, f"{args} ended with {done.returncode}\n{done.stdout}\n{done.stderr}")
        return done.stdout

    for tool in ("blood", "clang"):
        found = shutil.which(tool, path=env["PATH"])
        works = found and subprocess.run([found, "--version"], env=env, capture_output=True).returncode == 0
        need(not works, f"{found} works here, so this is not a clean system")
    print("ok: neither Blood nor Clang works here")

    report = call("/bin/sh", str(archives / "install.sh"), "--from", str(archives))
    print(report, end="")
    need(f"rm '{binary}'" in report, "the report does not say how to remove the binary")

    version = call(binary, "--version").strip()
    need(version in report, f"{version} is not the version in the report")
    contract = json.loads(call(binary, "contract", "--json"))
    need("blood-localhost/v1" in json.dumps(contract), f"unexpected contract: {contract}")
    print(f"ok: {version}, and its contract")

    call(binary, "daemon", "start")
    preview = json.loads(call(binary, "run", "--json", "--", sys.executable, "server.py"))
    need(preview["ready"], f"the preview is not ready: {preview}")
    port = int(preview["url"].rsplit(":", 1)[1].rstrip("/"))
    need(get(port, preview["host"]) == (200, PAGE), "the page is not the one of the server")
    print(f"ok: {preview['url']} shows the page")
    call(binary, "stop", preview["preview_id"])
    status, _ = get(port, preview["host"])
    need(status == 503, f"after the stop the page answers {status}")
    need(not runs(preview["process"]["pid"]), "the server still runs after the stop")
    print("ok: the server is stopped")
    stop_daemon(binary, env)
    print("ok: the daemon is stopped")

    binary.unlink()
    left = sorted(str(p.relative_to(home)) for p in home.rglob("*") if p.is_file())
    strange = [p for p in left if not p.startswith(".local/state/blood-localhost/")]
    need(not strange, f"files outside the folder that the report names: {strange}")
    print("ok: after the removal, only the state folder that the report names is left")


if __name__ == "__main__":
    if len(sys.argv) != 2:
        sys.exit(__doc__)
    signal.signal(signal.SIGTERM, lambda *_: sys.exit(143))
    main(Path(sys.argv[1]).resolve())

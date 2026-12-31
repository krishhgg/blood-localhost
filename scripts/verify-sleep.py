#!/usr/bin/env python3
"""Checks with the real binary that an app nobody uses goes to sleep and that a page wakes it, also when the daemon is
killed or restarted in between. Takes about half a minute.

Usage: verify-sleep.py <bdev> [<older bdev>]

With an older `bdev` it also checks that this one refuses the saved state and changes nothing.
"""

import fcntl
import hashlib
import http.client
import json
import os
import signal
import subprocess
import sys
import tempfile
import time
from pathlib import Path

APP = """import http.server, os, signal, sys, time
home = sys.argv[1]
def stop(*_):
    open(home + "/stopping", "w").close()
    while os.path.exists(home + "/hold"): time.sleep(.02)
    os._exit(0)
signal.signal(signal.SIGTERM, stop)
with open(home + "/starts", "a") as f: f.write("x")
if sys.argv[2:] == ["fork"] and os.fork():
    signal.signal(signal.SIGTERM, lambda *_: os._exit(0))
    while True: time.sleep(1)
class App(http.server.BaseHTTPRequestHandler):
    def do_GET(self):
        self.send_response(200); self.send_header("Content-Length", "2"); self.end_headers(); self.wfile.flush()
        while self.path == "/open" and not os.path.exists(home + "/seen"): time.sleep(.02)
        self.wfile.write(b"ok")
    def log_message(self, *args): pass
# The usual one looks up a host name first, which can take longer than the app has to start.
http.server.HTTPServer.server_bind = __import__("socketserver").TCPServer.server_bind
http.server.ThreadingHTTPServer(("127.0.0.1", int(os.environ["PORT"])), App).serve_forever()
"""


def main(bdev, home, older):
    state, repo = home / "state", home / "app"

    def cli(*args, fails=False):
        done = subprocess.run([bdev, *map(str, args), "--state-dir", state], text=True, capture_output=True, timeout=60)
        assert (done.returncode != 0) == fails, (args, done.stdout, done.stderr)
        return done.stderr if fails else done.stdout

    def seen():
        return json.loads(cli("list", "--json"))["services"][0]

    def expect(want):
        end = time.monotonic() + 15
        while (got := seen())["state"] != want:
            assert time.monotonic() < end, f"{got['state']}, not {want}"
            time.sleep(0.05)
        return got

    def page(path="/page", while_open=lambda: None):
        snap = seen()
        port = int(snap["url"].rstrip("/").rpartition(":")[2])
        conn = http.client.HTTPConnection("127.0.0.1", port, timeout=30)
        conn.request("GET", path, headers={"Host": f"{snap['host']}:{port}"})
        reply = conn.getresponse()
        while_open()
        text = reply.read().decode()
        conn.close()
        return reply.status, text if reply.status == 200 else json.loads(text)["error"]["code"]

    def starts():
        return len((home / "starts").read_text())

    def kill_daemon():
        os.kill(json.loads((state / "daemon.lock").read_text())["pid"], signal.SIGKILL)
        with open(state / "daemon.lock") as lock:
            fcntl.flock(lock, fcntl.LOCK_EX)  # The killed daemon holds it until all its files are closed.

    def passed(what):
        print(f"PASS {what}", flush=True)

    repo.mkdir()
    (repo / "app.py").write_text(APP)
    subprocess.run(["git", "init", "-q", "-b", "main", repo], check=True)
    subprocess.run(["git", "-C", repo, "-c", "user.name=t", "-c", "user.email=t@example.invalid", "commit", "-q",
                    "--allow-empty", "-m", "x"], check=True)
    def run(*extra):
        return subprocess.run([bdev, "run", "--cwd", repo, "--adapter", "custom", "--sleep-after", "2s", "--state-dir", state,
                               "--json", "--", "python3", "app.py", home, *extra], text=True, capture_output=True, timeout=60)

    ran = run()
    try:
        assert ran.returncode == 0, ran.stdout + ran.stderr
        snap = json.loads(ran.stdout)
        assert "goes to sleep after 2 seconds without use" in cli("status"), cli("status")
        slept = expect("sleeping")
        assert (slept["ready"], slept["process"], slept["process_run_id"], slept["failure"]) == (False, None, None, None), slept
        try:
            os.kill(snap["process"]["pid"], 0)
            raise AssertionError("the app still runs")
        except ProcessLookupError:
            passed("it sleeps, and its process has ended")
        # Both before the page, because the app may sleep again 2 seconds after it.
        (home / "stopping").unlink()
        (home / "hold").touch()

        def awake():
            """The open page keeps the app awake while this looks."""
            state_now = seen()["state"]
            (home / "seen").touch()
            assert state_now == "ready", state_now

        assert page("/open", awake) == (200, "ok") and starts() == 2
        passed("a page wakes it and gets its answer")

        end = time.monotonic() + 15
        while not (home / "stopping").exists():
            assert time.monotonic() < end, "no second sleep"
            time.sleep(0.02)
        kill_daemon()
        (home / "hold").unlink()
        cli("daemon", "start")
        expect("sleeping")
        assert page() == (200, "ok") and starts() == 3
        passed("a daemon killed while the app was being put to sleep: the next one finds it asleep, and a page wakes it")

        expect("sleeping")
        kill_daemon()
        cli("daemon", "start")
        assert seen()["state"] == "sleeping"
        cli("daemon", "stop")
        cli("daemon", "start")
        assert seen()["state"] == "sleeping" and starts() == 3 and page() == (200, "ok") and starts() == 4
        passed("asleep through a killed and a stopped daemon")

        expect("sleeping")
        cli("stop", snap["preview_id"])
        assert page() == (503, "SERVICE_NOT_READY") and seen()["state"] == "stopped"
        cli("daemon", "stop")
        cli("daemon", "start")
        assert page() == (503, "SERVICE_NOT_READY") and seen()["state"] == "stopped" and starts() == 4
        passed("stopped while asleep: it stays stopped, also under a new daemon")

        # The server is a child here. The main process ends with the first signal, and the daemon is killed before the child ends.
        for name in ("stopping", "hold"):
            (home / name).unlink(missing_ok=True)
        (home / "hold").touch()  # Before the run, because the app may sleep 2 seconds after it.
        again = run("fork")
        assert again.returncode == 0, again.stdout + again.stderr
        end = time.monotonic() + 15
        while not (home / "stopping").exists():
            assert time.monotonic() < end, "no sleep of the second app"
            time.sleep(0.02)
        kill_daemon()
        cli("daemon", "start")
        expect("orphaned")
        assert page() == (503, "SERVICE_ORPHANED") and "SERVICE_ORPHANED" in cli("start", snap["preview_id"], fails=True) and starts() == 5
        (home / "hold").unlink()
        end = time.monotonic() + 15
        while "SERVICE_ORPHANED" in (said := subprocess.run([bdev, "start", snap["preview_id"], "--state-dir", state], text=True,
                                                            capture_output=True, timeout=60)).stderr:
            assert time.monotonic() < end, said.stderr
            time.sleep(0.1)
        assert said.returncode == 0 and starts() == 6, said.stderr
        expect("sleeping")
        assert page() == (200, "ok") and starts() == 7
        passed("given up while it was being put to sleep: no page starts a second one, and once it has ended it starts, sleeps and wakes")
        expect("sleeping")
    finally:
        stopped = subprocess.run([bdev, "daemon", "stop", "--state-dir", state], text=True, capture_output=True, timeout=60)
    assert stopped.returncode == 0, stopped.stderr
    if older:
        def files():
            return {f.name: hashlib.sha256(f.read_bytes()).hexdigest() for f in state.iterdir()
                    if f.is_file() and f.suffix in (".json", ".jsonl")}
        before = files()
        for args in (["list"], ["daemon", "start"], ["stop", snap["preview_id"]]):
            done = subprocess.run([older, *args, "--state-dir", state], text=True, capture_output=True, timeout=60)
            assert done.returncode != 0, (args, done.stdout)
            print(f"  older bdev {args[0]}: {done.stderr.strip()[:300]}")
        assert files() == before, "the older bdev changed the saved state"
        passed("an older bdev refuses this state and changes nothing")
    return 0


if __name__ == "__main__":
    signal.signal(signal.SIGTERM, lambda *_: sys.exit(143))
    with tempfile.TemporaryDirectory(prefix="bdev-sleep-", dir="/tmp") as tmp:
        sys.exit(main(str(Path(sys.argv[1]).resolve()), Path(tmp).resolve(), str(Path(sys.argv[2]).resolve()) if sys.argv[2:] else None))

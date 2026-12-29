#!/usr/bin/env python3
"""Checks that an app gets ready and stays ready beside a child whose open files nobody may read, and that such a
child alone never makes it ready. On Linux a sandboxed browser that a dev server starts is such a child. Other
systems have no call that hides a process of the same user, so there is nothing to check there.

Usage: verify-hidden-child.py <bdev> [<chrome>]

<chrome> is a Chrome or Chromium with a working sandbox. Without it, `google-chrome` is used if it is installed.
"""

import json
import os
import shutil
import signal
import subprocess
import sys
import tempfile
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

LIMIT_MS = 20_000
# HOW: "early" starts the child before the app listens, "late" when `go` exists. "apart" puts it into its own
# session. "only" leaves the socket to the child alone. "browser" starts a real browser, as Puppeteer does it.
APP = r'''import ctypes, http.server, os, pathlib, socket, subprocess, sys, threading, time
how, home, chrome = sys.argv[1].split(), pathlib.Path(sys.argv[2]), sys.argv[3]
class App(http.server.BaseHTTPRequestHandler):
    def do_GET(self):
        self.send_response(200)
        self.end_headers()
    def log_message(self, *args):
        pass
server = http.server.ThreadingHTTPServer(("127.0.0.1", int(os.environ["PORT"])), App, bind_and_activate=False)
def browser():
    started = subprocess.Popen([chrome, "--headless", "--disable-gpu", "--no-first-run", "--remote-debugging-port=0",
                      f"--user-data-dir={home}/profile", "about:blank"], start_new_session=True)
    (home / "browser").write_text(str(started.pid))
def end_with(parent):
    while os.getppid() == parent:
        time.sleep(.1)
    os._exit(0)
def child():
    parent = os.getpid()
    if os.fork():
        return
    if "apart" in how:
        os.setsid()
    if ctypes.CDLL(None).prctl(4, 0, 0, 0, 0):
        os._exit(1)
    (home / "part").write_text(str(os.getpid()))
    (home / "part").rename(home / "child")
    if "only" in how:
        threading.Thread(target=server.serve_forever, daemon=True).start()
    end_with(parent)
start = browser if "browser" in how else child
def later():
    while not (home / "go").exists():
        time.sleep(.02)
    start()
if "only" in how:
    server.server_bind()
    server.server_activate()
    start()
    server.socket.close()
    time.sleep(600)
if "early" in how:
    start()
    while not (home / ("profile/DevToolsActivePort" if "browser" in how else "child")).exists():
        time.sleep(.02)
else:
    threading.Thread(target=later, daemon=True).start()
server.server_bind()
server.server_activate()
server.serve_forever()
'''


def below(root):
    """The PIDs of every living process below `root`, and those whose open files we may not read."""
    parents = {}
    for entry in filter(str.isdigit, os.listdir("/proc")):
        try:
            process_state, parent = Path(f"/proc/{entry}/stat").read_text().rsplit(")", 1)[1].split()[:2]
        except OSError:
            continue  # It has ended.
        # Nobody may read the files of an ended process either, so it must not count as hidden.
        if process_state not in "ZX":
            parents[int(entry)] = int(parent)
    found = [root]
    for pid in found:
        found += [child for child, parent in parents.items() if parent == pid]
    hidden = []
    for pid in found[1:]:
        try:
            os.listdir(f"/proc/{pid}/fd")
        except PermissionError:
            hidden.append(pid)
        except OSError:
            pass
    return found[1:], hidden


def is_renderer(pid):
    try:
        return "--type=renderer" in Path(f"/proc/{pid}/cmdline").read_text()
    except OSError:
        return False  # It has ended.


def reason(snap):
    return "{code}: {message}".format(**snap["failure"]) if snap["failure"] else "no failure given"


def wait_for(what, ok, seconds=20):
    end = time.monotonic() + seconds
    while not ok():
        assert time.monotonic() < end, f"no {what} within {seconds}s"
        time.sleep(.05)


def check(bdev, tmp, chrome, how):
    home = tmp / how.replace(" ", "-")
    repo, state = home / "repo", home / "state"
    repo.mkdir(parents=True)
    (repo / "app.py").write_text(APP)
    subprocess.run(["git", "init", "-q", "-b", "main", repo], check=True)

    def cli(*args, tail=()):
        return subprocess.run([bdev, *map(str, args), "--state-dir", str(state), "--json", *map(str, tail)],
                              text=True, capture_output=True, timeout=60)

    def service():
        return json.loads(cli("list").stdout)["services"][0]

    # The page of a browser runs in its sandbox. Its helpers alone would not show that it works.
    wanted = is_renderer if "browser" in how else bool
    try:
        ran = cli("run", "--cwd", repo, "--adapter", "custom", "--ready-timeout-ms", LIMIT_MS if "only" not in how else 4000,
                  tail=("--", sys.executable, "app.py", how, home, chrome or "-"))
        if "only" in how:
            now = service()
            assert (home / "child").exists() and not now["ready"], (ran.stdout, ran.stderr)
            assert "could not read which process listens" in reason(now), reason(now)
            return "refused with " + reason(now)
        assert ran.stdout, ran.stderr
        snap = json.loads(ran.stdout)
        assert ran.returncode == 0 and snap["ready"], (snap["state"], reason(snap))
        root = snap["process"]["pid"]
        (home / "go").touch()
        wait_for("child with unreadable files", lambda: any(map(wanted, below(root)[1])))
        # A daemon that refuses the port because of the child gives up readiness within this time.
        end = time.monotonic() + 5
        while time.monotonic() < end:
            now = service()
            assert now["ready"] and now["process"]["pid"] == root, (now["state"], reason(now))
            time.sleep(.2)
        children, hidden = below(root)
        assert any(map(wanted, hidden)), "the hidden child has ended"
        return f"ready for 5s with {len(hidden)} unreadable of {len(children)} children"
    finally:
        cli("daemon", "stop")
        # A child ends by itself with the app. A browser does not, and has its own session.
        if (home / "browser").exists():
            leader = int((home / "browser").read_text())
            command = Path(f"/proc/{leader}/cmdline")
            if command.exists() and f"{home}/profile" in command.read_text():
                os.killpg(leader, signal.SIGKILL)
                time.sleep(.5)


def main(bdev, chrome, tmp):
    cases = ["early", "early apart", "late", "late apart", "only", "only apart"]
    if chrome:
        cases += ["early browser", "late browser"]
    else:
        print("NOTE no Chrome found, so the browser cases did not run")

    def run(how):
        try:
            return f"PASS {how}: {check(bdev, tmp, chrome, how)}", True
        except Exception as err:  # Report every case before failing.
            return f"FAIL {how}: {type(err).__name__} {err}", False

    with ThreadPoolExecutor(4) as pool:
        results = list(pool.map(run, cases))
    for line, _ in results:
        print(line, flush=True)
    return 0 if all(ok for _, ok in results) else 1


if __name__ == "__main__":
    signal.signal(signal.SIGTERM, lambda *_: sys.exit(143))
    if sys.platform != "linux":
        print("SKIP nothing to check: only Linux lets a process hide its open files from its own user")
        sys.exit(0)
    browser = sys.argv[2] if len(sys.argv) > 2 else shutil.which("google-chrome")
    scratch = tempfile.mkdtemp(prefix="bdev-hidden-", dir="/tmp")
    try:
        sys.exit(main(str(Path(sys.argv[1]).resolve()), browser, Path(scratch).resolve()))
    finally:
        shutil.rmtree(scratch, ignore_errors=True)  # A browser that is just ending may still write.

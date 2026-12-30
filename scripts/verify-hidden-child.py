#!/usr/bin/env python3
"""Checks that an app gets ready and stays ready beside a child whose open files nobody may read, and that such a
child alone never makes it ready. The child is a process with PR_SET_DUMPABLE 0, or a Chrome that the app starts. The
Chromium we tested hid the files of its renderers with its setuid sandbox and hid nothing with user namespaces. If
nothing is hidden, the browser cases check nothing, and a NOTE line says so. Only Linux is checked: other systems have
no call that hides a process of the same user.

Usage: verify-hidden-child.py <bdev> [<chrome>]

<chrome> is a Chrome or Chromium. Without it, `google-chrome` is used if it is installed.
"""

import http.client
import json
import os
import shutil
import signal
import subprocess
import sys
import tempfile
import time
from collections import namedtuple
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

LIMIT_MS = 20_000
HIDES_NOTHING = "this Chrome hides nothing, so this case did not check what it is for. The app was ready beside it:"
# HOW: "early" starts the child before the app listens, "late" when `go` exists. "apart" puts it into its own
# session. "only" leaves the socket to the child alone. "browser" starts a real browser in its own session, as
# Puppeteer does it, and with "grouped" in the app's own group.
APP = r'''import ctypes, http.server, os, pathlib, socket, subprocess, sys, threading, time
how, home, chrome = sys.argv[1].split(), pathlib.Path(sys.argv[2]), sys.argv[3]
class App(http.server.BaseHTTPRequestHandler):
    def do_GET(self):
        self.send_response(200)
        self.end_headers()
        self.wfile.write(str(os.getpid()).encode())
    def log_message(self, *args):
        pass
server = http.server.ThreadingHTTPServer(("127.0.0.1", int(os.environ["PORT"])), App, bind_and_activate=False)
def browser():
    subprocess.Popen([chrome, "--headless", "--disable-gpu", "--no-first-run", "--remote-debugging-port=0",
                      f"--user-data-dir={home}/profile", "about:blank"], start_new_session="grouped" not in how)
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
    (home / "part").write_text(f"{os.getpid()} {os.environ['PORT']}")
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


Process = namedtuple("Process", "parent group session start")


def processes():
    """Every process that has not ended, by its PID. PID and start time together name one process."""
    found = {}
    for entry in filter(str.isdigit, os.listdir("/proc")):
        try:
            fields = Path(f"/proc/{entry}/stat").read_text().rsplit(")", 1)[1].split()
        except OSError:
            continue  # It has ended.
        # Nobody may read the files of an ended process either, so it must not count as hidden.
        if fields[0] not in "ZX":
            found[int(entry)] = Process(*map(int, fields[1:4]), int(fields[19]))
    return found


def is_hidden(pid):
    try:
        os.listdir(f"/proc/{pid}/fd")
    except PermissionError:
        return True
    except OSError:
        pass  # It has ended.
    return False


def below(root):
    """The PIDs of every living process below `root`, and those whose open files we may not read."""
    now = processes()
    found = [root]
    for pid in found:
        found += [child for child, process in now.items() if process.parent == pid]
    return found[1:], list(filter(is_hidden, found[1:]))


def started_by(home, known):
    """Every living process of the case in `home`: those that name its folder, their descendants, and the members of
    their groups and sessions, also when the leader has ended. `known` keeps what was found for the next call."""
    now = processes()
    for pid, process in now.items():
        try:
            if f"{home}/" in Path(f"/proc/{pid}/cmdline").read_text(errors="replace"):
                known[pid] = process
        except OSError:
            pass  # It has ended.
    while True:
        # Another process that has one of our numbers now is not ours, and neither is its group.
        numbers = {pid for pid, process in known.items() if pid not in now or now[pid].start == process.start}
        living = {pid: now[pid] for pid in numbers if pid in now}
        # We belong to none of the groups, because the daemon and the apps lead their own.
        more = {pid: process for pid, process in now.items() if pid not in living and pid != os.getpid() and (
            process.parent in living
            or any(n in numbers and known[n].start <= process.start for n in (process.group, process.session)))}
        if not more:
            return living
        known.update(more)


def end_all(home, known):
    """Ends every process of the case. Returns a description of those that are still there after ten seconds."""
    end = time.monotonic() + 10
    while living := started_by(home, known):
        if time.monotonic() > end:
            return describe(living)
        for pid, process in living.items():
            try:
                handle = os.pidfd_open(pid)
            except OSError:
                continue  # It has ended.
            try:
                # The handle stays with one process. It is ours if the start time is still the same.
                if (same := processes().get(pid)) and same.start == process.start:
                    signal.pidfd_send_signal(handle, signal.SIGKILL)
            except OSError:
                pass  # It has ended, or it is still there at the end.
            finally:
                os.close(handle)
        time.sleep(.05)
    return ""


def listening_on(port):
    """The sockets that listen on `port`, by the name that their holders' files show."""
    rows = [line.split() for line in Path("/proc/net/tcp").read_text().splitlines()[1:]]
    return {f"socket:[{row[9]}]" for row in rows if row[3] == "0A" and int(row[1].split(":")[1], 16) == port}


def answers_alone(home, how):
    """Whether the hidden child is there now and is the one that answers on the app's port. Its parent, the server,
    is readable and does not hold the socket any more."""
    try:
        child, port = map(int, (home / "child").read_text().split())
        before = processes()[child]
        sockets = listening_on(port)
        held = {os.readlink(f"/proc/{before.parent}/fd/{fd}") for fd in os.listdir(f"/proc/{before.parent}/fd")}
        asked = http.client.HTTPConnection("127.0.0.1", port, timeout=2)
        asked.request("GET", "/")
        answer = asked.getresponse().read()
        asked.close()
        after = processes().get(child)
    except (OSError, KeyError, http.client.HTTPException):
        return False  # Not yet.
    return bool(sockets and not sockets & held and answer == str(child).encode() and is_hidden(child)
                and after == before and (before.session == child) == ("apart" in how))


def is_renderer(pid):
    try:
        return "--type=renderer" in Path(f"/proc/{pid}/cmdline").read_text()
    except OSError:
        return False  # It has ended.


def describe(pids):
    """One line for each process, with what tells the kinds of sandbox apart."""
    lines = []
    for pid in pids:
        try:
            # A child of Chrome joins its words with spaces.
            command = Path(f"/proc/{pid}/cmdline").read_text().replace("\0", " ").split()
            facts = dict(line.split(":", 1) for line in Path(f"/proc/{pid}/status").read_text().splitlines() if ":" in line)
        except OSError:
            continue  # It has ended.
        try:
            os.listdir(f"/proc/{pid}/fd")
            files = "readable"
        except OSError as err:
            files = type(err).__name__
        kind = next((word[7:] for word in command if word.startswith("--type=")), "-")
        shown = " ".join(f"{name}={'/'.join(facts.get(name, '?').split())}" for name in
                         ("PPid", "State", "Seccomp", "NoNewPrivs", "NSpid"))
        lines.append(f"  {pid} {facts.get('Name', '?').strip()} type={kind} files={files} {shown}")
    return "\n".join(lines) or "  no process"


def reason(snap):
    return "{code}: {message}".format(**snap["failure"]) if snap["failure"] else "no failure given"


def wait_for(what, ok, seconds=20):
    end = time.monotonic() + seconds
    while not ok():
        assert time.monotonic() < end, f"no {what} within {seconds}s"
        time.sleep(.05)


def check(bdev, tmp, chrome, how, known):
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

    browser = "browser" in how
    try:
        with ThreadPoolExecutor(1) as pool:
            start = pool.submit(cli, "run", "--cwd", repo, "--adapter", "custom",
                                "--ready-timeout-ms", LIMIT_MS if "only" not in how else 4000,
                                tail=("--", sys.executable, "app.py", how, f"{home}/", chrome or "-"))
            alone = 0
            while "only" in how and not start.done():
                # Counts only if the start was still waiting after the child had answered.
                alone += answers_alone(home, how) and not start.done()
                time.sleep(.05)
            ran = start.result()
        if "only" in how:
            now = service()
            assert alone, f"the unreadable child never answered alone on the port during the start: {reason(now)}"
            assert ran.returncode and not now["ready"], (ran.stdout, ran.stderr)
            assert "could not read which process listens" in reason(now), reason(now)
            return f"refused, although the unreadable child answered {alone} times during the start: {reason(now)}"
        assert ran.stdout, ran.stderr
        snap = json.loads(ran.stdout)
        assert ran.returncode == 0 and snap["ready"], (snap["state"], reason(snap))
        root = snap["process"]["pid"]
        (home / "go").touch()
        try:
            # The page of a browser runs in its sandbox. Its helpers alone would not show that it works.
            if browser:
                wait_for("renderer", lambda: any(map(is_renderer, below(root)[0])))
            else:
                wait_for("child with unreadable files", lambda: below(root)[1])
        except AssertionError as err:
            raise AssertionError(f"{err}. Below the app:\n{describe(below(root)[0])}") from None
        # A daemon that refuses the port because of the child gives up readiness within this time.
        end = time.monotonic() + 5
        while time.monotonic() < end:
            now = service()
            assert now["ready"] and now["process"]["pid"] == root, (now["state"], reason(now))
            time.sleep(.2)
        children, hidden = below(root)
        # The daemon refuses the port because of an unreadable process of this kind.
        strays = [pid for pid, process in processes().items() if process.group == root and pid not in [root, *children]]
        assert not any(map(is_hidden, strays)), f"unreadable, in the app's group and not below it:\n{describe(strays)}"
        if browser and any(map(is_renderer, children)) and not hidden:
            return f"{HIDES_NOTHING}\n{describe(children)}"
        assert any(map(is_renderer, hidden)) if browser else hidden, \
            f"the hidden child has ended. Below the app:\n{describe(children)}"
        grouped = sum(process.group == root for pid, process in processes().items() if pid in hidden)
        return (f"ready for 5s with {len(hidden)} unreadable of {len(children)} children, {grouped} of them in the "
                f"app's group, which has {len(strays)} readable processes that are not below the app")
    finally:
        started_by(home, known)
        try:
            stopped = cli("daemon", "stop")
            unstopped = "" if stopped.returncode == 0 else f"{stopped.stdout} {stopped.stderr}"
        except (OSError, subprocess.TimeoutExpired) as err:
            unstopped = f"{type(err).__name__} {err}"
        # A browser in its own session outlives the app, so it is always ended here.
        left = end_all(home, known)
        assert not unstopped and not left, f"daemon stop failed: {unstopped or 'no'}. Still running:\n{left or '  none'}"


def main(bdev, chrome, tmp, seen):
    cases = ["early", "early apart", "late", "late apart", "only", "only apart"]
    if chrome:
        cases += ["early browser", "late browser", "early browser grouped", "late browser grouped"]
    else:
        print("NOTE no Chrome found, so the browser cases did not run")

    def run(how):
        try:
            said = check(bdev, tmp, chrome, how, seen.setdefault(how, {}))
            return f"{'NOTE' if said.startswith(HIDES_NOTHING) else 'PASS'} {how}: {said}", True
        except Exception as err:  # Report every case before failing.
            # A failed clean-up must not hide what failed before it.
            first = f"\n  after {type(err.__context__).__name__} {err.__context__}" if err.__context__ and not err.__suppress_context__ else ""
            return f"FAIL {how}: {type(err).__name__} {err}{first}", False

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
    scratch = Path(tempfile.mkdtemp(prefix="bdev-hidden-", dir="/tmp")).resolve()
    seen = {}
    try:
        sys.exit(main(str(Path(sys.argv[1]).resolve()), browser, scratch, seen))
    finally:
        # A case that could not end its processes has failed. Then the folder is kept.
        if any(started_by(scratch, known) for known in [{}, *seen.values()]):
            print(f"FAIL {scratch} was kept, because processes of this check are still there", flush=True)
        else:
            shutil.rmtree(scratch)

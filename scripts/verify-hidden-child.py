#!/usr/bin/env python3
"""Checks that an app gets ready and stays ready beside a child whose open files nobody may read, and that such a
child alone never makes it ready. The child is a process with PR_SET_DUMPABLE 0, or a Chrome that the app starts. The
Chromium we tested hid the files of its renderers with its setuid sandbox and hid nothing with user namespaces. If
nothing is hidden, the browser cases only check that a renderer lives and that the app is ready beside it, and a NOTE
line says so. Only Linux is checked: other systems have no call that hides a process of the same user.

Usage: verify-hidden-child.py <bdev> [<chrome>]

<chrome> is a Chrome or Chromium. Without it, `google-chrome` is used if it is installed.
"""

import ctypes
import http.client
import json
import os
import select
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
INTERRUPTS = (signal.SIGINT, signal.SIGTERM)
# HOW: "early" starts the child before the app listens, "late" when `go` exists. "apart" puts it into its own
# session. "only" leaves the socket to the child alone. "browser" starts a real browser in its own session, as
# Puppeteer does it, and with "grouped" in the app's own group.
APP = r'''import ctypes, http.server, os, pathlib, socket, socketserver, subprocess, sys, threading, time
how, home, chrome = sys.argv[1].split(), pathlib.Path(sys.argv[2]), sys.argv[3]
class App(http.server.BaseHTTPRequestHandler):
    def do_GET(self):
        self.send_response(200)
        self.end_headers()
        self.wfile.write(str(os.getpid()).encode())
    def log_message(self, *args):
        pass
# HTTPServer looks up its own name between bind and listen. That can outlast the readiness deadline.
http.server.HTTPServer.server_bind = socketserver.TCPServer.server_bind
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
    """Every process that has not ended, by its PID. A name may hold any bytes, so nothing here is read as text."""
    found = {}
    for entry in filter(str.isdigit, os.listdir("/proc")):
        try:
            fields = Path(f"/proc/{entry}/stat").read_bytes().rsplit(b")", 1)[1].split()
        except OSError:
            continue  # It has ended.
        # Nobody may read the files of an ended process either, so it must not count as hidden.
        if fields[0] not in (b"Z", b"X"):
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


def ignore_interrupts():
    """An interrupt must not end a clean-up that has begun. Call this in a `finally` inside the `try` whose own `finally`
    cleans up: an interrupt that comes just before this has an effect raises here, and must not skip the clean-up."""
    for each in INTERRUPTS:
        signal.signal(each, signal.SIG_IGN)


def adopt_orphans():
    """From now on, a process below this one becomes our child when its parent ends."""
    if ctypes.CDLL(None).prctl(36, 1, 0, 0, 0) != 0:
        raise RuntimeError("PR_SET_CHILD_SUBREAPER failed")


def end_children():
    """Ends everything that this process has started, directly or not. Returns a description of what is still there
    after ten seconds. When a child ends, its own children become ours, because of `adopt_orphans`. A child keeps its PID
    until we wait for it, so a signal cannot reach another process."""
    end = time.monotonic() + 10
    while True:
        try:
            while os.waitpid(-1, os.WNOHANG)[0]:
                pass
        except ChildProcessError:
            return ""  # There are no children left.
        if time.monotonic() > end:
            return describe(below(os.getpid())[0])
        for pid, process in processes().items():
            if process.parent == os.getpid():
                try:
                    os.kill(pid, signal.SIGKILL)
                except PermissionError:
                    pass  # Another user's process, such as a sandbox helper. It may end by itself.
        time.sleep(.05)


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
        return b"--type=renderer" in Path(f"/proc/{pid}/cmdline").read_bytes()
    except OSError:
        return False  # It has ended.


def describe(pids):
    """One line for each process, with what tells the kinds of sandbox apart."""
    lines = []
    for pid in pids:
        try:
            # A child of Chrome joins its words with spaces.
            command = Path(f"/proc/{pid}/cmdline").read_text(errors="replace").replace("\0", " ").split()
            facts = dict(line.split(":", 1) for line in Path(f"/proc/{pid}/status").read_text(errors="replace").splitlines() if ":" in line)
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


def check(bdev, home, chrome, how):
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
        try:
            stopped = cli("daemon", "stop")
            unstopped = "" if stopped.returncode == 0 else f"{stopped.stdout} {stopped.stderr}"
        except (OSError, subprocess.TimeoutExpired) as err:
            unstopped = f"{type(err).__name__} {err}"
        assert not unstopped, f"daemon stop failed: {unstopped}"


# Outlives every `daemon stop`: a process in its own session whose parents have ended. The clean-up has to find it.
LEFTOVER = "import os, time\nif os.fork(): os._exit(0)\nos.setsid()\nif os.fork(): os._exit(0)\ntime.sleep(300)"


def run_case(bdev, chrome, home, how):
    """Runs one case in this process, which everything that the case starts stays below, also after a double fork or
    setsid. Whatever ends the case, an interrupt too, its processes are ended last."""
    adopt_orphans()
    said, ok = f"FAIL {how}: interrupted", False
    alive, held = os.pipe()
    try:
        try:
            try:
                subprocess.run([sys.executable, "-c", LEFTOVER], pass_fds=[held], stdout=subprocess.DEVNULL, check=True)
            finally:
                os.close(held)
            said = check(bdev, home, chrome, how)
            said, ok = f"{'NOTE' if said.startswith(HIDES_NOTHING) else 'PASS'} {how}: {said}", True
        except Exception as err:
            # A failed `daemon stop` must not hide what failed before it.
            first = f"\n  after {type(err.__context__).__name__} {err.__context__}" if err.__context__ and not err.__suppress_context__ else ""
            said = f"FAIL {how}: {type(err).__name__} {err}{first}"
        finally:
            ignore_interrupts()
    finally:
        left = end_children()
        # The pipe ends with the last process that holds it.
        if not left and not select.select([alive], [], [], 0)[0]:
            left = "  a process whose parents had ended"
        if left:
            said, ok = f"{said}\nFAIL {how}: the clean-up did not end\n{left}", False
        print(said, flush=True)
    return 0 if ok else 1


# Not part of any case, but it names the folder of one, and its own name is not UTF-8. No case may touch it or stumble.
BYSTANDER = r"import ctypes, sys; ctypes.CDLL(None).prctl(15, b'by\xff', 0, 0, 0); print(flush=True); sys.stdin.read()"


def main(bdev, chrome):
    adopt_orphans()  # Those of a case that is killed itself.
    cases = ["early", "early apart", "late", "late apart", "only", "only apart"]
    if chrome:
        cases += ["early browser", "late browser", "early browser grouped", "late browser grouped"]
    else:
        print("NOTE no Chrome found, so the browser cases did not run")
    running, failed = [], []

    def run(how):
        with subprocess.Popen([sys.executable, __file__, bdev, chrome or "", tmp / how.replace(" ", "-"), how],
                              text=True, stdout=subprocess.PIPE) as case:
            running.append(case)
            said = case.communicate()[0].rstrip()
        if case.returncode and "FAIL" not in said:
            said = f"{said}\nFAIL {how}: the case ended with status {case.returncode}".lstrip()
        return said, case.returncode == 0

    pool, bystander, orphans, left = ThreadPoolExecutor(4), None, "", ""
    # From here on there is something to remove, so an interrupt waits until the `try` has begun.
    signal.pthread_sigmask(signal.SIG_BLOCK, INTERRUPTS)
    tmp = Path(tempfile.mkdtemp(prefix="bdev-hidden-", dir=os.path.realpath("/tmp")))
    try:
        try:
            signal.pthread_sigmask(signal.SIG_UNBLOCK, INTERRUPTS)  # Before any child starts, because it would inherit this.
            bystander = subprocess.Popen([sys.executable, "-c", BYSTANDER, f"{tmp}/early/log"], stdin=subprocess.PIPE, stdout=subprocess.PIPE)
            bystander.stdout.readline()
            assert b"by\xff" in Path(f"/proc/{bystander.pid}/stat").read_bytes(), "the bystander has no such name"
            for how, (said, ok) in zip(cases, pool.map(run, cases)):
                failed += [] if ok else [how]
                print(said, flush=True)
            if bystander.poll() is not None:
                failed.append("bystander")
                print(f"FAIL a process that belongs to no case was ended: {bystander.returncode}", flush=True)
        finally:
            ignore_interrupts()
    finally:
        # Nothing is printed before all of this is done, because the output may be closed.
        try:
            # After an interrupt, the cases that still run clean up as well. One that is just starting runs to its end.
            pool.shutdown(wait=False, cancel_futures=True)
            for case in running:
                case.terminate()
            pool.shutdown()
            if bystander:
                bystander.kill()
                bystander.communicate()
            if found := below(os.getpid())[0]:
                orphans = describe(found)
        finally:
            left = end_children()
            if not left:
                shutil.rmtree(tmp, ignore_errors=True)
        if orphans:
            failed.append("orphans")
            print(f"FAIL these processes were left, and had to be ended here:\n{orphans}", flush=True)
        if tmp.exists():
            failed.append("folder")
            print(f"FAIL {tmp} was kept. Still running:\n{left or '  no process'}", flush=True)
    return 1 if failed else 0


def interrupted(number, _):
    """Ends this process through its clean-up."""
    ignore_interrupts()
    sys.exit(128 + number)


if __name__ == "__main__":
    if sys.flags.optimize:
        sys.exit("FAIL the checks are asserts, and Python leaves them out with -O or PYTHONOPTIMIZE")
    if sys.platform != "linux":
        print("SKIP nothing to check: only Linux lets a process hide its open files from its own user")
        sys.exit(0)
    for each in INTERRUPTS:
        signal.signal(each, interrupted)
    if len(sys.argv) == 5:  # One case, started by `main`.
        sys.exit(run_case(sys.argv[1], sys.argv[2], Path(sys.argv[3]), sys.argv[4]))
    browser = sys.argv[2] if len(sys.argv) > 2 else shutil.which("google-chrome")
    sys.exit(main(str(Path(sys.argv[1]).resolve()), browser))

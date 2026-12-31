#!/usr/bin/env python3
"""Checks how an app that bdev gave up is used again: once nothing of it is left, and not before.

Usage: verify-way-out-of-orphaned.py <bdev> [case ...]
"""

from contextlib import suppress
import fcntl
from http.client import HTTPConnection
import json
import os
from pathlib import Path
import re
import signal
import socket
import subprocess
import sys
import tempfile
import time
from urllib.parse import urlsplit

LINUX = sys.platform == "linux"
# Like `npm run dev`: the main process only starts the server and waits for it.
WRAPPER = """
import subprocess, sys
home = sys.argv[1]
server = subprocess.Popen([sys.executable, "-u", home + "/server.py", home])
open(home + "/server", "w").write(str(server.pid))
server.wait()
"""
SERVER = """
import ctypes, os, socket, subprocess, sys, threading, time
home = sys.argv[1]
HELPER = '''
import ctypes, os, sys, time
home, kind = sys.argv[1:]
if kind == "unreadable": ctypes.CDLL(None).prctl(4, 0, 0, 0, 0)
open(home + "/new", "w").write(str(os.getpid()))
os.replace(home + "/new", home + "/helper")
time.sleep(60)
'''
def helpers():
    while not os.path.exists(home + "/start"): time.sleep(.01)
    subprocess.Popen([sys.executable, "-c", HELPER, home, open(home + "/start").read()], start_new_session=True, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
threading.Thread(target=helpers, daemon=True).start()
server = socket.socket()
server.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
server.bind(("127.0.0.1", int(os.environ["PORT"])))
server.listen(16)
open(home + "/port", "w").write(os.environ["PORT"])
while True:
    conn, _ = server.accept()
    try:
        conn.settimeout(1)
        conn.recv(4096)
        conn.sendall(b"HTTP/1.1 200 OK\\r\\nContent-Length: 2\\r\\nConnection: close\\r\\n\\r\\nok")
    except OSError: pass
    conn.close()
"""


def until(done, seconds=10, late="timed out"):
    end = time.monotonic() + seconds
    while not done():
        assert time.monotonic() < end, late
        time.sleep(.02)


def crc32c(data):
    crc = 0xFFFFFFFF
    for byte in data:
        crc ^= byte
        for _ in range(8):
            crc = crc >> 1 ^ (0x82F63B78 if crc & 1 else 0)
    return crc ^ 0xFFFFFFFF


def end(pid):
    """Kills a process and waits until it has ended."""
    with suppress(ProcessLookupError):
        os.kill(pid, signal.SIGKILL)
    def ended():
        stat = subprocess.run(["ps", "-o", "stat=", "-p", str(pid)], text=True, capture_output=True).stdout.strip()
        return not stat or stat.startswith("Z")
    until(ended)


class Fixture:
    """One daemon with its own state and one app. Leaving it ends everything it started."""

    def __init__(self, bdev, base):
        self.bdev, self.root = bdev, Path(base)
        self.state, self.home, self.repo = self.root / "state", self.root / "home", self.root / "repo"

    def __enter__(self):
        self.home.mkdir()
        (self.home / "wrapper.py").write_text(WRAPPER)
        (self.home / "server.py").write_text(SERVER)
        subprocess.run(["git", "init", "-q", "-b", "main", self.repo], check=True)
        self.json("daemon", "start")
        self.launch = ("run", "--cwd", self.repo, "--adapter", "custom")
        self.command = ("--", sys.executable, "-u", self.home / "wrapper.py", self.home)
        self.first = self.json(*self.launch, command=self.command)
        self.preview = self.first["preview_id"]
        assert self.asks() == "ok"
        return self

    def __exit__(self, *_):
        for pid in self.left():
            end(pid)
        until(lambda: not self.left())

    def left(self, pid=None):
        """The running processes whose command line names this fixture's own folder, or only `pid`."""
        lines = subprocess.run(["ps", "-axww", "-o", "pid=,stat=,command="], text=True, capture_output=True).stdout
        rows = [line.split(None, 2) for line in lines.splitlines() if f"{self.root}/" in line]
        return [int(row[0]) for row in rows if not row[1].startswith("Z") and pid in (None, int(row[0]))]

    def run(self, *args, command=()):
        return subprocess.run([self.bdev, *map(str, args), "--state-dir", self.state, *map(str, command)],
                              text=True, capture_output=True, timeout=60)

    def json(self, *args, command=()):
        done = self.run(*args, "--json", command=command)
        assert done.returncode == 0, (args[:2], done.returncode, " ".join(done.stderr.split())[-500:])
        return json.loads(done.stdout)

    def service(self):
        return self.json("list")["services"][0]

    def asks(self):
        url = urlsplit(self.first["url"])
        client = HTTPConnection("127.0.0.1", url.port, timeout=10)
        client.request("GET", "/", headers={"Host": url.netloc})
        text = client.getresponse().read().decode()
        client.close()
        return text

    def number(self, name):
        until(lambda: (self.home / name).exists() and (self.home / name).read_text())
        return int((self.home / name).read_text())

    def kill_daemon(self):
        """The daemon is killed, as in a crash, so nothing stops the app."""
        with open(self.state / "daemon.lock") as lock:
            end(json.load(lock)["pid"])
            fcntl.flock(lock, fcntl.LOCK_EX)  # Free only once the daemon has really ended.

    def given_up(self, helper=None):
        """The daemon and then the main process are killed, and the server lives on. Returns the server's PID."""
        server = self.number("server")
        self.kill_daemon()
        if helper:
            (self.home / "start").write_text(helper)
            self.helper = self.number("helper")
        end(self.first["process"]["pid"])
        self.json("daemon", "start")
        assert self.service()["state"] == "orphaned", self.service()
        return server

    def end_with_log_writer(self, server):
        """Ends the server and waits for the app's log writer, which then ends by itself. `refused` compares the processes."""
        lines = subprocess.run(["ps", "-axww", "-o", "pid=,command="], text=True, capture_output=True).stdout.splitlines()
        writers = [int(line.split()[0]) for line in lines if " __log-writer " in line and f"{self.root}/" in line]
        assert len(writers) == 1, f"not exactly one log writer: {writers}"
        end(server)
        until(lambda: not self.left(writers[0]), late=f"the log writer {writers[0]} has not ended 10 seconds after the server")

    def from_another_system_start(self):
        """Changes the saved launch as if the system had started again since. No daemon may run."""
        change = lambda text: re.subn(r'("system_start_id":")[0-9A-Fa-f-]{36}"', r'\g<1>11111111-2222-4333-8444-555555555555"', text)
        snapshot, journal = self.state / "state.json", self.state / "journal.jsonl"
        changed, lines = 0, []
        for line in journal.read_text().splitlines():
            seq, size, op = re.fullmatch(r'\{"seq":(\d+),"len":(\d+),"crc32c":"\w+","op":(.*)\}', line).groups()
            op, count = change(op)
            changed += count
            lines.append(f'{{"seq":{seq},"len":{size},"crc32c":"{crc32c(f"{seq}:{size}:{op}".encode()):08x}","op":{op}}}\n')
        journal.write_text("".join(lines))
        if snapshot.exists():
            text, count = change(snapshot.read_text())
            changed += count
            snapshot.write_text(text)
        assert changed, "no launch was saved with the start of the system"

    def refused(self, *texts):
        """Nothing changes, nothing is signaled, and each command says why."""
        before = self.left()
        for args, command in ((("start", self.preview), ()), (self.launch, self.command), (("stop", self.preview), ())):
            done = self.run(*args, command=command)
            assert done.returncode != 0 and "error [SERVICE_ORPHANED]: " in done.stderr, done
            for text in texts:
                assert text in done.stderr, f"{args[0]}: no '{text}' in {' '.join(done.stderr.split())}"
        assert self.service()["state"] == "orphaned" and set(before) <= set(self.left()), self.service()

    def runs_again(self, *how, command=()):
        snap = self.json(*how, command=command)
        snap = snap.get("service", snap)
        assert snap["ready"] and self.asks() == "ok", snap
        assert (snap["preview_id"], snap["url"]) == (self.preview, self.first["url"]), "another preview or link"


def start(fx):
    server = fx.given_up()
    fx.refused(f"process {server} (", "still runs")
    end(server)
    # A process that others started since then, and that cannot be read on Linux, says nothing about this app.
    code = "import ctypes, time; ctypes.CDLL(None).prctl(4, 0, 0, 0, 0); print(1, flush=True); time.sleep(60)" if LINUX else "print(1, flush=True); import time; time.sleep(60)"
    with subprocess.Popen([sys.executable, "-c", code], stdout=subprocess.PIPE) as other:
        other.stdout.readline()
        try:
            fx.runs_again("start", fx.preview)
        finally:
            other.kill()
    return "refused while the server runs, then started with the same link"


def run(fx):
    end(fx.given_up())
    fx.runs_again(*fx.launch, command=fx.command)
    return "a run works too once the server has ended"


def stop(fx):
    end(fx.given_up())
    assert fx.json("stop", fx.preview)["state"] == "stopped"
    service = fx.service()
    assert service["state"] == "stopped" and service["failure"] is None, service
    fx.runs_again("start", fx.preview)
    return "a stop leaves a stopped app without a failure"


def daemon(fx):
    server = fx.given_up()
    fx.kill_daemon()
    fx.json("daemon", "start")
    assert fx.service()["state"] == "orphaned" and fx.left(server), fx.service()
    fx.kill_daemon()
    end(server)
    fx.json("daemon", "start")
    service = fx.service()
    assert service["state"] == "stopped" and service["failure"] is None, service
    fx.runs_again("start", fx.preview)
    return "a starting daemon looks once more"


def together(fx):
    end(fx.given_up())
    asks = [("start", fx.preview), fx.launch, ("start", fx.preview), fx.launch]
    running = [subprocess.Popen([fx.bdev, *map(str, args), "--state-dir", fx.state, *map(str, fx.command if args[0] == "run" else ())],
                                text=True, stdout=subprocess.PIPE, stderr=subprocess.PIPE) for args in asks]
    said = [(task.communicate(timeout=60)[1], task.returncode) for task in running]
    assert any(code == 0 for _, code in said), said
    assert not any("SERVICE_ORPHANED" in text for text, _ in said), said
    service = fx.service()
    assert service["ready"] and (service["preview_id"], service["url"]) == (fx.preview, fx.first["url"]), service
    servers = subprocess.run(["ps", "-axww", "-o", "command="], text=True, capture_output=True).stdout.splitlines()
    assert sum(f"{fx.home}/server.py" in line for line in servers) == 1, "not exactly one server"
    assert fx.asks() == "ok"
    return "four commands at the same time start it once"


def port(fx):
    fx.end_with_log_writer(fx.given_up())
    number = fx.number("port")
    with socket.socket() as other:
        other.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        def bound():
            with suppress(OSError):
                other.bind(("127.0.0.1", number))
                return True
        until(bound)
        other.listen()
        fx.refused(f"Port {number} ", f"process {os.getpid()} (", "not known to belong")
    fx.runs_again("start", fx.preview)
    return "another program on the port is named, and it blocks the start only while it is there"


def helper(fx):
    fx.end_with_log_writer(fx.given_up("plain"))
    fx.refused(f"process {fx.helper} (", "still runs")
    end(fx.helper)
    fx.runs_again("start", fx.preview)
    return "a process that bdev never saw is found by its launch number"


def unreadable(fx):
    fx.end_with_log_writer(fx.given_up("unreadable"))
    fx.refused(f"process {fx.helper} (", "could not read")
    end(fx.helper)
    fx.runs_again("start", fx.preview)
    return "a process that cannot be read, and that may be the app's, keeps everything as it is"


def restart(fx):
    # Nothing is left after a restart of the system, so a process that looks like a leftover is none.
    fx.end_with_log_writer(fx.given_up("unreadable" if LINUX else "plain"))
    fx.refused(f"process {fx.helper} (")
    fx.kill_daemon()
    fx.from_another_system_start()
    fx.json("daemon", "start")
    service = fx.service()
    assert service["state"] == "stopped" and service["failure"] is None, service
    fx.runs_again("start", fx.preview)
    assert fx.left(fx.helper), "the other process was ended"
    return "after another start of the system nothing blocks the app"


CASES = {"start": start, "run": run, "stop": stop, "daemon": daemon, "together": together, "port": port, "helper": helper, "restart": restart}
if LINUX:
    CASES["unreadable"] = unreadable


def main():
    bdev, failed = str(Path(sys.argv[1]).resolve()), 0
    for name in sys.argv[2:] or CASES:
        with tempfile.TemporaryDirectory(prefix="bdev-way-out-") as base:
            try:
                with Fixture(bdev, os.path.realpath(base)) as fx:
                    print(f"PASS {name}: {CASES[name](fx)}", flush=True)
            except AssertionError as err:
                failed += 1
                print(f"FAIL {name}: {str(err)[:600]}", flush=True)
    sys.exit(1 if failed else 0)


if __name__ == "__main__":
    main()

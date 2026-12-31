"""Check what a preview answers when its checkout changed while no daemon was running, and that
commands which only read leave a changed checkout to the next request or start."""

from concurrent.futures import ThreadPoolExecutor
from contextlib import suppress
from http.client import HTTPConnection
import fcntl
import json
import os
from pathlib import Path
import shutil
import signal
import subprocess
import sys
import tempfile
import time
from urllib.parse import urlsplit

APP = """
import http.server, os, socketserver
from pathlib import Path
class App(http.server.BaseHTTPRequestHandler):
    def do_GET(self):
        self.send_response(200)
        self.end_headers()
        self.wfile.write(b"original")
    def log_message(self, *args):
        pass
# HTTPServer looks up its own name between bind and listen. That can outlast the readiness deadline.
http.server.HTTPServer.server_bind = socketserver.TCPServer.server_bind
http.server.ThreadingHTTPServer(("127.0.0.1", int(os.environ["PORT"])), App).serve_forever()
"""


def git(*args):
    subprocess.run(["git", "-c", "user.name=t", "-c", "user.email=t@example.invalid", *map(str, args)],
                   check=True, capture_output=True, timeout=20)


class Fixture:
    def __init__(self, binary, base, name):
        self.binary, self.root = binary, Path(base) / name
        self.state, self.pids, self.daemon = self.root / "state", set(), 0
        self.root.mkdir()

    def __enter__(self):
        self.main = self.root / "main"
        git("init", "-q", "-b", "main", self.main)
        git("-C", self.main, "commit", "-q", "--allow-empty", "-m", "start")
        (self.root / "app.py").write_text(APP)
        self.boot()
        return self

    def __exit__(self, *_):
        # The slash keeps apart fixtures where one name starts with the other, such as `unreadable`.
        def left():
            lines = subprocess.run(["ps", "-axww", "-o", "pid=,stat=,command="], text=True, capture_output=True).stdout
            rows = [line.split(None, 2) for line in lines.splitlines() if f"{self.root}/" in line]
            return [int(row[0]) for row in rows if not row[1].startswith("Z")]

        for pid in {self.daemon, *self.pids, *left()}:
            if self.alive(pid):
                with suppress(ProcessLookupError):  # It ended after the look.
                    os.kill(pid, signal.SIGKILL)
        until(lambda: not left())  # The folder is removed next.

    def alive(self, pid):
        """True while `pid` runs and its command line names this fixture's own folder."""
        proc = subprocess.run(["ps", "-ww", "-o", "stat=,command=", "-p", str(pid)], text=True, capture_output=True)
        return bool(pid) and f"{self.root}/" in proc.stdout and not proc.stdout.lstrip().startswith("Z")

    def json(self, *args, command=()):
        proc = subprocess.run([self.binary, *map(str, args), "--state-dir", str(self.state), "--json", *map(str, command)],
                              text=True, capture_output=True, timeout=60)
        assert proc.returncode == 0 and not proc.stderr, proc
        return json.loads(proc.stdout)

    def error(self, *args):
        """The code of a command that must fail."""
        proc = subprocess.run([self.binary, *map(str, args), "--state-dir", str(self.state), "--json"],
                              text=True, capture_output=True, timeout=60)
        assert proc.returncode and not proc.stdout, (proc.returncode, proc.stdout, proc.stderr)
        return json.loads(proc.stderr)["error"]["code"]

    def renumber(self):
        """Save another device number for every checkout, as if its disk had been mounted anew."""
        def edit(value):
            for key, part in value.items() if isinstance(value, dict) else enumerate(value):
                if key in ("root_id", "git_dir_id", "common_dir_id"):
                    part["dev"] += 1_000_000
                elif isinstance(part, (dict, list)):
                    edit(part)
            return value

        state, journal, lines = self.state / "state.json", self.state / "journal.jsonl", []
        state.write_text(json.dumps(edit(json.loads(state.read_text())), indent=2) + "\n")
        for line in journal.read_text().splitlines():
            record = json.loads(line)
            assert sealed(record["seq"], record["op"]) == (record["len"], record["crc32c"]), "the journal format changed"
            record["len"], record["crc32c"] = sealed(record["seq"], edit(record["op"]))
            lines.append(json.dumps(record, separators=(",", ":"), ensure_ascii=False) + "\n")
        journal.write_text("".join(lines))

    def boot(self):
        self.json("daemon", "start")
        self.daemon = json.loads((self.state / "daemon.lock").read_text())["pid"]

    def crash(self):
        os.kill(self.daemon, signal.SIGKILL)
        until(lambda: not self.alive(self.daemon) and self.unlocked())

    def unlocked(self):
        """True once the killed daemon holds its lock no more. Linux empties the command line of a
        dying process before it closes its files, so `alive` can be false too early."""
        with open(self.state / "daemon.lock") as lock:
            try:
                fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError:
                return False
            # Closing is not enough: a process that another case starts just now has a copy of the open file until its exec.
            fcntl.flock(lock, fcntl.LOCK_UN)
        return True

    def linked(self, name):
        path = self.root / name
        git("-C", self.main, "worktree", "add", "-q", "-b", name, path)
        return path

    def run(self, path):
        snap = self.json("run", "--cwd", path, "--adapter", "custom",
                         command=("--", sys.executable, "-u", self.root / "app.py"))
        self.pids.add(snap["process"]["pid"])
        assert snap["ready"] and self.get(snap) == (200, "")
        return snap

    def get(self, snap):
        """The status and error code of the original bookmark. It never asks the daemon first."""
        url = urlsplit(snap["url"])
        client = HTTPConnection("127.0.0.1", url.port, timeout=10)
        try:
            client.request("GET", "/", headers={"Host": url.netloc})
            reply = client.getresponse()
            body = reply.read()
        finally:
            client.close()
        return reply.status, "" if reply.status == 200 else json.loads(body)["error"]["code"]

    def answers(self, snap, seconds=3):
        """Every different answer over a while, in order."""
        seen, deadline = [], time.monotonic() + seconds
        while time.monotonic() < deadline:
            now = self.get(snap)
            if not seen or seen[-1] != now:
                seen.append(now)
            time.sleep(.1)
        return seen


def sealed(seq, op):
    """The length and CRC-32C that the journal stores with an operation."""
    data, crc = json.dumps(op, separators=(",", ":"), ensure_ascii=False).encode(), 0xFFFFFFFF
    for byte in f"{seq}:{len(data)}:".encode() + data:
        crc ^= byte
        for _ in range(8):
            crc = crc >> 1 ^ (0x82F63B78 if crc & 1 else 0)
    return len(data), f"{crc ^ 0xFFFFFFFF:08x}"


def until(predicate, seconds=10):
    deadline = time.monotonic() + seconds
    while not predicate():
        assert time.monotonic() < deadline, "timed out"
        time.sleep(.02)


GONE = (410, "WORKTREE_REMOVED")
UNSURE = (503, "WORKTREE_METADATA_UNAVAILABLE")


def ends_gone(fx, snap, running):
    seen = fx.answers(snap)
    assert seen[-1] == GONE and (200, "") not in seen, seen
    code = fx.error("resolve", snap["preview_id"])
    assert code == GONE[1], code
    pid = snap["process"]["pid"]
    until(lambda: not fx.alive(pid))
    fx.crash()
    fx.boot()
    assert fx.answers(snap, 1) == [GONE], "the 410 did not survive another restart"
    return seen


def change(fx, path, kind):
    if kind == "deleted":
        shutil.rmtree(path)
    elif kind == "removed":
        git("-C", fx.main, "worktree", "remove", "--force", path)
    elif kind == "replaced":
        git("-C", fx.main, "worktree", "remove", "--force", path)
        git("-C", fx.main, "worktree", "add", "-q", path, path.name)


def gone(kind, main, running):
    def case(fx):
        path = fx.root / "solo" if main else fx.linked("feature")
        if main:
            git("init", "-q", "-b", "solo", path)
        snap = fx.run(path)
        if not running:
            fx.json("stop", snap["preview_id"])
        fx.crash()
        if main and kind == "replaced":
            shutil.rmtree(path)
            git("init", "-q", "-b", "solo", path)
        else:
            change(fx, path, kind)
        fx.boot()
        seen = ends_gone(fx, snap, running)
        return f"{seen}"
    case.__name__ = f"{'main' if main else 'linked'}_{kind}_{'running' if running else 'stopped'}"
    return case


def moved(fx):
    path = fx.linked("feature")
    snap = fx.run(path)
    fx.crash()
    target = fx.root / "elsewhere"
    git("-C", fx.main, "worktree", "move", path, target)
    fx.boot()
    seen = fx.answers(snap)
    assert GONE not in seen and (200, "") not in seen, seen
    return f"{seen}"


def stays_unsure(fx, snap, *words):
    """The page and `resolve` both say 503, also after another restart, and nothing is made permanent."""
    seen = fx.answers(snap, 2)
    assert seen[-1] == UNSURE and GONE not in seen and (200, "") not in seen, seen
    failure = fx.json("resolve", snap["preview_id"])["failure"]
    assert failure["code"] == UNSURE[1] and all(word in failure["message"] for word in words), failure
    fx.crash()
    fx.boot()
    again = fx.answers(snap, 2)
    assert again[-1] == UNSURE and GONE not in again and (200, "") not in again, again
    assert "tombstone_worktree" not in (fx.state / "journal.jsonl").read_text()
    entry = json.loads((fx.state / "state.json").read_text())["entries"][0]
    assert entry["preview_id"] == snap["preview_id"] and entry["state"] != "removed", entry
    return f"{seen}"


def away(name, hide, back, *words, main=False, renumber=False):
    """A checkout that cannot be found or read for a while. `hide` and `back` get its containing folder."""
    def case(fx):
        disk = fx.root / "disk"
        disk.mkdir()
        path = disk / "feature"
        if main:
            git("init", "-q", "-b", "solo", path)
        else:
            path = fx.linked("disk/feature")
        snap = fx.run(path)
        fx.crash()
        if renumber:
            fx.renumber()
        hide(fx, disk)
        try:
            fx.boot()
            seen = stays_unsure(fx, snap, f"bdev remove {snap['preview_id']}", *words)
        finally:
            back(fx, disk)
        until(lambda: fx.get(snap) == (200, ""))
        assert fx.json("resolve", snap["preview_id"])["url"] == snap["url"]
        return f"{seen}, and 200 once it was back"
    case.__name__ = name
    return case


def set_aside(fx, disk):
    disk.rename(fx.root / "aside")


def put_back(fx, disk):
    (fx.root / "aside").rename(disk)


def empty_mount(fx, disk):
    set_aside(fx, disk)
    (disk / "feature").mkdir(parents=True)


def mount_again(fx, disk):
    shutil.rmtree(disk)
    put_back(fx, disk)


def lock_and_hide(fx, disk):
    git("-C", fx.main, "worktree", "lock", disk / "feature")
    (disk / "feature").rename(fx.root / "aside")


def unhide(fx, disk):
    (fx.root / "aside").rename(disk / "feature")


AWAY = [
    away("unreadable", lambda fx, disk: (disk / "feature").chmod(0), lambda fx, disk: (disk / "feature").chmod(0o755)),
    away("unreadable_parent", lambda fx, disk: disk.chmod(0), lambda fx, disk: disk.chmod(0o755)),
    away("unreadable_parent_main", lambda fx, disk: disk.chmod(0), lambda fx, disk: disk.chmod(0o755), main=True),
    away("parent_missing", set_aside, put_back, "folder that contained it"),
    away("parent_missing_main", set_aside, put_back, "folder that contained it", main=True),
    away("empty_mount_point", empty_mount, mount_again, "another device", renumber=True),
    away("empty_mount_point_main", empty_mount, mount_again, "another device", main=True, renumber=True),
    away("locked", lock_and_hide, unhide, "locked"),
]


def removed_by_hand(fx):
    (fx.root / "disk").mkdir()
    snap = fx.run(fx.linked("disk/feature"))
    fx.crash()
    shutil.rmtree(fx.root / "disk")
    fx.boot()
    stays_unsure(fx, snap)
    fx.json("remove", snap["preview_id"])
    assert fx.get(snap) == GONE
    until(lambda: not fx.alive(snap["process"]["pid"]))
    return "parent gone for good, then 'bdev remove'"


def renumbered(main):
    def case(fx):
        path = fx.root / "solo" if main else fx.linked("feature")
        if main:
            git("init", "-q", "-b", "solo", path)
        snap = fx.run(path)
        fx.crash()
        fx.renumber()
        fx.boot()
        until(lambda: fx.get(snap) == (200, ""))
        now = fx.json("resolve", snap["preview_id"])
        assert [now[k] for k in ("url", "worktree_id")] == [snap[k] for k in ("url", "worktree_id")]
        assert now["process"]["pid"] == snap["process"]["pid"]
        saved = [json.loads(line)["op"] for line in (fx.state / "journal.jsonl").read_text().splitlines()]
        assert any(op["op"] == "relocate_worktree" and op["root_id"]["dev"] == path.stat().st_dev for op in saved)
        return "taken over by the daemon, same URL and process"
    case.__name__ = f"renumbered_{'main' if main else 'linked'}"
    return case


def renumbered_run(fx):
    path = fx.linked("feature")
    snap = fx.run(path)
    fx.json("stop", snap["preview_id"])
    fx.crash()
    fx.renumber()
    again = fx.json("register", "--path", path)
    assert (again["preview_id"], again["host"]) == (snap["preview_id"], snap["host"]), again
    fx.boot()
    assert fx.run(path)["url"] == snap["url"]
    return "'register' and 'run' keep the preview ID and URL"


def renumbered_unproven(fx):
    """Without the ID file in the Git folder nothing proves that it is the same checkout."""
    path = fx.root / "solo"
    git("init", "-q", "-b", "solo", path)
    (path / ".git").chmod(0o555)
    try:
        snap = fx.run(path)
        fx.crash()
        fx.renumber()
        fx.boot()
        seen = stays_unsure(fx, snap, f"bdev remove {snap['preview_id']}")
        fx.json("remove", snap["preview_id"])
        assert fx.run(path)["preview_id"] != snap["preview_id"] and fx.get(snap) == GONE
    finally:
        (path / ".git").chmod(0o755)
    return f"{seen}, and a new preview after 'bdev remove'"


# What the commands and the HTTP routes that only read answer, by the last word of their name.
FIELDS = {
    "list": {"event_cursor", "services"},
    "status": {"event_cursor", "services"},
    "diagnostics": {"event_cursor", "diagnostics"},
    "inspect": {"event_cursor", "service", "endpoint", "diagnostics"},
    "logs": {"service_id", "preview_id", "from_cursor", "next_cursor", "earliest_cursor", "available_end_cursor",
             "lines", "truncated", "dropped_bytes", "write_error_count", "writer_exited"},
}
# How a preview is shown whose checkout changed while its app kept running: state, ready and failure code.
SHOWN = {
    "untouched": ("ready", True, None),
    "deleted": ("removed", False, GONE[1]),
    "replaced": ("removed", False, GONE[1]),
    "moved": ("starting", False, None),
    "hidden": ("starting", False, UNSURE[1]),
}


def check_read(kind, route, targeted, failed, text, name, other):
    """Compare one answer about the preview `name` with what `kind` must give."""
    data = json.loads(text)
    assert data.pop("schema") == "blood-localhost/v1", (route, text)
    if targeted and SHOWN[kind][0] == "removed":
        assert failed and set(data) == {"error"} and data["error"]["code"] == GONE[1], (route, text)
        return
    assert not failed and data.pop("daemon_id") and set(data) == FIELDS[route], (route, text)
    if route == "logs":
        assert data["preview_id"] == name and isinstance(data["lines"], list), text
    shown = data.get("services", [data["service"]] if "service" in data else [])
    states = {snap["preview_id"]: (snap["state"], snap["ready"], (snap["failure"] or {}).get("code")) for snap in shown}
    if route in ("list", "status"):
        assert states == {name: SHOWN[kind], other: SHOWN["untouched"]}, (route, states)
    elif route == "inspect":
        assert states == {name: SHOWN[kind]} and bool(data["endpoint"]) == SHOWN[kind][1], (route, text)
    if "diagnostics" in data:
        found = [(item["code"], item["preview_id"]) for item in data["diagnostics"]]
        assert found == ([("SERVICE_NOT_READY", name)] if kind == "hidden" else []), (route, found)


def reads(kind):
    """Neither the saved registry nor the app may change, whatever happened to the checkout."""
    def case(fx):
        (fx.root / "disk").mkdir()
        path = fx.linked("disk/feature")
        snap, other = fx.run(path), fx.run(fx.main)
        name = snap["preview_id"]

        def http(route):
            url = urlsplit(snap["url"])
            client = HTTPConnection("127.0.0.1", url.port, timeout=10)
            try:
                client.request("GET", route, headers={"Host": f"bdev.localhost:{url.port}",
                                                      "X-Bdev-Control-Token": (fx.state / "control.token").read_text().strip()})
                reply = client.getresponse()
                return reply.status, reply.read().decode()
            finally:
                client.close()

        def saved():
            files = [(fx.state / part).read_bytes() for part in ("state.json", "journal.jsonl")]
            status, text = http("/v1/state")
            assert status == 200, text
            services = json.loads(text)["services"]
            for service in services:
                del service["revision"]["observed_at"]  # The time of this look.
            return files, services

        if kind == "moved":
            git("-C", fx.main, "worktree", "move", path, fx.root / "elsewhere")
        elif kind == "hidden":
            (fx.root / "disk").rename(fx.root / "away")
        elif kind != "untouched":
            shutil.rmtree(path)
            if kind == "replaced":
                git("-C", fx.main, "worktree", "prune")
                git("-C", fx.main, "worktree", "add", "-q", "--detach", path)
        before, answers = saved(), {}
        for _ in range(3):
            for args in (["inspect", name], ["logs", name], ["list"], ["status"]):
                proc = subprocess.run([fx.binary, *args, "--state-dir", str(fx.state), "--json"], text=True,
                                      capture_output=True, timeout=60)
                assert bool(proc.returncode) != bool(proc.stdout) == (not proc.stderr), (args, proc)
                check_read(kind, args[0], name in args, proc.returncode, proc.stdout or proc.stderr, name,
                           other["preview_id"])
                answers[args[0]] = proc.returncode
            for route in ("diagnostics", f"diagnostics?target={name}", f"services/inspect?target={name}",
                          f"services/logs?target={name}"):
                status, text = http(f"/v1/{route}")
                assert status == (GONE[0] if "?" in route and SHOWN[kind][0] == "removed" else 200), (route, status, text)
                check_read(kind, route.split("?")[0].split("/")[-1], "?" in route, status != 200, text, name,
                           other["preview_id"])
                answers[route.split("?")[0]] = status
        time.sleep(1)
        after = saved()
        assert after[0] == before[0], ("saved files changed", after[0], before[0])
        assert after[1] == before[1], [
            {key: (old[key], new[key]) for key in old if old[key] != new[key]} for old, new in zip(before[1], after[1])]
        assert fx.alive(snap["process"]["pid"]) and fx.alive(other["process"]["pid"]), "an app was stopped"
        # The comparison does notice a change: a request for the preview is allowed to make one.
        if kind in ("deleted", "replaced"):
            assert fx.answers(snap, 1)[-1] == GONE and saved()[0] != before[0]
        assert fx.get(other) == (200, "")
        return f"{answers}"
    case.__name__ = f"reads_{kind}"
    return case


def main():
    cases = [gone(kind, own, running) for kind in ("deleted", "removed", "replaced") for own in (False, True)
             for running in (True, False) if not (own and kind == "removed")] + [
                moved, *AWAY, removed_by_hand, renumbered(False), renumbered(True), renumbered_run, renumbered_unproven,
                *map(reads, ("untouched", "deleted", "replaced", "moved", "hidden"))]
    chosen = [case for case in cases if case.__name__ in sys.argv[2:]] or cases
    binary = str(Path(sys.argv[1]).resolve())

    def run(case):
        with Fixture(binary, base, case.__name__) as fx:
            return case(fx)

    with tempfile.TemporaryDirectory(prefix="bdev-offline-", dir="/tmp") as base, ThreadPoolExecutor(4) as pool:
        base = os.path.realpath(base)
        failed = 0
        for case, job in [(case, pool.submit(run, case)) for case in chosen]:
            try:
                print("PASS", case.__name__, job.result(), flush=True)
            except Exception as err:  # Report every case before failing.
                failed += 1
                print("FAIL", case.__name__, type(err).__name__, err, flush=True)
    sys.exit(1 if failed else 0)


main()

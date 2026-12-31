"""Check what `bdev tls trust`, `status` and `untrust` say about the user's own trust store.

Every case uses its own throwaway HOME, so no real keychain or database is read or changed. On Linux
bdev must never run `certutil`, so a stand-in tells if it did. One case runs the commands that bdev prints with the
real `certutil` on a throwaway database, and CI fails without it. On macOS a stand-in replaces `security`.

`--real-keychain` checks the search, the status and the removal of a certificate that is not
trusted in the real login keychain. It adds certificates there, so it runs only on a GitHub-hosted
machine, which is thrown away afterwards."""

import base64
import fcntl
import hashlib
import json
import os
from pathlib import Path
import re
import shlex
import shutil
import signal
import subprocess
import sys
import tempfile
import time

REAL = shutil.which("certutil")

# Runs instead of certutil and tells that somebody did, in one place for every HOME that a case sets.
CERTUTIL = """#!/bin/sh
echo "$*" >>%s
exit 1
"""

# Knows one certificate and, apart from it, its trust settings. `refuse` is a user who cancels.
# Like macOS it goes by the certificate in the file it is given, and `kill` ends bdev at that step. `plan` makes
# it wait there like the password window, also after bdev has ended.
SECURITY = """#!/bin/sh
chain="$HOME/chain" step=$1
for last; do :; done
[ "$(cat "$HOME/kill" 2>/dev/null)" = "$step" ] && kill -9 $PPID && exit 1
[ "$(cat "$HOME/plan" 2>/dev/null)" = "wait $step" ] && touch "$HOME/asking" && while [ -e "$HOME/plan" ]; do sleep 0.05; done
refused() { [ -e "$HOME/refuse" ] && echo "cancelled by the user" >&2; }
fp_of() { openssl x509 -in "$1" -noout -fingerprint -sha256 2>/dev/null | sed 's/.*=//; s/://g'; }
trusts() { fp=$(fp_of "$1") && [ -n "$fp" ] && [ "$fp" = "$(cat "$chain.trusted" 2>/dev/null)" ]; }
case $step in
  find-certificate) [ -e "$HOME/locked" ] && exit 36
    [ -e "$chain" ] || exit 0
    case " $* " in *" -p "*) cat "$HOME/unrelated.pem" "$chain" ;;
      *) printf 'SHA-256 hash: %s\nSHA-1 hash: AB\n' "$(fp_of "$chain")" ;; esac ;;
  verify-cert) trusts "$last" ;;
  add-trusted-cert) [ -e "$HOME/err" ] && cp "$HOME/err" "$HOME/err-seen"
    cp "$last" "$chain"; refused && exit 1; fp_of "$last" >"$chain.trusted" ;;
  delete-certificate)
    case " $* " in *" -t "*)
      refused && exit 1
      trusts "$chain" || { echo "no trust settings" >&2; exit 1; }
      rm "$chain.trusted" ;;
    esac
    rm "$chain" ;;
  remove-trusted-cert) refused && exit 1; trusts "$last" || { echo "no trust settings" >&2; exit 1; }
    rm "$chain.trusted" ;;
  *) exit 2 ;;
esac
"""


class Fixture:
    def __init__(self, binary, home):
        self.binary, self.home, self.state = binary, home, home / "state"
        self.db, self.export = home / ".pki/nssdb", home / ".local/share/ca-certificates"
        self.tools, self.begun, self.cwd = home / "tools", [], None
        self.tools.mkdir(parents=True)
        self.env = {"HOME": str(home), "PATH": f"{self.tools}:/usr/bin:/bin",
                    **{key: os.environ[key] for key in ("LD_LIBRARY_PATH", "TMPDIR") if key in os.environ}}
        self.tool("certutil", CERTUTIL % shlex.quote(str(home / "certutil-was-run")))
        self.fp = self.tls("init")["ca_fingerprint_sha256"]
        self.nick = f"Blood Localhost Dev CA ({self.fp[:16]})"

    def tool(self, name, text):
        (self.tools / name).write_text(text)
        (self.tools / name).chmod(0o755)

    def raw(self, *args):
        return subprocess.run([self.binary, "tls", *args, "--state-dir", str(self.state)],
                              env=self.env, cwd=self.cwd, text=True, capture_output=True, timeout=30,
                              start_new_session=True)  # No terminal, so nothing can wait for an answer.

    def tls(self, *args):
        proc = self.raw(*args, "--json")
        assert proc.returncode == 0, proc.stderr
        return json.loads(proc.stdout)

    @staticmethod
    def brief(answer):
        return {key: answer[key] for key in ("action", "trust_backend", "trust_installed", "trusted", "trust_problem")}

    def refused(self, *args):
        proc = self.raw(*args, "--json")
        assert proc.returncode > 0 and not proc.stdout, (proc.returncode, proc.stdout)
        error = json.loads(proc.stderr)["error"]
        return error["code"], error["message"]

    def killed(self, *args):
        assert self.raw(*args, "--json").returncode == -signal.SIGKILL

    def shows(self, installed, trusted, *words):
        """`status` looks again each time, and names a reason for everything short of trusted."""
        now = self.tls("status")
        assert (now["trust_installed"], now["trusted"]) == (installed, trusted), self.brief(now)
        assert all(word in (now["trust_problem"] or "") for word in words), self.brief(now)
        assert not trusted or now["trust_problem"] is None, self.brief(now)
        return now

    def stand_in(self):
        """Replaces `security`. Gives its certificate, its trust settings and the user's refusal."""
        shutil.copy(self.other(), self.home / "unrelated.pem")
        self.tool("security", SECURITY)
        return self.home / "chain", self.home / "chain.trusted", self.home / "refuse"

    def other(self, name="other"):
        """The CA of another state folder. NSS sees the same subject name as in ours."""
        path = self.home / f"{name}.pem"
        if not path.exists():
            spare = self.home / name
            subprocess.run([self.binary, "tls", "init", "--state-dir", spare, "--json"], env=self.env, check=True,
                           capture_output=True)
            shutil.copy(spare / "tls/ca.pem", path)
        return path

    def printed(self, answer):
        """The commands in what bdev tells the user to do."""
        lines = answer["trust_instructions"].splitlines()
        return [line.strip() for line in lines if line.startswith(("  certutil ", "  mkdir "))]

    def in_shell(self, command):
        """Runs a printed command as the user would, with the real certutil."""
        path = f"{Path(REAL).parent}:/usr/bin:/bin"
        subprocess.run(["/bin/sh", "-c", command], check=True, env={**self.env, "PATH": path}, capture_output=True)

    def database(self, folder=None):
        """The flags and the fingerprint of every certificate in a real database, by name."""
        def certutil(*args):
            return subprocess.run([REAL, "-d", f"sql:{folder or self.db}", *args], check=True, text=True,
                                  capture_output=True, env=self.env).stdout
        names = re.findall(r"^(\S.*?)\s+([a-zA-Z]*,[a-zA-Z]*,[a-zA-Z]*)\s*$", certutil("-L"), re.M)
        return {name: (flags, fingerprints(certutil("-L", "-a", "-n", name))) for name, flags in names}

    def plan(self, step, flag):
        (self.home / "plan").write_text(f"{step} {flag}")

    def go_on(self):
        (self.home / "plan").unlink()

    def begin(self, *args):
        """Starts a command and leaves it running."""
        proc = subprocess.Popen([self.binary, "tls", *args, "--state-dir", str(self.state), "--json"], env=self.env,
                                text=True, stdout=subprocess.PIPE, stderr=subprocess.PIPE, start_new_session=True)
        self.begun.append(proc)
        return proc

    def end(self):
        """Ends what a failed case left running, with the stand-ins it started."""
        for proc in self.begun:
            try:
                os.killpg(proc.pid, signal.SIGKILL)
            except (ProcessLookupError, PermissionError):  # macOS says the latter for a group of zombies.
                pass
            proc.wait()

    @staticmethod
    def ended(proc):
        out, err = proc.communicate(timeout=30)
        assert proc.returncode == 0, err
        return json.loads(out)

    def asked(self):
        """Starts `trust` and returns once it waits for the user's answer."""
        self.plan("wait", "add-trusted-cert")
        (self.home / "asking").unlink(missing_ok=True)
        proc = self.begin("trust")
        until(lambda: (self.home / "asking").exists() or proc.poll() is not None)
        assert proc.poll() is None, proc.communicate()
        return proc

    def half_renewed(self):
        """Starts `init --renew` and stops it after its first file, before it saves the state."""
        leaf, saved = self.state / "tls/leaf.pem", self.state / "tls/tls-state.json"
        for _ in range(20):
            old, before = leaf.read_bytes(), saved.read_bytes()
            proc = self.begin("init", "--renew")
            while leaf.read_bytes() == old and proc.poll() is None:
                pass
            proc.send_signal(signal.SIGSTOP)
            if leaf.read_bytes() != old and saved.read_bytes() == before:
                return proc
            proc.send_signal(signal.SIGCONT)
            self.ended(proc)
        raise AssertionError("`init --renew` was never caught halfway")

    def busy(self, *args):
        started = time.monotonic()
        code, message = self.refused(*args)
        assert code == "TLS_BUSY" and "password window" in message, (code, message)
        assert time.monotonic() - started < 5

    def matches(self):
        """The certificates, both keys and the saved record belong together."""
        tls = self.state / "tls"
        state = json.loads((tls / "tls-state.json").read_text())

        def openssl(*args):
            return subprocess.run(["openssl", *map(str, args)], text=True, capture_output=True, check=True).stdout
        for name in ("ca", "leaf"):
            shown = openssl("x509", "-in", tls / f"{name}.pem", "-noout", "-fingerprint", "-sha256")
            assert shown.split("=")[1].strip().replace(":", "").lower() == state[f"{name}_fingerprint_sha256"], name
            assert openssl("x509", "-in", tls / f"{name}.pem", "-noout", "-pubkey") \
                == openssl("pkey", "-in", tls / f"{name}.key.pem", "-pubout"), f"the key of {name}.pem is another one"
        openssl("verify", "-CAfile", tls / "ca.pem", tls / "leaf.pem")
        return state

    def installed(self):
        """The fingerprint of our certificate that the user's store has now. On Linux that is only the copy."""
        if sys.platform == "darwin":
            trusted = self.home / "chain.trusted"
            return trusted.read_text().strip().lower() if trusted.exists() else None
        copies = [fingerprints(path.read_text()) for path in self.export.glob("bdev-ca-*")]
        assert len(copies) < 2 and all(len(found) == 1 for found in copies), copies
        return copies[0][0] if copies else None


def fingerprints(text):
    """Of every certificate in the text, in its order."""
    blocks = re.findall("-----BEGIN CERTIFICATE-----(.+?)-----END CERTIFICATE-----", text, re.S)
    return [hashlib.sha256(base64.b64decode(block)).hexdigest() for block in blocks]


def until(true, seconds=10):
    end = time.monotonic() + seconds
    while not true():
        assert time.monotonic() < end, "waited too long"
        time.sleep(0.02)


def user_store(fx):
    if sys.platform == "darwin":
        fx.stand_in()


def rotate_while_asked(fx):
    """The certificate that is installed is the recorded one, whatever happens to ca.pem meanwhile."""
    user_store(fx)
    current, other = fx.state / "tls/ca.pem", fx.other("replacement").read_bytes()
    proc = fx.asked()
    try:
        fx.shows(False, False)  # Answers while `trust` waits.
        fx.busy("init", "--rotate-ca")
        fx.busy("init", "--renew")
        fx.busy("trust")
        good = current.read_bytes()
        current.write_bytes(other)
    finally:
        fx.go_on()
    fx.ended(proc)
    current.write_bytes(good)
    state = fx.matches()
    assert fx.installed() == state["trusted_ca_fingerprint"] == fx.fp and state["trusted"]
    assert fx.tls("untrust")["action"] == "untrusted" and fx.installed() is None


def trust_while_renewing(fx):
    """A renewal never saves a record that forgets a certificate trusted meanwhile."""
    user_store(fx)
    proc = fx.half_renewed()
    try:
        fx.busy("trust")
        assert fx.installed() is None
    finally:
        proc.send_signal(signal.SIGCONT)
    fx.ended(proc)
    assert fx.tls("trust")["trusted"] is (sys.platform == "darwin")
    assert fx.matches()["trusted_ca_fingerprint"] == fx.installed() == fx.fp
    fx.tls("init", "--renew")
    assert fx.matches()["trusted_ca_fingerprint"] == fx.fp
    done = fx.tls("untrust")["action"]
    assert done == ("untrusted" if sys.platform == "darwin" else "copy_removed") and fx.installed() is None


def untrust_while_asked(fx):
    user_store(fx)
    proc = fx.asked()
    try:
        fx.busy("untrust")
    finally:
        fx.go_on()
    assert fx.ended(proc)["trusted"] and fx.installed() == fx.fp
    assert fx.tls("untrust")["action"] == "untrusted" and fx.installed() is None


def killed_while_asked(fx):
    """The question outlives `trust` and can still install the certificate, so nothing else may change it."""
    user_store(fx)
    proc = fx.asked()
    try:
        proc.kill()
        proc.wait()
        fx.busy("untrust")
        fx.busy("init", "--rotate-ca")
        fx.shows(False, False)
    finally:
        fx.go_on()
    until(lambda: fx.installed() == fx.fp)
    until(lambda: fx.raw("init").returncode == 0)
    fx.shows(True, True)
    assert fx.tls("untrust")["action"] == "untrusted" and fx.installed() is None


def renew_twice(fx):
    proc = fx.half_renewed()
    try:
        fx.busy("init", "--renew")
    finally:
        proc.send_signal(signal.SIGCONT)
    fx.ended(proc)
    fx.matches()
    assert fx.tls("init", "--renew")["action"] == "renewed_leaf"
    fx.matches()


def lock_held(fx):
    user_store(fx)
    before = fx.matches()
    with open(fx.state / "tls/tls.lock") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        for args in (["init", "--renew"], ["init", "--rotate-ca"], ["trust"], ["untrust"]):
            fx.busy(*args)
        fx.shows(False, False)
    assert fx.matches() == before and fx.installed() is None


def lock_file(fx):
    lock = fx.state / "tls/tls.lock"
    assert lock.stat().st_mode & 0o7777 == 0o600
    first = lock.stat().st_ino
    fx.tls("init", "--rotate-ca")
    assert lock.stat().st_ino == first
    lock.chmod(0o666)
    assert fx.refused("init", "--renew")[0] == "INSECURE_STATE_LAYOUT"
    lock.unlink()
    lock.symlink_to(fx.home / "elsewhere")
    assert fx.refused("init", "--renew")[0] == "INSECURE_STATE_LAYOUT" and not (fx.home / "elsewhere").exists()
    lock.unlink()
    # `status` neither needs the file nor makes it.
    fx.tls("status")
    assert not lock.exists()


def foreign_ca_key(fx):
    """A leaf signed with the key of another CA would be useless, so nothing is written."""
    fx.other()
    tls = fx.state / "tls"
    shutil.copy(fx.home / "other/tls/ca.key.pem", tls / "ca.key.pem")
    before = {path.name: path.read_bytes() for path in tls.iterdir()}
    code, message = fx.refused("init", "--renew")
    assert code == "TLS_CA_KEY_MISMATCH" and "--rotate-ca" in message, (code, message)
    assert {path.name: path.read_bytes() for path in tls.iterdir()} == before
    fx.tls("init", "--rotate-ca")
    fx.matches()


def linux_export_only(fx):
    # Other programs share this folder. A mode of 0775 is normal with a umask of 002.
    fx.export.mkdir(parents=True)
    fx.export.chmod(0o775)
    (fx.export / "other.crt").write_text("not ours")
    done = fx.tls("trust")
    assert done["action"] == "exported" and done["trust_backend"] == "linux-user-ca-dir", fx.brief(done)
    fx.shows(True, False, "only copied", "does not know whether a browser trusts it")
    assert fx.tls("status")["trust_instructions"] is None
    text = fx.raw("status").stdout
    assert "trust_installed: true\ntrusted: false\n" in text and "trust_problem: The certificate was only copied" in text
    copy = next(fx.export.glob("bdev-ca-*"))
    kept = copy.read_bytes()
    assert copy.stat().st_mode & 0o7777 == 0o644 and fx.installed() == fx.fp
    again = fx.tls("trust")
    assert again["action"] == "exported" and again["trust_instructions"] == done["trust_instructions"]
    assert again["trust_instructions"] in fx.raw("trust").stdout
    copy.unlink()
    fx.shows(False, False, "no longer")
    copy.write_bytes(fx.other().read_bytes())
    fx.shows(False, False, "fingerprint")
    assert fx.refused("untrust")[0] == fx.refused("trust")[0] == "STORE_CORRUPT" and copy.exists()
    copy.write_bytes(kept)
    done = fx.tls("untrust")
    assert done["action"] == "copy_removed" and not copy.exists() and fx.printed(done), fx.brief(done)
    fx.shows(False, False)
    assert fx.tls("untrust")["action"] == "already_untrusted"
    assert fx.export.stat().st_mode & 0o7777 == 0o775 and (fx.export / "other.crt").read_text() == "not ours"
    # A folder that is gone takes nothing with it, and `trust` makes a new one.
    fx.tls("trust")
    shutil.rmtree(fx.export)
    done = fx.tls("untrust")
    assert done["action"] == "copy_already_removed" and not fx.export.exists() and fx.printed(done), fx.brief(done)
    assert fx.tls("trust")["action"] == "exported" and fx.export.stat().st_mode & 0o022 == 0

    # The copy of an earlier CA goes away by itself, with the command for exactly that certificate.
    fx.tls("init", "--rotate-ca")
    fx.shows(False, False, "earlier CA", "bdev tls untrust")
    assert fx.refused("trust")[0] == "TLS_TRUST_CONFLICT" and fx.installed() == fx.fp
    done = fx.tls("untrust")
    assert done["action"] == "copy_removed" and fx.installed() is None and fx.nick in fx.printed(done)[-1]
    fx.tls("trust")
    assert fx.installed() == fx.tls("status")["ca_fingerprint_sha256"] != fx.fp


def linux_database_untouched(fx):
    """No command opens a browser database, and all work the same when nobody can."""
    fx.db.mkdir(parents=True)
    (fx.db / "cert9.db").write_bytes(b"not a database")
    fx.db.chmod(0)
    try:
        for args in (["trust"], ["status"], ["trust"], ["untrust"], ["trust"], ["init", "--renew"], ["untrust"]):
            done = fx.tls(*args)
            assert not done["trusted"], fx.brief(done)
    finally:
        fx.db.chmod(0o700)
    assert (fx.db / "cert9.db").read_bytes() == b"not a database" and len(list(fx.db.iterdir())) == 1


def linux_browser_folders(fx):
    """The commands name the database that a browser takes. What is no folder, or cannot be looked at,
    counts as not there, and stops neither `trust` nor `untrust`."""
    saved, wrong = fx.state / "tls/tls-state.json", []
    before = saved.read_bytes()

    def file(path):
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text("a file")

    def link(path):
        path.parent.mkdir(parents=True, exist_ok=True)
        path.symlink_to("nowhere")

    def closed(path):
        path.mkdir(parents=True)
        path.chmod(0)

    old, new = ".pki/nssdb", ".local/share/pki/nssdb"
    for name, odd, make, data, real in (
            ("the older database is a file", old, file, None, new),
            ("the older database is a broken link", old, link, None, new),
            (".pki is a file", ".pki", file, None, new),
            (".pki cannot be searched", ".pki", closed, None, new),
            ("the newer database is a file", new, file, None, None),
            ("the data folder is /dev/null", None, None, "/dev/null", None),
            ("the data folder is a file", "data", file, "data", None),
            ("pki in the data folder is a file", "data/pki", file, "data", None),
            ("the data folder cannot be searched", "data", closed, "data", None),
            ("the older database is a link to a folder", None, None, None, old)):
        home = fx.home / name.replace("/", "")
        home.mkdir()
        fx.env["HOME"] = str(home)
        fx.env.pop("XDG_DATA_HOME", None)
        if data:
            fx.env["XDG_DATA_HOME"] = str(home / data)
        if odd:
            make(home / odd)
        if real == old:
            (home / "elsewhere").mkdir()
            (home / ".pki").mkdir()
            (home / old).symlink_to(home / "elsewhere")
        elif real:
            (home / real).mkdir(parents=True)
        saved.write_bytes(before)
        for step, action, count in (("trust", "exported", 1 if real else 3), ("untrust", "copy_removed", 1)):
            proc = fx.raw(step, "--json")
            if proc.returncode:
                wrong.append(f"{name}: {step} fails with {json.loads(proc.stderr)['error']['code']}")
                continue
            done = json.loads(proc.stdout)
            commands = fx.printed(done)
            named = shlex.split(commands[-1])[2]
            if (done["action"], named, len(commands)) != (action, f"sql:{home / (real or old)}", count):
                wrong.append(f"{name}: {step} gives {done['action']}, {commands}")
        if list((home / ".local/share/ca-certificates").glob("bdev-ca-*")):
            wrong.append(f"{name}: the copy is left")
        if json.loads(saved.read_text())["trusted_ca_fingerprint"]:
            wrong.append(f"{name}: the record is left")
        if make is closed:
            (home / odd).chmod(0o700)
    assert not wrong, "\n  ".join([""] + wrong)


def linux_relative_home(fx):
    """Every path in the commands is absolute, so they work in any folder."""
    fx.cwd, fx.env["HOME"] = fx.home, "-foo"
    home = fx.home / "-foo"
    make, create, add = map(shlex.split, fx.printed(fx.tls("trust")))
    db, copy = str(home / ".pki/nssdb"), next((home / ".local/share/ca-certificates").glob("bdev-ca-*"))
    assert make == ["mkdir", "-p", "-m", "700", "--", db], make
    assert create[2] == add[2] == f"sql:{db}" and add[-1] == str(copy), (create, add)
    subprocess.run(make, cwd="/", check=True)
    assert (home / ".pki/nssdb").stat().st_mode & 0o7777 == 0o700
    done = fx.tls("untrust")
    remove, = map(shlex.split, fx.printed(done))
    assert done["action"] == "copy_removed" and remove[2] == f"sql:{db}" and not copy.exists(), remove


def linux_earlier_record(fx):
    """An earlier bdev wrote to the database itself. This one shows the command and forgets the record."""
    saved, old = fx.state / "tls/tls-state.json", fx.home / "earlier/nssdb"
    before = saved.read_text()
    for rotated in (False, True):
        saved.write_text(json.dumps({**json.loads(before), "trust_backend": "linux-user-nss", "trust_target": str(old),
                                     "trusted_ca_fingerprint": fx.fp, "trusted": True}))
        saved.chmod(0o600)
        if rotated:
            fx.tls("init", "--rotate-ca")
            fx.shows(False, False, "earlier CA", "bdev tls untrust")
        else:
            fx.shows(None, False, str(old), "does not know", "bdev tls untrust")
            code, message = fx.refused("trust")
            assert code == "TLS_TRUST_CONFLICT" and "bdev tls untrust" in message, message
        assert fx.installed() is None
        done = fx.tls("untrust")
        assert (done["action"], done["trust_installed"], done["trusted"]) == ("untracked", None, False), fx.brief(done)
        assert "no longer tracks it" in done["trust_problem"] and str(old) in done["trust_problem"], fx.brief(done)
        command, = fx.printed(done)
        assert shlex.split(command) == ["certutil", "-d", f"sql:{old}", "-D", "-n", fx.nick], command
        assert json.loads(saved.read_text())["trusted_ca_fingerprint"] is None and not old.exists()
        fx.shows(False, False)
        assert fx.tls("trust")["action"] == "exported" and fx.tls("untrust")["action"] == "copy_removed"


def linux_printed_commands(fx):
    """The printed commands do what they say to a real database, in every folder a browser may use."""
    odd = fx.home / "it's a home; $HOME"
    odd.mkdir()
    other, = fingerprints(fx.other().read_text())
    for home, data, folder in ((fx.home / "new", None, ".pki/nssdb"), (odd, None, ".pki/nssdb"),
                               (fx.home / "xdg", None, ".local/share/pki/nssdb"),
                               (fx.home / "data", "elsewhere", "elsewhere/pki/nssdb"),
                               (fx.home / "both", None, ".pki/nssdb")):
        home.mkdir(exist_ok=True)
        fx.env["HOME"], db = str(home), home / folder
        fx.env.pop("XDG_DATA_HOME", None)
        if data:
            fx.env["XDG_DATA_HOME"] = str(home / data)
        if home.name in ("xdg", "data", "both"):  # The browser ran before.
            for made in [db] + [home / ".local/share/pki/nssdb"] * (home.name == "both"):
                made.mkdir(parents=True)
                fx.in_shell(f"certutil -d {shlex.quote(f'sql:{made}')} -N --empty-password")
        commands = fx.printed(fx.tls("trust"))
        assert len(commands) == (1 if home.name in ("xdg", "data", "both") else 3), commands
        for command in commands[:-1]:
            fx.in_shell(command)
        # The CA of another state folder has the same subject name, and it has to stay.
        steps = [commands[-1], f"certutil -d {shlex.quote(f'sql:{db}')} -A -t C,, -n unrelated -i {shlex.quote(str(fx.other()))}"]
        for command in reversed(steps) if home.name in ("new", "xdg") else steps:
            fx.in_shell(command)
        found = fx.database(db)
        assert set(found) == {"unrelated", fx.nick} and found[fx.nick][0] == "C,,", found
        assert fx.fp in found[fx.nick][1], found
        removal, = fx.printed(fx.tls("untrust"))
        fx.in_shell(removal)
        found = fx.database(db)
        assert found == {"unrelated": ("C,,", [other])}, found
    fx.env["HOME"] = str(fx.home)


def isolated(fx):
    store = fx.home / "store"
    assert fx.tls("trust", "--trust-store-dir", str(store))["trusted"]
    fx.shows(True, True)
    copy = next(path for path in store.iterdir() if path.name.startswith("bdev-ca-"))
    copy.unlink()
    fx.shows(False, False, "missing")
    assert fx.tls("trust", "--trust-store-dir", str(store))["trusted"]
    # Ended after the files were written and before that was saved.
    saved = fx.state / "tls/tls-state.json"
    state = json.loads(saved.read_text())
    assert state["trusted"]
    saved.write_text(json.dumps({**state, "trusted": False}))
    fx.shows(True, True)
    shutil.rmtree(store)
    fx.shows(False, False, "missing")


def macos_stand_in(fx):
    chain, trusted, refuse = fx.stand_in()
    done = fx.tls("trust")
    assert done["action"] == "trusted", fx.brief(done)
    fx.shows(True, True)
    assert fx.tls("trust")["action"] == "already_trusted"
    trusted.unlink()
    fx.shows(True, False, "does not trust")
    assert fx.tls("trust")["action"] == "trusted"
    (fx.home / "locked").touch()
    fx.shows(None, False, "keychain")
    (fx.home / "locked").unlink()

    # The window can be out of sight, so the terminal says it first. JSON readers get only JSON.
    fx.tls("untrust")
    with open(fx.home / "err", "w") as err:
        subprocess.run([fx.binary, "tls", "trust", "--state-dir", fx.state], env=fx.env, check=True, timeout=30,
                       stdout=subprocess.DEVNULL, stderr=err)
    seen = (fx.home / "err-seen").read_text()
    assert "macOS may ask for your password in a window" in seen, seen
    (fx.home / "err").unlink()
    assert "in a window" in fx.raw("untrust").stderr
    assert not fx.raw("trust", "--json").stderr
    assert fx.tls("untrust")["action"] == "untrusted"
    # An isolated store opens no window, also when it is only known from the last trust.
    assert not fx.raw("trust", "--trust-store-dir", str(fx.home / "store")).stderr
    done = fx.raw("untrust")
    assert done.returncode == 0 and not done.stderr, done.stderr
    fx.tls("trust")

    # A user who refuses keeps both, and the next attempt still knows what to remove.
    refuse.touch()
    assert fx.refused("untrust") == ("TLS_UNTRUST_FAILED", "security delete-certificate failed: cancelled by the user")
    refuse.unlink()
    fx.shows(True, True)
    assert fx.tls("untrust")["action"] == "untrusted" and not chain.exists() and not trusted.exists()
    assert fx.tls("untrust")["action"] == "already_untrusted"

    # Deleted by hand. Its trust settings stay behind and must go as well.
    fx.tls("trust")
    chain.unlink()
    fx.shows(False, False, "no longer", "still trusts it", "bdev tls untrust")
    refuse.touch()
    assert fx.refused("untrust")[0] == "TLS_UNTRUST_FAILED" and trusted.exists()
    refuse.unlink()
    assert fx.tls("untrust")["action"] == "untrusted" and not trusted.exists()
    fx.tls("trust")
    chain.unlink()
    trusted.unlink()
    fx.shows(False, False, "no longer", "bdev tls trust")
    assert fx.tls("untrust")["action"] == "already_untrusted"

    # Installed, but the trust settings were never written.
    refuse.touch()
    assert fx.refused("trust")[0] == "TLS_TRUST_FAILED"
    refuse.unlink()
    fx.shows(True, False, "does not trust")
    assert fx.tls("untrust")["action"] == "untrusted" and not chain.exists()


def macos_own_copy(fx):
    """`untrust` removes exactly the certificate that was trusted, whatever happened to `ca.pem` since."""
    chain, trusted, refuse = fx.stand_in()
    tls = fx.state / "tls"
    current, copy, saved = tls / "ca.pem", tls / "trusted-ca.pem", tls / "tls-state.json"
    good = current.read_bytes()

    def damage():
        current.write_text("damaged")

    def rotate():
        assert fx.tls("init", "--rotate-ca")["action"] == "rotated_ca"
        fx.shows(False, False, "earlier CA", "bdev tls untrust")
        assert fx.refused("trust")[0] == "TLS_TRUST_CONFLICT"

    def install(complete):
        """`complete` is false for a user who cancels the window: installed, without trust settings."""
        refuse.touch()
        if complete:
            refuse.unlink()
            assert fx.tls("trust")["action"] == "trusted"
        else:
            assert fx.refused("trust")[0] == "TLS_TRUST_FAILED"
            refuse.unlink()
        assert copy.read_bytes() == current.read_bytes() and chain.exists() and trusted.exists() == complete
        assert "PRIVATE" not in copy.read_text()

    def removed(action="untrusted"):
        done = fx.tls("untrust")
        assert done["action"] == action and done["trust_problem"] is None, fx.brief(done)
        assert not chain.exists() and not trusted.exists() and not copy.exists()
        assert json.loads(saved.read_text())["trusted_ca_fingerprint"] is None

    # With full trust, after a cancelled window, and after the certificate was deleted by hand.
    # Without the copy, an unchanged ca.pem has the same certificate.
    for change in (damage, current.unlink, rotate, copy.unlink):
        for complete, by_hand in ((True, False), (False, False), (True, True)):
            install(complete)
            if by_hand:
                chain.unlink()
            change()
            removed()
            if change is not rotate:
                current.write_bytes(good)
            good = current.read_bytes()

    # Without both, the certificate is read back from the keychain.
    for change in (damage, current.unlink, rotate):
        for lose in (copy.unlink, lambda: copy.write_bytes(fx.other().read_bytes())):
            for complete in (True, False):
                install(complete)
                lose()
                change()
                if change is not rotate:
                    fx.shows(True, False, "no copy", "bdev tls untrust")
                if complete:
                    refuse.touch()
                    assert fx.refused("untrust")[0] == "TLS_UNTRUST_FAILED" and chain.exists() and trusted.exists()
                    refuse.unlink()
                removed()
                if change is not rotate:
                    current.write_bytes(good)
                good = current.read_bytes()

    # Nothing is left to ask macOS with. That is no clean removal, but it does not hold the user either.
    install(True)
    fp = fx.tls("status")["ca_fingerprint_sha256"]
    for lost in (chain, copy, current):
        lost.unlink()
    fx.shows(False, False, "no copy", "bdev tls untrust")
    done = fx.tls("untrust")
    assert (done["action"], done["trust_installed"], done["trusted"]) == ("untracked", None, False), fx.brief(done)
    assert all(word in done["trust_problem"] for word in (fp, "Blood Localhost", "could not check", "Keychain Access"))
    assert trusted.exists() and fx.tls("untrust")["action"] == "already_untrusted"
    current.write_bytes(good)
    trusted.unlink()

    # Ended after the copy was written, before and after the state named it.
    before = saved.read_bytes()
    (fx.home / "kill").write_text("add-trusted-cert")
    fx.killed("trust")
    (fx.home / "kill").unlink()
    assert copy.read_bytes() == good and not chain.exists()
    fx.shows(False, False, "no longer")
    removed("already_untrusted")
    copy.write_bytes(good)
    saved.write_bytes(before)
    fx.shows(False, False)
    assert fx.tls("untrust")["action"] == "already_untrusted"
    assert fx.tls("init", "--rotate-ca")["action"] == "rotated_ca"
    install(True)
    removed()

    # A copy that cannot be written stops `trust` before it touches the state or the keychain.
    before = saved.read_bytes()
    copy.symlink_to(fx.home / "elsewhere")
    fx.refused("trust")
    assert saved.read_bytes() == before and not chain.exists()


def macos_real_keychain(fx):
    """Search, status and removal of a certificate that is not trusted, in the real login keychain.

    Setting trust always waits for the password in a window, so no script can finish it. This ends
    `trust` at that window."""
    def security(*args):
        return subprocess.run(["security", *map(str, args)], text=True, capture_output=True, timeout=20)

    def there(fp):
        found = security("find-certificate", "-a", "-Z", keychain)
        assert found.returncode == 0, found.stderr
        return fp.upper() in found.stdout

    keychain, own = Path(os.environ["HOME"]) / "Library/Keychains/login.keychain-db", fx.state / "tls/ca.pem"
    assert keychain.is_file(), "there is no login keychain"
    unrelated = fx.other()
    other_fp = json.loads((fx.home / "other/tls/tls-state.json").read_text())["ca_fingerprint_sha256"]
    fx.env["HOME"] = os.environ["HOME"]
    added = security("add-certificates", "-k", keychain, unrelated)
    assert added.returncode == 0 and there(other_fp) and not there(fx.fp), added.stderr

    waiting = subprocess.Popen([fx.binary, "tls", "trust", "--state-dir", str(fx.state)], env=fx.env, text=True,
                               stdout=subprocess.DEVNULL, stderr=subprocess.PIPE, start_new_session=True)
    try:
        note = waiting.stderr.readline()
        time.sleep(5)
        assert waiting.poll() is None and "in a window" in note, (waiting.poll(), note)
    finally:
        os.killpg(waiting.pid, signal.SIGKILL)
        waiting.communicate(timeout=20)
    present = there(fx.fp)
    print("certificate in the keychain after trust ended at the window:", present, flush=True)
    if not present:
        fx.shows(False, False, "no longer")
        added = security("add-certificates", "-k", keychain, own)
        assert added.returncode == 0 and there(fx.fp), added.stderr
    fx.shows(True, False, "does not trust")

    # The certificate to remove is then only in the keychain, and `untrust` has to read it from there.
    assert fx.tls("init", "--rotate-ca")["action"] == "rotated_ca"
    (fx.state / "tls/trusted-ca.pem").unlink()
    # Nothing was trusted, so this needs no password. With real trust settings macOS may ask for one.
    assert fx.tls("untrust")["action"] == "untrusted"
    assert not there(fx.fp), "the certificate is still in the keychain"
    assert there(other_fp), "an unrelated certificate was removed"
    fx.shows(False, False)


def main():
    cases = [isolated, renew_twice, lock_held, lock_file, foreign_ca_key, trust_while_renewing]
    if sys.argv[2:] == ["--real-keychain"]:
        hosted = os.environ.get("GITHUB_ACTIONS") == "true" and os.environ.get("RUNNER_ENVIRONMENT") == "github-hosted"
        if sys.platform != "darwin" or not hosted:
            sys.exit("refused: --real-keychain runs only on a GitHub-hosted Mac")
        cases = [macos_real_keychain]
    elif sys.platform == "darwin":
        cases += [macos_stand_in, macos_own_copy, rotate_while_asked, untrust_while_asked, killed_while_asked]
    else:
        cases += [linux_export_only, linux_database_untouched, linux_browser_folders, linux_relative_home,
                  linux_earlier_record]
        if REAL:
            cases.append(linux_printed_commands)
        else:
            print("SKIP the printed commands, because certutil is not on PATH", flush=True)
            if os.environ.get("CI") == "true":
                sys.exit("FAIL: in CI this case must run")
    failed = 0
    for case in cases:
        with tempfile.TemporaryDirectory(prefix="bdev-trust-", dir="/tmp") as home:
            fx = Fixture(str(Path(sys.argv[1]).resolve()), Path(home).resolve())
            try:
                case(fx)
                assert not (fx.home / "certutil-was-run").exists(), "bdev ran certutil"
                print("PASS", case.__name__, flush=True)
            except Exception as err:  # Report every case before failing.
                failed += 1
                print("FAIL", case.__name__, type(err).__name__, err, "line", err.__traceback__.tb_next.tb_lineno
                      if err.__traceback__.tb_next else "", flush=True)
            finally:
                fx.end()
    sys.exit(1 if failed else 0)


main()

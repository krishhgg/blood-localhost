"""Check what `bdev tls trust`, `status` and `untrust` say about the user's own trust store.

Every case uses its own throwaway HOME, so no real keychain or database is read or changed. On Linux
the NSS cases need `certutil` on PATH, and CI fails without it. On macOS a stand-in replaces the `security` command.

`--real-keychain` checks the search, the status and the removal of a certificate that is not
trusted in the real login keychain. It adds certificates there, so it runs only on a GitHub-hosted
machine, which is thrown away afterwards."""

import base64
import hashlib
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

REAL = shutil.which("certutil")

# Runs instead of certutil. It can fail one step, only claim to have done it, wait in it like a password question, or
# kill bdev just before or after it. The plan names that step, an argument of the call, and which one of those calls it is.
WRAPPER = """#!/bin/sh
step= flag= nth=
[ -e "$HOME/plan" ] && read -r step flag nth <"$HOME/plan"
case " $* " in *" $flag "*) ;; *) step= ;; esac
if [ -n "$step" ] && [ -n "$nth" ]; then
  count=$(($(cat "$HOME/count") + 1)); echo $count >"$HOME/count"
  [ $count = "$nth" ] || step=
fi
[ "$step" = fail ] && { echo "certutil: planned failure" >&2; exit 255; }
[ "$step" = skip ] && exit 0
[ "$step" = before ] && kill -9 $PPID && exit 1
[ "$step" = wait ] && touch "$HOME/asking" && while [ -e "$HOME/plan" ]; do sleep 0.05; done
"$REAL_CERTUTIL" "$@"; code=$?
[ "$step" = after ] && kill -9 $PPID
exit $code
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
        self.tools, self.begun = home / "tools", []
        self.unrelated_first = False
        self.tools.mkdir(parents=True)
        self.env = {"HOME": str(home), "PATH": f"{self.tools}:/usr/bin:/bin", "REAL_CERTUTIL": str(REAL),
                    **{key: os.environ[key] for key in ("LD_LIBRARY_PATH", "TMPDIR") if key in os.environ}}
        self.fp = self.tls("init")["ca_fingerprint_sha256"]
        self.nick = f"Blood Localhost Dev CA ({self.fp[:16]})"

    def tool(self, name, text):
        (self.tools / name).write_text(text)
        (self.tools / name).chmod(0o755)

    def raw(self, *args):
        return subprocess.run([self.binary, "tls", *args, "--state-dir", str(self.state)],
                              env=self.env, text=True, capture_output=True, timeout=30,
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
        """`status` looks again each time, and names a reason for everything short of trusted. With `words` it must have one."""
        now = self.tls("status")
        assert (now["trust_installed"], now["trusted"]) == (installed, trusted), self.brief(now)
        assert all(word in (now["trust_problem"] or "") for word in words), self.brief(now)
        assert words or not trusted or now["trust_problem"] is None, self.brief(now)
        return now

    def nss(self):
        self.tool("certutil", WRAPPER)
        self.db.mkdir(parents=True)
        self.certutil("-N", "--empty-password")
        self.certutil("-A", "-t", "C,,", "-n", "unrelated", "-i", self.other())
        return self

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

    def certutil(self, *args):
        return subprocess.run([REAL, "-d", f"sql:{self.db}", *map(str, args)], check=True, text=True,
                              capture_output=True, env=self.env).stdout

    def lines(self, name):
        """The trust of every certificate with exactly this name."""
        return [trust for shown, trust in re.findall(r"^(\S.*?) +(\S*,\S*,\S*) *$", self.certutil("-L"), re.M) if shown == name]

    def names(self):
        listed = self.certutil("-L")
        assert "unrelated" in listed, "an unrelated certificate was removed"
        return self.nick in listed

    def plan(self, step, flag, nth=""):
        """For every call with this argument, or only for the one with this number."""
        (self.home / "count").write_text("0")
        (self.home / "plan").write_text(f"{step} {flag} {nth}\n")

    def calls(self, command):
        """How often `certutil` runs in a command that is refused."""
        self.plan("count", "-d", 0)
        self.refused(command)
        self.go_on()
        return int((self.home / "count").read_text())

    def made(self, subject):
        """A certificate that has nothing to do with ours."""
        path = self.home / "made.pem"
        subprocess.run(["openssl", "req", "-x509", "-newkey", "ec", "-pkeyopt", "ec_paramgen_curve:prime256v1", "-nodes", "-subj",
                        f"/CN={subject}", "-keyout", self.home / "made.key", "-out", path], check=True, capture_output=True)
        return path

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
        self.plan("wait", "add-trusted-cert" if sys.platform == "darwin" else "-A")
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
        """The fingerprint of our certificate that the user's store trusts now."""
        if sys.platform == "darwin":
            trusted = self.home / "chain.trusted"
            return trusted.read_text().strip().lower() if trusted.exists() else None
        if not self.names():
            return None
        # NSS prints every certificate with this subject name, newest first, so "unrelated" can come before ours.
        unrelated, = fingerprints(self.other().read_text())
        found = fingerprints(self.certutil("-L", "-a", "-n", self.nick))
        assert found.count(unrelated) == 1 and len(found) == 2, \
            f"expected the unrelated certificate {unrelated} once and one other: {found}"
        assert not self.unrelated_first or found[0] == unrelated, "the unrelated certificate did not come first"
        found.remove(unrelated)
        return found[0]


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
        return
    # The unrelated CA gets a later second than ours, because NSS then prints it first.
    second = int(time.time())
    until(lambda: int(time.time()) > second)
    fx.nss()
    fx.unrelated_first = True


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
    assert fx.tls("trust")["trusted"] and fx.matches()["trusted_ca_fingerprint"] == fx.installed() == fx.fp
    fx.tls("init", "--renew")
    assert fx.matches()["trusted_ca_fingerprint"] == fx.fp
    assert fx.tls("untrust")["action"] == "untrusted" and fx.installed() is None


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
    fx.shows(True, False, "only copied")
    text = fx.raw("status").stdout
    assert "trust_installed: true\ntrusted: false\n" in text and "trust_problem: The certificate was only copied" in text
    copy = next(fx.export.glob("bdev-ca-*"))
    kept = copy.read_bytes()
    copy.unlink()
    fx.shows(False, False, "no longer")
    copy.write_bytes(fx.other().read_bytes())
    fx.shows(False, False, "fingerprint")
    copy.write_bytes(kept)
    assert fx.tls("untrust")["action"] == "untrusted" and not copy.exists()
    fx.shows(False, False)
    assert fx.export.stat().st_mode & 0o7777 == 0o775 and (fx.export / "other.crt").read_text() == "not ours"
    # A folder that is gone takes nothing with it, and `trust` makes a new one.
    fx.tls("trust")
    shutil.rmtree(fx.export)
    assert fx.tls("untrust")["action"] == "already_untrusted" and not fx.export.exists()
    assert fx.tls("trust")["action"] == "exported" and fx.export.stat().st_mode & 0o022 == 0


def linux_certutil_missing(fx):
    fx.nss()
    before = (fx.state / "tls/tls-state.json").read_bytes()
    (fx.tools / "certutil").unlink()
    # A certutil of the machine itself must not answer instead.
    for name in ("sh", "uname"):
        (fx.tools / name).symlink_to(shutil.which(name))
    fx.env["PATH"] = str(fx.tools)
    code, message = fx.refused("trust")
    assert code == "TLS_CERTUTIL_MISSING" and "libnss3-tools" in message, message
    assert not fx.export.exists() and (fx.state / "tls/tls-state.json").read_bytes() == before
    fx.shows(None, False, "cannot tell", "not installed")
    # Somebody can have imported it by hand, so `untrust` does not say that it is not there.
    assert fx.refused("untrust")[0] == "TLS_CERTUTIL_MISSING"
    fx.tool("certutil", WRAPPER)
    fx.env["PATH"] += ":/usr/bin:/bin"
    done = fx.tls("trust")
    assert done["action"] == "trusted", fx.brief(done)
    fx.env["PATH"] = str(fx.tools)
    (fx.tools / "certutil").unlink()
    fx.shows(None, False, "not installed")
    assert fx.refused("untrust")[0] == "TLS_CERTUTIL_MISSING"


def linux_nss(fx):
    fx.nss()
    done = fx.tls("trust")
    assert done["action"] == "trusted" and done["trusted"] and fx.names(), fx.brief(done)
    fx.shows(True, True)
    assert fx.tls("trust")["action"] == "already_trusted"
    fx.certutil("-M", "-t", ",,", "-n", fx.nick)
    fx.shows(True, False, "does not trust")
    assert fx.tls("trust")["trusted"]
    fx.certutil("-D", "-n", fx.nick)
    fx.shows(False, False, "no longer")
    assert fx.tls("untrust")["action"] == "already_untrusted"
    assert fx.tls("trust")["trusted"] and fx.tls("untrust")["action"] == "untrusted" and not fx.names()
    assert fx.tls("untrust")["action"] == "already_untrusted"


def linux_nss_other_certificate(fx):
    fx.nss()
    fx.tls("trust")
    fx.certutil("-D", "-n", fx.nick)
    fx.certutil("-A", "-t", "C,,", "-n", fx.nick, "-i", fx.other("replacement"))
    fx.shows(False, False, "fingerprint")
    assert [fx.installed()] == fingerprints(fx.other("replacement").read_text())
    assert fx.refused("untrust")[0] == "STORE_CORRUPT" and fx.names()


def linux_nss_name_twice(fx):
    """Another CA has our name as well. `certutil -D` would delete the newer one, and that is not ours."""
    fx.nss()
    fx.tls("trust")
    fx.certutil("-A", "-t", "C,,", "-n", fx.nick, "-i", fx.other("replacement"))
    before = fx.certutil("-L"), fx.certutil("-L", "-a", "-n", fx.nick)
    fx.shows(None, False, "2 certificates")
    for command in ("untrust", "trust"):
        code, message = fx.refused(command)
        assert code == "TLS_TRUST_CONFLICT" and "2 certificates" in message, (command, code, message)
        assert (fx.certutil("-L"), fx.certutil("-L", "-a", "-n", fx.nick)) == before, command
    # The state still knows our certificate, so the command works once the other one has another name.
    fx.certutil("-D", "-n", fx.nick)
    assert fingerprints(fx.certutil("-L", "-a", "-n", fx.nick)).count(fx.fp) == 1
    assert fx.tls("untrust")["action"] == "untrusted" and not fx.names()


def linux_nss_name_of_another(fx):
    """Another CA has our name, and ours is there under another one. `certutil -L -n` prints both for each name."""
    for trust, own in (("C,,", ",,"), (",,", ",,"), (",,", "p,p,"), (",,", "C,,")):
        fx.db.exists() and shutil.rmtree(fx.db)
        fx.nss()
        fx.tls("trust")
        fx.certutil("-D", "-n", fx.nick)
        fx.certutil("-A", "-t", trust, "-n", fx.nick, "-i", fx.other("replacement"))
        fx.certutil("-A", "-t", own, "-n", "moved", "-i", fx.state / "tls/ca.pem")
        both = sorted(fingerprints(fx.certutil("-L", "-a", "-n", fx.nick)))
        assert fx.fp in both and len(both) == 3
        if trust == ",,":
            code, message = fx.refused("trust")
            assert code == "TLS_TRUST_CONFLICT" and "another certificate" in message, (code, message)
            assert fx.lines(fx.nick) == [trust], "another certificate is trusted now"
            # Ours has the trust that it had, and the message says so.
            assert fx.lines("moved") == [own] and ("changed nothing" in message) and "'moved'" in message, (fx.certutil("-L"), message)
            assert ("is trusted there" in message) == (own == "C,,"), message
        if (trust, own) == (",,", ",,"):
            fx.plan("fail", ",,")  # The step that takes the trust back.
            code, message = fx.refused("trust")
            fx.go_on()
            assert code == "TLS_TRUST_CONFLICT" and "made it trusted there" in message and "planned failure" in message, message
            assert fx.lines("moved") == ["C,,"] and fx.lines(fx.nick) == [trust]
        code, message = fx.refused("untrust")
        assert code == "TLS_TRUST_CONFLICT" and "another certificate" in message, (code, message)
        assert fx.lines(fx.nick) == [trust] and "C" not in fx.lines("moved")[0], fx.certutil("-L")
        assert sorted(fingerprints(fx.certutil("-L", "-a", "-n", fx.nick))) == both, "a certificate was removed"
        fx.certutil("-D", "-n", fx.nick)
        fx.certutil("-D", "-n", "moved")
        assert fx.tls("untrust")["action"] == "already_untrusted"


def linux_nss_every_step(fx):
    """Our name belongs to another CA, and each call of certutil fails or is the last one. bdev is then right about ours."""
    fx.nss()
    fx.tls("trust")
    fx.certutil("-D", "-n", fx.nick)
    fx.certutil("-A", "-t", ",,", "-n", fx.nick, "-i", fx.other("replacement"))
    saved = fx.state / "tls/tls-state.json"
    record = saved.read_bytes()

    def there():
        return sorted(fingerprints(fx.certutil("-L", "-a", "-n", fx.nick)))

    for command, own in (("trust", ",,"), ("untrust", "C,,")):
        fx.certutil("-A", "-t", own, "-n", "moved", "-i", fx.state / "tls/ca.pem")
        kept, both = fx.home / f"kept-{command}", there()
        assert fx.fp in both and len(both) == 3
        shutil.copytree(fx.db, kept)
        steps = [(step, "-d", nth) for nth in range(1, fx.calls(command) + 1) for step in ("fail", "before", "after")]
        seen = set()
        for plan in [*steps, ("skip", "-A", 1), ("skip", "-A", 2)]:
            shutil.rmtree(fx.db)
            shutil.copytree(kept, fx.db)
            saved.write_bytes(record)
            fx.plan(*plan)
            message = ""
            if plan[0] in ("fail", "skip"):
                message = fx.refused(command)[1]
            else:
                fx.killed(command)
            fx.go_on()
            now, = fx.lines("moved")
            trusted = now.startswith("C")
            seen.add((plan[0], trusted))
            told = command, plan, now, message
            assert fx.lines(fx.nick) == [",,"] and there() == both, told
            assert "changed nothing" not in message or now == own, told
            assert "made it trusted there" not in message or trusted, told
            assert "no longer trusted" not in message or not trusted, told
            try:
                fx.shows(True, trusted, "'moved'" if trusted else "does not trust")
            except AssertionError as err:
                raise AssertionError(told, *err.args) from None
        # Each way to end was tried before the trust of ours changed and after it.
        assert {(step, trusted) for step in ("fail", "before", "after") for trusted in (True, False)} <= seen, seen


def linux_nss_no_names(fx):
    """`certutil -L` prints a certificate without a name like one that is called (NULL)."""
    ours = fx.state / "tls/ca.pem"

    def database(*certificates):
        """None has the subject of ours, because certutil would print ours for that name as well."""
        fx.db.exists() and shutil.rmtree(fx.db)
        fx.db.mkdir(parents=True)
        fx.certutil("-N", "--empty-password")
        for i, (trust, name, own) in enumerate(certificates):
            fx.certutil("-A", "-t", trust, "-n", name, "-i", ours if own else fx.made(f"without{i}"))
        return fx.certutil("-L")

    fx.tool("certutil", WRAPPER)
    for names in (["(NULL)"], [""], ["", "(NULL)"]):
        database(*(("C,,", name, False) for name in names))
        assert fx.tls("untrust")["action"] == "already_untrusted", names
        assert fx.tls("trust")["action"] == "trusted" and fx.lines(fx.nick) == ["C,,"], names
        assert fx.tls("untrust")["action"] == "untrusted" and fx.lines("(NULL)") == ["C,,"] * len(names), names
    # Ours is one of the two, trusted or not.
    for trust in ("C,,", ",,"):
        for own in ("", "(NULL)"):
            before = database(*((trust, name, name == own) for name in ("", "(NULL)")))
            for command in ("untrust", "trust"):
                code, message = fx.refused(command)
                assert code == "TLS_TRUST_CONFLICT" and "'(NULL)'" in message and fx.certutil("-L") == before, (own, code, message)
            fx.shows(True, trust == "C,,", *([] if trust == "C,," else ["'(NULL)'"]))
    # certutil shows only one of several without a name. Which one is up to NSS, so this goes on until it was not ours.
    hidden = 0
    for attempt in range(20):
        before = database(*(("C,,", "", i == attempt % 2) for i in range(2)))
        for command in ("untrust", "trust"):
            code, message = fx.refused(command)
            assert code == "TLS_TRUST_CONFLICT" and fx.certutil("-L") == before, (command, code, message)
            hidden += "cannot show all" in message
            assert "cannot show all" in message or "'(NULL)'" in message, message
        now = fx.tls("status")
        assert now["trust_installed"] is not False and (now["trusted"] or "cannot tell" in now["trust_problem"]), fx.brief(now)
        if hidden:
            break
    assert hidden == 2, "both commands say it of the same database"
    # The same with a record that bdev trusted ours under its own name, which is gone. It cannot say that ours is gone too.
    saved, kept = fx.state / "tls/tls-state.json", fx.home / "hidden"
    unknown = saved.read_bytes()
    shutil.copytree(fx.db, kept)
    database()
    assert fx.tls("trust")["action"] == "trusted" and saved.read_bytes() != unknown
    shutil.rmtree(fx.db)
    shutil.copytree(kept, fx.db)
    for command in ("untrust", "trust"):
        code, message = fx.refused(command)
        assert code == "TLS_TRUST_CONFLICT" and "cannot show all" in message and fx.certutil("-L") == before, (code, message)
    fx.shows(None, False, "cannot show all")
    # Our name can also belong to one with another subject. Then certutil does not print ours for it.
    for trust in ("C,,", ",,"):
        before = database((trust, "elsewhere", True), ("C,,", fx.nick, False))
        fx.shows(True, trust == "C,,", *([] if trust == "C,," else ["'elsewhere'"]))
        for command in ("untrust", "trust"):
            assert fx.refused(command)[0] == "STORE_CORRUPT" and fx.certutil("-L") == before, command
    database(("C,,", fx.nick, False))
    fx.shows(False, False, "expected fingerprint")
    saved.write_bytes(unknown)
    # As long as none of them is trusted for TLS, they do not stand in the way.
    database((",,", "", False), ("p,,", "", False), (",C,", "", False))
    assert fx.tls("untrust")["action"] == "already_untrusted"
    assert fx.tls("trust")["action"] == "trusted" and fx.tls("untrust")["action"] == "untrusted"


def by_hand(fx, trust):
    """Somebody imported the exported certificate and gave it a name. bdev did not, so it leaves it alone and says where it is."""
    trusted, name = trust.startswith("C"), "By hand"
    assert fx.tls("trust")["action"] == "exported"
    copy = next(fx.export.glob("bdev-ca-*"))
    fx.nss()
    fx.certutil("-A", "-t", trust, "-n", name, "-i", copy)
    before = fx.certutil("-L")

    def left_alone(command):
        code, message = fx.refused(command)
        assert code == "TLS_TRUST_CONFLICT" and f"'{name}'" in message and "Delete it" in message, (command, code, message)
        assert fx.certutil("-L") == before, command

    # Exported and still known to bdev.
    for command in ("trust", "untrust"):
        left_alone(command)
    fx.shows(True, trusted, *([] if trusted else [f"'{name}'"]))
    assert copy.exists()
    # Nothing is known to bdev any more: the state is the one from before `trust`.
    saved = fx.state / "tls/tls-state.json"
    exported = saved.read_bytes()
    fx.certutil("-D", "-n", name)
    assert fx.tls("untrust")["action"] == "untrusted" and not copy.exists()
    fx.shows(False, False)
    fx.certutil("-A", "-t", trust, "-n", name, "-i", fx.state / "tls/ca.pem")
    unknown = saved.read_bytes()
    assert unknown != exported
    for command in ("trust", "untrust"):
        left_alone(command)
    fx.shows(True, trusted, *([] if trusted else [f"'{name}'"]))
    assert saved.read_bytes() == unknown and fx.certutil("-L") == before
    # Trusted by bdev in the database, and then renamed.
    fx.certutil("-D", "-n", name)
    assert fx.tls("untrust")["action"] == "already_untrusted"
    assert fx.tls("trust")["action"] == "trusted"
    fx.certutil("-D", "-n", fx.nick)
    fx.certutil("-A", "-t", trust, "-n", name, "-i", fx.state / "tls/ca.pem")
    for command in ("untrust", "trust"):
        left_alone(command)
    fx.shows(True, trusted, *([] if trusted else [f"'{name}'"]))
    # With the certificate of another CA beside it, certutil prints ours for both names.
    fx.certutil("-A", "-t", "C,,", "-n", "Twin", "-i", fx.other("replacement"))
    before = fx.certutil("-L")
    left_alone("trust")
    left_alone("untrust")
    # Its trust is not taken for the one of ours.
    fx.shows(True, trusted, *([] if trusted else [f"'{name}'"]))
    # As the message says.
    fx.certutil("-D", "-n", name)
    fx.shows(False, False, "no longer")
    assert fx.tls("untrust")["action"] == "already_untrusted" and fx.tls("trust")["action"] == "trusted"
    assert fx.tls("untrust")["action"] == "untrusted" and fx.lines("Twin") == ["C,,"]


def linux_nss_by_hand(fx):
    by_hand(fx, ",,")


def linux_nss_by_hand_trusted(fx):
    by_hand(fx, "C,,")


def linux_nss_odd_names(fx):
    """A certificate without a name, or with a name that begins with a space, does not stand in the way."""
    fx.nss()
    for i, name in enumerate(("", "  led by spaces", "n" * 80, "Näme mit Ümlaut")):
        fx.certutil("-A", "-t", ",,", "-n", name, "-i", fx.made(f"odd{i}"))
    assert fx.tls("untrust")["action"] == "already_untrusted"
    assert fx.tls("trust")["action"] == "trusted" and fx.tls("untrust")["action"] == "untrusted"
    fx.certutil("-A", "-t", ",,", "-n", "  ours", "-i", fx.state / "tls/ca.pem")
    for command in ("trust", "untrust"):
        code, message = fx.refused(command)
        assert code == "TLS_TRUST_CONFLICT" and "'  ours'" in message, (command, code, message)


def linux_nss_names_of_two_lines(fx):
    """`certutil -L` prints some names so that no line shows them whole. Then bdev says that it cannot tell, and changes nothing."""
    fx.tool("certutil", WRAPPER)
    saved, ours = fx.state / "tls/tls-state.json", fx.state / "tls/ca.pem"
    unknown, told = saved.read_bytes(), []

    def database(*certificates):
        fx.db.exists() and shutil.rmtree(fx.db)
        fx.db.mkdir(parents=True)
        fx.certutil("-N", "--empty-password")
        for trust, name, file in certificates:
            fx.certutil("-A", "-t", trust, "-n", name, "-i", file)
        return fx.certutil("-L")

    # An empty database, and one with a normal certificate, are not in the way.
    for certificates in ([], [("C,,", "n" * 60, fx.made("whole"))]):
        database(*certificates)
        assert fx.tls("untrust")["action"] == "already_untrusted" and fx.tls("trust")["action"] == "trusted"
        known = saved.read_bytes()
        assert fx.tls("untrust")["action"] == "untrusted"
        fx.shows(False, False)
    # Each line of the fifth name looks like one of its own, and leads to another certificate. So does the second line of the
    # last name. Its first line is long enough, but shows no trust.
    plain = ("C,,", "plain", fx.made("plain"))
    for name in ("manual\n", "\nmanual", "   ", "\n", "plain C,,\nplain", "y" * 64 + " z\n" + "plain".ljust(60)):
        # bdev knows nothing of it, or has trusted ours under its own name, which is gone.
        for record in (unknown, known):
            before = database(plain, ("C,,", name, ours))
            saved.write_bytes(record)
            now = fx.tls("status")
            seen = [now["trust_installed"], now["trusted"], "line break" in (now["trust_problem"] or "")]
            for command in ("untrust", "trust"):
                proc = fx.raw(command, "--json")
                seen.append(json.loads(proc.stderr)["error"]["code"] if proc.returncode else json.loads(proc.stdout)["action"])
                seen.append(fx.certutil("-L") == before and saved.read_bytes() == record)
                saved.write_bytes(record)
            if seen != [None, False, True, "TLS_CERTUTIL_FAILED", True, "TLS_CERTUTIL_FAILED", True]:
                told.append((name, record == known, *seen))
    assert not told, told


def linux_nss_copy_under_our_name(fx):
    """Somebody imported the exported certificate under the name that bdev uses. Whether it is trusted goes by the database."""
    assert fx.tls("trust")["action"] == "exported"
    copy = next(fx.export.glob("bdev-ca-*"))
    fx.nss()
    for trust in ("C,,", ",,"):
        fx.certutil("-A", "-t", trust, "-n", fx.nick, "-i", copy)
        before = fx.certutil("-L")
        fx.shows(True, trust == "C,,", *([] if trust == "C,," else ["not trusted there", fx.nick]))
        # Both say where it is, because `untrust` does not take away what bdev did not put there.
        for command in ("trust", "untrust"):
            code, message = fx.refused(command)
            assert code == "TLS_TRUST_CONFLICT" and f"'{fx.nick}'" in message and "Delete it" in message, (command, code, message)
            assert fx.certutil("-L") == before and copy.exists(), command
        fx.certutil("-D", "-n", fx.nick)
    # Without it there, the copy is what counts. If the database cannot be read, nobody knows.
    fx.shows(True, False, "only copied")
    fx.certutil("-A", "-t", "C,,", "-n", fx.nick, "-i", copy)
    fx.plan("fail", "-L")
    fx.shows(None, False, "copied", "cannot tell")
    fx.go_on()
    # An earlier CA of bdev that was copied says nothing about the one that is trusted now.
    saved = fx.state / "tls/tls-state.json"
    kept = saved.read_text()
    saved.write_text(json.dumps({**json.loads(kept), "trusted_ca_fingerprint": "0" * 64}))
    fx.shows(True, True, "earlier CA")
    saved.write_text(kept)
    # As the messages say.
    fx.certutil("-D", "-n", fx.nick)
    assert fx.refused("trust")[0] == "TLS_TRUST_CONFLICT"
    assert fx.tls("untrust")["action"] == "untrusted" and fx.tls("trust")["action"] == "trusted" and fx.lines(fx.nick) == ["C,,"]


def linux_nss_longer_name(fx):
    """A name that only begins with ours is another name."""
    fx.nss()
    longer = f"{fx.nick} copy"
    fx.certutil("-A", "-t", "C,,", "-n", longer, "-i", fx.made("other"))
    assert fx.tls("trust")["action"] == "trusted" and fx.lines(fx.nick) == ["C,,"]
    fx.shows(True, True)
    assert fx.tls("untrust")["action"] == "untrusted" and fx.lines(fx.nick) == [] and fx.lines(longer) == ["C,,"]


def linux_nss_only_claimed(fx):
    """certutil says that it worked, and nothing changed."""
    fx.nss()
    fx.plan("skip", "-A")
    assert fx.refused("trust")[0] == "TLS_TRUST_FAILED"
    fx.go_on()
    fx.tls("trust")
    # Without a trusted CA of the same subject, which could be ours under another name.
    fx.certutil("-D", "-n", "unrelated")
    fx.certutil("-M", "-t", ",,", "-n", fx.nick)
    fx.plan("skip", "-A")
    code, message = fx.refused("trust")
    assert code == "TLS_TRUST_FAILED", (code, message, fx.certutil("-L"))
    fx.go_on()
    fx.tls("trust")
    fx.certutil("-A", "-t", "C,,", "-n", "unrelated", "-i", fx.other("unrelated"))
    fx.plan("skip", "-D")
    assert fx.refused("untrust")[0] == "TLS_UNTRUST_FAILED" and fx.names()
    fx.go_on()
    # The step that proves whose name it is. It says nothing about another certificate, and ours keeps its trust.
    before = fx.certutil("-L")
    fx.plan("skip", "-A", 1)
    code, message = fx.refused("untrust")
    fx.go_on()
    assert code == "TLS_UNTRUST_FAILED" and "did not change the trust" in message, (code, message)
    assert fx.certutil("-L") == before
    fx.shows(True, True)
    assert fx.tls("untrust")["action"] == "untrusted" and not fx.names()


def linux_nss_no_copy(fx):
    """The certificate to remove is only in the database, and `untrust` was stopped after its first step."""
    fx.nss()
    fx.tls("trust")
    fx.tls("init", "--rotate-ca")
    for _ in range(2):
        (fx.state / "tls/trusted-ca.pem").unlink(missing_ok=True)
        fx.plan("after", "-A")
        fx.killed("untrust")
        fx.go_on()
        assert fx.names() and "C" not in fx.lines(fx.nick)[0]
    assert fx.tls("untrust")["action"] == "untrusted" and not fx.names()


def linux_nss_failed_steps(fx):
    fx.nss()
    fx.plan("fail", "-A")
    assert fx.refused("trust")[0] == "TLS_CERTUTIL_FAILED"
    fx.go_on()
    fx.shows(False, False)
    assert fx.tls("untrust")["action"] == "already_untrusted"
    fx.plan("fail", "-A")
    fx.refused("trust")
    fx.go_on()
    assert fx.tls("trust")["trusted"]
    fx.plan("fail", "-D")
    assert "planned failure" in fx.refused("untrust")[1]
    fx.go_on()
    fx.shows(True, True)
    fx.plan("fail", "-L")
    assert fx.refused("untrust")[0] == "TLS_CERTUTIL_FAILED"
    fx.shows(None, False, "planned failure")
    fx.go_on()
    assert fx.tls("untrust")["action"] == "untrusted" and not fx.names()


def linux_nss_crash(fx):
    fx.nss()
    for step, there in (("before", False), ("after", True)):
        for recover in ("untrust", "trust"):
            fx.plan(step, "-A")
            fx.killed("trust")
            fx.go_on()
            assert fx.names() is there
            fx.shows(there, there)
            fx.tls(recover)
            assert fx.names() is (recover == "trust")
            fx.tls("untrust")
            assert not fx.names()
    for step, there in (("before", True), ("after", False)):
        for recover in ("untrust", "trust"):
            fx.tls("trust")
            fx.plan(step, "-D")
            fx.killed("untrust")
            fx.go_on()
            assert fx.names() is there
            fx.shows(there, there)
            fx.tls(recover)
            assert fx.names() is (recover == "trust")
            fx.tls("untrust")


def linux_nss_broken(fx):
    fx.nss()
    fx.tls("trust")
    db = fx.db / "cert9.db"
    kept = db.read_bytes()
    db.write_bytes(b"broken" * 200)
    fx.shows(None, False, "certutil failed")
    assert fx.refused("untrust")[0] == fx.refused("trust")[0] == "TLS_CERTUTIL_FAILED"
    db.write_bytes(kept)
    fx.shows(True, True)
    fx.tls("init", "--rotate-ca")
    fx.shows(False, False, "earlier CA")
    assert fx.refused("trust")[0] == "TLS_TRUST_CONFLICT"
    assert fx.tls("untrust")["action"] == "untrusted" and not fx.names()
    fx.tls("trust")
    shutil.rmtree(fx.db)
    fx.shows(False, False, "no longer")
    assert fx.tls("untrust")["action"] == "already_untrusted"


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


def linux_nss_password(fx):
    fx.tool("certutil", WRAPPER)
    fx.db.mkdir(parents=True)
    (fx.home / "password").write_text("not empty\n")
    fx.certutil("-N", "-f", fx.home / "password")
    code, message = fx.refused("trust")
    assert code == "TLS_CERTUTIL_FAILED" and "has a password" in message, message
    assert not fx.tls("status")["trusted"]
    fx.tls("untrust")
    assert fx.nick not in fx.certutil("-L")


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
    asking = [rotate_while_asked, trust_while_renewing, untrust_while_asked, killed_while_asked]
    cases = [isolated, renew_twice, lock_file, foreign_ca_key]
    if sys.argv[2:] == ["--real-keychain"]:
        hosted = os.environ.get("GITHUB_ACTIONS") == "true" and os.environ.get("RUNNER_ENVIRONMENT") == "github-hosted"
        if sys.platform != "darwin" or not hosted:
            sys.exit("refused: --real-keychain runs only on a GitHub-hosted Mac")
        cases = [macos_real_keychain]
    elif sys.platform == "darwin":
        cases += [macos_stand_in, macos_own_copy, *asking]
    else:
        cases.append(linux_export_only)
        if REAL:
            cases += [linux_certutil_missing, linux_nss, linux_nss_other_certificate, linux_nss_name_twice,
                      linux_nss_name_of_another, linux_nss_every_step, linux_nss_no_names, linux_nss_by_hand,
                      linux_nss_by_hand_trusted, linux_nss_odd_names, linux_nss_names_of_two_lines,
                      linux_nss_copy_under_our_name, linux_nss_longer_name, linux_nss_only_claimed,
                      linux_nss_no_copy, linux_nss_failed_steps, linux_nss_crash, linux_nss_broken, linux_nss_password, *asking]
        else:
            print("SKIP the NSS cases, because certutil is not on PATH", flush=True)
            if os.environ.get("CI") == "true":
                sys.exit("FAIL: in CI these cases must run")
    failed = 0
    for case in cases:
        with tempfile.TemporaryDirectory(prefix="bdev-trust-", dir="/tmp") as home:
            fx = Fixture(str(Path(sys.argv[1]).resolve()), Path(home).resolve())
            try:
                case(fx)
                print("PASS", case.__name__, flush=True)
            except Exception as err:  # Report every case before failing.
                failed += 1
                print("FAIL", case.__name__, type(err).__name__, err, "line", err.__traceback__.tb_next.tb_lineno
                      if err.__traceback__.tb_next else "", flush=True)
            finally:
                fx.end()
    sys.exit(1 if failed else 0)


main()

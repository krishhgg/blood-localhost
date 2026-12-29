"""Check what `bdev tls trust`, `status` and `untrust` say about the user's own trust store.

Every case uses its own throwaway HOME, so no real keychain or database is read or changed. On Linux
the NSS cases need `certutil` on PATH, and CI fails without it. On macOS a stand-in replaces the `security` command.

`--real-keychain` checks the search, the status and the removal of a certificate that is not
trusted in the real login keychain. It adds certificates there, so it runs only on a GitHub-hosted
machine, which is thrown away afterwards."""

import json
import os
from pathlib import Path
import shutil
import signal
import subprocess
import sys
import tempfile
import time

REAL = shutil.which("certutil")

# Runs instead of certutil. It can fail one step, or kill bdev just before or after it.
WRAPPER = """#!/bin/sh
plan=$(cat "$HOME/plan" 2>/dev/null)
case " $* " in *" ${plan#* } "*) step=${plan% *} ;; *) step= ;; esac
[ "$step" = fail ] && { echo "certutil: planned failure" >&2; exit 255; }
[ "$step" = before ] && kill -9 $PPID && exit 1
"$REAL_CERTUTIL" "$@"; code=$?
[ "$step" = after ] && kill -9 $PPID
exit $code
"""

# Knows one certificate and, apart from it, its trust settings. `refuse` is a user who cancels.
# Like macOS it goes by the certificate in the file it is given, and `kill` ends bdev at that step.
SECURITY = """#!/bin/sh
chain="$HOME/chain" step=$1
for last; do :; done
[ "$(cat "$HOME/kill" 2>/dev/null)" = "$step" ] && kill -9 $PPID && exit 1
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
        self.tools = home / "tools"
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
        """`status` looks again each time, and names a reason for everything short of trusted."""
        now = self.tls("status")
        assert (now["trust_installed"], now["trusted"]) == (installed, trusted), self.brief(now)
        assert all(word in (now["trust_problem"] or "") for word in words), self.brief(now)
        assert not trusted or now["trust_problem"] is None, self.brief(now)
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

    def names(self):
        listed = self.certutil("-L")
        assert "unrelated" in listed, "an unrelated certificate was removed"
        return self.nick in listed

    def plan(self, step, flag):
        (self.home / "plan").write_text(f"{step} {flag}")

    def go_on(self):
        (self.home / "plan").unlink()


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
    fx.shows(False, False)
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
    assert fx.refused("untrust")[0] == "STORE_CORRUPT" and fx.names()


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
    cases = [isolated]
    if sys.argv[2:] == ["--real-keychain"]:
        hosted = os.environ.get("GITHUB_ACTIONS") == "true" and os.environ.get("RUNNER_ENVIRONMENT") == "github-hosted"
        if sys.platform != "darwin" or not hosted:
            sys.exit("refused: --real-keychain runs only on a GitHub-hosted Mac")
        cases = [macos_real_keychain]
    elif sys.platform == "darwin":
        cases += [macos_stand_in, macos_own_copy]
    else:
        cases.append(linux_export_only)
        if REAL:
            cases += [linux_certutil_missing, linux_nss, linux_nss_other_certificate, linux_nss_failed_steps,
                      linux_nss_crash, linux_nss_broken, linux_nss_password]
        else:
            print("SKIP the NSS cases, because certutil is not on PATH", flush=True)
            if os.environ.get("CI") == "true":
                sys.exit("FAIL: in CI these cases must run")
    failed = 0
    for case in cases:
        with tempfile.TemporaryDirectory(prefix="bdev-trust-", dir="/tmp") as home:
            try:
                case(Fixture(str(Path(sys.argv[1]).resolve()), Path(home).resolve()))
                print("PASS", case.__name__, flush=True)
            except Exception as err:  # Report every case before failing.
                failed += 1
                print("FAIL", case.__name__, type(err).__name__, err, "line", err.__traceback__.tb_next.tb_lineno
                      if err.__traceback__.tb_next else "", flush=True)
    sys.exit(1 if failed else 0)


main()

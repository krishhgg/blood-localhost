"""Check what `bdev tls trust`, `status` and `untrust` say about the user's own trust store.

Every case uses its own throwaway HOME, so no real keychain or database is read or changed. On Linux
the NSS cases need `certutil` on PATH. On macOS a stand-in replaces the `security` command."""

import json
import os
from pathlib import Path
import shutil
import signal
import subprocess
import sys
import tempfile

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

# Knows one keychain: a file with the certificate, and next to it whether macOS would trust it.
SECURITY = """#!/bin/sh
chain="$HOME/chain"
case $1 in
  find-certificate) [ -e "$HOME/locked" ] && exit 36
    [ -e "$chain.sha256" ] && printf 'SHA-256 hash: %s\\nSHA-1 hash: AB\\n' "$(tr a-f A-F <"$chain.sha256")"; exit 0 ;;
  verify-cert) [ -e "$chain.trusted" ] ;;
  add-trusted-cert) [ -e "$HOME/declined" ] && { cp "$HOME/fp" "$chain.sha256"; echo declined >&2; exit 1; }
    cp "$HOME/fp" "$chain.sha256"; touch "$chain.trusted" ;;
  delete-certificate) rm -f "$chain.sha256" "$chain.trusted" ;;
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
        (home / "fp").write_text(self.fp)
        self.nick = f"Blood Localhost Dev CA ({self.fp[:16]})"

    def tool(self, name, text):
        (self.tools / name).write_text(text)
        (self.tools / name).chmod(0o755)

    def raw(self, *args):
        return subprocess.run([self.binary, "tls", *args, "--state-dir", str(self.state)],
                              env=self.env, text=True, capture_output=True, timeout=30)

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
    done = fx.tls("trust")
    assert done["action"] == "exported" and done["trust_backend"] == "linux-user-ca-dir", fx.brief(done)
    fx.shows(True, False, "only copied")
    text = fx.raw("status").stdout
    assert "trust_installed: true\ntrusted: false\n" in text and "trust_problem: The certificate was only copied" in text
    copy = next(fx.export.iterdir())
    kept = copy.read_bytes()
    copy.unlink()
    fx.shows(False, False, "no longer")
    copy.write_bytes(fx.other().read_bytes())
    fx.shows(False, False, "fingerprint")
    copy.write_bytes(kept)
    assert fx.tls("untrust")["action"] == "untrusted" and not copy.exists()
    fx.shows(False, False)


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
    shutil.rmtree(store)
    fx.shows(False, False, "missing")


def macos_stand_in(fx):
    fx.tool("security", SECURITY)
    done = fx.tls("trust")
    assert done["action"] == "trusted", fx.brief(done)
    fx.shows(True, True)
    (fx.home / "chain.trusted").unlink()
    fx.shows(True, False, "does not trust")
    assert fx.tls("trust")["action"] == "trusted"
    (fx.home / "locked").touch()
    fx.shows(None, False, "keychain")
    (fx.home / "locked").unlink()
    (fx.home / "chain.sha256").unlink()
    fx.shows(False, False, "no longer")
    assert fx.tls("untrust")["action"] == "already_untrusted"
    (fx.home / "chain.trusted").unlink()
    (fx.home / "declined").touch()
    assert fx.refused("trust")[0] == "TLS_TRUST_FAILED"
    fx.shows(True, False, "does not trust")
    assert fx.tls("untrust")["action"] == "untrusted" and not (fx.home / "chain.sha256").exists()


def main():
    cases = [isolated]
    if sys.platform == "darwin":
        cases.append(macos_stand_in)
    else:
        cases.append(linux_export_only)
        if REAL:
            cases += [linux_certutil_missing, linux_nss, linux_nss_other_certificate, linux_nss_failed_steps,
                      linux_nss_crash, linux_nss_broken]
        else:
            print("SKIP the NSS cases, because certutil is not on PATH", flush=True)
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

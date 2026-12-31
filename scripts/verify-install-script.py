"""Check scripts/install.sh against local archives and pretended systems. Needs no built binary and no network.

usage: verify-install-script.py [SHELL [ARGS...]]   (runs install.sh with /bin/sh, or for example with: zsh --emulate sh)
"""

import hashlib
import io
import os
from pathlib import Path
import re
import shutil
import signal
import subprocess
import sys
import tarfile
import tempfile

SCRIPT = Path(__file__).resolve().parent / "install.sh"
NAME = re.search(r'^NAME="(.+)"$', SCRIPT.read_text(), re.M)[1]
SHELL = [shutil.which(sys.argv[1]) or sys.argv[1], *sys.argv[2:]] if len(sys.argv) > 1 else ["/bin/sh"]
TARGETS = ("macos-arm64", "linux-x86_64", "linux-arm64")
RELEASES = "https://github.com/krishhgg/blood-localhost/releases"
X86 = "flags\t\t: fpu sse4_2 fma avx avx2 bmi1 bmi2\n"
ARM = "Features\t: fp asimd aes atomics asimddp\n"
MAC = {"os": "Darwin", "arch": "arm64", "macos": "15.0"}
LINUX = {"os": "Linux", "arch": "x86_64", "libc": "glibc 2.34", "cpu": X86}
LINUX_ARM = {"os": "Linux", "arch": "aarch64", "libc": "glibc 2.39", "cpu": ARM}


def program(text):
    return f"#!/bin/sh\n{text}\n"


def quoted(path):
    return "'" + str(path).replace("'", "'\\''") + "'"


def default_signals():
    """A signal that is ignored where this runs, as HUP under nohup, stays ignored in a shell, and no trap changes that."""
    for one in (signal.SIGHUP, signal.SIGINT, signal.SIGTERM):
        signal.signal(one, signal.SIG_DFL)


def version_line(version, target):
    return f"{NAME} {version} (blood-localhost/v1) {target}"


def binary(version, target):
    return program(f"echo '{version_line(version, target)}'")


class Case:
    """One pretended system with its own home, temporary folder and archives."""

    def __init__(self, root, system):
        self.root = Path(root).resolve()
        self.home, self.tmp, self.dist, self.tools = (self.root / n for n in ("home", "tmp", "dist", "tools"))
        for folder in (self.home, self.tmp, self.dist, self.tools):
            folder.mkdir()
        self.bin = self.home / ".local/bin"
        self.sums = []
        self.env = {"HOME": str(self.home), "TMPDIR": str(self.tmp), "PATH": f"{self.tools}:/usr/bin:/bin:/usr/sbin:/sbin"}
        self.tool("uname", f'case "$1" in -s) echo {system["os"]} ;; -m) echo {system["arch"]} ;; esac')
        self.tool("sw_vers", f'echo {system.get("macos", "none")}')
        self.tool("sysctl", f'echo {system.get("sysctl", 0)}')
        self.tool("getconf", f'case "$1" in LONG_BIT) echo {system.get("bits", 64)} ;; *) echo "{system["libc"]}" ;; esac' if "libc" in system else "exit 1")
        # install.sh reads the CPU flags with grep from /proc/cpuinfo, which a test cannot replace.
        (self.root / "cpuinfo").write_text(system.get("cpu", ""))
        grep = shutil.which("grep", path="/usr/bin:/bin")
        self.tool("grep", f'if [ "$3" = /proc/cpuinfo ]; then exec {grep} "$1" "$2" "{self.root}/cpuinfo"; fi\nexec {grep} "$@"')

    def tool(self, name, text):
        (self.tools / name).write_text(program(text))
        (self.tools / name).chmod(0o755)

    def archive(self, target, version="0.1.0", text=None, kind=tarfile.REGTYPE, listed_sum=None):
        folder = f"{NAME}-{version}-{target}"
        data = (text if text is not None else binary(version, target)).encode()
        with tarfile.open(self.dist / f"{folder}.tar.gz", "w:gz") as out:
            entry = tarfile.TarInfo(f"{folder}/{NAME}")
            entry.type, entry.mode = kind, 0o755
            if kind == tarfile.REGTYPE:
                entry.size = len(data)
            else:
                entry.linkname = "/bin/sh"
            out.addfile(entry, io.BytesIO(data))
        real = hashlib.sha256((self.dist / f"{folder}.tar.gz").read_bytes()).hexdigest()
        self.sums.append(f"{listed_sum or real}  {folder}.tar.gz\n")
        (self.dist / "SHA256SUMS").write_text("".join(self.sums))

    def run(self, *args, script=None, local=True, typed=""):
        command = [*SHELL, str(script or SCRIPT), *(["--from", str(self.dist)] if local else []), *args]
        done = subprocess.run(command, env=self.env, cwd=self.home, input=typed, capture_output=True, text=True, timeout=60,
                              preexec_fn=default_signals)
        assert not list(self.tmp.iterdir()), f"temporary files were left: {list(self.tmp.iterdir())}"
        if self.bin.is_dir():
            extra = [p.name for p in self.bin.iterdir() if p.name != NAME]
            assert not extra, f"extra files in the bin folder: {extra}"
        return done

    def installs(self, *args, line, **kw):
        done = self.run(*args, **kw)
        assert done.returncode == 0, f"failed: {done.stderr}"
        target = self.bin / NAME
        assert target.is_file() and target.stat().st_mode & 0o777 == 0o755, f"{NAME} is not an executable file"
        assert subprocess.check_output([target], text=True).strip() == line, "another archive was installed"
        for part in (str(target), "SHA-256 checked", f"rm {quoted(target)}", "daemon stop", ".local/state/blood-localhost"):
            assert part in done.stdout, f"the report does not say {part!r}: {done.stdout}"
        return done

    def refuses(self, *args, says, **kw):
        before = self.bin_state()
        done = self.run(*args, **kw)
        assert done.returncode != 0, f"succeeded: {done.stdout}"
        assert says in done.stderr, f"the error does not say {says!r}: {done.stderr}"
        assert self.bin_state() == before, "the bin folder changed"
        return done

    def bin_state(self):
        if not self.bin.exists():
            return None
        return {p.name: os.readlink(p) if p.is_symlink() else p.read_bytes() for p in self.bin.iterdir()}


CASES = []


def case(name, system=LINUX):
    def add(check):
        CASES.append((name, system, check))
        return check
    return add


def picks(system, target):
    def check(c):
        for one in TARGETS:
            c.archive(one)
        done = c.installs(line=version_line("0.1.0", target))
        assert "is not in your PATH" in done.stdout, "the PATH hint is missing"
    return check


for label, system, target in (
    ("macOS 15 on Apple silicon", MAC, "macos-arm64"),
    ("macOS 26 in a shell under Rosetta", MAC | {"arch": "x86_64", "macos": "26.2", "sysctl": 1}, "macos-arm64"),
    ("Linux x86-64 with glibc 2.34", LINUX, "linux-x86_64"),
    ("Linux arm64 with glibc 2.39", LINUX_ARM, "linux-arm64"),
):
    case(f"{label} gets its archive", system)(picks(system, target))


def refused(says):
    def check(c):
        for one in TARGETS:
            c.archive(one)
        done = c.refuses(says=says)
        assert "Nothing was installed." in done.stderr and "Supported: macOS 15" in done.stderr
        assert c.bin_state() is None, "a folder was made on an unsupported system"
    return check


for label, system, says in (
    ("an Intel Mac", MAC | {"arch": "x86_64"}, "Intel Mac"),
    ("macOS 14", MAC | {"macos": "14.8.1"}, "macOS 14.8.1"),
    ("glibc 2.31", LINUX | {"libc": "glibc 2.31"}, "glibc 2.31"),
    ("a system without glibc", {k: v for k, v in LINUX.items() if k != "libc"}, "no glibc"),
    ("an x86-64 CPU without AVX2", LINUX | {"cpu": X86.replace("avx2 ", "")}, "'avx2'"),
    ("an arm64 CPU without atomics", LINUX_ARM | {"cpu": ARM.replace("atomics ", "")}, "'atomics'"),
    ("a 32-bit system on a 64-bit kernel", LINUX_ARM | {"bits": 32}, "32-bit"),
    ("Linux on RISC-V", LINUX | {"arch": "riscv64"}, "riscv64"),
    ("FreeBSD", {"os": "FreeBSD", "arch": "amd64"}, "FreeBSD"),
):
    case(f"{label} is refused", system)(refused(says))


@case("a folder that also holds and lists install.sh")
def lists_the_script(c):
    c.archive("linux-x86_64")
    with (c.dist / "SHA256SUMS").open("a") as sums:
        sums.write(f"{hashlib.sha256(SCRIPT.read_bytes()).hexdigest()}  install.sh\n")
    c.installs(line=version_line("0.1.0", "linux-x86_64"))


@case("a wrong sum installs nothing and keeps the old binary")
def wrong_sum(c):
    c.archive("linux-x86_64")
    c.installs(line=version_line("0.1.0", "linux-x86_64"))
    c.sums.clear()
    c.archive("linux-x86_64", "0.2.0", listed_sum="0" * 64)
    c.refuses(says=f"SHA-256 sum of {NAME}-0.2.0-linux-x86_64.tar.gz is wrong")


@case("a binary that does not start is not installed")
def broken_binary(c):
    c.archive("linux-x86_64", text=program("echo 'cannot load' >&2; exit 1"))
    done = c.refuses("--bin-dir", str(c.home), says="does not start here")
    assert "cannot load" in done.stderr, "its own message is missing"
    assert not [p.name for p in c.home.iterdir()], "something was left behind"


@case("an archive with a link in place of the binary is refused")
def link_in_archive(c):
    c.archive("linux-x86_64", kind=tarfile.SYMTYPE)
    c.refuses(says="not a plain file")


@case("a folder without the archive, the list or this system is refused")
def missing_files(c):
    c.refuses(says="SHA256SUMS is not in")
    c.archive("linux-arm64")
    c.refuses(says="no archive for linux-x86_64")
    c.archive("linux-x86_64")
    (c.dist / f"{NAME}-0.1.0-linux-x86_64.tar.gz").unlink()
    c.refuses(says=f"{NAME}-0.1.0-linux-x86_64.tar.gz is not in")


@case("two versions need --version, and an update says what it replaced")
def versions(c):
    c.archive("linux-x86_64", "0.1.0")
    c.archive("linux-x86_64", "0.2.0")
    c.refuses(says="Choose one with --version")
    c.refuses("--version", "0.3.0", says="in version 0.3.0")
    for wrong in ("0.1", "v", "0.1.0\n0.2.0", "vv0.1.0"):
        c.refuses("--version", wrong, says="not a version")
    first = c.installs("--version", "0.1.0", line=version_line("0.1.0", "linux-x86_64"))
    assert "It replaces" not in first.stdout, "a first install claims to replace something"
    done = c.installs("--version", "v0.2.0", line=version_line("0.2.0", "linux-x86_64"))
    assert f"It replaces {NAME} 0.1.0" in done.stdout, done.stdout


@case("another program or a link with the same name is left alone")
def foreign_program(c):
    c.archive("linux-x86_64")
    c.bin.mkdir(parents=True)
    (c.bin / NAME).write_text(program("echo something else"))
    (c.bin / NAME).chmod(0o755)
    c.refuses(says="is another program")
    (c.bin / NAME).unlink()
    (c.bin / NAME).symlink_to("/bin/sh")
    c.refuses(says="is not a plain file")


@case("sudo is refused")
def with_sudo(c):
    c.archive("linux-x86_64")
    c.tool("id", "echo 0")
    c.env["SUDO_USER"] = "somebody"
    c.refuses(says="do not use sudo")


@case("a folder with a space, and one in the PATH behind another binary of that name")
def other_folder(c):
    c.archive("linux-x86_64")
    folder = c.home / "my tools"
    c.env["PATH"] += f":{folder}"
    done = c.run("--bin-dir", str(folder))
    assert done.returncode == 0 and (folder / NAME).is_file(), done.stderr
    assert "PATH" not in done.stdout, done.stdout
    assert f"To change over: {NAME} daemon stop" not in done.stdout, "a first install tells how to change over"
    c.env["PATH"] += "/"
    done = c.run("--bin-dir", str(folder))
    assert "PATH" not in done.stdout, f"a slash at the end of the PATH entry: {done.stdout}"
    assert f"To change over: {NAME} daemon stop && {NAME} daemon start\n" in done.stdout, done.stdout
    c.tool(NAME, "echo other")
    done = c.run("--bin-dir", str(folder))
    assert f"'{NAME}' runs {c.tools}/{NAME}" in done.stdout, done.stdout
    full = quoted(folder / NAME)
    assert f"To change over: {full} daemon stop && {full} daemon start\n" in done.stdout, done.stdout
    assert f"first run {full} tls untrust" in done.stdout, done.stdout


@case("a relative folder, also one that is called - or starts with it")
def relative_folder(c):
    c.archive("linux-x86_64")
    c.env["OLDPWD"] = str(c.tools)
    for name in ("-", "-P", "tools/here"):
        done = c.run("--bin-dir", name)
        assert done.returncode == 0 and (c.home / name / NAME).is_file(), f"{name}: {done.stderr}"
        assert f"to   {c.home / name / NAME}\n" in done.stdout, done.stdout


@case("the printed commands work for a folder with characters that a shell reads")
def printed_commands(c):
    c.archive("linux-x86_64")
    folder = c.home / """a "b" $HOME `id` \\n it's"""
    installed = folder / NAME

    def pasted(line):
        return subprocess.run([*SHELL, "-c", line], env=c.env, cwd=c.home, capture_output=True, text=True, timeout=60)

    for _ in range(2):
        done = c.run("--bin-dir", str(folder))
        assert done.returncode == 0 and installed.is_file(), done.stderr
        assert f"to   {installed}\n" in done.stdout, done.stdout
    lines = done.stdout.splitlines()
    export = next(line for line in lines if line.startswith("  export PATH="))
    found = pasted(f"{export}\ncommand -v {NAME}").stdout
    assert found == f"{installed}\n", f"{export!r} finds {found!r}"
    change = next(line for line in lines if line.startswith("To change over: ")).removeprefix("To change over: ")
    done = pasted(change)
    assert done.stdout.count(version_line("0.1.0", "linux-x86_64")) == 2, f"{change!r}: {done.stderr}"
    start = next(i for i, line in enumerate(lines) if line.startswith("To remove it"))
    untrust = lines[start].partition("first run ")[2].removesuffix("):")
    assert untrust.endswith(" tls untrust"), lines[start]
    for line in (untrust, *lines[start + 1:start + 3]):
        done = pasted(line)
        assert done.returncode == 0, f"{line!r}: {done.stderr}"
    assert not installed.exists(), "the printed rm did not remove it"


@case("it works inside TMPDIR, also when that name starts with - or holds =")
def temporary_folder(c):
    c.archive("linux-x86_64")
    tar = shutil.which("tar", path="/usr/bin:/bin")
    c.tool("tar", f'ls -- "$TMPDIR" >"{c.root}/seen"\nexec {tar} "$@"')
    for folder, given in ((c.tmp, str(c.tmp)), (c.home / "-tmp", "-tmp"), (c.home / "a=b", "a=b")):
        folder.mkdir(exist_ok=True)
        c.tmp, c.env["TMPDIR"] = folder, given
        done = c.run()
        assert done.returncode == 0, f"{given}: {done.stderr}"
        seen = (c.root / "seen").read_text().split()
        assert len(seen) == 1 and seen[0].startswith(f"{NAME}-install."), f"{given} held {seen} while it ran"


@case("a signal in the middle leaves nothing behind")
def signals(c):
    c.archive("linux-x86_64")
    for name, status in (("HUP", 129), ("INT", 130), ("TERM", 143)):
        c.tool("mv", f'kill -s {name} "$PPID"; sleep 0.2')
        done = c.run()
        assert done.returncode == status, f"{name}: ended with {done.returncode}: {done.stderr}"
        assert c.bin_state() == {}, f"{name}: something was installed"


@case("the binary cannot read what is typed or piped into the script")
def keeps_input(c):
    line = version_line("0.1.0", "linux-x86_64")
    c.archive("linux-x86_64", text=program(f"[ -z \"$(cat)\" ] || exit 1\necho '{line}'"))
    for _ in range(2):
        done = c.run(typed="the rest of a script\n")
        assert done.returncode == 0, done.stderr


@case("a script that was cut off runs nothing")
def cut_off(c):
    c.archive("linux-x86_64")
    whole = SCRIPT.read_bytes()
    half = c.root / "half.sh"
    for size in (len(whole) - len(b'main "$@"\n'), len(whole) // 2, len(whole) // 4):
        half.write_bytes(whole[:size])
        c.run(script=half)
        assert c.bin_state() is None, f"the first {size} bytes installed something"


@case("a download asks for the right release and fails clearly without one")
def download(c):
    c.archive("linux-x86_64")
    c.tool("curl", f'''while [ $# -gt 1 ]; do [ "$1" = -o ] && out="$2"; shift; done
echo "$1" >>"{c.root}/asked"
case "$1" in */v9.9.9/*) exit 22 ;; esac
cp "{c.dist}/${{1##*/}}" "$out"''')
    names = ("SHA256SUMS", f"{NAME}-0.1.0-linux-x86_64.tar.gz")
    c.installs(line=version_line("0.1.0", "linux-x86_64"), local=False)
    c.installs("--version", "0.1.0", line=version_line("0.1.0", "linux-x86_64"), local=False)
    asked = (c.root / "asked").read_text().split()
    wanted = [f"{RELEASES}/{where}/{n}" for where in ("latest/download", "download/v0.1.0") for n in names]
    assert asked == wanted, f"asked for {asked}"
    c.refuses("--version", "9.9.9", says="could not download", local=False)


def main():
    failed = 0
    for name, system, check in CASES:
        with tempfile.TemporaryDirectory(prefix="install-script-") as root:
            try:
                check(Case(root, system))
                print(f"ok: {name}")
            except (AssertionError, OSError, subprocess.SubprocessError) as problem:
                failed += 1
                print(f"FAILED: {name}: {problem}")
    print(f"{len(CASES) - failed} of {len(CASES)} checks passed")
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main())

#!/usr/bin/env python3
"""Checks what `bdev run` and `bdev start` say about an app that does not start, with real commands and apps.

Usage: verify-start-errors.py <bdev>
"""

import json
import os
import re
import signal
import subprocess
import sys
import tempfile
from pathlib import Path

ESC = "\x1b"
LOUD = f"""import sys
for i in range(30): print("line", i)
print("{ESC}[31mred{ESC}[0m {ESC}]0;title\\x07end secret-in-log")
sys.exit(3)
"""


def main(bdev, home):
    state = home / "a state"
    env = {**os.environ, "BLOOD_LOCALHOST_HOME": str(home / "unused")}

    def cli(*args, cwd=home):
        return subprocess.run([bdev, *map(str, args), "--state-dir", state], cwd=cwd, env=env, text=True,
                              capture_output=True, timeout=60)

    def run(repo, *command, options=()):
        return subprocess.run([bdev, "run", "--state-dir", state, *options, "--", *map(str, command)], cwd=repo, env=env,
                              text=True, capture_output=True, timeout=60)

    def make(name, files):
        repo = home / name
        repo.mkdir()
        for file, text in files.items():
            (repo / file).write_text(text)
        subprocess.run(["git", "init", "-q", "-b", "main", repo], check=True)
        subprocess.run(["git", "-C", repo, "-c", "user.name=t", "-c", "user.email=t@example.invalid", "commit", "-q",
                        "--allow-empty", "-m", "x"], check=True)
        return repo

    def service(repo):
        return next(s for s in json.loads(cli("list", "--json").stdout)["services"] if s["worktree_path"] == str(repo))

    repo = make("app", {"loud.py": LOUD, "quiet.py": "import sys; sys.exit(4)", "plain.txt": "x",
                        "deaf.py": "import time; print('on port 3456', flush=True); time.sleep(60)"})
    try:
        ran = run(repo, sys.executable, "loud.py")
        target = service(repo)["preview_id"]
        lines = [f"  line {i}" for i in range(11, 30)] + ["  red end secret-in-log"]
        end = "\nThe end of the app's log:\n" + "\n".join(lines) + f"\nMore of the log: bdev logs {target} --state-dir '{state}'\n"
        assert ran.returncode == 1 and ran.stdout.endswith(end) and ESC not in ran.stdout and not ran.stderr, ran
        more = ran.stdout.splitlines()[-1].split("More of the log: bdev ")[1]
        shown = subprocess.run(f"'{bdev}' {more}", shell=True, text=True, capture_output=True, env=env, timeout=60)
        assert shown.returncode == 0 and shown.stdout.startswith("line 0\n") and "secret-in-log" in shown.stdout, shown
        again = cli("start", target)
        assert again.returncode == 1 and again.stdout.endswith(end), again
        print("ok: an app that ends shows the end of its log and the command for more")

        listed = cli("list")
        assert "secret-in-log" not in listed.stdout + cli("inspect", target).stdout, listed
        ran = run(repo, sys.executable, "loud.py", options=["--json"])
        assert ran.returncode == 1 and "More of the log" not in ran.stdout and not ran.stderr, ran
        assert "secret-in-log" not in json.loads(ran.stdout)["failure"]["message"], ran
        print("ok: the log is in no other text, and --json stays JSON")

        ran = run(repo, sys.executable, "quiet.py")
        assert "exited with code 4" in ran.stdout and "\nbdev found nothing in the log of the app.\n" in ran.stdout, ran
        print("ok: an empty log is named")

        for command, said in [
            (["bdev-npn", "run", "dev"], "The program 'bdev-npn' was not found in the PATH of the bdev daemon (no such file or directory)."),
            (["./none"], f"The program './none' does not exist in '{repo}' (no such file or directory)."),
            (["./plain.txt"], "The file './plain.txt' may not be executed (permission denied)."),
            (["API_KEY=hidden", "node"], "The program 'API_KEY=[REDACTED]' was not found"),
        ]:
            ran = run(repo, *command)
            assert ran.returncode == 1 and ran.stderr.startswith(f"error [LAUNCH_SPAWN_FAILED]: {said}"), ran
            now = service(repo)
            assert now["state"] == "failed" and now["failure"]["message"].startswith(said), now
            assert cli("start", target).stderr == ran.stderr
        print("ok: a program that cannot be started is named, also in the list")

        ran = run(repo, sys.executable, "deaf.py", options=["--ready-timeout-ms", "1500"])
        assert re.search(r"does not listen on port \d+\. It must listen on the port in the environment variable PORT, on 127\.0\.0\.1\.", ran.stdout), ran
        assert "\n  on port 3456\n" in ran.stdout, ran
        print("ok: an app on another port is told about PORT")

        package = {"package.json": '{"scripts":{"dev":"bdev-no-vite"},"devDependencies":{"vite":"8"}}', "package-lock.json": "{}"}
        fresh = make("fresh", package)
        ran = run(fresh, "sh", "-c", "exit 127")
        said = f"The dependencies are not installed in this checkout. Run 'npm install' in '{fresh}'."
        assert said in ran.stdout, ran
        (fresh / "node_modules").mkdir()
        assert "dependencies" not in run(fresh, "sh", "-c", "exit 127").stdout
        print("ok: missing dependencies are named, and only if node_modules is missing")
    finally:
        cli("daemon", "stop")


if __name__ == "__main__":
    signal.alarm(120)
    with tempfile.TemporaryDirectory(prefix="bdev-start-errors-") as folder:
        main(str(Path(sys.argv[1]).resolve()), Path(folder).resolve())

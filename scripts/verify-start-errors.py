#!/usr/bin/env python3
"""Checks what `bdev run` and `bdev start` say about an app that does not start, with real commands and apps.

Usage: verify-start-errors.py <bdev>
"""

import html
import http.client
import json
import os
import re
import signal
import subprocess
import sys
import tempfile
import threading
import time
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

    def ask(repo, page=False):
        """Sends one request to the link of the app and returns the status and the JSON of the answer, or the page for a browser."""
        host = service(repo)["url"].split("//")[1]
        link = http.client.HTTPConnection("127.0.0.1", int(host.rsplit(":", 1)[1]), timeout=60)
        try:
            link.request("GET", "/page", headers={"Host": host, **({"Accept": "text/html,*/*;q=0.8"} if page else {})})
            answer = link.getresponse()
            text = answer.read().decode()
            return answer.status, text if page else json.loads(text)
        finally:
            link.close()

    def ask_while_starting(repo, go, *command, options=()):
        """What a request gets that waits for a start that fails, and what the command says. `go` ends the wait."""
        got = []
        started = subprocess.Popen([bdev, "run", "--state-dir", state, "--json", *options, "--", *map(str, command)], cwd=repo,
                                   env=env, text=True, stdout=subprocess.PIPE, stderr=subprocess.PIPE)
        try:
            for _ in range(200):
                now = [s for s in json.loads(cli("list", "--json").stdout)["services"] if s["worktree_path"] == str(repo)]
                if now and now[0]["state"] == "starting" and now[0]["process"]:
                    break
                time.sleep(0.02)
            else:
                raise AssertionError(now)
            asked = threading.Thread(target=lambda: got.append(ask(repo)), daemon=True)
            asked.start()
            time.sleep(0.5)
            assert not got and started.poll() is None, (got, "the request did not wait")
            go()
            asked.join(30)
            out, err = started.communicate(timeout=30)
        finally:
            started.kill()
        assert got and got[0][0] == 503 and got[0][1]["error"]["code"] == "SERVICE_FAILED", got
        failure = json.loads(out)["failure"]
        assert got[0][1]["failure"]["code"] == failure["code"] and got[0][1]["failure"]["message"] == failure["message"], (got, out, err)
        assert got[0][1]["error"]["hint"].startswith("Run 'bdev logs "), got
        return failure["message"]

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
            status, answer = ask(repo)
            assert status == 503 and answer["error"]["code"] == "SERVICE_FAILED" and said in answer["failure"]["message"], answer
            assert answer["failure"]["message"] == now["failure"]["message"], answer
            # Nothing ran, so the page must not send anybody to a log.
            assert answer["error"]["hint"].startswith(f"Run 'bdev start {target}' to try again"), answer
        print("ok: a program that cannot be started is named, also in the list and to a request")

        closed = make("closed", {"app.sh": "#!/bin/sh\nexit 4\n"})
        (closed / "app.sh").chmod(0o755)
        assert "exited with code 4" in run(closed, "./app.sh").stdout
        target = service(closed)["preview_id"]
        closed.chmod(0)
        try:
            ran = cli("start", target)
        finally:
            closed.chmod(0o755)
        # Nothing stops root here, so the start then ends with code 4 and this fails.
        said = f"bdev may not enter the folder '{closed}' (permission denied)."
        assert ran.returncode == 1 and ran.stderr.startswith(f"error [LAUNCH_SPAWN_FAILED]: {said}"), ran
        assert service(closed)["failure"]["message"].startswith(said), service(closed)
        print("ok: a folder that may not be entered is named, and not the program")

        odd = "./a <b>'folder'</b> & \"more\"/" + "long-name/" * 40 + "start.sh"
        run(repo, odd)
        reason = service(repo)["failure"]["message"]
        assert reason.startswith(f"The program '{odd}' does not exist in '{repo}'"), reason
        status, page = ask(repo, page=True)
        assert status == 503 and "<b>'" not in page and "&lt;b&gt;&#39;folder&#39;&lt;/b&gt; &amp; &quot;more&quot;/" in page, page
        shown = f"<p><b>Reason:</b> {reason} (LAUNCH_SPAWN_FAILED)</p>"
        assert shown in html.unescape(page), page
        print("ok: a browser gets the whole reason, and nothing in it is markup")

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

        late = make("late", {**package, "late.py": "import os, sys, time\nwhile not os.path.exists('go'): time.sleep(0.02)\nsys.exit(127)"})
        told = ask_while_starting(late, (late / "go").touch, sys.executable, "late.py")
        assert told.endswith(f"The dependencies are not installed in this checkout. Run 'npm install' in '{late}'."), told
        told = ask_while_starting(repo, lambda: None, sys.executable, "deaf.py", options=["--ready-timeout-ms", "3000"])
        assert told.endswith("It must listen on the port in the environment variable PORT, on 127.0.0.1."), told
        print("ok: a request that waited for the start gets the same reason")
    finally:
        cli("daemon", "stop")


if __name__ == "__main__":
    signal.alarm(120)
    with tempfile.TemporaryDirectory(prefix="bdev-start-errors-") as folder:
        main(str(Path(sys.argv[1]).resolve()), Path(folder).resolve())

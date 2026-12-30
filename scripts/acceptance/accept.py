"""Plays a new user who follows only the README: install, real projects with npm and pnpm and two worktrees each, a restart, a crash,
the usual mistakes, a removed worktree, and the removal of the tool.

usage: accept.py RELEASE_DIR   (one archive or more, SHA256SUMS and install.sh)
needs: Python 3, Git, Node 22 with npm, network for npm. pnpm is installed into the test folder. ACCEPT_CHROME names a Chrome or Chromium.
ACCEPT_PROJECTS chooses the projects (default vite:npm,next:npm,vite:pnpm,next:pnpm), ACCEPT_JOBS how many run at the same time (default 4).
Everything lives in a new folder with a home folder of its own. No admin rights, no keychain, no trust store.
"""
import concurrent.futures as cf, http.client, json, os, re, shutil, signal, subprocess, sys, tempfile, threading, time
from pathlib import Path
from urllib.parse import urlsplit

NAME = os.environ.get("ACCEPT_NAME", "bdev")       # the name of the command, only here
STATE = os.environ.get("ACCEPT_STATE", ".local/state/blood-localhost")  # the folder that the README names
CREATE_VITE, VITE, PLUGIN, CREATE_NEXT, PNPM = "9.4.2", "8.4.6", "6.4.0", "16.5.3", os.environ.get("ACCEPT_PNPM", "12.31.0")
PNPM_INSTALLS = int(PNPM.split(".")[0]) >= 11   # "pnpm dev" then installs what is missing by itself
PROJECTS = [x.split(":") for x in os.environ.get("ACCEPT_PROJECTS", "vite:npm,next:npm,vite:pnpm,next:pnpm").split(",")]
JOBS = int(os.environ.get("ACCEPT_JOBS", "4"))
CHROME = os.environ.get("ACCEPT_CHROME") or "/Applications/Google Chrome.app/Contents/MacOS/Google Chrome"
HERE, MAC = Path(__file__).resolve().parent, sys.platform == "darwin"
RELEASE = Path(sys.argv[1]).resolve()
ROOT = Path(tempfile.mkdtemp(prefix="acc-", dir="/tmp")).resolve()
HOME, WORK, TMP = ROOT / "home", ROOT / "home/work", ROOT / "tmp"
BIN = HOME / ".local/bin" / NAME
WORK.mkdir(parents=True); TMP.mkdir()
NODE = str(Path(shutil.which("node")).parent)
ENV = {"HOME": str(HOME), "PATH": f"{NODE}:/usr/bin:/bin:/usr/sbin:/sbin", "TMPDIR": str(TMP), "LANG": "C.UTF-8", "TERM": "dumb",
       "npm_config_update_notifier": "false", "npm_config_fund": "false", "npm_config_audit": "false", "NEXT_TELEMETRY_DISABLED": "1", "GIT_CONFIG_NOSYSTEM": "1"}
for k in ("ACCEPT_CHROME_ARGS", "LD_LIBRARY_PATH_CHROME"):
    if k in os.environ: ENV[k] = os.environ[k]
FAILED, LOCK, T0 = [], threading.Lock(), time.time()


def say(text):
    with LOCK: print(f"[{time.time()-T0:5.1f}] " + str(text).replace(str(ROOT), "~~"), flush=True)


def check(ok, text, detail=""):
    say(("ok:   " if ok else "FAIL: ") + text + (f"\n        {detail}" if detail and not ok else ""))
    if not ok: FAILED.append(text)
    return ok


def run(cwd, *a, show=True, t=120):
    b = time.time()
    try:
        r = subprocess.run([str(x) for x in a], cwd=cwd, env=ENV, text=True, capture_output=True, timeout=t, stdin=subprocess.DEVNULL)
        code, out = r.returncode, (r.stdout + r.stderr).strip()
    except subprocess.TimeoutExpired as e: code, out = "TIMEOUT", str(e.stdout)
    if show: say(f"$ {' '.join(map(str, a))}   (in {cwd})\n" + "\n".join("        | " + l for l in out.splitlines()) + f"\n        -> {code}, {time.time()-b:.1f} s")
    return code, out


def tool(cwd, *a, **k): return run(cwd, NAME if a[0] != "" else NAME, *[x for x in a if x != ""], **k)


def services(): return json.loads(tool(WORK, "list", "--json", show=False)[1])["services"]


def service(path):
    l = [s for s in services() if s["worktree_path"] == str(path)]
    return next((s for s in l if s["state"] != "removed"), l[-1] if l else None)


def get(url, html=False):
    u = urlsplit(url); c = http.client.HTTPConnection("127.0.0.1", u.port, timeout=40)
    try:
        c.request("GET", "/", headers={"Host": u.netloc, **({"Accept": "text/html"} if html else {})}); r = c.getresponse()
        return r.status, r.read().decode(errors="replace")
    except OSError as e: return "ERR", repr(e)
    finally: c.close()


def plain(text): return re.sub(r"\s+", " ", re.sub(r"<(style|script).*?</\1>|<[^>]+>", " ", text, flags=re.S)).strip()


def processes():
    """Every process of this user whose folder or command line lies in the test folder: {pid: command}"""
    found = {}
    for l in subprocess.run(["ps", "-axww", "-o", "pid=,stat=,command="], text=True, capture_output=True, errors="replace").stdout.splitlines():
        pid, stat, cmd = (l.split(None, 2) + [""])[:3]
        if not stat.startswith("Z"): found[int(pid)] = cmd
    if MAC:
        inside, pid = set(), 0
        for l in subprocess.run(["lsof", "-a", "-u", str(os.getuid()), "-d", "cwd", "-Fpn"], text=True, capture_output=True).stdout.splitlines():
            if l[0] == "p": pid = int(l[1:])
            elif l[0] == "n" and l[1:].startswith(str(ROOT)): inside.add(pid)
    else:
        inside = set()
        for pid in found:
            try:
                if os.readlink(f"/proc/{pid}/cwd").startswith(str(ROOT)): inside.add(pid)
            except OSError: pass
    return {p: c for p, c in found.items() if (p in inside or str(ROOT) in c) and p != os.getpid()}


def files(base):
    return {str(p) for p in Path(base).rglob("*") if not p.is_dir() or p.is_symlink()}


def outside():
    """What lies where the tool could write apart from the home folder: its own folders in /tmp, and the real home of whoever runs the test"""
    real = Path(os.path.expanduser("~"))
    # The state folder of the real user is only looked at, never used.
    seen = {str(p) for d in ("/tmp", "/var/tmp") for p in Path(d).glob(f"*{NAME}*")}
    return seen | ({str(p) for p in (real / STATE).glob("*")} if real != HOME else set()) | {str(p) for p in (real / ".local/bin").glob(NAME)}


def browser(url, old, file=None, new=None):
    p = tempfile.mkdtemp(prefix="chrome-", dir=ROOT)
    env = dict(ENV); a = [NODE + "/node", str(HERE / "page.mjs"), CHROME, p, url, old] + ([str(file), new] if file else [])
    r = subprocess.run(a, env=env, text=True, capture_output=True, timeout=100, cwd=ROOT); shutil.rmtree(p, ignore_errors=True)
    try: return json.loads(r.stdout)
    except ValueError: return {"error": r.stdout + r.stderr}


def page(name, url, old, file=None, new=None):
    r = browser(url, old, file, new)
    ok = r.get("opened_ms") is not None and (not file or r.get("changed_ms") is not None)
    check(ok, f"{name}: the browser shows {old!r}" + (f", and after the change {new!r}" if file else ""), json.dumps(r))
    if ok and file: check(r["without_reload"], f"{name}: the change came in {r['changed_ms']} ms, without a reload")
    if ok: check(not r["errors"], f"{name}: no error in the console of the browser", r["errors"])


def says(name, answer, *words, code=True):
    c, out = answer
    if code: check(c not in (0, "TIMEOUT"), f"{name}: the exit code is an error", f"exit {c}")
    missing = [w for w in words if not re.search(w, out, re.I)]
    check(not missing, f"{name}: the message says what to do", f"not in the message: {missing}")


# ---------------------------------------------------------------- 1. install
def install():
    say("== 1. install")
    if MAC: sums = ["shasum", "-a", "256", "-c", "SHA256SUMS"]
    else: sums = ["sha256sum", "-c", "SHA256SUMS"]
    check(run(RELEASE, *sums)[0] == 0, "the archive has the sum of SHA256SUMS")
    bad = ROOT / "damaged"; shutil.copytree(RELEASE, bad)
    for f in bad.glob("*.tar.gz"):
        with f.open("r+b") as h: h.seek(1000); h.write(b"damaged")
    c, out = run(ROOT, "/bin/sh", RELEASE / "install.sh", "--from", bad)
    check(c != 0 and not BIN.exists(), "a damaged archive is refused, and nothing is installed", out); shutil.rmtree(bad)
    c, report = run(ROOT, "/bin/sh", RELEASE / "install.sh", "--from", RELEASE)
    check(c == 0 and BIN.exists(), "the install script ends well", report)
    check("PATH" in report, "the report says that the folder is not in PATH yet")
    ENV["PATH"] = f"{BIN.parent}:{ENV['PATH']}"
    check(tool(WORK, "--version")[0] == 0, "a new shell finds the command")
    return report


# ---------------------------------------------------------------- 2. projects
def commit(d, text):
    run(d, "git", "add", "-A", show=False); run(d, "git", "-c", "user.name=dev", "-c", "user.email=dev@example.invalid", "commit", "-qm", text, show=False)


def project(kind, pm):
    name = f"{kind}-{pm}"; main, feature = WORK / f"{name}-app", WORK / f"{name}-app-feature"
    dlx = ["npx", "-y"] if pm == "npm" else ["pnpm", "dlx"]
    if kind == "vite":
        c, o = run(WORK, *dlx, f"create-vite@{CREATE_VITE}", main.name, "--template", "react", "--no-interactive", show=False)
        if c: raise SystemExit(f"the {name} project could not be made: {o}")
        pkg = json.loads((main / "package.json").read_text())
        pkg["devDependencies"] = {"vite": VITE, "@vitejs/plugin-react": PLUGIN}
        pkg["dependencies"] = {"react": "19.3.1", "react-dom": "19.3.1"}
        (main / "package.json").write_text(json.dumps(pkg, indent=2)); src, old = "src/App.jsx", "Get started"
    else:
        c, o = run(WORK, *dlx, f"create-next-app@{CREATE_NEXT}", main.name, "--yes", "--js", "--app", "--no-tailwind", "--no-eslint", f"--use-{pm}", "--skip-install", "--disable-git", show=False)
        if c: raise SystemExit(f"the {name} project could not be made: {o}")
        src, old = "app/page.js", "To get started"
    c, o = run(main, pm, "install", show=pm == "pnpm", t=300)
    if c: raise SystemExit(f"{pm} install failed: {o}")
    run(main, "git", "init", "-q", "-b", "main", show=False); commit(main, "start")
    run(main, "git", "worktree", "add", "-q", "-b", "feature", feature)
    f = feature / src; f.write_text(f.read_text().replace(old, "Feature page")); commit(feature, "feature")
    say(f"ok:   the {name} project and its second worktree are there")
    return dict(kind=name, pm=pm, dev=[pm, "run", "dev"] if pm == "npm" else [pm, "dev"], main=main, feature=feature, src=src, old=old)


def start(p, where="main"):
    d = p[where]; c, out = tool(d, "run", "--", *p["dev"])
    m = re.search(r"https?://\S+", out)
    check(c == 0 and m, f"{d.name}: starts and prints a link", out)
    return m[0].rstrip("/") if m else None


def side_by_side(p):
    k = p["kind"]; p["url"] = start(p)
    if p["pm"] == "pnpm" and PNPM_INSTALLS:
        check(not (p["feature"] / "node_modules").exists(), f"{k}: nothing is installed in the new worktree")
    else:
        says(f"{k}, new worktree without {p['pm']} install", tool(p["feature"], "run", "--", *p["dev"]), f"\\b{p['pm']} install")
        tool(p["feature"], "logs", service(p["feature"])["preview_id"])
        c, o = run(p["feature"], p["pm"], "install", show=False, t=300); check(c == 0, f"{k}: {p['pm']} install in the worktree", o)
    p["furl"] = start(p, "feature")
    check(p["url"] and p["furl"] and p["url"] != p["furl"], f"{k}: two links side by side: {p['url']} {p['furl']}")
    page(f"{k} main", p["url"], p["old"], p["main"] / p["src"], "Changed in main")
    page(f"{k} feature", p["furl"], "Feature page", p["feature"] / p["src"], "Changed in feature")
    page(f"{k} main, after the change in the worktree", p["url"], "Changed in main")


# ---------------------------------------------------------------- 3. restart, crash, mistakes, removed worktree
def restart(ps):
    say("== 3. restart of the daemon")
    before = {s["worktree_path"]: s["url"] for s in services()}
    check(tool(WORK, "daemon", "stop")[0] == 0, "daemon stop"); time.sleep(1)
    left = {p: c for p, c in processes().items()}
    check(not left, "after daemon stop nothing runs", left)
    c, out = tool(WORK, "daemon", "start"); check(c == 0, "daemon start", out)
    after = {s["worktree_path"]: s["url"] for s in services()}
    check(before == after, "all links are the same after the restart", f"{before}\n{after}")
    for p in ps:
        s, text = get(p["url"], html=True); say(f"      the page of the stopped {p['kind']} app: {s} {plain(text)[:600]}")
        check(s == 503 and re.search(rf"{NAME} (start|run)", text), f"{p['kind']}: the page of the stopped app says how to start it")
    pid = {p["kind"]: service(p["main"])["preview_id"] for p in ps}
    for p in ps:
        c, out = tool(p["main"], "start", pid[p["kind"]]); check(c == 0, f"{p['kind']}: start <preview_id> after the restart", out)
        page(f"{p['kind']} after the restart", p["url"], "Changed in main")
        check(start(p, "feature") == p["furl"], f"{p['kind']}: run in the worktree gives the same link")


def crash(p):
    k, s = p["kind"], service(p["main"]); pid = (s["process"] or {}).get("pid")
    if not check(pid in processes(), f"{k}: the process in list --json is one of this test"): return
    os.killpg(pid, signal.SIGKILL); say(f"      killed the group of {pid}"); time.sleep(3)
    code, text = get(p["url"], html=True); say(f"      the page of the killed {k} app: {code} {plain(text)[:600]}")
    check(code == 503 and re.search(rf"{NAME} (start|run)", text), f"{k}: the page of the killed app says how to start it")
    say(f"      list says: {service(p['main'])['state']}")
    check(start(p) == p["url"], f"{k}: started again on the same link"); page(f"{k} after the crash", p["url"], "Changed in main")


def mistakes(ps):
    say("== mistakes"); d = ps[0]["main"]
    m = WORK / "mistakes"; run(d, "git", "worktree", "add", "-q", "-b", "mistakes", m)
    says("wrong command", tool(m, "run", "--", "npn", "run", "dev"), "npn", "not found|no such|PATH")
    says("wrong script", tool(m, "run", "--", "npm", "run", "dve"), "missing script")
    tool(m, "logs", service(m)["preview_id"])
    says("wrong subcommand", tool(m, "strat"), "strat", "usage|help|unknown")
    says("run without a command", tool(m, "run"), rf"{NAME} run")
    says("run without --", tool(m, "run", "npm", "run", "dev"), "--")
    says("start without a target", tool(m, "start"), rf"{NAME} (start|list)")
    says("start with a wrong target", tool(m, "start", "nope"), rf"{NAME} list")
    plain_dir = WORK / "no-git"; plain_dir.mkdir(); says("folder without Git", tool(plain_dir, "run", "--", "npm", "run", "dev"), "git")
    c, o = tool(m, "--help"); check(c == 0 and re.search(r"daemon <?start", o), "--help names the commands")
    tool(m, ""); tool(m, "list")
    run(d, "git", "worktree", "remove", "--force", m)


def long_log():
    """An app that says a lot and then crashes. Its last lines hold the reason."""
    say("== a long log with a crash at its end"); d = WORK / "talker"; d.mkdir()
    (d / "crash.mjs").write_text("for (let i = 1; i <= 3000; i++) console.log('line ' + i)\nthrow new Error('THE REASON')\n")
    run(d, "git", "init", "-q", "-b", "main", show=False); commit(d, "start")
    says("app that crashes after 3,000 lines", tool(d, "run", "--", "node", "crash.mjs"), rf"THE REASON|{NAME} logs")
    r = subprocess.run([NAME, "logs", service(d)["preview_id"]], cwd=d, env=ENV, text=True, capture_output=True, timeout=30, stdin=subprocess.DEVNULL)
    lines = r.stdout.splitlines(); say(f"      logs: {len(lines)} lines, from {lines[:1]} to {lines[-3:]}, and on stderr: {r.stderr.strip()}")
    check(r.returncode == 0 and "Error: THE REASON" in r.stdout and "line 3000" in lines, "logs shows the reason and the last lines of the app")
    check(len(lines) == 200 and "line 1" not in lines, "logs shows 200 lines", len(lines))
    check("--limit" in r.stderr and "--limit" not in r.stdout, "logs says how to see older lines, and only on stderr", r.stderr)
    c, out = tool(d, "logs", service(d)["preview_id"], "--limit", "4096", show=False)
    check(c == 0 and out.startswith("line 1\n") and "THE REASON" in out, "logs --limit 4096 shows everything", out[:200])


def removed(p):
    k = p["kind"]; s = service(p["feature"]); c, o = run(p["main"], "git", "worktree", "remove", "--force", p["feature"])
    check(c == 0, f"{k}: git worktree remove", o)
    end, seen = time.time() + 30, []
    while time.time() < end:
        code, text = get(p["furl"], html=True)
        if not seen or seen[-1] != code: seen.append(code)
        if code == 410 and len(seen) and time.time() > end - 25: break
        time.sleep(.5)
    say(f"      the page of the removed {k} worktree: {seen} {plain(text)[:500]}")
    check(seen and seen[0] == 410 and seen[-1] == 410, f"{k}: the link of the removed worktree answers 410, at once and later", seen)
    end = time.time() + 15
    while time.time() < end and any(str(p["feature"]) in c for c in processes().values()): time.sleep(.5)
    left = {q: c for q, c in processes().items() if str(p["feature"]) in c}
    check(not left, f"{k}: no process of the removed worktree is left after 15 s", left)
    check(get(p["url"])[0] == 200, f"{k}: the main checkout still answers")


# ---------------------------------------------------------------- 4. remove
def uninstall(report, before):
    say("== 4. stop and remove")
    check(tool(WORK, "daemon", "stop")[0] == 0, "daemon stop"); time.sleep(1)
    check(start(PS[0]) == PS[0]["url"], "run starts the daemon by itself, with the same link")
    check(tool(WORK, "daemon", "stop")[0] == 0, "daemon stop"); time.sleep(1)
    left = processes(); check(not left, "no process is left", left)
    BIN.unlink(); shutil.rmtree(HOME / STATE)
    check(f'rm "{BIN}"' in report and STATE in report, "the report of the install script names both, the command and the state folder")
    own = [f for f in files(HOME) if not f.startswith(str(WORK))]
    kinds = sorted({"/".join(Path(f).relative_to(HOME).parts[:3 if "Library" in f else 1]) for f in own})
    say(f"      other files in the home folder come from: {kinds}")
    strange = [f for f in own if re.search(NAME + r"|blood", f.replace(str(ROOT), ""), re.I)]
    known = [k for k in kinds if not re.match(r"\.npm|\.local$|\.pnpm|\.cache|\.config/nextjs|\.config|Library/", k)]
    check(not strange and not known, "nothing of the tool is left in the home folder", strange or known)
    t = sorted(str(p.relative_to(TMP)) for p in TMP.iterdir()); say(f"      left in the temporary folder: {t}")
    check(not [x for x in t if NAME in x], "nothing of the tool is left in the temporary folder")
    dirty = [run(p["main"], "git", "status", "--short", show=False)[1] for p in PS]; say(f"      git status of the projects: {dirty}")
    check(outside() == before, "nothing changed outside of the test folder", outside() ^ before)


before, PS, pool = outside(), [], cf.ThreadPoolExecutor(JOBS)
say(f"{NAME}, {sys.platform}, node {subprocess.run([NODE+'/node','-v'],text=True,capture_output=True).stdout.strip()}, folder {ROOT}, shown as ~~")
if os.geteuid() == 0: sys.exit("run this as an ordinary user")
try:
    if any(pm == "pnpm" for _, pm in PROJECTS):
        # A user has it already, so it lies apart from the home folder.
        c, o = run(ROOT, "npm", "install", "-g", "--prefix", ROOT / "pnpm", f"pnpm@{PNPM}")
        if c: raise SystemExit("pnpm could not be installed")
        ENV["PATH"] = f"{ROOT}/pnpm/bin:{ENV['PATH']}"
    making = [pool.submit(project, *x) for x in PROJECTS]
    report = install(); PS = [m.result() for m in making]
    say(f"== 2. {len(PS)} projects, two worktrees each"); check(tool(WORK, "daemon", "start")[0] == 0, "daemon start")
    list(pool.map(side_by_side, PS)); tool(WORK, "list")
    restart(PS); list(pool.map(crash, PS)); mistakes(PS); long_log(); list(pool.map(removed, PS)); uninstall(report, before)
except BaseException as e:
    FAILED.append(repr(e)); say(f"FAIL: the test itself ended: {e!r}"); import traceback; traceback.print_exc()
    if BIN.exists(): tool(WORK, "daemon", "stop")
left = processes()
if left: say(f"LEFT, nothing was signalled: {left}")
elif "ACCEPT_KEEP" not in os.environ: shutil.rmtree(ROOT)
say(f"{len(FAILED)} failed: {FAILED}"); sys.exit(bool(FAILED))

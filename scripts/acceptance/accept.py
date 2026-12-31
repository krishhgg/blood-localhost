"""Plays a new user who follows only the README: install the archive, run real projects with npm and pnpm
in two worktrees each, look at them in a browser, and remove the tool.

usage: accept.py RELEASE_DIR   (one archive or more, SHA256SUMS and install.sh)
needs: Python 3, Git, Node 22 with npm, network for npm. pnpm is installed into the test folder. ACCEPT_CHROME names a Chrome or Chromium.
ACCEPT_PROJECTS chooses the projects (default vite:npm,next:npm,vite:pnpm,next:pnpm), ACCEPT_JOBS how many run at the same time (default 4).
Everything lives in a new folder with a home folder of its own. No admin rights, no keychain, no trust store.
"""
import concurrent.futures as cf, json, os, re, shutil, subprocess, sys, tempfile, threading, time
from pathlib import Path

STATE = os.environ.get("ACCEPT_STATE", ".local/state/blood-localhost")  # the folder that the README names
CREATE_VITE, VITE, PLUGIN, CREATE_NEXT, PNPM = "9.4.2", "8.4.6", "6.4.0", "16.5.3", os.environ.get("ACCEPT_PNPM", "12.31.0")
PNPM_INSTALLS = int(PNPM.split(".")[0]) >= 11   # "pnpm dev" then installs what is missing by itself
PROJECTS = [x.split(":") for x in os.environ.get("ACCEPT_PROJECTS", "vite:npm,next:npm,vite:pnpm,next:pnpm").split(",")]
JOBS = int(os.environ.get("ACCEPT_JOBS", "4"))
CHROME = os.environ.get("ACCEPT_CHROME") or "/Applications/Google Chrome.app/Contents/MacOS/Google Chrome"
HERE, MAC = Path(__file__).resolve().parent, sys.platform == "darwin"
RELEASE = Path(sys.argv[1]).resolve()
NAME = re.search(r'^NAME="([a-z]+)"$', (RELEASE / "install.sh").read_text(), re.M)[1]  # the install script alone decides on the name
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


def tool(cwd, *a, **k): return run(cwd, NAME, *a, **k)


def services(): return json.loads(tool(WORK, "list", "--json", show=False)[1])["services"]


def service(path):
    l = [s for s in services() if s["worktree_path"] == str(path)]
    return next((s for s in l if s["state"] != "removed"), l[-1] if l else None)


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


# ---------------------------------------------------------------- 3. remove
def uninstall(report, before):
    say("== 3. stop and remove")
    check(tool(WORK, "daemon", "stop")[0] == 0, "daemon stop"); time.sleep(1)
    check(start(PS[0]) == PS[0]["url"], "run starts the daemon by itself, with the same link")
    check(tool(WORK, "daemon", "stop")[0] == 0, "daemon stop"); time.sleep(1)
    left = processes(); check(not left, "no process is left", left)
    BIN.unlink(); shutil.rmtree(HOME / STATE)
    check(f"rm '{BIN}'" in report and STATE in report, "the report of the install script names both, the command and the state folder")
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
    uninstall(report, before)
except BaseException as e:
    FAILED.append(repr(e)); say(f"FAIL: the test itself ended: {e!r}"); import traceback; traceback.print_exc()
    if BIN.exists(): tool(WORK, "daemon", "stop")
left = processes()
if left: say(f"LEFT, nothing was signalled: {left}")
elif "ACCEPT_KEEP" not in os.environ: shutil.rmtree(ROOT)
say(f"{len(FAILED)} failed: {FAILED}"); sys.exit(bool(FAILED))

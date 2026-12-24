r"""CI / CD / CO release pipeline for your apps (local, no servers touched).

  CI  check the app: syntax, the app's own tests, the standard tests, scanners, production build, health. Records a pass against the code's fingerprint.
  CD  continuous delivery: copy what changed to  RELEASE_HOME\_staging\<app>  (needs a CI pass on the same code).
  CO  continuous deployment: copy the staged app to the live copy (needs a CD; writes the server checklist).

Usage (Windows Python; run from any folder):
  python release.py list
  python release.py ci <app> [--quick] [--force]       --quick skips the scanners and the production build;
                                                       skipped if this code passed in the last 30 days (--force runs anyway)
  python release.py standard <app> [--url <address>]   only the standard tests, against the dev copy or another address;
                                                       records nothing (the image tests use the last CI image)
  python release.py stop <app>                         stop a CI that is running for the app (recorded as cancelled)
  python release.py cd <app> [--dry-run] [--seed-from <folder>] [--force] [--restart] [--allow-dirty]
  python release.py co <app> [--yes] [--server-sums <file>] [--force]     without --yes CO only shows the plan
  python release.py confirm <app> [--server-sums <file>] [--target <name>]   after install.sh --verify on the server:
                                                       record the release as live (--target for a live_extra copy)
  python release.py init <app-folder> --name <app>     writes a starter release.json to fill in

<app> is a name from apps.json (next to this file) or an app folder holding release.json.
Rules: never copies .env, compose files or anything in the manifest's "never" list; backs up the target first and
keeps only the newest 3 backups per target; never prints secret values; never contacts a server.
One CI per app at a time: a new `ci` for an app whose CI is still running asks the old run to stop (it stops at once,
removes its scanner containers and is recorded as CANCELLED, never as a pass), then starts fresh. A running CI also
stops by itself when the shipped files in the dev folder change, so it never finishes on code that is out of date.
"""
import argparse, contextlib, fnmatch, hashlib, importlib.util, json, os, re, shutil, subprocess, sys, tarfile, threading, time, urllib.request
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime
from pathlib import Path

HERE = Path(__file__).resolve().parent
REGISTRY = HERE / "apps.json"
# Standard tests every app gets, next to this file (loaded by path: `python -I` leaves this folder off sys.path)
STANDARD = HERE / "standard_tests.py"
_spec = importlib.util.spec_from_file_location("standard_tests", STANDARD)
standard = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(standard)
# Where staging copies, pipeline state and backups live. Set RELEASE_HOME to choose; default: ~/release-pipeline-work
WORK = Path(os.environ.get("RELEASE_HOME") or Path.home() / "release-pipeline-work")
STAGING_ROOT = WORK / "_staging"
PIPE_ROOT = STAGING_ROOT / "_pipeline"
BACKUPS = WORK / "_backups"
# Optional scanner script (Trivy, gitleaks, Semgrep); CI warns and carries on without it. Set RELEASE_SCANNER to use one.
SC_SCAN = Path(os.environ.get("RELEASE_SCANNER") or HERE / "scanners" / "sc_scan.sh")
KEEP_BACKUPS = 3
KEEP_REPORTS = 5       # newest ci-, cd- and co- reports kept per app in _pipeline\<app> (18 Dec 2026; was 10)
KEEP_BUNDLES = 2       # newest release bundles kept per app; anything state.json points to is always kept
KEEP_LIVE_BACKUPS = 2  # live-copy backups made by CO: newest 2 per app, name always holds "live" (9 Dec 2026)
SKIP_DIRS = {".git", "__pycache__", "node_modules", ".venv", "venv", "uploads", ".pytest_cache"}
ALWAYS_NEVER = [".env", ".env.*.local", "*.pyc", "*.pem", "*.key", "id_rsa*", "docker-compose*.yml", "docker-compose*.yaml"]
ALWAYS_ALLOW = {".env.example"}


def now():
    return datetime.now().strftime("%Y%m%d_%H%M%S")


def sha(p: Path) -> str:
    h = hashlib.sha256()
    with open(p, "rb") as f:
        for chunk in iter(lambda: f.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest()


def say(msg=""):
    print(msg, flush=True)


# ---------------------------------------------------------------- manifest
def resolve_app(arg: str) -> Path:
    p = Path(arg)
    if p.is_dir() and (p / "release.json").exists():
        return p.resolve()
    reg = json.loads(REGISTRY.read_text(encoding="utf-8")) if REGISTRY.exists() else {}
    if arg in reg:
        return Path(reg[arg]).resolve()
    sys.exit(f"Unknown app '{arg}'. Add it to {REGISTRY} or pass a folder that holds release.json.")


def load(arg: str):
    src = resolve_app(arg)
    m = json.loads((src / "release.json").read_text(encoding="utf-8"))
    m["source"] = str(src)
    m.setdefault("staging", str(STAGING_ROOT / m["name"]))
    # Fixed rule (8 Dec 2026): every staged app lives in STAGING_ROOT\<app>, nowhere else.
    if Path(m["staging"]).resolve() != (STAGING_ROOT / m["name"]).resolve():
        sys.exit(f"Stopped: release.json 'staging' is {m['staging']}, but staging must be {STAGING_ROOT / m['name']}. "
                 f"Fix the manifest (or remove the key to use the default).")
    m.setdefault("never", [])
    m.setdefault("backup_prefix", {})
    pipe = PIPE_ROOT / m["name"]
    pipe.mkdir(parents=True, exist_ok=True)
    return m, src, pipe


def is_never(rel: str, m) -> bool:
    if rel in ALWAYS_ALLOW:
        return False
    base = rel.rsplit("/", 1)[-1]
    for pat in ALWAYS_NEVER + m["never"]:
        if fnmatch.fnmatch(rel, pat) or ("/" not in pat and fnmatch.fnmatch(base, pat)):
            return True
    return False


def ship_set(root: Path, m) -> dict:
    """rel path -> Path for every file the manifest ships, found under root."""
    out = {}
    if not root.exists():
        return out
    for pat in m["ship"]:
        for p in root.glob(pat):
            if not p.is_file():
                continue
            rel = p.relative_to(root).as_posix()
            if any(part in SKIP_DIRS for part in rel.split("/")[:-1]) or is_never(rel, m):
                continue
            out[rel] = p
    return dict(sorted(out.items()))


def hashes(files: dict) -> dict:
    return {rel: sha(p) for rel, p in files.items()}


def tree_id(h: dict) -> str:
    return hashlib.sha256("\n".join(f"{k} {v}" for k, v in sorted(h.items())).encode()).hexdigest()[:16]


def hashes_at(root: Path, rels) -> dict:
    return {rel: (sha(root / rel) if (root / rel).is_file() else None) for rel in rels}


def state_load(pipe: Path) -> dict:
    f = pipe / "state.json"
    return json.loads(f.read_text(encoding="utf-8")) if f.exists() else {}


def state_save(pipe: Path, st: dict):
    (pipe / "state.json").write_text(json.dumps(st, indent=2), encoding="utf-8")
    removed = prune_pipeline(pipe, st)
    if removed:
        say(f"Cleanup ({pipe.name}): removed {removed}")


TS = r"(\d{8}_\d{6})"


def prune_pipeline(pipe: Path, st: dict) -> str:
    """Keep the newest KEEP_REPORTS ci-/cd-/co- reports and KEEP_BUNDLES bundles per app; a scan-<time> folder goes
    with its CI report. Never removes anything state.json points to (last CI, cancelled CI, CD, CO, server), nor a
    scan folder newer than the newest CI report (a CI that is still running)."""
    keep_names = set()
    def walk(v):
        if isinstance(v, dict):
            for x in v.values():
                walk(x)
        elif isinstance(v, list):
            for x in v:
                walk(x)
        elif isinstance(v, str) and ("\\" in v or "/" in v):
            keep_names.add(Path(v).name)
    walk(st)

    def stamped(pattern, dirs=False):
        out = []
        for f in pipe.iterdir():
            mt = re.fullmatch(pattern, f.name)
            if mt and f.is_dir() == dirs:
                out.append((mt.group(1), f))
        return sorted(out)                                   # oldest first (timestamps sort as text)

    doomed, counts = [], {}
    def cut(label, items, keep):
        old = [f for _, f in items[:-keep] if f.name not in keep_names] if len(items) > keep else []
        doomed.extend(old)
        if old:
            counts[label] = len(old)
        return {ts for ts, f in items if f not in old}

    ci_kept = cut("CI reports", stamped(rf"ci-{TS}\.md"), KEEP_REPORTS)
    cut("CD reports", stamped(rf"cd-{TS}\.md"), KEEP_REPORTS)
    cut("CO checklists", stamped(rf"co-{TS}(?:-[A-Za-z0-9_]+)?-checklist\.md"), KEEP_REPORTS)
    cut("bundles", stamped(rf".+-release-{TS}\.tar\.gz"), KEEP_BUNDLES)
    all_ci = [ts for ts, _ in stamped(rf"ci-{TS}\.md")]
    newest_ci = max(all_ci) if all_ci else ""
    scans = [f for ts, f in stamped(rf"scan-{TS}", dirs=True)
             if ts not in ci_kept and ts <= newest_ci and f.name not in keep_names]
    doomed.extend(scans)
    if scans:
        counts["scan folders"] = len(scans)

    for f in doomed:
        try:
            shutil.rmtree(f) if f.is_dir() else f.unlink()
        except OSError as e:                                 # a file still open (e.g. a scanner) just waits for next time
            say(f"  cleanup skipped {f.name}: {e}")
    return ", ".join(f"{n} {k}" for k, n in counts.items())


def git(src: Path, *args):
    r = subprocess.run(["git", "-C", str(src), *args], capture_output=True, text=True)
    return r.returncode, r.stdout.strip()


def git_info(src: Path, rels):
    code, head = git(src, "rev-parse", "--short", "HEAD")
    if code != 0:
        return {"repo": False}
    # One status for the whole tree, then match the shipped files (passing thousands of paths overflows the
    # Windows command line; seen with a PHP app's vendor/).
    _, dirty = git(src, "-c", "core.quotepath=off", "status", "--porcelain", "-uall") if rels else (0, "")
    want = set(rels)
    hits = 0
    for line in dirty.splitlines():
        path = line[3:].split(" -> ")[-1].strip().strip('"')
        hits += path in want
    return {"repo": True, "commit": head, "dirty_shipped_files": hits}


def git_tag(src: Path, rels, tag: str) -> str:
    gi = git_info(src, rels)
    if not gi.get("repo"):
        return "no tag (not a git repo)"
    if gi["dirty_shipped_files"]:
        return f"no tag: {gi['dirty_shipped_files']} shipped files are not committed (commit first to get a tag)"
    code, _ = git(src, "tag", tag)
    return f"tagged {tag} on {gi['commit']}" if code == 0 else f"tag {tag} failed"


# ---------------------------------------------------------------- backups
def backup(target: Path, prefix: str, keep: int = KEEP_BACKUPS) -> tuple:
    """tar.gz the whole target folder, check it, then keep only the newest `keep` backups for this prefix.
    Returns (None, 0, []) when the target holds no files yet (nothing to protect)."""
    if not any(p.is_file() for p in target.rglob("*")):
        return None, 0, []
    BACKUPS.mkdir(parents=True, exist_ok=True)
    stamp = datetime.now().strftime("%Y%m%d_%H%M")
    out = BACKUPS / f"{prefix}-{stamp}.tar.gz"
    n = 1
    while out.exists():
        n += 1
        out = BACKUPS / f"{prefix}-{stamp}{n:02d}.tar.gz"

    def skip(ti):
        parts = ti.name.split("/")
        return None if any(x in ("__pycache__", "node_modules") for x in parts) else ti

    with tarfile.open(out, "w:gz") as tf:
        tf.add(target, arcname=target.name, filter=skip)
    with tarfile.open(out, "r:gz") as tf:
        count = sum(1 for _ in tf.getmembers())
    if count < 2 or out.stat().st_size == 0:
        out.unlink(missing_ok=True)
        sys.exit(f"Backup check failed for {target}; nothing was changed.")
    rx = re.compile(rf"^{re.escape(prefix)}-\d{{8}}_\d{{4}}(\d{{2}})?\.tar\.gz$")
    mine = sorted([p for p in BACKUPS.iterdir() if rx.match(p.name)], key=lambda p: p.stat().st_mtime)
    removed = []
    for old in mine[:-keep]:
        old.unlink()
        removed.append(old.name)
    return out, count, removed


# ---------------------------------------------------------------- CI lock, graceful stop and restart (9 Dec 2026)
STOP_WAIT = 60         # seconds a running CI gets to stop by itself before it is forced
WATCH_EVERY = 30       # seconds between fingerprint checks while a long step runs


class Cancelled(Exception):
    """The CI run was stopped (a new CI or `stop` asked for it, or the dev files changed)."""


def pid_alive(pid) -> bool:
    """True if a Python process with this id is still running. Never signals the process."""
    try:
        pid = int(pid)
    except (TypeError, ValueError):
        return False
    if os.name == "nt":                      # os.kill(pid, 0) would terminate the process on Windows
        import ctypes
        k = ctypes.windll.kernel32
        h = k.OpenProcess(0x1000, False, pid)            # PROCESS_QUERY_LIMITED_INFORMATION
        if not h:
            return False
        try:
            code = ctypes.c_ulong()
            if not k.GetExitCodeProcess(h, ctypes.byref(code)) or code.value != 259:   # STILL_ACTIVE
                return False
            buf, n = ctypes.create_unicode_buffer(1024), ctypes.c_ulong(1024)
            return "python" in buf.value.lower() if k.QueryFullProcessImageNameW(h, 0, buf, ctypes.byref(n)) else True
        finally:
            k.CloseHandle(h)
    try:
        os.kill(pid, 0)
        return True
    except OSError:
        return False


def kill_tree(pid):
    if os.name == "nt":
        subprocess.run(["taskkill", "/PID", str(pid), "/T", "/F"], capture_output=True)
    else:
        try:
            os.killpg(os.getpgid(int(pid)), 9)
        except OSError:
            pass


def remove_scan_containers(name) -> int:
    """Scanner containers started by this app's CI carry the label release-ci.app=<name> (see sc_scan.sh SC_LABEL)."""
    try:
        r = subprocess.run(["docker", "ps", "-q", "--filter", f"label=release-ci.app={name}"],
                           capture_output=True, text=True, timeout=30)
        ids = (r.stdout or "").split()
        if ids:
            subprocess.run(["docker", "rm", "-f", *ids], capture_output=True, timeout=60)
        # and the scanners' temporary copy of the app, left behind when a run is stopped (17 Dec 2026)
        r = subprocess.run(["docker", "volume", "ls", "-q", "--filter", f"label=release-ci.app={name}"],
                           capture_output=True, text=True, timeout=30)
        if (r.stdout or "").split():
            subprocess.run(["docker", "volume", "rm", *r.stdout.split()], capture_output=True, timeout=60)
        return len(ids)
    except (OSError, subprocess.SubprocessError):
        return 0


class CiRun:
    """One CI at a time per app: lock file, stop request file, and child commands that can be stopped."""

    def __init__(self, m, src, pipe):
        self.m, self.src, self.pipe = m, src, pipe
        self.lock, self.stopf = pipe / "ci.lock", pipe / "ci.stop"
        self.tid, self.last_watch, self.owned = None, time.time(), False
        self.cancelled = None        # set once, so steps running side by side all stop together

    @contextlib.contextmanager
    def background(self):
        """Lets steps run side by side (17 Dec 2026). If one stops or breaks, the others are stopped too, never left behind."""
        self.pool = ThreadPoolExecutor(2)
        try:
            yield
        except BaseException as e:
            self.cancelled = self.cancelled or str(e) or type(e).__name__
            raise
        finally:
            self.pool.shutdown(wait=True)
            if self.cancelled:
                remove_scan_containers(self.m["name"])

    def read_lock(self):
        try:
            return json.loads(self.lock.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return None

    def stop_other(self, reason):
        """Ask a running CI for this app to stop; force it after STOP_WAIT. Returns what happened, or None if none ran."""
        info = self.read_lock()
        if not info:
            return None
        if not pid_alive(info.get("pid")):
            self.lock.unlink(missing_ok=True)
            self.stopf.unlink(missing_ok=True)
            return "an earlier CI had ended without tidying up; its lock was cleared"
        say(f"  CI already running for {self.m['name']} (started {info.get('started')}, process {info.get('pid')}): asking it to stop ...")
        self.stopf.write_text(json.dumps({"reason": reason, "at": now()}), encoding="utf-8")
        end = time.time() + STOP_WAIT
        while time.time() < end and self.lock.exists() and pid_alive(info.get("pid")):
            time.sleep(1)
        if self.lock.exists() and pid_alive(info.get("pid")):
            kill_tree(info["pid"])
            n = remove_scan_containers(self.m["name"])
            st = state_load(self.pipe)
            st["ci_cancelled"] = {"time": now(), "tree": info.get("tree"), "reason": reason + " (forced: it did not stop in time)"}
            state_save(self.pipe, st)
            outcome = f"the running CI did not stop within {STOP_WAIT} s and was ended; {n} scanner container(s) removed"
        else:
            outcome = "the running CI stopped cleanly and was recorded as cancelled"
        self.lock.unlink(missing_ok=True)
        self.stopf.unlink(missing_ok=True)
        return outcome

    def acquire(self):
        outcome = self.stop_other("a new CI was started")
        if outcome:
            say(f"  {outcome}")
        self.pipe.mkdir(parents=True, exist_ok=True)
        self.stopf.unlink(missing_ok=True)
        for t in self.pipe.glob(".ci-*.tmp"):      # output files left by a run that was killed outright
            t.unlink(missing_ok=True)
        fd = os.open(self.lock, os.O_CREAT | os.O_EXCL | os.O_WRONLY)      # fails if another CI got in first
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            json.dump({"pid": os.getpid(), "started": now()}, f)
        self.owned = True
        remove_scan_containers(self.m["name"])     # anything an earlier stopped run left; none can be running now

    def set_tree(self, tid, key=None):
        self.tid = tid
        info = self.read_lock() or {}
        info.update(pid=os.getpid(), tree=tid, key=key)
        self.lock.write_text(json.dumps(info), encoding="utf-8")

    def check(self, where, files_too=True):
        """Raise Cancelled if a stop was asked for, or (files_too) if the shipped files changed since the start."""
        if self.cancelled:
            raise Cancelled(self.cancelled)
        if self.stopf.exists():
            try:
                why = json.loads(self.stopf.read_text(encoding="utf-8")).get("reason", "stop requested")
            except (OSError, ValueError):
                why = "stop requested"
            self.cancelled = f"{why} (during {where})"
            raise Cancelled(self.cancelled)
        if files_too and self.tid:
            self.last_watch = time.time()
            if tree_id(hashes(ship_set(self.src, self.m))) != self.tid:
                self.cancelled = f"shipped files in the dev folder changed during {where}; run CI again to check the new code"
                raise Cancelled(self.cancelled)

    def run(self, cmd, timeout=3600, **kw):
        """Like subprocess.run(capture_output=True, text=True) but stops the command at once when the run is cancelled."""
        out_f = (self.pipe / f".ci-out-{os.getpid()}-{threading.get_ident()}.tmp").open("w+", encoding="utf-8", errors="replace")
        err_f = (self.pipe / f".ci-err-{os.getpid()}-{threading.get_ident()}.tmp").open("w+", encoding="utf-8", errors="replace")
        extra = {"start_new_session": True} if os.name != "nt" else {}
        try:
            p = subprocess.Popen(cmd, stdout=out_f, stderr=err_f, **extra, **kw)
            end = time.time() + timeout
            while p.poll() is None:
                try:
                    self.check("a running step", files_too=time.time() - self.last_watch >= WATCH_EVERY)
                except Cancelled:
                    kill_tree(p.pid)
                    remove_scan_containers(self.m["name"])
                    raise
                if time.time() > end:
                    kill_tree(p.pid)
                    raise subprocess.TimeoutExpired(cmd, timeout)
                time.sleep(1)
            out_f.seek(0)
            err_f.seek(0)
            return subprocess.CompletedProcess(cmd, p.returncode, out_f.read(), err_f.read())
        finally:
            for f in (out_f, err_f):
                f.close()
                try:
                    Path(f.name).unlink(missing_ok=True)
                except OSError:   # a stopped child can hold the file a moment longer; the next CI removes it
                    pass

    def release(self):
        if self.owned:
            info = self.read_lock() or {}
            if info.get("pid") == os.getpid():
                self.lock.unlink(missing_ok=True)
                self.stopf.unlink(missing_ok=True)
            self.owned = False


def cmd_standard(a):
    """The standard tests alone, all of them (the app's own tests do not run here, so none is skipped). Records nothing."""
    m, src, _ = load(a.app)
    ci = m.get("ci", {})
    say(f"Standard tests {m['name']}  {a.url or ci.get('health') or '(no address)'}")
    res = standard.source_tests(m, src, ship_set(src, m), say) + standard.live_tests(m, a.url or ci.get("health"), say)
    tag = image_tag(m)
    if subprocess.run(["docker", "image", "inspect", tag], capture_output=True).returncode == 0:
        res += standard.image_tests(m, tag, lambda c, timeout=None: subprocess.run(
            c, capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=timeout), say)
    failed = [n for n, s, _, _ in res if s == "FAIL"]
    say(f"{'FAIL: ' + ', '.join(failed) if failed else 'PASS'}")
    return 1 if failed else 0


def cmd_stop(a):
    m, src, pipe = load(a.app)
    run = CiRun(m, src, pipe)
    outcome = run.stop_other("asked to stop it")
    say(f"stop {m['name']}: {outcome or 'no CI is running for this app'}")
    return 0


# ---------------------------------------------------------------- CI
NOISE = re.compile(r"collation version|^DETAIL:|^HINT:|DeprecationWarning|# noqa")


def test_failure_log(name: str, out: str) -> str:
    """Report block for a failed test: every FAIL line and any traceback first, then the tail without
    repeated warning noise, so the failing check is never pushed out of view (9 Dec 2026)."""
    lines = out.splitlines()
    fails = [l for l in lines if l.startswith("FAIL")]
    tb = []
    if "Traceback (most recent call last):" in out:
        i = max(i for i, l in enumerate(lines) if l.startswith("Traceback (most recent call last):"))
        tb = lines[i:i + 40]
    tail = [l for l in lines if not NOISE.search(l)][-25:]
    diags = [l for l in lines if l.startswith("DIAG")][-30:]   # error replies a test chose to print
    parts = [f"\n#### {name}", "", f"Failed checks ({len(fails)}):", "```", *(fails or ["(no FAIL line: the test stopped early, see the traceback or output)"]), "```"]
    if diags:
        parts += ["", "Error replies the test printed (DIAG; some are expected refusals):", "```", *diags, "```"]
    if tb:
        parts += ["", "Traceback:", "```", *tb, "```"]
    parts += ["", "Last 25 lines (database and deprecation warnings left out):", "```", *tail, "```"]
    return "\n".join(parts)


def run_tests(cfg, log, runner=None):
    sp_run = runner.run if runner else (lambda c, timeout=None, **k: subprocess.run(
        c, capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=timeout, **k))
    results = []
    files = []
    for pat in cfg.get("files", []):
        base = Path(pat).parent
        files += sorted(base.glob(Path(pat).name))
    container = cfg.get("container")

    def one(f):
        t0 = time.time()
        if container:
            subprocess.run(["docker", "cp", str(f), f"{container}:/tmp/release_ci_test.py"], check=True, capture_output=True)
            cmd = ["docker", "exec", "-w", cfg.get("workdir", "/app")]
            for k, v in cfg.get("env", {}).items():
                cmd += ["-e", f"{k}={v}"]
            cmd += [container, "python", "/tmp/release_ci_test.py"]
        else:
            cmd = [sys.executable, str(f)]
        try:
            r = sp_run(cmd, timeout=cfg.get("timeout", 900))
            out = (r.stdout or "") + (r.stderr or "")
            ok = r.returncode == 0 and (cfg.get("pass_marker", "") in out) and ("SOME FAILED" not in out)
        except subprocess.TimeoutExpired:
            out, ok = "timed out", False
        secs = time.time() - t0
        say(f"  {'PASS' if ok else 'FAIL'}  {f.name}  ({secs:.0f}s)")
        return f.name, ok, secs, "" if ok else test_failure_log(f.name, out)

    # "parallel": how many test files may run at once. Only for files that each bring their own database; files run in a
    # shared container always go one at a time, because they share its data.
    with ThreadPoolExecutor(1 if container else max(1, int(cfg.get("parallel", 1)))) as pool:
        for name, ok, secs, failure in pool.map(one, files):
            results.append((name, ok, secs))
            if failure:
                log.append(failure)
    for c in cfg.get("commands", []):
        t0 = time.time()
        try:
            r = sp_run(c, timeout=cfg.get("timeout", 900), shell=True)
            ok, out = r.returncode == 0, (r.stdout or "") + (r.stderr or "")
        except subprocess.TimeoutExpired:
            ok, out = False, "timed out"
        results.append((c, ok, time.time() - t0))
        say(f"  {'PASS' if ok else 'FAIL'}  {c}  ({time.time() - t0:.0f}s)")
        if not ok:  # keep the output of a failed test command in the report (10 Dec 2026)
            log.append(test_failure_log(c[:80], out))
    return results


def find_bash():
    for c in (os.environ.get("RELEASE_BASH"), r"C:\Program Files\Git\bin\bash.exe", shutil.which("bash")):
        if c and Path(c).exists():
            return c
    return None


def run_scans(src: Path, outdir: Path, shipped: set, m, runner=None):
    """Returns (blockers, warnings, summary lines)."""
    blockers, warns, lines = [], [], []
    bash = find_bash()
    if not bash or not SC_SCAN.exists():
        warns.append("scanners not run (bash or sc_scan.sh missing)")
        return blockers, warns, lines
    env = dict(os.environ, SC_EXPOSED=m.get("exposed", "unknown"), MSYS_NO_PATHCONV="0",
               # folders that never ship and are slow to scan (release.json ci.scan_skip); git history is still scanned
               SC_SKIP_PATHS=",".join(m.get("ci", {}).get("scan_skip", [])),
               # bundled third-party code Semgrep skips (release.json ci.semgrep_skip); Trivy and gitleaks still scan it
               SC_SEMGREP_SKIP=",".join(m.get("ci", {}).get("semgrep_skip", [])),
               SC_LABEL=f"release-ci.app={m['name']}")    # lets a stopped CI find and remove its scanner containers
    scan_cmd = [bash, SC_SCAN.as_posix(), src.as_posix(), outdir.as_posix()]
    if runner:
        r = runner.run(scan_cmd, env=env, timeout=3600)
    else:
        r = subprocess.run(scan_cmd, capture_output=True, text=True, encoding="utf-8", errors="replace", env=env, timeout=3600)
    if "MISSING IMAGE" in (r.stdout or ""):
        warns.append("scanner images missing; pull them (see TOOL-SCANS.md)")
    # A scanner that wrote no report must not pass silently (9 Dec 2026: Trivy timed out and Semgrep hit its time
    # limit in every CI that day, and CI still said PASS). Say which, with the scanner's own failure line.
    out_text = (r.stdout or "") + "\n" + (r.stderr or "")
    fail_lines = [ln.strip() for ln in out_text.splitlines()
                  if ln.strip() and any(w in ln for w in (" failed", "stopped after", "refusing"))]
    expected = {"trivy_fs.json": "Trivy", "gitleaks_dir.json": "gitleaks (files)", "semgrep.json": "Semgrep"}
    if (src / ".git").exists():
        expected["gitleaks_git.json"] = "gitleaks (history)"
    missing = [label for f, label in expected.items() if not (outdir / f).exists() or (outdir / f).stat().st_size == 0]
    for label in missing:
        warns.insert(0, f"SCANNER GAP: {label} wrote no report, so its checks did not run")
        lines.append(f"- {label}: NO REPORT (not checked)")
    for ln in fail_lines:
        warns.insert(len(missing), f"scanner said: {ln}")
    tv = outdir / "trivy_fs.json"
    if tv.exists():
        data = json.loads(tv.read_text(encoding="utf-8") or "{}")
        vul, mis = [], []
        # Misconfigurations you accepted, with the reason (release.json ci.trivy_accepted: [{"id", "target", "reason"}]).
        # They no longer block, but every report lists them (9 Dec 2026).
        acc_t = {(str(x.get("id")), str(x.get("target"))): str(x.get("reason", "")).strip()
                 for x in m.get("ci", {}).get("trivy_accepted", []) or [] if isinstance(x, dict)}
        for res in data.get("Results", []) or []:
            for v in res.get("Vulnerabilities", []) or []:
                vul.append(v)
                if v.get("Severity") in ("CRITICAL", "HIGH") and v.get("FixedVersion"):
                    blockers.append(f"{v['Severity']} {v['VulnerabilityID']} in {v.get('PkgName')} {v.get('InstalledVersion')} (fixed in {v['FixedVersion']})")
            for c in res.get("Misconfigurations", []) or []:
                if c.get("Status") == "FAIL" and c.get("Severity") in ("CRITICAL", "HIGH"):
                    msg = f"{c['Severity']} {c.get('ID')} in {res.get('Target')}: {c.get('Title')}"
                    reason = acc_t.get((str(c.get("ID")), str(res.get("Target"))))
                    if reason:
                        lines.append(f"- Accepted (release.json ci.trivy_accepted): {msg}. Reason: {reason}")
                    else:
                        (blockers if res.get("Target") in shipped else warns).append(msg)
                    mis.append(c)
        lines.append(f"- Trivy: {len(vul)} known-vulnerable packages, {len(mis)} high/critical misconfigurations")
    gl = outdir / "gitleaks_dir.json"
    if gl.exists():
        hits = json.loads(gl.read_text(encoding="utf-8") or "[]") or []
        for h in hits:
            rel = str(h.get("File", "")).replace("/src/", "", 1).lstrip("/")
            msg = f"possible secret ({h.get('RuleID')}) at {rel}:{h.get('StartLine')} (value redacted)"
            (blockers if rel in shipped else warns).append(msg + ("" if rel in shipped else " - not shipped"))
        lines.append(f"- gitleaks (files): {len(hits)} hits")
    gg = outdir / "gitleaks_git.json"
    if gg.exists():
        hits = json.loads(gg.read_text(encoding="utf-8") or "[]") or []
        if hits:
            warns.append(f"gitleaks found {len(hits)} possible secrets in git history (see {gg.name})")
        lines.append(f"- gitleaks (history): {len(hits)} hits")
    sg = outdir / "semgrep.json"
    if sg.exists():
        res = (json.loads(sg.read_text(encoding="utf-8") or "{}") or {}).get("results", [])
        accepted = m.get("ci", {}).get("semgrep_accepted", [])
        open_ = []
        for x in res:
            rel = x.get("path", "").replace("/src/", "", 1)
            key = f"{x.get('check_id', '').split('.')[-1]}:{rel}"
            if key not in accepted:
                open_.append(f"{x.get('extra', {}).get('severity')} {key}:{x.get('start', {}).get('line')}")
        if open_:
            warns.append(f"Semgrep: {len(open_)} hits to review: " + "; ".join(open_[:8]))
        # Files Semgrep gave up on (rule time-outs on big files) were only partly checked: name them (9 Dec 2026).
        sg_data = json.loads(sg.read_text(encoding="utf-8") or "{}") or {}
        partial = sorted({str(e.get("path", "")).replace("/src/", "", 1) for e in sg_data.get("errors", []) or []
                          if "Timeout" in str(e.get("type", "")) and e.get("path")})
        if partial:
            warns.append(f"Semgrep: {len(partial)} file(s) only partly checked (rule time-outs): " + ", ".join(partial[:10]))
        lines.append(f"- Semgrep: {len(res)} hits, {len(res) - len(open_)} already reviewed and accepted")
    return blockers, warns, lines


CI_PASS_MAX_DAYS = 30   # a pass older than this runs again, so the scanners see newly published CVEs (9 Dec 2026)


def ci_key(src: Path, m, tid: str) -> str:
    """What a CI result depends on: the shipped files plus release.json, the standard tests and the app's test files and commands.
    Editing a test or the manifest therefore counts as a change, even though it does not change the shipped files."""
    h = hashlib.sha256(tid.encode())
    h.update(sha(STANDARD).encode())  # new or changed standard tests run on every app again
    rj = src / "release.json"
    if rj.exists():
        h.update(rj.read_bytes())
    tests = m.get("ci", {}).get("tests", {}) or {}
    for pat in tests.get("files", []):
        for f in sorted(Path(pat).parent.glob(Path(pat).name)):
            h.update(f.name.encode() + sha(f).encode())
    h.update(json.dumps(tests.get("commands", [])).encode())
    return h.hexdigest()[:16]


def ci_skip_reason(st: dict, key: str, quick: bool):
    """A reason to skip this CI (the same code already passed recently), or None to run it."""
    last = st.get("ci") or {}
    if not last.get("passed") or last.get("key") != key:
        return None                    # never passed on this code, or something changed: run
    if last.get("quick") and not quick:
        return None                    # only a quick pass on record; a full run was asked for (CO needs one)
    try:
        age = datetime.now() - datetime.strptime(last["time"], "%Y%m%d_%H%M%S")
    except (KeyError, ValueError):
        return None
    if age.days >= CI_PASS_MAX_DAYS:
        return None                    # old pass: run again so the scanners see new CVEs
    left = CI_PASS_MAX_DAYS - age.days
    return (f"nothing changed since CI PASS at {last['time']} ({'quick' if last.get('quick') else 'full'}, "
            f"fingerprint {last.get('tree')}); no run needed. It runs again in {left} day{'s' if left != 1 else ''} "
            f"to catch new CVEs, or now with --force. Report: {last.get('report')}")


def cmd_ci(a):
    m, src, pipe = load(a.app)
    run = CiRun(m, src, pipe)
    say(f"CI {m['name']}  source {src}")
    files = ship_set(src, m)
    tid = tree_id(hashes(files))
    key = ci_key(src, m, tid)
    if not a.force:
        info = run.read_lock()
        if info and info.get("key") == key and pid_alive(info.get("pid")):
            say(f"  a CI is already running on this same code (started {info.get('started')}); leaving it to finish. "
                f"Use --force to restart it.")
            return 0
        reason = ci_skip_reason(state_load(pipe), key, a.quick)
        if reason:
            say(f"  CI skipped: {reason}")
            return 0
    run.acquire()                     # stops a CI still running for this app (on other code, or with --force)
    ts = now()
    try:
        files = ship_set(src, m)      # read again: files may have changed while an old run was stopping
        tid = tree_id(hashes(files))
        key = ci_key(src, m, tid)
        run.set_tree(tid, key)
        with run.background():
            return ci_steps(a, m, src, pipe, ts, files, tid, run, key)
    except Cancelled as e:
        rep = pipe / f"ci-{ts}.md"
        rep.write_text("\n".join([f"# CI {m['name']} - {ts}", "", "**Result: CANCELLED**", "",
                                  f"- Source: `{src}`", f"- Fingerprint at start `{tid}`", f"- Reason: {e}", "",
                                  "Not a pass or a fail: CD still needs a CI pass for the current code.", ""]), encoding="utf-8")
        st = state_load(pipe)
        st["ci_cancelled"] = {"time": ts, "tree": tid, "reason": str(e), "report": str(rep)}
        state_save(pipe, st)          # st["ci"] (the last finished CI) is left as it was
        say(f"\nCI CANCELLED: {e}\n  report: {rep}")
        return 3
    finally:
        run.release()


def image_tag(m):
    return (m.get("ci", {}).get("build") or {}).get("tag", f"release-ci/{m['name']}:latest")


def build_image(m, src, run):
    """The production build. Returns the finished docker command."""
    bd = m["ci"]["build"]
    # "context": build folder relative to the app (default the app folder itself), e.g. "backend" (10 Dec 2026)
    cmd = ["docker", "build", "-q", "-f", str(src / bd["dockerfile"]), "-t", image_tag(m), str(src / bd.get("context", "."))]
    for attempt in (1, 2, 3):
        r = run.run(cmd, timeout=3600)
        # Retry only network trouble reaching the registry (TLS/handshake/timeouts), not build errors (9 Dec 2026).
        if not r.returncode or not re.search(r"TLS handshake|i/o timeout|failed to do request|connection reset|EOF", r.stderr or ""):
            break
        if attempt < 3:
            say(f"  production build: registry network error, retry {attempt} of 2 in 20 s")
            time.sleep(20)
    return r


def ci_steps(a, m, src, pipe, ts, files, tid, run, key=None):
    say(f"  {len(files)} shipped files, fingerprint {tid}")
    blockers, warns, log, lines = [], [], [], []

    # 1. nothing secret in the ship set
    leaked = [rel for rel in files if is_never(rel, m)]
    if leaked:
        blockers.append("ship set contains never-ship files: " + ", ".join(leaked))

    # 2. syntax
    node = shutil.which("node")
    bad = []
    for rel, p in files.items():
        try:
            if rel.endswith(".py"):
                compile(p.read_text(encoding="utf-8"), rel, "exec")
            elif rel.endswith(".json"):
                json.loads(p.read_text(encoding="utf-8"))
            elif rel.endswith(".js") and node:
                r = subprocess.run([node, "--check", str(p)], capture_output=True, text=True)
                if r.returncode:
                    raise SyntaxError(r.stderr.strip().splitlines()[-1] if r.stderr.strip() else "node --check failed")
        except Exception as e:  # noqa: BLE001
            bad.append(f"{rel}: {type(e).__name__}: {e}")
    blockers += [f"syntax: {b}" for b in bad]
    say(f"  syntax: {'OK' if not bad else str(len(bad)) + ' errors'} (.py, .json{', .js' if node else ''})")
    run.check("syntax")

    # 3. tests, with the scanners and the production build running beside them
    ci = m.get("ci", {})
    started = time.time()
    if not a.quick:
        say(f"  started beside the tests: scanners (Trivy, gitleaks, Semgrep){', production build' if ci.get('build') else ''}")
        scans = run.pool.submit(run_scans, src, pipe / f"scan-{ts}", set(files), m, run)
        build = run.pool.submit(build_image, m, src, run) if ci.get("build") else None
    tests = []
    if ci.get("tests"):
        say("  tests:")
        tests = run_tests(ci["tests"], log, run)
        run.check("tests")
        failed = [n for n, ok, _ in tests if not ok]
        if failed:
            blockers.append("tests failed: " + ", ".join(failed))
    skip, problems = standard.covered(m, src, tests)      # what the app's own tests already did is not done twice
    warns += problems
    say("  standard tests" + (f" ({len(skip)} already done by the app's own tests):" if skip else ":"))
    std = standard.source_tests(m, src, files, say, skip)

    # 4. health of the running dev copy
    if ci.get("health"):
        try:
            code = urllib.request.urlopen(ci["health"], timeout=10).status
        except Exception as e:  # noqa: BLE001
            code = f"error {type(e).__name__}"
        say(f"  health {ci['health']}: {code}")
        if code != 200:
            blockers.append(f"health check returned {code}")
    std += standard.live_tests(m, ci.get("health"), say, skip)
    run.check("standard tests")

    # 5. scanners and production build: started before the tests, collected here (skipped with --quick)
    if not a.quick:
        if not scans.done():
            say("  waiting for the scanners ...")
        b, w, lines = scans.result()
        blockers += b
        warns += w
        say("  scanners: done")
        run.check("scanners")
        if build:
            r = build.result()
            if r.returncode:
                blockers.append(f"production build failed: {(r.stderr or '').strip().splitlines()[-1:]}")
                log.append("\n#### build (last 25 lines)\n```\n" + "\n".join((r.stderr or "").splitlines()[-25:]) + "\n```")
            say(f"  production build: {'OK' if not r.returncode else 'FAILED'}")
            if not r.returncode:
                say("  standard tests on the production image:")
                std += standard.image_tests(m, image_tag(m), run.run, say, skip)
    else:
        warns.append("quick run: scanners and production build skipped (a full CI is needed before CO)")

    run.check("the last step")        # never record a result for code that changed while CI ran
    blockers += [f"standard test {n}: {d}" for n, s, d, _ in std if s == "FAIL"]
    warns += [f"standard test {n}: {d}" for n, s, d, _ in std if s == "WARN"]
    std_ran = [s for _, s, _, _ in std if s != "SKIP"]
    passed = not blockers
    gi = git_info(src, list(files))
    rep = pipe / f"ci-{ts}.md"
    rep.write_text("\n".join([
        f"# CI {m['name']} - {ts}", "",
        f"**Result: {'PASS' if passed else 'FAIL'}**  ({'quick' if a.quick else 'full'})", "",
        f"- Source: `{src}`", f"- Shipped files: {len(files)}, fingerprint `{tid}`",
        f"- Git: {('commit ' + gi['commit'] + (', ' + str(gi['dirty_shipped_files']) + ' shipped files not committed' if gi['dirty_shipped_files'] else ', clean')) if gi.get('repo') else 'not a git repo'}",
        f"- Took: {int(time.time() - started) // 60} min {int(time.time() - started) % 60} s",
        f"- The app's own tests: {sum(1 for t in tests if t[1])}/{len(tests)} suites passed" if tests else "- The app's own tests: none",
        f"- Standard tests: {std_ran.count('PASS')} passed, {std_ran.count('WARN')} with a warning, {std_ran.count('FAIL')} failed, {len(std) - len(std_ran)} skipped", *lines, "",
        "## Blockers", *([f"- {b}" for b in blockers] or ["- none"]), "",
        "## Warnings", *([f"- {w}" for w in warns] or ["- none"]), "",
        "## Standard tests", "| Test | Result | Checks that | Detail |", "|---|---|---|---|",
        *[f"| {n} | {s} | {doc} | {d.replace('|', '/') or '-'} |" for n, s, d, doc in std], *log, ""]), encoding="utf-8")
    st = state_load(pipe)
    st["ci"] = {"time": ts, "tree": tid, "key": key, "passed": passed, "quick": bool(a.quick), "git": gi, "report": str(rep)}
    state_save(pipe, st)
    say(f"\nCI {'PASS' if passed else 'FAIL'}  in {int(time.time() - started) // 60} min {int(time.time() - started) % 60} s  report: {rep}")
    for b in blockers:
        say(f"  BLOCKER: {b}")
    for w in warns:
        say(f"  warning: {w}")
    return 0 if passed else 1


# ---------------------------------------------------------------- copy step shared by CD and CO
def plan_copy(from_root: Path, to_root: Path, m):
    src_files = ship_set(from_root, m)
    src_h = hashes(src_files)
    dst_h = hashes_at(to_root, src_h)
    changed = [r for r in src_h if dst_h[r] != src_h[r]]
    orphans = sorted(set(ship_set(to_root, m)) - set(src_files))
    return src_files, src_h, changed, orphans


def drift(to_root: Path, recorded: dict):
    if not recorded:
        return []
    now_h = hashes_at(to_root, recorded)
    return [r for r, v in recorded.items() if now_h[r] != v]


def do_copy(from_root, to_root, changed, src_h):
    done = []
    for rel in changed:
        dst = to_root / rel
        existed = dst.exists()
        dst.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(from_root / rel, dst)
        if sha(dst) != src_h[rel]:
            sys.exit(f"Copy check failed for {rel}; restore from the backup.")
        done.append((rel, "replaced" if existed else "added", dst.stat().st_size))
    return done


def env_keys(p: Path):
    if not p.exists():
        return set()
    return {l.split("=", 1)[0].strip() for l in p.read_text(encoding="utf-8", errors="replace").splitlines()
            if "=" in l and not l.lstrip().startswith("#")}


def ensure_staging_root():
    STAGING_ROOT.mkdir(parents=True, exist_ok=True)
    ht = STAGING_ROOT / ".htaccess"
    if not ht.exists():  # in case this sits under a web server's root: never serve staged apps or their .env files
        ht.write_text("# Staged apps hold .env files; never serve this folder.\nRequire all denied\n", encoding="utf-8")


# ---------------------------------------------------------------- CD
def cmd_cd(a):
    m, src, pipe = load(a.app)
    ensure_staging_root()
    st = state_load(pipe)
    ts = now()
    stg = Path(m["staging"])
    cur = tree_id(hashes(ship_set(src, m)))
    ci = st.get("ci", {})
    if not ci.get("passed") or ci.get("tree") != cur:
        sys.exit(f"CD stopped: no CI pass for the current code (fingerprint {cur}; last CI "
                 f"{ci.get('tree', 'none')} {'PASS' if ci.get('passed') else 'FAIL/none'}). Run CI first.")
    gi = git_info(src, list(ship_set(src, m)))
    if gi.get("repo") and gi["dirty_shipped_files"] and not a.allow_dirty:
        sys.exit(f"CD stopped: {gi['dirty_shipped_files']} shipped files are not committed in {src}. Commit them first, "
                 "so the release is tagged and can be rolled back from git (or use --allow-dirty).")
    seeded = ""
    if not stg.exists():
        if a.seed_from:
            seed = Path(a.seed_from).resolve()
            shutil.copytree(seed, stg, ignore=shutil.ignore_patterns("__pycache__", "node_modules"))
            seeded = f"Staging created from `{seed}` (whole folder, including its own .env and git history)."
        else:
            stg.mkdir(parents=True)
            seeded = "Staging folder created empty: give it its own .env and compose file (never copied from the source)."
        say(seeded)
    dr = drift(stg, st.get("cd", {}).get("files", {}))
    if dr and not a.force:
        sys.exit("CD stopped: these staged files were edited after the last CD: " + ", ".join(dr) +
                 "\nMove those edits into the source app, or run again with --force to overwrite them.")
    src_files, src_h, changed, orphans = plan_copy(src, stg, m)
    say(f"CD {m['name']}: {len(changed)} of {len(src_h)} shipped files differ in {stg}")
    for r in changed:
        say(f"  {'replace' if (stg / r).exists() else 'add    '}  {r}")
    if orphans:
        say("  only in staging (left alone): " + ", ".join(orphans))
    if a.dry_run:
        say("dry run: nothing copied")
        return 0
    bk, removed, done = None, [], []
    if changed:
        bk, n, removed = backup(stg, m["backup_prefix"].get("staging", f"{m['name']}_staging"))
        say((f"  backup {bk.name} ({n} entries)" if bk else "  backup skipped: target was empty") + (f"; removed old: {', '.join(removed)}" if removed else ""))
        done = do_copy(src, stg, changed, src_h)
    tag = git_tag(src, list(src_h), f"staged-{m['name']}-{ts}") if changed else "no tag (nothing changed)"
    smoke = ""
    if m.get("staging_up") and (changed or a.restart):
        # rebuild and restart the staging app so it runs the new code (staging has its own compose and .env)
        say(f"  rebuilding staging: {m['staging_up']}")
        r = subprocess.run(m["staging_up"], shell=True, cwd=str(stg), capture_output=True, text=True,
                           encoding="utf-8", errors="replace", timeout=1800)
        if r.returncode:
            smoke = "staging rebuild FAILED: " + " ".join((r.stderr or r.stdout or "").strip().splitlines()[-2:])
    if m.get("staging_health") and not smoke:
        code, waited = None, 0
        while waited <= (120 if m.get("staging_up") else 0):
            try:
                code = urllib.request.urlopen(m["staging_health"], timeout=10).status
                if code == 200:
                    break
            except Exception as e:  # noqa: BLE001
                code = type(e).__name__
            time.sleep(3)
            waited += 3
        smoke = (f"staging health {m['staging_health']}: {code}" if code == 200 else
                 f"staging health {m['staging_health']}: not healthy ({code}); check `docker logs` for the staging container")
        if code == 200 and m.get("staging_url"):
            smoke += f" - test it at {m['staging_url']}"
    rep = pipe / f"cd-{ts}.md"
    rep.write_text("\n".join([
        f"# CD {m['name']} - {ts}", "", f"- From `{src}` to `{stg}`", f"- CI: {ci['time']} PASS, fingerprint `{cur}`",
        *([f"- {seeded}"] if seeded else []),
        f"- Backup: `{bk}`" if bk else "- Backup: not needed (nothing changed or staging was empty)",
        *([f"- Old backups removed (max {KEEP_BACKUPS}): {', '.join(removed)}"] if removed else []),
        f"- Git: {tag}", *([f"- {smoke}"] if smoke else []), "",
        f"## Files copied ({len(done)})", "", "| File | Action | Bytes |", "|---|---|---|",
        *[f"| `{r}` | {k} | {s:,} |" for r, k, s in done], "",
        *([f"Only in staging (not touched): {', '.join(orphans)}", ""] if orphans else []),
        "Staging keeps its own `.env` and compose file; they are never copied.", ""]), encoding="utf-8")
    st["cd"] = {"time": ts, "tree": cur, "files": src_h, "report": str(rep), "ci_quick": ci.get("quick")}
    state_save(pipe, st)
    say(f"CD done: {len(done)} files copied, all checked. {tag}. Report: {rep}")
    if smoke:
        say("  " + smoke)
    return 0


# ---------------------------------------------------------------- CO
def live_prefix(m) -> str:
    """Live-copy backups always carry 'live' in the file name, so they stand apart from local backups in _backups."""
    p = m["backup_prefix"].get("live", f"{m['name']}_live")
    return p if "live" in p.lower() else f"{p}_live"


def co_targets(m) -> list:
    """The live copies CO keeps up to date. The first is "live" from release.json, exactly as before. An app may list
    more under "live_extra" (for example the same release also as plain PHP in a hosting panel's
    public_html). Each extra copy has its own backups, bundle, server steps and confirm, and may leave out ("drop")
    shipped files it does not use. With "retire_unshipped", files in that copy that are not part of the release and
    not under "keep" are moved out: into the backup on this PC, and on the server into <bundle>-retired.tar.gz.
    "source": the copy is a subfolder of the staged app (e.g. "php/public_html"); only
    shipped files under it go to that copy, at paths relative to it. The main copy may also "drop" (top-level key)."""
    out = [{"key": None, "label": "live copy", "live": Path(m["live"]), "prefix": live_prefix(m), "drop": m.get("drop", []),
            "keep": [], "retire": False, "server": m.get("server", {}), "stem": f"{m['name']}-release", "source": ""}]
    for e in m.get("live_extra", []):
        key = e["name"]
        if not re.fullmatch(r"[A-Za-z0-9_]+", key):
            sys.exit(f"Stopped: live_extra name '{key}' may hold only letters, digits and _.")
        for k in e.get("keep", []):
            if not re.fullmatch(r"[A-Za-z0-9_.\-/]+", k) or k.startswith("/") or ".." in k:
                sys.exit(f"Stopped: keep entry '{k}' for {key} must be a folder ending in / or an exact file path.")
        source = e.get("source", "").strip("/")
        if source and (not re.fullmatch(r"[A-Za-z0-9_.\-/]+", source) or ".." in source):
            sys.exit(f"Stopped: source '{source}' for {key} must be a plain subfolder of the app.")
        pre = e.get("backup_prefix", f"{m['name']}_live_{key}")
        out.append({"key": key, "label": f"{key} copy", "live": Path(e["live"]), "prefix": pre if "live" in pre.lower() else f"{pre}_live",
                    "drop": e.get("drop", []), "keep": e.get("keep", []), "retire": bool(e.get("retire_unshipped")),
                    "server": e.get("server", {}), "stem": f"{m['name']}-{key}-release", "source": source})
    return out


def t_state(st: dict, t, kind: str) -> dict:
    """kind 'co' or 'server': the main copy keeps the old keys st['co'] / st['server']; extras live under *_extra."""
    return st.get(kind, {}) if t["key"] is None else st.get(f"{kind}_extra", {}).get(t["key"], {})


def t_state_set(st: dict, t, kind: str, val: dict):
    if t["key"] is None:
        st[kind] = val
    else:
        st.setdefault(f"{kind}_extra", {})[t["key"]] = val


def kept(rel: str, keep) -> bool:
    return any(rel.startswith(k) if k.endswith("/") else rel == k for k in keep)


def keep_regex(keep) -> str:
    """The same keep rules as grep -E lines for install.sh on the server."""
    esc = lambda x: re.sub(r"([.\[\](){}*+?|^$\\])", r"\\\1", x)
    return "".join(("^" + esc(k) if k.endswith("/") else "^" + esc(k) + "$") + "\n" for k in keep)


def t_base(stg: Path, t) -> Path:
    """Where this copy's files are read from: the staged app, or its "source" subfolder."""
    return stg / t["source"] if t["source"] else stg


def t_files(stg: Path, m, t) -> dict:
    files = ship_set(stg, m)
    if t["source"]:
        pre = t["source"] + "/"
        files = {r[len(pre):]: p for r, p in files.items() if r.startswith(pre)}
    if t["drop"]:
        files = {r: p for r, p in files.items()
                 if not any(fnmatch.fnmatch(r, d) or ("/" not in d and fnmatch.fnmatch(r.rsplit("/", 1)[-1], d)) for d in t["drop"])}
    return files


def t_plan(stg: Path, m, t) -> dict:
    files = t_files(stg, m, t)
    src_h = hashes(files)
    live = t["live"]
    dst_h = hashes_at(live, src_h)
    changed = [r for r in src_h if dst_h[r] != src_h[r]]
    if t["retire"]:
        retire = sorted(r for r in (p.relative_to(live).as_posix() for p in live.rglob("*") if p.is_file())
                        if r not in src_h and not kept(r, t["keep"]))
        orphans = []
    else:
        retire = []
        orphans = sorted(set(ship_set(live, m)) - set(files))
    return {"src_h": src_h, "changed": changed, "retire": retire, "orphans": orphans}


def cmd_co(a):
    m, src, pipe = load(a.app)
    st = state_load(pipe)
    ts = now()
    stg = Path(m["staging"])
    cd = st.get("cd")
    if not cd:
        sys.exit("CO stopped: nothing has been staged yet. Run CI and CD first.")
    if cd.get("ci_quick"):
        sys.exit("CO stopped: the staged code passed only a quick CI. Run a full CI and CD first.")
    dr = drift(stg, cd["files"])
    if dr:
        sys.exit("CO stopped: staging changed after the last CD: " + ", ".join(dr) + ". Run CI and CD again.")
    targets = co_targets(m)
    for t in targets:
        if not t["live"].exists():
            sys.exit(f"CO stopped: {t['label']} not found at {t['live']} (set it in release.json).")
    # each live copy must still match what we last released into it (and the main one the real server, if sums were given)
    problems = []
    for t in targets:
        d = drift(t["live"], t_state(st, t, "co").get("files", {}))
        if d:
            problems.append(f"{t['label']} edited since the last CO: " + ", ".join(d))
    if a.server_sums:
        server_drift, live = [], targets[0]["live"]
        for line in Path(a.server_sums).read_text(encoding="utf-8", errors="replace").splitlines():
            mt = re.match(r"^([0-9a-f]{64})\s+\*?(.+)$", line.strip())
            if not mt:
                continue
            rel = mt.group(2).strip().lstrip("./")
            for pre in m.get("server_path_prefixes", []):
                if rel.startswith(pre):
                    rel = rel[len(pre):].lstrip("/")
            mine = live / rel
            if not mine.is_file() or sha(mine) != mt.group(1):
                server_drift.append(rel)
        if server_drift:
            problems.append("live copy differs from the server: " + ", ".join(server_drift))
    if problems and not a.force:
        sys.exit("CO stopped: a live copy no longer matches. " + "; ".join(problems) + ". Refresh the live copy, or use --force.")
    plans = []
    for t in targets:
        pl = t_plan(stg, m, t)
        plans.append(pl)
        say(f"CO {m['name']} -> {t['label']}: {len(pl['changed'])} of {len(pl['src_h'])} release files differ in {t['live']}"
            + (" (up to date)" if not pl["changed"] and not pl["retire"] else ""))
        for r in pl["changed"]:
            say(f"  {'replace' if (t['live'] / r).exists() else 'add    '}  {r}")
        if pl["retire"]:
            say(f"  {len(pl['retire'])} old files not in this release will be moved into the backup: "
                + ", ".join(pl["retire"][:15]) + (f" ... (+{len(pl['retire']) - 15} more)" if len(pl["retire"]) > 15 else ""))
        if pl["orphans"]:
            say("  only in live (left alone): " + ", ".join(pl["orphans"]))
    if not a.yes:
        say("plan only: run with --yes to back up the live copies and copy these files")
        return 0
    all_rels = sorted({r for pl in plans for r in pl["src_h"]})
    tag = git_tag(src, all_rels, f"released-{m['name']}-{ts}")
    out = []
    for t, pl in zip(targets, plans):
        out.append(co_one(m, st, pipe, ts, stg, cd, t, pl, tag))
        state_save(pipe, st)
    say("\n".join(out))
    return 0


def co_one(m, st, pipe, ts, stg, cd, t, pl, tag) -> str:
    live, src_h, changed, retire = t["live"], pl["src_h"], pl["changed"], pl["retire"]
    prev = t_state(st, t, "co")
    if not changed and not retire and prev.get("tree") == cd["tree"]:
        # up to date ("if either copy is up to date, focus on the other"): no backup, no new bundle
        b = prev.get("bundle")
        return (f"CO: the {t['label']} is already up to date (released {prev.get('time')}); nothing copied, no new bundle."
                + (f" Still to install on the server: {b}" if b and Path(b).exists() and t_state(st, t, "server").get("tree") != cd["tree"] else ""))
    first_ever = not t_state(st, t, "server")
    old_env = env_keys(live / "secure" / ".env.example") | env_keys(live / ".env.example")
    bk, removed, done = None, [], []
    if changed or retire:
        bk, n, removed = backup(live, t["prefix"], KEEP_LIVE_BACKUPS)
        say(f"  {t['label']}: " + (f"backup {bk.name} ({n} entries)" if bk else "backup skipped: target was empty")
            + (f"; removed old: {', '.join(removed)}" if removed else ""))
        done = do_copy(t_base(stg, t), live, changed, src_h)
        for r in retire:  # safe: the backup above holds them
            (live / r).unlink()
    new_env = sorted((env_keys(live / "secure" / ".env.example") | env_keys(live / ".env.example")) - old_env)
    if not new_env and first_ever:  # first release to the server: list every setting name to check
        new_env = sorted(env_keys(live / "secure" / ".env.example") | env_keys(live / ".env.example"))
    rec = {"time": ts, "tree": cd["tree"], "files": src_h, "backup": str(bk) if bk else None,
           "retired": len(retire)}
    t_state_set(st, t, "co", rec)

    # the bundle holds what differs from what is confirmed on the server (everything, until a release is confirmed)
    on_server = t_state(st, t, "server").get("files", {})
    bundle_rels = [r for r in src_h if on_server.get(r) != src_h[r]]
    first = not on_server
    if not bundle_rels:
        return (f"CO done for the {t['label']}: {len(done)} files copied" + (f", {len(retire)} old files moved out" if retire else "")
                + f". The server already has this release (confirmed {t_state(st, t, 'server').get('time')}); no bundle needed.")
    name = f"{t['stem']}-{ts}"
    bundle = pipe / f"{name}.tar.gz"
    sums = "".join(f"{src_h[r]}  {r}\n" for r in bundle_rels)
    rebuild = any(r.endswith(("requirements.txt", "requirements.in", "package.json", "package-lock.json", "composer.json", "composer.lock")) or "Dockerfile" in r for r in bundle_rels)
    front = any(r.startswith(("frontend/", "static/", "public/", "assets/")) or r.endswith((".js", ".css", ".html")) for r in bundle_rels)
    srv = t["server"]
    folder = srv.get("app_dir", "<app folder on the server>")
    steps = [
        f"**Back up on the server** (in `{srv.get('root', '<compose folder>')}`): " + srv.get("backup", f"`tar -czf release-backups/{m['name']}-$(date +%Y%m%d_%H%M).tar.gz {folder}`"),
        f"**Upload one file**, `{bundle.name}`, to that folder, then unpack it: `tar -xzf {bundle.name}`",
        f"**Check the bundle** (changes nothing): `sh {name}/install.sh {folder}`. It checks every file's fingerprint and lists what will be added or replaced"
        + (", and the old files that are not part of this release (they will be moved out)." if t["retire"] else "."),
        f"**Install it:** `sh {name}/install.sh {folder} --apply`. It saves the files it replaces to `{name}-replaced.tar.gz` first, copies the {len(bundle_rels)} files, then checks them again."
        + (f" Old files that are not part of the release are saved to `{name}-retired.tar.gz`, then removed (kept: {', '.join(f'`{k}`' for k in t['keep'])})." if t["retire"] else ""),
    ]
    if new_env:
        steps.append("**Settings:** make sure the server's env file has these names (values per environment; never copy them from this PC): " + ", ".join(f"`{k}`" for k in new_env))
    steps += srv.get("extra_steps", [])
    steps.append("**Rebuild and restart:** " + (srv.get("rebuild", "`docker compose build --no-cache <service> && docker compose up -d <service>`") if rebuild
                                               else srv.get("restart", srv.get("rebuild", "`docker compose up -d --build <service>`"))))
    steps.append("**Check health:** " + srv.get("health", "the app's health address returns 200"))
    if front:
        steps.append("**See the changes:** open the site and press Ctrl+F5 once so the browser loads the new scripts and styles.")
    steps += srv.get("after", [])
    said = f"installed {m['name']}" + (f" {t['key']}" if t["key"] else "")
    steps.append(f"**Confirm the release:** `sh {name}/install.sh {folder} --verify` prints VERIFIED. Tell Claude \"{said}\" "
                 f"(it runs `release.py confirm {m['name']}" + (f" --target {t['key']}" if t["key"] else "") + "`), so the next bundle holds only what changes after this one.")
    ck_text = "\n".join([
        f"# {m['name']} ({t['label']}): server release checklist ({ts})", "",
        f"CO copied the staged app into `{live}` and built the release bundle. Nothing was sent to the server.", "",
        f"- **Bundle:** `{bundle}`",
        f"- Backup of the {t['label']} on this PC: `{bk}`" if bk else f"- Backup: not needed (the {t['label']} already matched staging)",
        *([f"- Old backups removed (max {KEEP_LIVE_BACKUPS}): {', '.join(removed)}"] if removed else []),
        *([f"- Not used by this copy, left out: {', '.join(f'`{d}`' for d in t['drop'])}"] if t["drop"] else []),
        f"- Git: {tag}", f"- Code fingerprint `{cd['tree']}` (CI and CD passed)",
        "- " + ("First release through the pipeline: the bundle holds every release file, because nothing is confirmed on the server yet." if first
                else f"Holds what changed since the release confirmed on the server on {t_state(st, t, 'server').get('time')}."), "",
        f"## Files in the bundle ({len(bundle_rels)})", "", "| File | Bytes |", "|---|---|",
        *[f"| `{r}` | {(t_base(stg, t) / r).stat().st_size:,} |" for r in bundle_rels], "",
        *([f"## Old files moved out of the copy on this PC ({len(retire)})", "",
           "They are in the backup above. On the server, install.sh finds the old files there itself (it may find more or fewer).", "",
           *[f"- `{r}`" for r in retire], ""] if retire else []),
        *([f"Only on live, left alone: {', '.join(pl['orphans'])}", ""] if pl["orphans"] else []),
        "Never upload `.env` or compose files from this PC; the server keeps its own.", "",
        "## Steps on the server", "", *[f"{i}. {s}" for i, s in enumerate(steps, 1)], "",
        *([f"Full guide: `{m['guide']}`", ""] if m.get("guide") else []),
        "## Rollback", "", f"Quick: `tar -xzf {name}-replaced.tar.gz -C {folder}` puts the replaced files back (files that were new stay; they are listed by the check step)"
        + (f", and `tar -xzf {name}-retired.tar.gz -C {folder}` puts the old files back" if t["retire"] else "") + ". Then restart.",
        "", "Full: " + srv.get("rollback", "restore the server backup from step 1 and rebuild."), ""])
    extra = {"ALLFILES": "".join(r + "\n" for r in src_h), "KEEP": keep_regex(t["keep"])} if t["retire"] else {}
    make_bundle(bundle, name, t_base(stg, t), bundle_rels, sums, ck_text, extra)
    ck = pipe / (f"co-{ts}-checklist.md" if t["key"] is None else f"co-{ts}-{t['key']}-checklist.md")
    ck.write_text(ck_text, encoding="utf-8")
    rec.update(checklist=str(ck), bundle=str(bundle), bundle_files=bundle_rels)
    return (f"CO done for the {t['label']}: {len(done)} files copied" + (f", {len(retire)} old files moved into the backup" if retire else "")
            + f", all checked. {tag}.\n  Bundle ({len(bundle_rels)} files{', first release: all release files' if first else ''}): {bundle}\n  Server checklist: {ck}")


INSTALL_SH = r"""#!/bin/sh
# Install this release into the app folder on the server. Run it from the folder the bundle was unpacked in.
#   sh __NAME__/install.sh <app-folder>            check only: verifies the bundle and lists what would change
#   sh __NAME__/install.sh <app-folder> --apply    saves the files it replaces, copies the release in, checks it
#   sh __NAME__/install.sh <app-folder> --verify   confirms the app folder matches this release
# It never touches .env, compose files, the database or containers.
# Bundles with ALLFILES and KEEP also move out old files that are not part of the release (archived first):
# every file in the app folder that is not listed in ALLFILES and not matched by a KEEP rule.
set -eu
HERE=$(cd "$(dirname "$0")" && pwd)
APP=${1:?usage: sh install.sh <app-folder> [--apply|--verify]}
MODE=${2:-check}
[ -d "$APP" ] || { echo "app folder not found: $APP"; exit 1; }
APP=$(cd "$APP" && pwd)
echo "== bundle check"
(cd "$HERE/files" && sha256sum -c --quiet "$HERE/SHA256SUMS") || { echo "BUNDLE DAMAGED: do not install; upload it again"; exit 1; }
echo "bundle OK: $(wc -l < "$HERE/SHA256SUMS") files, fingerprints match"
if [ "$MODE" = "--verify" ]; then
  if (cd "$APP" && sha256sum -c --quiet "$HERE/SHA256SUMS"); then echo "VERIFIED: $APP matches __NAME__"; exit 0; fi
  echo "NOT VERIFIED: the files listed above differ from the release"; exit 1
fi
NEW=0; REP=0; SAME=0; : > "$HERE/.replace"
while IFS= read -r line; do
  sum=${line%% *}; rel=${line#*  }
  if [ ! -f "$APP/$rel" ]; then echo "  add      $rel"; NEW=$((NEW+1))
  elif [ "$(sha256sum "$APP/$rel" | cut -d' ' -f1)" != "$sum" ]; then echo "  replace  $rel"; REP=$((REP+1)); echo "$rel" >> "$HERE/.replace"
  else SAME=$((SAME+1)); fi
done < "$HERE/SHA256SUMS"
echo "== $NEW to add, $REP to replace, $SAME already the same"
: > "$HERE/.retire"
if [ -f "$HERE/ALLFILES" ] && [ -f "$HERE/KEEP" ]; then
  (cd "$APP" && find . -type f | sed 's#^\./##' | LC_ALL=C sort) > "$HERE/.present"
  LC_ALL=C sort "$HERE/ALLFILES" > "$HERE/.all"
  LC_ALL=C comm -23 "$HERE/.present" "$HERE/.all" | grep -v -E -f "$HERE/KEEP" > "$HERE/.retire" || true
  RET=$(wc -l < "$HERE/.retire" | tr -d ' ')
  if [ "$RET" -gt 0 ]; then
    echo "== $RET old files are not part of this release and will be moved out (archived first):"
    head -n 40 "$HERE/.retire" | sed 's/^/  retire   /'
    [ "$RET" -gt 40 ] && echo "  ... full list: $HERE/.retire"
  else echo "== no old files to move out"; fi
fi
if [ "$MODE" != "--apply" ]; then echo "check only: nothing changed. Run again with --apply to install."; exit 0; fi
OUT="$(dirname "$HERE")/__NAME__-replaced.tar.gz"
if [ -s "$HERE/.replace" ]; then
  (cd "$APP" && tar -czf "$OUT" -T "$HERE/.replace") && echo "saved the $REP files being replaced to $OUT"
fi
(cd "$HERE/files" && tar -cf - .) | (cd "$APP" && tar -xf - --no-same-owner)
if (cd "$APP" && sha256sum -c --quiet "$HERE/SHA256SUMS"); then
  echo "INSTALLED and checked: __NAME__."
else
  echo "INSTALL CHECK FAILED: restore with: tar -xzf $OUT -C $APP"; exit 1
fi
if [ -s "$HERE/.retire" ]; then
  RETOUT="$(dirname "$HERE")/__NAME__-retired.tar.gz"
  (cd "$APP" && tar -czf "$RETOUT" -T "$HERE/.retire") && tar -tzf "$RETOUT" > /dev/null || { echo "could not archive the old files; nothing removed"; exit 1; }
  while IFS= read -r f; do rm -f "$APP/$f"; done < "$HERE/.retire"
  echo "moved $(wc -l < "$HERE/.retire" | tr -d ' ') old files out; they are in $RETOUT (put back with: tar -xzf $RETOUT -C $APP)"
fi
echo "Now restart the app (see CHECKLIST.md)."
"""


def make_bundle(bundle: Path, name: str, stg: Path, rels, sums: str, checklist: str, extra: dict = None):
    import io

    def add_bytes(tf, arc, data: bytes, mode=0o644):
        ti = tarfile.TarInfo(arc)
        ti.size, ti.mode, ti.mtime = len(data), mode, int(time.time())
        tf.addfile(ti, io.BytesIO(data))

    with tarfile.open(bundle, "w:gz") as tf:
        for r in rels:
            tf.add(stg / r, arcname=f"{name}/files/{r}", recursive=False)
        add_bytes(tf, f"{name}/SHA256SUMS", sums.encode())
        add_bytes(tf, f"{name}/CHECKLIST.md", checklist.encode("utf-8"))
        add_bytes(tf, f"{name}/install.sh", INSTALL_SH.replace("__NAME__", name).encode(), 0o755)
        for fname, text in (extra or {}).items():
            add_bytes(tf, f"{name}/{fname}", text.encode("utf-8"))
    with tarfile.open(bundle, "r:gz") as tf:  # check it opens and holds every file
        got = {n.name for n in tf.getmembers()}
    missing = [r for r in rels if f"{name}/files/{r}" not in got]
    if missing:
        sys.exit("Bundle check failed, missing: " + ", ".join(missing))


def cmd_confirm(a):
    """Record that the last CO bundle is installed on the server (after install.sh --verify printed VERIFIED)."""
    m, src, pipe = load(a.app)
    st = state_load(pipe)
    targets = co_targets(m)
    t = next((x for x in targets if x["key"] == (a.target or None)), None)
    if t is None:
        sys.exit(f"Unknown target '{a.target}'. This app has: " + ", ".join(x["key"] or "(main, no --target)" for x in targets))
    co = t_state(st, t, "co")
    if not co:
        sys.exit(f"Nothing to confirm: no CO has run for the {t['label']}.")
    if a.server_sums:  # optional extra proof: fingerprints taken on the server
        live_prefixes = m.get("server_path_prefixes", [])
        got = {}
        for line in Path(a.server_sums).read_text(encoding="utf-8", errors="replace").splitlines():
            mt = re.match(r"^([0-9a-f]{64})\s+\*?(.+)$", line.strip())
            if mt:
                rel = mt.group(2).strip().lstrip("./")
                for pre in live_prefixes:
                    if rel.startswith(pre):
                        rel = rel[len(pre):].lstrip("/")
                got[rel] = mt.group(1)
        bad = [r for r, h in co["files"].items() if got.get(r) != h]
        if bad:
            sys.exit("Not confirmed: the server differs from the release in: " + ", ".join(bad))
    when = now()
    t_state_set(st, t, "server", {"time": when, "files": co["files"], "tree": co["tree"], "bundle": co.get("bundle")})
    state_save(pipe, st)
    tag = git_tag(src, list(co["files"]), f"live-{m['name']}" + (f"-{t['key']}" if t["key"] else "") + f"-{when}")
    say(f"Confirmed: release {co['tree']} is on the server for {m['name']} ({t['label']}). {tag}. The next CO bundle for it holds only later changes.")
    return 0


# ---------------------------------------------------------------- misc
def cmd_list(_a):
    reg = json.loads(REGISTRY.read_text(encoding="utf-8")) if REGISTRY.exists() else {}
    for name, folder in reg.items():
        st = state_load(PIPE_ROOT / name) if (PIPE_ROOT / name).exists() else {}
        last = lambda k: (st.get(k, {}).get("time", "-") + (" PASS" if k == "ci" and st.get("ci", {}).get("passed") else (" FAIL" if k == "ci" and "ci" in st else "")))
        say(f"{name:12} {folder}\n             CI {last('ci')} | CD {last('cd')} | CO {last('co')}")
    return 0


def cmd_init(a):
    src = Path(a.folder).resolve()
    f = src / "release.json"
    if f.exists():
        sys.exit(f"{f} already exists")
    f.write_text(json.dumps({
        "name": a.name, "staging": str(STAGING_ROOT / a.name), "live": "<path to the live copy>",
        "ship": ["<glob of files that go to the server, e.g. backend/*.py>"], "never": ["Dockerfile.dev"],
        "backup_prefix": {"staging": f"{a.name}_staging", "live": f"{a.name}_live"},
        "ci": {"health": "<http://localhost:PORT/health or remove>", "tests": {"commands": ["<test command>"]}},
        "server": {"root": "<folder with the compose file>", "app_dir": "<app folder on the server>"}}, indent=2), encoding="utf-8")
    say(f"wrote {f}; fill it in and add \"{a.name}\": \"{src.as_posix()}\" to {REGISTRY}")
    return 0


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    sp = ap.add_subparsers(dest="cmd", required=True)
    sp.add_parser("list")
    p = sp.add_parser("ci"); p.add_argument("app"); p.add_argument("--quick", action="store_true")
    p.add_argument("--force", action="store_true", help="run even if this code already passed, or restart a run on the same code")
    p = sp.add_parser("standard"); p.add_argument("app"); p.add_argument("--url")
    p = sp.add_parser("stop"); p.add_argument("app")
    p = sp.add_parser("cd"); p.add_argument("app"); p.add_argument("--dry-run", action="store_true")
    p.add_argument("--seed-from"); p.add_argument("--force", action="store_true")
    p.add_argument("--restart", action="store_true", help="rebuild and restart staging even if no file changed")
    p.add_argument("--allow-dirty", action="store_true", help="stage shipped files that are not committed (no tag)")
    p = sp.add_parser("co"); p.add_argument("app"); p.add_argument("--yes", action="store_true")
    p.add_argument("--server-sums"); p.add_argument("--force", action="store_true")
    p = sp.add_parser("confirm"); p.add_argument("app"); p.add_argument("--server-sums")
    p.add_argument("--target", help="an extra live copy from release.json live_extra (e.g. public_html); default: the main one")
    p = sp.add_parser("init"); p.add_argument("folder"); p.add_argument("--name", required=True)
    a = ap.parse_args()
    sys.exit({"list": cmd_list, "ci": cmd_ci, "standard": cmd_standard, "stop": cmd_stop, "cd": cmd_cd, "co": cmd_co, "confirm": cmd_confirm, "init": cmd_init}[a.cmd](a))


if __name__ == "__main__":
    main()

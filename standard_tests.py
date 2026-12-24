r"""Standard tests that CI runs on every app, with or without tests of its own (17 Dec 2026).

Three groups:
  source  the shipped files (always)
  live    the running dev copy, at the address of ci.health (read-only: GET requests, never signed in)
  image   the production image CI just built (full CI only; started without network, env or volumes)

Each test returns PASS, FAIL (blocks CI), WARN (reported, does not block) or SKIP (does not apply to this app).
The app's own tests run first. A standard test that one of them already does is skipped, see covered().
An app can accept a known FAIL in release.json, with the reason: "ci": {"standard_accepted": {"<test id>": "<why>"}}.
Nothing found in a response is ever printed: only addresses, status codes and names.
"""
import json, re, ssl, time, urllib.error, urllib.parse, urllib.request
from html.parser import HTMLParser

PASS, FAIL, WARN, SKIP = "PASS", "FAIL", "WARN", "SKIP"
MAX_ASSETS = 60
MAX_API = 200
TEXT = (".py", ".php", ".js", ".ts", ".css", ".html", ".json", ".yml", ".yaml", ".sh", ".sql", ".md", ".conf", ".txt")
# Text that only appears when an app shows its inner errors to visitors
TRACES = re.compile(r"Traceback \(most recent call last\)|<b>(?:Fatal error|Parse error|Warning|Notice)</b>:|PHP Fatal error|"
                    r"Stack trace:|SQLSTATE\[|psycopg\d?\.errors|sqlalchemy\.exc\.|Whoops, looks like something went wrong|at Object\.<anonymous> \(")
# address -> what the real file looks like, so a single-page app that answers 200 for everything is not a false alarm
PRIVATE = {
    "/.env": r"(?m)^[A-Z][A-Z0-9_]{2,}\s*=", "/backend/.env": r"(?m)^[A-Z][A-Z0-9_]{2,}\s*=",
    "/.git/HEAD": r"^ref: ", "/.git/config": r"(?m)^\[core\]",
    "/docker-compose.yml": r"(?m)^services:", "/release.json": r'"ship"', "/Dockerfile": r"(?m)^FROM ",
    "/backup.sql": r"(?i)create table|insert into", "/composer.lock": r'"packages"', "/phpinfo.php": r"PHP Version",
}
SKIP_API = re.compile(r"logout|signout|sign-out|microsoft|oauth|callback|export|download|backup|report", re.I)


class Reply:
    def __init__(self, status, headers, body, url):
        self.status, self.headers, self.body, self.url = status, headers, body, url

    @property
    def text(self):
        return self.body.decode("utf-8", "replace")

    @property
    def kind(self):
        return (self.headers.get("Content-Type") or "").split(";")[0].strip().lower()


class SameHost(urllib.request.HTTPRedirectHandler):
    """Follow redirects inside the app only, never to a sign-in provider or another site."""

    def redirect_request(self, req, fp, code, msg, headers, newurl):
        if urllib.parse.urlsplit(newurl).netloc != urllib.parse.urlsplit(req.full_url).netloc:
            return None
        return super().redirect_request(req, fp, code, msg, headers, newurl)


def get(url, headers=None, timeout=15):
    opener = urllib.request.build_opener(SameHost(), urllib.request.HTTPSHandler(context=ssl.create_default_context()))
    request = urllib.request.Request(url, headers={"User-Agent": "release-ci", **(headers or {})})
    try:
        with opener.open(request, timeout=timeout) as r:
            return Reply(r.status, r.headers, r.read(5_000_000), r.url)
    except urllib.error.HTTPError as e:
        return Reply(e.code, e.headers, e.read(1_000_000), url)


class Assets(HTMLParser):
    def __init__(self):
        super().__init__()
        self.found = []

    def handle_starttag(self, tag, attrs):
        a = dict(attrs)
        if tag == "script" and a.get("src"):
            self.found.append((a["src"], "script"))
        elif tag == "img" and a.get("src"):
            self.found.append((a["src"], "image"))
        elif tag == "link" and a.get("href") and "stylesheet" in (a.get("rel") or "").lower():
            self.found.append((a["href"], "style"))


# Commands in ci.tests.commands that are known to do the same work as a standard test: noticed without any setup
SAME_COMMAND = {"image-packages": re.compile(r"\bphp -l\b|\bpip check\b")}


def covered(m, src, own_results):
    """({standard test id: the app's own test that already did it}, [problems]).

    release.json: "ci": {"tests": {"covers": {"image-user": "backend/tests/test_x.py::test_not_root"}}}
    Only counts when all the app's own tests passed in this run and the named test is still in that file; otherwise the
    standard test simply runs, so a deleted or renamed test can never leave a gap."""
    cfg = m.get("ci", {}).get("tests") or {}
    if not own_results or not all(ok for _, ok, *_ in own_results):
        return {}, []
    known, skip, problems = {test_id(fn) for fn in SOURCE + LIVE + IMAGE}, {}, []
    for name, pattern in SAME_COMMAND.items():
        for command in cfg.get("commands", []):
            found = pattern.search(command)
            if found:
                skip[name] = f"the app's own `{found[0]}` command"
    for name, where in (cfg.get("covers") or {}).items():
        file, _, test = where.partition("::")
        p = src / file
        if name not in known:
            problems.append(f"release.json ci.tests.covers names an unknown standard test: {name}")
        elif not test or not p.is_file() or not re.search(rf"\b{re.escape(test)}\b", p.read_text(encoding="utf-8", errors="replace")):
            problems.append(f"{where} no longer exists, so the standard test {name} ran instead")
        else:
            skip[name] = where
    return skip, problems


def few(items, n=6):
    items = list(items)
    return ", ".join(items[:n]) + (f" and {len(items) - n} more" if len(items) > n else "")


# ---------------------------------------------------------------- source
def source_conflicts(ctx):
    """No unfinished merge is left in a shipped file."""
    bad = []
    for rel, p in ctx["files"].items():
        if rel.lower().endswith(TEXT):
            text = p.read_text(encoding="utf-8", errors="replace")
            if re.search(r"(?m)^<{7} ", text) and re.search(r"(?m)^>{7} ", text):
                bad.append(rel)
    return (FAIL, "merge markers in " + few(bad)) if bad else (PASS, "")


def source_empty(ctx):
    """No shipped code file is empty by accident (a failed save or copy)."""
    bad = [rel for rel, p in ctx["files"].items()
           if rel.lower().endswith((".js", ".css", ".html", ".php")) and not {"vendor", "node_modules"} & set(rel.split("/"))
           and p.stat().st_size == 0]
    return (WARN, "empty: " + few(bad)) if bad else (PASS, "")


def source_own_tests(ctx):
    """Tests the app has are connected to CI."""
    if ctx["m"].get("ci", {}).get("tests"):
        return PASS, "the app's own tests are connected"
    skip = {"node_modules", "vendor", ".venv", "venv", ".git", "__pycache__", "scratch", "uploads"}
    found = []
    for pattern in ("test_*.py", "*_test.py", "phpunit.xml*", "*Test.php", "*.test.js", "*.spec.js", "*.spec.ts"):
        found += [p.relative_to(ctx["src"]).as_posix() for p in ctx["src"].rglob(pattern) if not skip & set(p.relative_to(ctx["src"]).parts)]
    if found:
        return WARN, "the app has tests that CI does not run; add them to release.json ci.tests: " + few(sorted(set(found)), 4)
    return WARN, "the app has no tests of its own, so its workflows and permissions are not tested; only these standard tests ran"


# ---------------------------------------------------------------- live
def live_home(ctx):
    """The first page opens and has content."""
    r = ctx["home"]
    if r.status >= 400:
        return FAIL, f"the first page returned {r.status}"
    return (PASS, "") if len(r.body) > 50 else (FAIL, "the first page is empty")


def live_assets(ctx):
    """Every script, style and image on the first page loads, with the right type."""
    page = ctx["home"]
    if page.kind != "text/html":
        return SKIP, "the first page is not HTML"
    parser = Assets()
    parser.feed(page.text)
    host, bad, checked = urllib.parse.urlsplit(page.url).netloc, [], 0
    for ref, what in list(dict.fromkeys(parser.found))[:MAX_ASSETS]:
        url = urllib.parse.urljoin(page.url, ref)
        parts = urllib.parse.urlsplit(url)
        if parts.scheme not in ("http", "https") or parts.netloc != host:
            continue
        r = get(url)
        checked += 1
        if r.status != 200:
            bad.append(f"{parts.path} ({r.status})")
        elif r.kind == "text/html" and what != "image":
            bad.append(f"{parts.path} (a web page instead of a {what})")
        elif not r.body:
            bad.append(f"{parts.path} (empty)")
    return (FAIL, "does not load: " + few(bad)) if bad else (PASS, f"{checked} files")


def live_errors(ctx):
    """Unknown and odd addresses get a clean answer: no crash and no inner error text."""
    bad = []
    for path in ("/release-ci-no-such-page", "/api/release-ci-no-such-page", "/%00", "/release-ci?id=%27%22%3E", "/../../etc/passwd"):
        r = get(ctx["base"] + path)
        if r.status >= 500:
            bad.append(f"{path} returned {r.status}")
        elif TRACES.search(r.text):
            bad.append(f"{path} shows inner error text")
    if TRACES.search(ctx["home"].text):
        bad.append("the first page shows inner error text")
    return (FAIL, few(bad)) if bad else (PASS, "")


def live_private(ctx):
    """Private files cannot be downloaded."""
    bad = []
    for path, looks_like in PRIVATE.items():
        r = get(ctx["base"] + path)
        if r.status == 200 and re.search(looks_like, r.text):
            bad.append(path)
    return (FAIL, "anyone can download " + few(bad)) if bad else (PASS, f"{len(PRIVATE)} addresses")


def live_reflection(ctx):
    """Text from the address bar is never put on the page as code."""
    probe = "<ci-probe x=1>"
    quoted = urllib.parse.quote(probe)
    for path in (f"/?q={quoted}", f"/release-ci-{quoted}", f"/login/?next={quoted}"):
        r = get(ctx["base"] + path)
        if r.kind == "text/html" and probe in r.text:
            return FAIL, f"{path.split('?')[0].split('-ci-')[0]} repeats the address unescaped (cross-site scripting)"
    return PASS, ""


def live_cors(ctx):
    """Other websites are not trusted with a signed-in visitor's data."""
    bad = []
    for path in dict.fromkeys(("/", ctx["health_path"])):
        h = get(ctx["base"] + path, {"Origin": "https://release-ci.example"}).headers
        origin, creds = h.get("Access-Control-Allow-Origin"), (h.get("Access-Control-Allow-Credentials") or "").lower()
        if origin == "https://release-ci.example" and creds == "true":
            bad.append(path)
    return (FAIL, "any website is allowed, with sign-in details, on " + few(bad)) if bad else (PASS, "")


def live_headers(ctx):
    """The browser protection headers are set."""
    h = ctx["home"].headers
    csp = h.get("Content-Security-Policy") or ""
    missing = [] if (h.get("X-Content-Type-Options") or "").lower() == "nosniff" else ["X-Content-Type-Options"]
    if not h.get("X-Frame-Options") and "frame-ancestors" not in csp:
        missing.append("X-Frame-Options")
    if not csp:
        missing.append("Content-Security-Policy")
    if not h.get("Referrer-Policy"):
        missing.append("Referrer-Policy")
    return (WARN, "not set on the dev copy (the live web server may add them): " + ", ".join(missing)) if missing else (PASS, "")


def live_cookies(ctx):
    """Cookies set before sign-in are protected."""
    bad = []
    for raw in ctx["home"].headers.get_all("Set-Cookie") or []:
        name, low = raw.split("=", 1)[0].strip(), raw.lower()
        lacks = [flag for flag in ("httponly", "samesite") if flag not in low]
        if lacks and not re.search(r"csrf|xsrf|theme|lang", name, re.I):  # these are read by the page on purpose
            bad.append(f"{name} (no {' or '.join(lacks)})")
    return (WARN, few(bad)) if bad else (PASS, "")


def api_paths(ctx):
    if "api" not in ctx:
        ctx["api"] = None
        r = get(ctx["base"] + "/openapi.json")
        if r.status == 200 and r.kind == "application/json":
            try:
                paths = json.loads(r.text).get("paths", {})
                ctx["api"] = [p for p, methods in paths.items() if "get" in methods and "{" not in p and not SKIP_API.search(p)][:MAX_API]
            except (ValueError, AttributeError):
                pass
    return ctx["api"]


def api_replies(ctx):
    if "replies" not in ctx:
        ctx["replies"] = {p: get(ctx["base"] + p) for p in api_paths(ctx)}
    return ctx["replies"]


def live_api(ctx):
    """No API address crashes when a visitor who is not signed in opens it."""
    paths = api_paths(ctx)
    if paths is None:
        return SKIP, "no /openapi.json"
    replies = api_replies(ctx)
    bad = [f"{p} ({r.status})" for p, r in replies.items() if r.status >= 500 or TRACES.search(r.text)]
    return (FAIL, "crashes: " + few(bad)) if bad else (PASS, f"{len(paths)} addresses")


def live_api_open(ctx):
    """Lists what answers without a sign-in, so a forgotten check is noticed."""
    if api_paths(ctx) is None:
        return SKIP, "no /openapi.json"
    expected = re.compile(r"health|ready|live|ping|version|auth/|login|session|config|csrf|branding|public", re.I)
    odd = [p for p, r in api_replies(ctx).items() if r.status == 200 and r.kind == "application/json" and not expected.search(p)]
    return (WARN, "answer without a sign-in, check that this is meant: " + few(odd)) if odd else (PASS, "")


def live_api_list(ctx):
    """The list of all API addresses is not open to everyone."""
    return (SKIP, "no /openapi.json") if api_paths(ctx) is None else (WARN, "/openapi.json is open to everyone")


# ---------------------------------------------------------------- image
def in_image(ctx, script, timeout=300):
    return ctx["run"](["docker", "run", "--rm", "--label", f"release-ci.app={ctx['m']['name']}", "--network", "none",
                       "--entrypoint", "sh", ctx["image"], "-c", script], timeout=timeout)


def image_private(ctx):
    """No .env, git history or private key is baked into the production image."""
    r = in_image(ctx, "echo started; find / -xdev \\( -path /proc -o -path /sys -o -path /usr -o -path /etc -o -path /lib \\) -prune -o "
                      "\\( -name .env -o -name .git -o -name id_rsa -o -name '*.key' \\) -print 2>/dev/null | head -20")
    lines = (r.stdout or "").split()
    if "started" not in lines:
        return SKIP, "the image has no shell to look inside"
    found = [line for line in lines if line.startswith("/")]
    return (FAIL, "in the image: " + few(found)) if found else (PASS, "")


def image_packages(ctx):
    """The installed packages fit together, and PHP files load in the image's PHP version."""
    r = in_image(ctx, "if command -v python >/dev/null 2>&1 && python -m pip --version >/dev/null 2>&1; then echo KIND python; python -m pip check; "
                      "elif command -v php >/dev/null 2>&1; then echo KIND php; "
                      "find \"$(pwd)\" -name '*.php' -not -path '*/vendor/*' -print0 | xargs -0 -r -n1 sh -c 'php -l \"$1\" 2>&1 || true' _ | grep -v '^No syntax errors' | grep -v '^$' | head -10; "
                      "fi", timeout=900)
    out = (r.stdout or "").strip().splitlines()
    if not out or not out[0].startswith("KIND"):
        return SKIP, "no Python or PHP in the image"
    if out[0] == "KIND python":
        return (PASS, "Python packages") if r.returncode == 0 else (FAIL, few(out[1:], 3))
    return (FAIL, few(out[1:], 3)) if out[1:] else (PASS, "PHP files")


def image_user(ctx):
    """The app does not run as root."""
    r = ctx["run"](["docker", "image", "inspect", "-f", "{{.Config.User}}", ctx["image"]], timeout=60)
    user = (r.stdout or "").strip().split(":")[0]
    return (WARN, "the image runs as root") if user in ("", "0", "root") else (PASS, f"user {user}")


SOURCE = [source_conflicts, source_empty, source_own_tests]
LIVE = [live_home, live_assets, live_errors, live_private, live_reflection, live_cors, live_headers, live_cookies, live_api, live_api_open, live_api_list]
IMAGE = [image_private, image_packages, image_user]


def test_id(fn):
    return fn.__name__.replace("_", "-")


def run_group(tests, ctx, say=print, skip=None):
    """[(id, status, detail, what it checks)]. A test that breaks is a FAIL, never silently dropped."""
    accepted = ctx["m"].get("ci", {}).get("standard_accepted", {}) or {}
    results = []
    for fn in tests:
        name = test_id(fn)
        if name in (skip or {}):
            results.append((name, SKIP, f"already done by {skip[name]}", (fn.__doc__ or "").strip()))
            say(f"    SKIP  {name}  already done by {skip[name]}")
            continue
        try:
            status, detail = fn(ctx)
        except Exception as e:  # noqa: BLE001
            if type(e).__name__ == "Cancelled":
                raise
            status, detail = FAIL, f"the test could not finish: {type(e).__name__}"
        if status == FAIL and name in accepted:
            status, detail = WARN, f"accepted ({accepted[name]}): {detail}"
        results.append((name, status, detail, (fn.__doc__ or "").strip()))
        say(f"    {status}  {name}{'  ' + detail if detail else ''}")
    return results


def source_tests(m, src, files, say=print, skip=None):
    return run_group(SOURCE, {"m": m, "src": src, "files": files}, say, skip)


def live_tests(m, url, say=print, skip=None):
    if not url:
        say("    SKIP  live tests: no ci.health address in release.json")
        return [("live", WARN, "not run: release.json has no ci.health address", "The running app")]
    parts = urllib.parse.urlsplit(url)
    ctx = {"m": m, "base": f"{parts.scheme}://{parts.netloc}", "health_path": parts.path or "/"}
    try:
        start = time.time()
        ctx["home"] = get(ctx["base"] + "/")
        ctx["seconds"] = time.time() - start
    except Exception as e:  # noqa: BLE001
        say(f"    FAIL  live tests: the app does not answer ({type(e).__name__})")
        return [("live", FAIL, f"the app does not answer at {ctx['base']} ({type(e).__name__})", "The running app")]
    return run_group(LIVE, ctx, say, skip)


def image_tests(m, image, run, say=print, skip=None):
    return run_group(IMAGE, {"m": m, "image": image, "run": run}, say, skip)

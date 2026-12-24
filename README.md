# Local release pipeline: CI, CD and CO

A small release pipeline for web apps that you run on your own computer. One Python file (`release.py`), one manifest per app (`release.json`), no build server and no account anywhere. It never contacts your server: the last step, installing on the server, stays in your hands, guided by a checklist and a self-checking bundle.

```
app folder ──CI──► checked ──CD──► staging copy ──CO──► live copy + release bundle ──(you, by hand)──► server
```

| Step | What it does | Command |
|---|---|---|
| CI | Checks the code. Copies nothing. | `python release.py ci <app>` (`--quick` skips scanners and the production build) |
| CD | Copies what changed to the staging copy | `python release.py cd <app>` (`--dry-run` shows the plan) |
| CO | Copies the staged app to the live copy and writes the server checklist and bundle | `python release.py co <app> --yes` (without `--yes` it only shows the plan) |
| confirm | After installing on the server, records that release as live | `python release.py confirm <app>` |

`python release.py list` shows every registered app with its last CI, CD and CO.

## Requirements

- Python 3.10 or newer. No packages are needed for the pipeline itself.
- Git (for release tags), Docker (for production image builds and the scanners) and Node.js (for `node --check` on JavaScript), each only if your apps use them.
- Optional scanners: a `sc_scan.sh` script that runs Trivy, gitleaks and Semgrep. Point `RELEASE_SCANNER` at it. Without one, CI warns and carries on.

## Setup

1. Choose where staging copies, pipeline state and backups live: set `RELEASE_HOME` (default `~/release-pipeline-work`).
2. Write a starter manifest in your app folder: `python release.py init <app-folder> --name <app>`.
3. Fill it in (see `examples/release.example.json`): `ship` (files that go to the server), `never` (local-only files), `live`, `ci.tests`, `ci.health`, `ci.build` and `server`.
4. Copy `apps.example.json` to `apps.json` and add `"<app>": "<app-folder>"`. You can also pass the app folder instead of a name.
5. Run `python release.py ci <app>`.

You can do these steps yourself, or [let your AI coding agent do them](#let-your-ai-coding-agent-set-it-up).

## Let your AI coding agent set it up

This works with an agent that can read files and run commands on your computer, such as Claude Code, Codex, Gemini CLI or Cursor. Download and unzip this repository, start a chat in the unzipped folder, change the two folders in the first lines, and paste this:

```
Set up this release pipeline for one of my apps.
Pipeline work folder (RELEASE_HOME): C:/release-work
My app's folder: C:/work/my-app

1. Read README.md, the top of release.py and examples/release.example.json. Tell me in three sentences what CI, CD and CO will do.
2. Check which of these are installed: Python 3.10 or newer, Git, Docker, Node.js. Tell me what is missing and what that means (for example, no Docker means no production image build). Stop if Python is missing.
3. Look at my app folder: its language, how it is started, its tests, its Dockerfile and its health address. Do not open .env or any file that holds passwords or keys; read .env.example for setting names only.
4. Run: python release.py init <my app folder> --name <short app name>
5. Fill in release.json from what you found: "ship" (only files the server needs), "never" (local-only files), "ci.tests", "ci.health", "ci.build", "live" and "server". Put [CHECK] where you are not sure. Show me the whole file and wait for my OK.
6. Copy apps.example.json to apps.json and add my app.
7. Set RELEASE_HOME to my pipeline work folder for this chat, then run: python release.py ci <app> --quick
8. Show me what passed, failed or warned, and what each failure means. Suggest fixes, but do not change my app's code without my OK.
9. Tell me the commands for the full CI, CD and CO, and remind me that CO only shows a plan until I add --yes myself.

Do not run cd or co unless I ask. Never run co with --yes. Never copy, print or change .env files, passwords or keys. Never connect to my server.
```

**Day to day,** in a chat in this folder (with `RELEASE_HOME` set):

```
Run CI for my-app. If it passes, show me the CD plan with --dry-run and wait for my OK.
After CD, give me the staging address to test. I will tell you when to run CO.
```

Read what your agent wants to run before you approve it, and read every `co-<time>-checklist.md` yourself before installing anything on a server.

## What each step does

**CI**
1. Works out the shipped files from the manifest and their fingerprint (a hash of every shipped file).
2. Refuses if a never-ship file (`.env`, keys, compose files) is in the ship set.
3. Syntax: Python compiles, JSON parses, JavaScript passes `node --check`.
4. Runs the app's own tests from the manifest, then the standard tests (below). The scanners and the production build run at the same time.
5. Checks that the running dev copy's health address returns 200.
6. **Blocks** on failed tests, syntax errors, a health failure, a failed build, a critical or high package CVE that has a fix, a high misconfiguration, or a possible secret in a shipped file. **Warns** on unreviewed Semgrep hits, secrets in files that don't ship, and secrets in git history.
7. Records the pass or fail against the fingerprint in `<RELEASE_HOME>/_staging/_pipeline/<app>/state.json`, with a report `ci-<time>.md`.

CI skips code that already passed: same fingerprint, same manifest, same tests. It runs again when the last run failed, when the pass is 30 days old (so scanners see newly published CVEs), when tests or the manifest change, or with `--force`. Only one CI per app runs at a time. A new one stops the old run, which is recorded as cancelled, never as a pass. A run also stops by itself if the shipped files change under it. `python release.py stop <app>` stops a running CI.

**Standard tests** (`standard_tests.py`) run on every app, whether or not it has tests of its own:
- **Shipped files:** no merge markers, no empty code files, and a warning when the app has no tests or has tests CI doesn't run.
- **Running dev copy** (GET requests only, never signed in): the first page and its scripts, styles and images load; unknown addresses answer cleanly; `.env` and `.git` can't be downloaded; address text isn't echoed as code; other websites aren't trusted with a signed-in visitor's data; security headers and cookie flags are set; with `/openapi.json`, no API address crashes for a visitor who isn't signed in.
- **Production image:** no `.env`, git history or key inside; packages fit together or PHP files parse; it doesn't run as root.
- To accept a known FAIL, give a reason: `"ci": {"standard_accepted": {"live-cors": "why"}}`.
- `python release.py standard <app> [--url <address>]` runs only these tests, for example against staging. It records nothing.
- After changing `standard_tests.py`, run `python test_standard_tests.py`: a deliberately bad app must fail the tests.

**CD**
1. Stops unless the last CI passed on exactly the current code.
2. Stops while shipped files are uncommitted (`--allow-dirty` overrides, with no tag), and if someone edited the staging copy directly (`--force` overwrites).
3. Backs up staging (newest 3 kept), copies only changed files and checks each copy by hash.
4. With `staging_up` in the manifest (for example `docker compose up -d --build`), it restarts staging and waits for `staging_health`.
5. Tags the commit `staged-<app>-<time>` and writes `cd-<time>.md`.

**CO**
1. Stops unless a CD exists, it came from a full CI, and staging is unchanged since.
2. Stops if the live copy changed since the last CO, or (with `--server-sums <file>`) differs from the real server. Make that file on the server with `find <app-folder> -type f -not -path '*/.git/*' -exec sha256sum {} +`.
3. Backs up the live copy (newest 2 kept), copies only changed files, checks them and tags `released-<app>-<time>`.
4. Writes `co-<time>-checklist.md` (files to upload, new settings by name only, rebuild advice, health check, rollback) and a bundle `<app>-release-<time>.tar.gz` holding `files/`, `SHA256SUMS`, `CHECKLIST.md` and `install.sh`.

**On the server:** unpack the bundle, then run `sh <bundle>/install.sh <app-folder>` (check only). Then `--apply` (saves the files it replaces, copies and re-checks), rebuild, and `--verify`. A damaged or altered bundle is refused. When `--verify` prints VERIFIED, run `confirm` on your computer. After the first confirm, bundles hold only what changed.

An app can have more than one live copy (`live_extra` in the manifest), for example a Docker build and a plain PHP copy for a hosting panel. Each copy gets its own backups, bundle and confirm (`--target <name>`).

## Rules built in

- Never copies `.env`, `.env.*.local`, keys, `*.pyc` or compose files, whatever the manifest says. `.env.example` is allowed. Every environment keeps its own secrets.
- Never prints secret values; gitleaks runs redacted.
- Staging is always `<RELEASE_HOME>/_staging/<app>`. That folder gets an `.htaccess` with `Require all denied` in case it sits under a web root.
- Folder limits per app: the newest 5 reports of each kind, 2 bundles, 3 staging backups and 2 live backups. Anything `state.json` refers to is never removed.

## Running staging beside dev

Give each staged app its own `docker-compose.yml` and `.env` in its staging folder (CD never copies them):
- Build with the production Dockerfile and bake the code in (no source mounts), so staging behaves like live.
- Use its own container name, a host port bound to `127.0.0.1`, its own uploads volume, database and login, and its own secret key.
- Keep e-mail off, so staging never mails real people.

## Tests

```
python test_standard_tests.py
```

## Licence

See `LICENSE`.

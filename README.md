# Local release pipeline: CI, CD and CO

[![Tests](https://github.com/bmartey/local-release-pipeline/actions/workflows/tests.yml/badge.svg)](https://github.com/bmartey/local-release-pipeline/actions/workflows/tests.yml) [![License: MIT](https://img.shields.io/badge/License-MIT-blue.svg)](LICENSE) [![OpenSSF Scorecard](https://api.scorecard.dev/projects/github.com/bmartey/local-release-pipeline/badge)](https://scorecard.dev/viewer/?uri=github.com/bmartey/local-release-pipeline)

A release pipeline for small web apps that runs on your own computer. One Python file (`release.py`), one manifest per app (`release.json`), no build server and no account anywhere.

It checks your app, copies it to a staging copy for you to test, then to a live copy, and packs a self-checking bundle with a step-by-step checklist for your server. **It never connects to your server.** You install the bundle there yourself.

```
app folder ──CI──► checked ──CD──► staging copy ──CO──► live copy + bundle ──(you, by hand)──► server ──confirm──► recorded as live
```

**Contents**
- [Who it is for](#who-it-is-for)
- [Requirements](#requirements)
- [Quick start (5 minutes)](#quick-start-5-minutes)
- [Let your AI coding agent set it up](#let-your-ai-coding-agent-set-it-up)
- [Commands](#commands)
- [Settings (environment variables)](#settings-environment-variables)
- [The manifest: release.json](#the-manifest-releasejson)
- [What each step does](#what-each-step-does)
- [Installing on the server](#installing-on-the-server)
- [Where everything is kept](#where-everything-is-kept)
- [Rules built in](#rules-built-in)
- [Running staging beside dev](#running-staging-beside-dev)
- [Troubleshooting](#troubleshooting)
- [FAQ](#faq)

## Who it is for

- You look after one or more web apps (Python, PHP, Node.js or static files, often in Docker) and install them on your servers by hand.
- You want every release tested, staged, backed up and checked by fingerprint, without setting up a CI server.
- You want an AI coding agent to do the routine work while you keep the final say. See [AGENTS.md](AGENTS.md).

## Requirements

| Tool | Needed for | Without it |
|---|---|---|
| Python 3.10 or newer | everything | nothing works |
| Git | release tags (`staged-`, `released-`, `live-`), the uncommitted-files check | CD needs `--allow-dirty`; no tags |
| Docker | production image build and image tests, scanners, staging with `staging_up` | CI warns and skips those parts |
| Node.js | `node --check` on JavaScript | JavaScript syntax is not checked |
| Bash (Git Bash on Windows) | the scanner script | scanners are not run |
| A scanner script `sc_scan.sh` (Trivy, gitleaks, Semgrep) | package CVEs, misconfigurations, secrets, code patterns | CI warns "scanners not run" and carries on |

The pipeline itself uses only Python's standard library. Nothing to `pip install`.

## Quick start (5 minutes)

1. **Download** this repository (Code → Download ZIP) and unzip it, or `git clone` it. Keep it outside your apps.
2. **Choose a work folder** for staging copies, reports and backups, and set `RELEASE_HOME`:

   ```
   # Windows PowerShell
   $env:RELEASE_HOME = "C:\release-work"
   # macOS / Linux
   export RELEASE_HOME=~/release-work
   ```

   Without it, `~/release-pipeline-work` is used. Set it the same way every time, for example in your shell profile.
3. **Write a manifest** in your app folder:

   ```
   python release.py init C:/work/myapp --name myapp
   ```

4. **Fill it in.** Open `C:/work/myapp/release.json`, replace every `<...>` and compare with [`examples/release.example.json`](examples/release.example.json). The minimum is `name`, `ship`, `live` and `ci.tests`. Each key is described [below](#the-manifest-releasejson).
5. **Register the app** (optional): copy `apps.example.json` to `apps.json` and add `"myapp": "C:/work/myapp"`. Otherwise give the app folder instead of the name in every command.
6. **Check it:**

   ```
   python release.py ci myapp --quick
   ```

   Fix what fails, then run the full `python release.py ci myapp`.
7. **Stage it:** `python release.py cd myapp --dry-run` shows the plan; without `--dry-run` it copies. Test the staging copy.
8. **Release it:** `python release.py co myapp` shows the plan; `python release.py co myapp --yes` does it and writes the checklist and bundle.
9. **Install it** on the server with the checklist ([below](#installing-on-the-server)), then `python release.py confirm myapp`.

## Let your AI coding agent set it up

This works with an agent that can read files and run commands on your computer, such as Claude Code, Codex, Gemini CLI or Cursor. The agent reads [AGENTS.md](AGENTS.md) for its rules. Start a chat in this folder, change the two folders in the first lines, and paste this:

```
Set up this release pipeline for one of my apps.
Pipeline work folder (RELEASE_HOME): C:/release-work
My app's folder: C:/work/my-app

1. Read AGENTS.md, README.md and examples/release.example.json. Tell me in three sentences what CI, CD and CO will do.
2. Check which of these are installed: Python 3.10 or newer, Git, Docker, Node.js, Bash. Tell me what is missing and what that means. Stop if Python is missing.
3. Look at my app folder: its language, how it starts, its tests, its Dockerfile and its health address. Do not open .env or any file that holds passwords or keys; read .env.example for setting names only.
4. Run: python release.py init <my app folder> --name <short app name>
5. Fill in release.json from what you found: "ship" (only files the server needs), "never" (local-only files), "ci.tests", "ci.health", "ci.build", "live" and "server". Put [CHECK] where you are not sure. Show me the whole file and wait for my OK.
6. Copy apps.example.json to apps.json and add my app.
7. Set RELEASE_HOME to my pipeline work folder for this chat, then run: python release.py ci <app> --quick
8. Show me what passed, failed or warned, and what each failure means. Suggest fixes, but do not change my app's code without my OK.
9. Tell me the commands for the full CI, CD and CO, and remind me that CO only shows a plan until --yes is added.

Do not run cd or co unless I ask. Never run co with --yes without my OK in this chat. Never copy, print or change .env files, passwords or keys. Never connect to my server.
```

**Day to day:**

```
Run CI for my-app. If it passes, show me the CD plan with --dry-run and wait for my OK.
After CD, give me the staging address to test. I will tell you when to run CO.
```

```
I installed my-app on the server and install.sh --verify printed VERIFIED. Run confirm for my-app.
```

```
CI failed for my-app. Read the newest ci- report, explain each failure in plain words and suggest the smallest fix. Do not change code yet.
```

Read what your agent wants to run before you approve it, and read every checklist yourself before installing anything on a server.

## Commands

`<app>` is a name from `apps.json` or an app folder that holds `release.json`.

| Command | What it does |
|---|---|
| `python release.py list` | Every registered app with its last CI, CD and CO |
| `python release.py init <folder> --name <app>` | Writes a starter `release.json` in the folder |
| `python release.py ci <app>` | Full CI: syntax, tests, standard tests, scanners, production build, health |
| `python release.py ci <app> --quick` | CI without the scanners and the production build (CO needs a full CI) |
| `python release.py ci <app> --force` | Runs even if this code already passed, or restarts a run on the same code |
| `python release.py standard <app> [--url <address>]` | Only the standard tests, for example against staging. Records nothing |
| `python release.py stop <app>` | Stops a running CI (recorded as cancelled) |
| `python release.py cd <app> --dry-run` | Shows what CD would copy |
| `python release.py cd <app>` | Copies what changed to the staging copy |
| `python release.py cd <app> --seed-from <folder>` | First CD only: starts staging from an existing copy (with its own `.env`) |
| `python release.py cd <app> --restart` | Restarts staging even if no file changed |
| `python release.py cd <app> --allow-dirty` | Stages uncommitted files (no tag is made) |
| `python release.py cd <app> --force` | Overwrites files someone edited directly in staging |
| `python release.py co <app>` | Shows the CO plan only |
| `python release.py co <app> --yes` | Copies to the live copy, writes the checklist and bundle |
| `python release.py co <app> --server-sums <file>` | Also stops if the live copy differs from the real server |
| `python release.py confirm <app> [--target <name>]` | After `install.sh --verify` printed VERIFIED: records the release as live |

Run `python release.py --help` for every option.

## Settings (environment variables)

| Variable | Default | What it sets |
|---|---|---|
| `RELEASE_HOME` | `~/release-pipeline-work` | Where staging copies, pipeline state, reports, bundles and backups go |
| `RELEASE_SCANNER` | `scanners/sc_scan.sh` next to `release.py` | The scanner script CI runs |
| `RELEASE_BASH` | Git Bash, then `bash` on the path | The Bash used to run the scanner script |

A scanner script is called as `bash sc_scan.sh <app folder> <output folder>`. It should write Trivy, gitleaks and Semgrep JSON results to the output folder. It also gets `SC_EXPOSED` (from the manifest), `SC_SKIP_PATHS`, `SC_SEMGREP_SKIP` and `SC_LABEL` (a Docker label to put on its containers, so a stopped CI can remove them).

## The manifest: release.json

One per app, in the app's folder. Paths in `ship`, `never` and `drop` are globs relative to the app folder (`**` matches any depth).

**Main keys**

| Key | Required | What it is |
|---|---|---|
| `name` | yes | Short app name: letters, digits, `-` and `_` |
| `ship` | yes | Files that go to the server, e.g. `["backend/*.py", "frontend/**/*", "Dockerfile.prod"]` |
| `never` | no | Files never shipped even if `ship` matches them, e.g. `["Dockerfile.dev"]`. `.env`, keys and compose files are always refused |
| `live` | yes for CO | Folder on this computer that mirrors the app on the server |
| `staging` | no | Leave it out. Staging is always `<RELEASE_HOME>/_staging/<name>` |
| `staging_up` | no | Command run in the staging folder after CD, e.g. `docker compose up -d --build` |
| `staging_health` | no | Address CD waits for (up to 2 minutes) after `staging_up` |
| `staging_url` | no | Address CD gives you for testing |
| `backup_prefix` | no | Backup names: `{"staging": "myapp_staging", "live": "myapp_live"}` |
| `exposed` | no | `"yes"` if the app faces the internet; passed to the scanner |
| `drop` | no | Shipped files the main live copy does not use |
| `guide` | no | Path of a fuller install guide, linked in the checklist |
| `server_path_prefixes` | no | Prefixes to strip from paths in a `--server-sums` file, e.g. `["apps/myapp/"]` |
| `live_extra` | no | More live copies of the same release ([below](#more-than-one-live-copy)) |

**`ci` keys**

| Key | What it is |
|---|---|
| `ci.health` | Health address of the running dev copy; must return 200. Also the base address for the standard tests |
| `ci.tests.commands` | Shell commands run in the app folder; exit code 0 is a pass, e.g. `["python -m pytest -q"]` |
| `ci.tests.files` | Globs of Python test files, each run on its own (with `python`, or inside `container`) |
| `ci.tests.container` | Run the `files` inside this running Docker container |
| `ci.tests.workdir` | Folder inside the container (default `/app`) |
| `ci.tests.env` | Extra environment variables for the container tests |
| `ci.tests.pass_marker` | Text a test file must print to count as passed, e.g. `"ALL PASS"` |
| `ci.tests.timeout` | Seconds per test file or command (default 900) |
| `ci.tests.parallel` | How many test files run at once (not with `container`) |
| `ci.tests.covers` | Standard tests your own tests already do: `{"image-user": "tests/test_x.py::test_not_root"}` |
| `ci.build.dockerfile` | Production Dockerfile, e.g. `"Dockerfile.prod"` |
| `ci.build.context` | Build folder relative to the app (default the app folder) |
| `ci.build.tag` | Image tag for the CI build |
| `ci.standard_accepted` | Known standard-test FAILs, with the reason: `{"live-cors": "why"}` |
| `ci.semgrep_accepted` | Reviewed Semgrep hits as `"<rule>:<path>"` |
| `ci.trivy_accepted` | Accepted misconfigurations: `[{"id": "...", "target": "...", "reason": "..."}]` |
| `ci.scan_skip` | Folders the scanners skip (never shipped and slow to scan) |
| `ci.semgrep_skip` | Bundled third-party code Semgrep skips (Trivy and gitleaks still scan it) |

**`server` keys** (text for the checklist; nothing is run on the server)

| Key | What it is |
|---|---|
| `server.root` | Folder on the server that holds the compose file |
| `server.app_dir` | The app's folder, relative to `root` |
| `server.backup` | Backup command to run before installing |
| `server.rebuild` | Rebuild command when images must be rebuilt |
| `server.restart` | Restart command when only files changed |
| `server.health` | How to check health after the restart |
| `server.extra_steps` | Extra steps before the rebuild |
| `server.after` | Extra steps after the health check, such as manual checks in the app |
| `server.rollback` | How to undo the release |

### More than one live copy

`live_extra` lists more copies of the same release, for example the Docker build and a plain PHP copy for a hosting panel:

```json
"live_extra": [
  {"name": "public_html", "live": "C:/mirror/public_html", "source": "php/public_html",
   "drop": ["Dockerfile.prod"], "retire_unshipped": true, "keep": ["uploads/", "config.php"],
   "server": {"root": "the folder that holds public_html"}}
]
```

- `name`: letters, digits and `_`. Use it with `confirm <app> --target <name>`.
- `source`: only shipped files under this subfolder go to this copy, at paths relative to it.
- `drop`: shipped files this copy does not use.
- `retire_unshipped`: files in the copy that are not part of the release are moved out (backed up first). `keep` lists folders (ending in `/`) and exact files never moved.
- Each copy gets its own backups, bundle, checklist and confirm.

## What each step does

**CI**
1. Works out the shipped files and their fingerprint (a hash of every shipped file).
2. Refuses if a never-ship file (`.env`, keys, compose files) is in the ship set.
3. Syntax: Python compiles, JSON parses, JavaScript passes `node --check`.
4. Runs your tests, then the standard tests. The scanners and the production build run at the same time.
5. Checks that `ci.health` returns 200.
6. **Blocks** on failed tests, syntax errors, a health failure, a failed build, a critical or high package CVE that has a fix, a high misconfiguration, or a possible secret in a shipped file. **Warns** on unreviewed Semgrep hits, secrets in files that don't ship and secrets in git history.
7. Records the pass or fail against the fingerprint, with a report `ci-<time>.md`.

CI skips code that already passed (same files, manifest and tests). It runs again when the last run failed, when the pass is 30 days old (so scanners see new CVEs), when tests or the manifest change, or with `--force`. Only one CI per app runs at a time: a new one stops the old one, which is recorded as cancelled, never as a pass. A run also stops by itself if the shipped files change under it.

**Standard tests** (`standard_tests.py`) run on every app. Their ids, for `standard_accepted` and `covers`:

| Group | Ids | What they check |
|---|---|---|
| Shipped files | `source-conflicts`, `source-empty`, `source-own-tests` | No merge markers, no empty code files, the app has tests that CI runs |
| Running dev copy (GET only, never signed in) | `live-home`, `live-assets`, `live-errors`, `live-private`, `live-reflection`, `live-cors`, `live-headers`, `live-cookies` | First page and its files load; unknown addresses answer cleanly; `.env` and `.git` can't be downloaded; address text isn't echoed as code; other sites aren't trusted with a signed-in visitor's data; security headers; cookie flags |
| API (if `/openapi.json` exists) | `live-api`, `live-api-open`, `live-api-list` | No API address crashes for a visitor who isn't signed in |
| Production image (full CI) | `image-private`, `image-packages`, `image-user` | No `.env`, git history or key inside; packages fit together or PHP parses; not running as root |

FAIL blocks CI, WARN is reported. After changing `standard_tests.py`, run `python test_standard_tests.py`: a deliberately bad app must fail.

**CD**
1. Stops unless the last CI passed on exactly the current code.
2. Stops while shipped files are uncommitted (`--allow-dirty` overrides, with no tag), and if someone edited the staging copy directly (`--force` overwrites).
3. Backs up staging (newest 3 kept), copies only changed files and checks each copy by hash.
4. With `staging_up`, restarts staging and waits for `staging_health`.
5. Tags the commit `staged-<app>-<time>` and writes `cd-<time>.md`.

**CO**
1. Stops unless a CD exists, it came from a full CI, and staging is unchanged since.
2. Stops if the live copy changed since the last CO, or (with `--server-sums`) differs from the real server.
3. Without `--yes`, shows the plan and stops.
4. Backs up the live copy (newest 2 kept), copies only changed files, checks them and tags `released-<app>-<time>`.
5. Writes `co-<time>-checklist.md` and the bundle `<app>-release-<time>.tar.gz`.

## Installing on the server

The checklist gives the exact commands for your app. In short:

1. Back up the app on the server (`server.backup`).
2. Upload the one bundle file to the folder named in the checklist and unpack it: `tar -xzf <app>-release-<time>.tar.gz`.
3. Check it (changes nothing): `sh <bundle>/install.sh <app-folder>`. A damaged or altered bundle is refused.
4. Install: `sh <bundle>/install.sh <app-folder> --apply`. It saves the files it replaces to `<bundle>-replaced.tar.gz`, copies, then checks again.
5. Add any new settings the checklist names to the server's env file (names only are listed; set values per environment).
6. Rebuild or restart, and check health.
7. `sh <bundle>/install.sh <app-folder> --verify` must print VERIFIED. Then, on your computer: `python release.py confirm <app>`.

After the first confirm, bundles hold only what changed since. To compare the live copy with the server before a CO, make a sums file on the server and pass it with `--server-sums`:

```
find <app-folder> -type f -not -path '*/.git/*' -exec sha256sum {} + > server-sums.txt
```

## Where everything is kept

```
<RELEASE_HOME>/
  _staging/
    .htaccess                 Require all denied, in case this sits under a web root
    <app>/                    the staging copy (its own .env and compose file)
    _pipeline/<app>/
      state.json              last CI, CD, CO and confirm, with fingerprints
      ci-<time>.md            CI reports (newest 5 kept)
      cd-<time>.md            CD reports (newest 5 kept)
      co-<time>-checklist.md  server checklists (newest 5 kept)
      <app>-release-<time>.tar.gz   bundles (newest 2 kept)
      scan-<time>/            scanner output for a kept CI report
  _backups/                   staging backups (newest 3) and live backups (newest 2, name holds "live")
```

Anything `state.json` refers to is never removed.

## Rules built in

- Never copies `.env`, `.env.*.local`, keys, `*.pyc` or compose files, whatever the manifest says. `.env.example` is allowed. Every environment keeps its own secrets.
- Never prints secret values; gitleaks runs redacted.
- Never connects to a server.
- Nothing untested reaches staging, and nothing unstaged reaches the live copy: each step checks the fingerprint of the step before.
- Every copy is checked by hash, and every target is backed up first.

## Running staging beside dev

Give each staged app its own `docker-compose.yml` and `.env` in `<RELEASE_HOME>/_staging/<app>` (CD never copies them):
- Build with the production Dockerfile and bake the code in (no source mounts), so staging behaves like live.
- Use its own container name, a host port bound to `127.0.0.1`, its own uploads volume, database and login, and its own secret key.
- Keep e-mail off, so staging never mails real people.

## Troubleshooting

| Message or problem | What to do |
|---|---|
| `Unknown app '<name>'` | Add it to `apps.json`, or give the app folder instead |
| `CI skipped: nothing changed since CI PASS` | Nothing to do; use `--force` to run anyway |
| `scanners not run (bash or sc_scan.sh missing)` | Install Git Bash or set `RELEASE_BASH`, and set `RELEASE_SCANNER`; or accept the warning |
| `release.json 'staging' is ...` | Remove `staging` from the manifest |
| CD stops: no CI pass on the current code | You changed files after CI. Run CI again |
| CD stops: uncommitted shipped files | Commit them, or use `--allow-dirty` (no tag) |
| CD stops: staging was edited | Copy the edits back to the app, or use `--force` to overwrite them |
| CO stops: live copy changed | Someone changed the live copy. Find out why before using `--force` |
| CO stops: CD came from a quick CI | Run a full CI and CD again |
| Health check fails | Start the dev copy, or fix `ci.health` |
| A standard test FAILs but is fine for your app | Add it to `ci.standard_accepted` with the reason |
| `install.sh` refuses the bundle | Upload it again; never edit a bundle by hand |

## FAQ

**Does it work without Docker?** Yes. Tests, standard tests, CD and CO work; the production build, image tests, scanners and `staging_up` need Docker.

**Which apps does it suit?** Apps you deploy by copying files: Python (FastAPI, Flask, Django), PHP, Node.js and static sites, with or without Docker.

**Can it deploy for me?** No, on purpose. It prepares and checks everything; you run the install on the server.

**Can I use it in a team?** It is built for one person's computer. Each person keeps their own `RELEASE_HOME`; share the manifests in the apps' repositories.

**Where are my secrets?** Only in each environment's own `.env`. The pipeline never copies or prints them, and the checklist lists setting names only.

## Tests

```
python -I -m py_compile release.py standard_tests.py test_standard_tests.py
python -I test_standard_tests.py
```

GitHub runs these on Windows, macOS and Linux with Python 3.10 and 3.14.

## Related tools

- **Use it with an AI agent:** [Agent Skills](https://github.com/bmartey/agent-skills) has a `release-pipeline` skill for this tool. In Claude Code: `/plugin marketplace add bmartey/agent-skills`, then `/plugin install agent-skills@agent-skills`.

More small open tools by the same author:

- [AI Memory Starter Kit](https://github.com/bmartey/ai-memory-starter-kit): a memory for your AI coding assistant that lasts between chats
- [External Security Check](https://github.com/bmartey/external-security-check): a read-only outside check of a live website
- [Clean GitHub Copy](https://github.com/bmartey/clean-github-copy): publish a clean, general copy of a private project
- [Secure App Starter](https://github.com/bmartey/secure-app-starter): security standards, an app checklist and passkey sign-in
- [Agent Skills](https://github.com/bmartey/agent-skills): skills that let an AI coding agent run these tools for you
- [SSL Converter](https://github.com/bmartey/ssl-converter): convert certificates and keys between formats
- [Domain Search](https://github.com/bmartey/domain-search): find your hostnames and watch their certificates and uptime

## Contributing and security

See [CONTRIBUTING](.github/CONTRIBUTING.md) and [SECURITY](.github/SECURITY.md).

## Licence

MIT. See [LICENSE](LICENSE).

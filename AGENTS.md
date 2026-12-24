# Rules for AI coding agents

These rules are for any AI agent (Claude Code, Codex, Gemini CLI, Cursor, Copilot and others) that runs this pipeline for a person. Read them before running any command here. `README.md` has every command and manifest key.

## What you may do without asking

- Read `README.md`, `release.py`, `standard_tests.py`, the examples and an app's `release.json`.
- Run `python release.py list`, `python release.py --help`, `python release.py ci <app>` (quick or full), `python release.py standard <app>`, `python release.py cd <app> --dry-run` and `python release.py co <app>` without `--yes` (it only shows the plan).
- Read the reports in `<RELEASE_HOME>/_staging/_pipeline/<app>/` and explain them.

## Ask first, every time

- `python release.py cd <app>` (copies to staging), and any `--force`, `--allow-dirty`, `--restart` or `--seed-from`.
- `python release.py co <app> --yes` (changes the live copy). An OK for one CO is not an OK for the next.
- `python release.py confirm <app>`: only after the person says `install.sh --verify` printed VERIFIED on the server.
- Writing or changing a `release.json` or `apps.json`: show the whole file first.
- Adding anything to `standard_accepted`, `semgrep_accepted` or `trivy_accepted`: give the reason, and never add one just to make CI pass.
- Changing the app's own code to fix a CI failure.

## Never

- Open, print, copy or change `.env` files, keys, passwords or tokens. Read `.env.example` for setting names only.
- Connect to a server, upload a bundle or run `install.sh` on a server. The person installs.
- Edit a bundle, a checklist or `state.json` by hand, or delete reports, bundles or backups.
- Weaken a safety rule in `release.py` (what is never copied, the backups, the fingerprint checks) to get past a stop.

## How to report

- Say which command you ran and its result: PASS, FAIL, WARN, SKIPPED or CANCELLED.
- For a failure, quote the failing check from the report, explain it in plain words and suggest the smallest fix.
- After CD, give the staging address. After CO, give the checklist and bundle paths and tell the person to read the checklist before installing.

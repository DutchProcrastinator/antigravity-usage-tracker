# CLAUDE.md

Handoff for a Claude agent. The project already has `AGENTS.md`; this file adds the context a Claude agent needs.

## What this project is
A small Python 3 (standard library only) utility that records usage-limit snapshots over time and charts them in a local dashboard.

Two parts exist today:
- `tracker.py` runs `agy usage --json` and appends `{"timestamp": ..., "usage": {...}}` as one line to `data/usage.jsonl`. It exits 1 on subprocess or JSON errors.
- `dashboard.py` builds `dashboard.html` from `data/usage.jsonl`, watches the file for changes, re-runs `tracker.py` every 300s (`--poll-interval`, 0 disables), and serves on port 8765 (port 8000 is rejected). Flags: `--once`, `--no-serve`, `--port`, `--interval`.
- `systemd/agy-usage-dashboard.service` runs `dashboard.py` as a user service. It is untracked.

## Conventions (from AGENTS.md and DECISIONS.md)
- Python 3.10+, standard library only (`subprocess`, `json`, `datetime`, `pathlib`, etc.).
- Keep functions small, single-purpose, and documented.
- Never swallow errors silently. Log to stderr or exit non-zero.
- Keep snapshots as JSON Lines with ISO-8601 timestamps.

## Verification
- `python3 tracker.py` (needs the `agy` CLI on PATH).
- `python3 dashboard.py --once` should exit 0 and report the snapshot count.
- Run these before any commit.

## Git and state
- Commit small, atomic changes after verification. Push to `origin` if a remote is configured.
- Keep `TASKS.md`, `DECISIONS.md`, `README.md`, and `HANDOFF.md` current. Keep `AGENTS.md` under 60 lines.
- Read `HANDOFF.md`, `TASKS.md`, and `DECISIONS.md` before exploring.

## Current state (as of 2026-12-12)
- `dashboard.py`, `dashboard.html` have uncommitted changes. `systemd/` is untracked.
- `data/usage.jsonl` has about 121 snapshots.
- `tracker.py` has no scheduler yet (TASKS.md: set up an hourly cron or systemd timer). The dashboard's built-in poller currently covers that.

# antigravity-usage-tracker

A lightweight utility that runs `agy usage --json` and appends timestamped snapshots to `data/usage.jsonl` for tracking and charting Antigravity quota usage over time.

## Tech Stack
- Python 3 (standard library only)

## Usage
```bash
python3 tracker.py
python3 transcript_stats.py   # summarise CLI and IDE transcripts (--source cli|ide to pick one)
```

`transcript_stats.py` reads the Antigravity CLI transcripts (`~/.gemini/antigravity-cli/brain/`) and IDE transcripts (`~/.gemini/antigravity/brain/`) without modifying them. Each source writes its own sidecars under `~/.gemini/backup/`, so the two stay separate. The sidecars hold token counts, model names and UTC days only, never prompt or response text. Unchanged transcripts are skipped. The dashboard shows one token panel per source, with totals per model, recent days, and a by-project table. Projects are inferred from project paths in tool calls, so they are approximate.

## Keeping the login alive on a headless host

If `agy usage` starts failing with "Please sign in", a systemd timer can make one tiny headless call every 3 hours. `haiku.py` makes that call: it asks agy for a haiku, appends it to `data/haiku.jsonl`, and the dashboard shows the latest one at the bottom.

```ini
# agy-token-keepalive.service
[Service]
Type=oneshot
Environment=HOME=/root
Environment=PATH=/root/.local/bin:/usr/local/bin:/usr/bin
Environment=SSH_CONNECTION=127.0.0.1 1 127.0.0.1 22
WorkingDirectory=/tmp
ExecStart=/usr/bin/python3 /opt/antigravity-usage-tracker/haiku.py
```

`agy -p` only authenticates under systemd when `SSH_CONNECTION` is set (found by bisecting; undocumented), hence the dummy value. Use the same `.timer` as in the claude-usage-tracker README. It uses a little Gemini quota per run, and it is unverified that it extends the login.

## Continuity Docs
See `AGENTS.md`, `TASKS.md`, `DECISIONS.md`, and `HANDOFF.md` for project state and conventions.

## License

GPL-3.0. See [LICENSE](LICENSE).

**Multiple machines:** sidecars of other machines go in `~/.gemini/backup/machines/<name>/antigravity-brain/` (and `antigravity-ide-brain/`); the dashboard shows a separate token panel per machine and source ("... on <machine>").

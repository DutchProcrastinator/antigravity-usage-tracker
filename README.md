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

## Continuity Docs
See `AGENTS.md`, `TASKS.md`, `DECISIONS.md`, and `HANDOFF.md` for project state and conventions.

## License

GPL-3.0. See [LICENSE](LICENSE).

**Multiple machines:** sidecars of other machines go in `~/.gemini/backup/machines/<name>/antigravity-brain/` (and `antigravity-ide-brain/`); the dashboard shows a separate token panel per machine and source ("... on <machine>").

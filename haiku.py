#!/usr/bin/env python3
"""Ask the agy CLI for a haiku and append it to data/haiku.jsonl.

Meant for the keepalive timer: the call keeps the login fresh, and the dashboard
shows the latest haiku at the bottom. Exits 1 on any failure.
"""

from datetime import datetime, timezone
import json
from pathlib import Path
import random
import subprocess
import sys

HAIKU_FILE = Path(__file__).resolve().parent / "data" / "haiku.jsonl"
COMMAND = ["agy", "--model", "gemini-4-hydrogen-low", "-p"]
THEMES = (
    "a quiet server room", "a rising usage graph", "token limits", "morning coffee",
    "a cron job at night", "a stale cache", "a Proxmox container", "autumn rain",
    "a forgotten TODO", "a green build", "the weekly reset", "a lighthouse",
)
TIMEOUT_SECONDS = 150
MAX_CHARS = 300


def ask_for_haiku() -> str:
    """Run the CLI once and return its trimmed answer; raise RuntimeError on failure."""
    prompt = (
        f"Write one haiku (5-7-5) about {random.choice(THEMES)}. "
        "Output only the three lines, no title, no quotes, no commentary."
    )
    result = subprocess.run(
        COMMAND + [prompt], capture_output=True, text=True, timeout=TIMEOUT_SECONDS, check=False
    )
    text = result.stdout.strip()
    if result.returncode != 0 or not text:
        raise RuntimeError(f"{COMMAND[0]} exited {result.returncode}: {(result.stderr or text)[:200]}")
    return text[:MAX_CHARS]


def append_haiku(text: str, path: Path = HAIKU_FILE) -> None:
    """Append one {timestamp, text} line to path."""
    path.parent.mkdir(parents=True, exist_ok=True)
    entry = {"timestamp": datetime.now(timezone.utc).isoformat(), "text": text}
    with path.open("a", encoding="utf-8") as handle:
        handle.write(json.dumps(entry, ensure_ascii=False) + "\n")


def main() -> int:
    try:
        text = ask_for_haiku()
    except (RuntimeError, OSError, subprocess.TimeoutExpired) as exc:
        print(f"haiku.py failed: {exc}", file=sys.stderr)
        return 1
    append_haiku(text)
    print(text)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

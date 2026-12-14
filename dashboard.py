#!/usr/bin/env python3
"""Generate dashboard.html from data/usage.jsonl, watch for changes, and serve it."""

import argparse
from datetime import datetime, timedelta, timezone
from functools import partial
from html import escape
from http.server import SimpleHTTPRequestHandler, ThreadingHTTPServer
import json
from pathlib import Path
import socket
import subprocess
import sys
import threading
import time

from transcript_stats import (
    SOURCES,
    TRANSCRIPT_RELPATH,
    NO_PROJECT,
    as_int,
    load_all_sidecars,
    sync,
)

ROOT_DIR = Path(__file__).resolve().parent
DATA_FILE = ROOT_DIR / "data" / "usage.jsonl"
OUTPUT_FILE = ROOT_DIR / "dashboard.html"
DEFAULT_PORT = 8765
TOKEN_FIELDS = ("steps", "input_tokens", "cache_read_tokens", "output_tokens")
RECENT_DAYS = 7
FIVE_HOURS = timedelta(hours=5)
IDLE_RESET_SLACK = timedelta(minutes=1)


def load_snapshots(data_path: Path = DATA_FILE) -> list[dict]:
    """Read and parse valid JSONL snapshots from data_path."""
    if not data_path.exists():
        return []
    snapshots: list[dict] = []
    with data_path.open("r", encoding="utf-8") as f:
        for line_no, raw in enumerate(f, start=1):
            line = raw.strip()
            if not line:
                continue
            try:
                snapshots.append(json.loads(line))
            except json.JSONDecodeError as exc:
                print(f"Skipping malformed JSONL line {line_no}: {exc}", file=sys.stderr)
    return snapshots


def extract_series(snapshots: list[dict]) -> tuple[list[dict], dict[str, dict]]:
    """Extract time-series points and latest bucket metadata from snapshots."""
    series_map: dict[str, dict] = {}
    latest_cards: list[dict] = []
    five_hour_starts: set[str] = set()

    for snap in snapshots:
        ts = snap.get("timestamp")
        groups = (
            snap.get("usage", {})
            .get("command", {})
            .get("data", {})
            .get("groups", [])
        )
        if not ts or not groups:
            continue
        for group in groups:
            g_name = group.get("name", "Unknown")
            for bucket in group.get("buckets", []):
                b_id = bucket.get("id") or f"{g_name}-{bucket.get('name', 'bucket')}"
                b_name = bucket.get("name", b_id)
                frac = bucket.get("remaining_fraction")
                if frac is None:
                    continue
                pct = round(float(frac) * 100.0, 2)
                if b_id not in series_map:
                    series_map[b_id] = {
                        "id": b_id,
                        "group": g_name,
                        "name": b_name,
                        "points": [],
                        "_last_reset": None,
                    }
                entry = series_map[b_id]
                points = entry["points"]
                prev_reset = entry["_last_reset"]
                if points and prev_reset:
                    try:
                        prev_dt = datetime.fromisoformat(points[-1]["t"])
                        curr_dt = datetime.fromisoformat(ts)
                        reset_dt = datetime.fromisoformat(prev_reset.replace("Z", "+00:00"))
                        if prev_dt < reset_dt < curr_dt:
                            pre_reset_dt = reset_dt - timedelta(seconds=1)
                            if points[-1]["v"] < 100.0 and pre_reset_dt > prev_dt:
                                points.append({"t": pre_reset_dt.isoformat(), "v": points[-1]["v"]})
                            points.append({"t": reset_dt.isoformat(), "v": 100.0})
                    except ValueError:
                        pass
                points.append({"t": ts, "v": pct})
                reset_val = bucket.get("reset_time")
                if reset_val and ("five hour" in b_name.lower() or "5h" in b_id.lower()):
                    try:
                        reset_dt = datetime.fromisoformat(reset_val.replace("Z", "+00:00"))
                        # An unused limit reports "now + 5h" on every snapshot: no window has started.
                        if reset_dt - datetime.fromisoformat(ts) < FIVE_HOURS - IDLE_RESET_SLACK:
                            five_hour_starts.add(reset_dt.isoformat())
                            five_hour_starts.add((reset_dt - FIVE_HOURS).isoformat())
                    except ValueError:
                        pass
                entry["_last_reset"] = reset_val

    now_dt = datetime.now(timezone.utc)
    for entry in series_map.values():
        points = entry["points"]
        last_reset = entry["_last_reset"]
        if points and last_reset:
            try:
                last_dt = datetime.fromisoformat(points[-1]["t"])
                reset_dt = datetime.fromisoformat(last_reset.replace("Z", "+00:00"))
                if last_dt < reset_dt <= now_dt:
                    pre_reset_dt = reset_dt - timedelta(seconds=1)
                    if points[-1]["v"] < 100.0 and pre_reset_dt > last_dt:
                        points.append({"t": pre_reset_dt.isoformat(), "v": points[-1]["v"]})
                    points.append({"t": reset_dt.isoformat(), "v": 100.0})
            except ValueError:
                pass

    if snapshots:
        last_groups = (
            snapshots[-1]
            .get("usage", {})
            .get("command", {})
            .get("data", {})
            .get("groups", [])
        )
        for group in last_groups:
            g_name = group.get("name", "Unknown")
            for bucket in group.get("buckets", []):
                frac = bucket.get("remaining_fraction")
                pct = round(float(frac) * 100.0, 1) if frac is not None else None
                reset_time = bucket.get("reset_time", "")
                if reset_time:
                    try:
                        if datetime.fromisoformat(reset_time.replace("Z", "+00:00")) <= now_dt:
                            pct = 100.0
                    except ValueError:
                        pass
                latest_cards.append(
                    {
                        "id": bucket.get("id", ""),
                        "group": g_name,
                        "name": bucket.get("name", ""),
                        "pct": pct,
                        "reset_time": reset_time,
                        "description": bucket.get("description", ""),
                    }
                )

    return latest_cards, series_map, sorted(five_hour_starts)


def brain_signature(brain_dir: Path) -> tuple[int, int]:
    """Return (transcript count, newest transcript mtime_ns) so the watcher sees new CLI or IDE activity."""
    if not brain_dir.is_dir():
        return (0, 0)
    mtimes = [p.stat().st_mtime_ns for p in brain_dir.glob(f"*/{TRANSCRIPT_RELPATH}")]
    return (len(mtimes), max(mtimes, default=0))


def machines_dir() -> Path:
    """Folder holding the sidecars synced in from other machines: <backup root>/machines/<name>/<source backup folder>/."""
    return next(iter(SOURCES.values()))[1].parent / "machines"


def machine_names() -> list[str]:
    root = machines_dir()
    return sorted(p.name for p in root.iterdir() if p.is_dir()) if root.is_dir() else []


def remote_signature() -> tuple[int, int]:
    """Return (sidecar count, newest mtime_ns) of synced-in sidecars so the watcher notices new data from other machines."""
    mtimes = []
    for path in machines_dir().glob("*/*/*.stats.json"):
        try:
            mtimes.append(path.stat().st_mtime_ns)
        except FileNotFoundError:
            continue
    return (len(mtimes), max(mtimes, default=0))


def activity_signature() -> tuple:
    """Return the brain signature of every transcript source, plus the synced-in sidecars."""
    return tuple(brain_signature(brain_dir) for brain_dir, _ in SOURCES.values()) + (remote_signature(),)


def load_panels() -> list[tuple[str, list[dict]]]:
    """Return [(panel title, sidecars)] per machine (this host first) and source. Empty panels are hidden,
    except that a source with no data anywhere keeps one hint panel for this host."""
    local = socket.gethostname()
    panels = []
    for machine in [local, *machine_names()]:
        for name, (_, backup_dir) in SOURCES.items():
            folder = backup_dir if machine == local else machines_dir() / machine / backup_dir.name
            panels.append((name, f"{PANEL_TITLES[name]} on {machine}", load_all_sidecars(folder), machine == local))
    has_data = {name for name, _, sidecars, _ in panels if sidecars}
    return [(title, sidecars) for name, title, sidecars, is_local in panels
            if sidecars or (is_local and name not in has_data)]


def sync_transcripts() -> None:
    """Refresh the transcript sidecars for every source and print any errors to stderr."""
    for name, (brain_dir, backup_dir) in SOURCES.items():
        report = sync(brain_dir, backup_dir)
        for error in report["errors"]:
            print(f"Transcript error ({name}): {error}", file=sys.stderr)


def sum_model_totals(sidecars: list[dict]) -> dict[str, dict[str, int]]:
    """Add up steps and token counts per model across all sidecars."""
    totals: dict[str, dict[str, int]] = {}
    for sidecar in sidecars:
        for name, bucket in sidecar.get("models", {}).items():
            row = totals.setdefault(name, dict.fromkeys(TOKEN_FIELDS, 0))
            for field in TOKEN_FIELDS:
                row[field] += as_int(bucket.get(field))
    return totals


def sum_daily_totals(sidecars: list[dict]) -> dict[str, dict[str, int]]:
    """Return {UTC day: {model: input + output tokens}} across all sidecars."""
    days: dict[str, dict[str, int]] = {}
    for sidecar in sidecars:
        for day, per_model in sidecar.get("days", {}).items():
            row = days.setdefault(day, {})
            for name, bucket in per_model.items():
                tokens = as_int(bucket.get("input_tokens")) + as_int(bucket.get("output_tokens"))
                row[name] = row.get(name, 0) + tokens
    return days


def sum_project_totals(sidecars: list[dict]) -> dict[str, dict[str, int]]:
    """Add up conversations, steps and tokens per inferred project across all sidecars."""
    totals: dict[str, dict[str, int]] = {}
    for sidecar in sidecars:
        name = sidecar.get("project", NO_PROJECT)
        row = totals.setdefault(name, {"conversations": 0, **dict.fromkeys(TOKEN_FIELDS, 0)})
        row["conversations"] += 1
        for field in TOKEN_FIELDS:
            row[field] += as_int(sidecar_model_total(sidecar, field))
    return totals


def sidecar_model_total(sidecar: dict, field: str) -> int:
    """Return one token field summed over all models in a sidecar."""
    return sum(as_int(bucket.get(field)) for bucket in sidecar.get("models", {}).values())


def html_table(headers: list[str], rows: list[list]) -> str:
    """Return a small HTML table; numbers get thousands separators and all text is escaped."""
    head = "".join(f"<th>{escape(str(h))}</th>" for h in headers)
    body = "".join(
        "<tr>" + "".join(f"<td>{escape(f'{c:,}' if isinstance(c, int) else str(c))}</td>" for c in row) + "</tr>"
        for row in rows
    )
    return f'<table class="tokens"><thead><tr>{head}</tr></thead><tbody>{body}</tbody></table>'


PANEL_TITLES = {"cli": "Antigravity CLI Tokens", "ide": "Antigravity IDE Tokens"}


def render_transcript_html(title: str, sidecars: list[dict]) -> str:
    """Render one token panel: totals per model and the most recent active days."""
    if not sidecars:
        body = '<p class="muted">No transcript stats yet. Run <code>python3 transcript_stats.py</code>.</p>'
    else:
        totals = sum_model_totals(sidecars)
        daily = sum_daily_totals(sidecars)
        models = sorted(totals)
        recent = sorted(daily)[-RECENT_DAYS:]
        body = (
            f'<p class="muted">{len(sidecars)} conversations</p>'
            + html_table(
                ["Model", "Steps", "Input", "Cache read", "Output"],
                [[name, *(totals[name][f] for f in TOKEN_FIELDS)] for name in models],
            )
            + f"<h4>Last {RECENT_DAYS} active days (input + output)</h4>"
            + html_table(
                ["Day (UTC)", *models],
                [[day, *(daily[day].get(name, 0) for name in models)] for day in recent],
            )
            + "<h4>By project (inferred from project paths in tool calls)</h4>"
            + html_table(
                ["Project", "Conversations", "Steps", "Input", "Cache read", "Output"],
                [
                    [name, row["conversations"], row["steps"], row["input_tokens"],
                     row["cache_read_tokens"], row["output_tokens"]]
                    for name, row in sorted(sum_project_totals(sidecars).items())
                ],
            )
        )
    return (
        '<section class="chart-panel transcript-panel">'
        f'<div class="chart-header"><strong>{escape(title)}</strong></div>'
        f"{body}</section>"
    )


def render_html(snapshots: list[dict], panels: list[tuple[str, list[dict]]] | None = None) -> str:
    """Render a self-contained dashboard.html string from parsed snapshots and per-machine transcript panels."""
    transcript_html = "".join(render_transcript_html(title, sidecars) for title, sidecars in panels or [])
    haiku_block = haiku_html(load_latest_haiku())
    latest_cards, series_map, five_hour_starts = extract_series(snapshots)
    last_ts = snapshots[-1].get("timestamp", "N/A") if snapshots else "No data yet"
    generated_at = datetime.now().astimezone().strftime("%Y-%m-%d %H:%M:%S %Z")
    payload = json.dumps(
        {
            "cards": latest_cards,
            "series": list(series_map.values()),
            "fiveHourStarts": five_hour_starts,
            "snapshotCount": len(snapshots),
            "lastTimestamp": last_ts,
            "generatedAt": generated_at,
        }
    )

    return f"""<!DOCTYPE html>
<html lang="en">
<head>
  <meta charset="UTF-8" />
  <meta name="viewport" content="width=device-width, initial-scale=1.0" />
  <meta http-equiv="refresh" content="60" />
  <title>AGY Usage Tracker</title>
  <style>
    :root {{
      --bg: #0f172a;
      --panel: #1e293b;
      --border: #334155;
      --text: #f8fafc;
      --muted: #94a3b8;
      --accent: #38bdf8;
    }}
    * {{ box-sizing: border-box; }}
    body {{
      margin: 0;
      padding: 24px;
      font-family: -apple-system, BlinkMacSystemFont, "Segoe UI", Roboto, sans-serif;
      background: var(--bg);
      color: var(--text);
    }}
    .container {{ max-width: 1100px; margin: 0 auto; }}
    header {{
      display: flex;
      flex-wrap: wrap;
      justify-content: space-between;
      align-items: baseline;
      gap: 12px;
      margin-bottom: 24px;
      border-bottom: 1px solid var(--border);
      padding-bottom: 16px;
    }}
    h1 {{ margin: 0; font-size: 1.5rem; }}
    .meta {{ color: var(--muted); font-size: 0.875rem; }}
{HAIKU_CSS}    .cards {{
      display: grid;
      grid-template-columns: repeat(auto-fit, minmax(240px, 1fr));
      gap: 16px;
      margin-bottom: 24px;
    }}
    .card {{
      background: var(--panel);
      border: 1px solid var(--border);
      border-radius: 10px;
      padding: 16px;
      display: flex;
      justify-content: space-between;
      align-items: center;
      gap: 12px;
    }}
    .card.hidden {{ display: none; }}
    .card-info {{ min-width: 0; }}
    .card-group {{ font-size: 0.75rem; color: var(--accent); text-transform: uppercase; letter-spacing: 0.04em; }}
    .card-name {{ font-size: 0.95rem; margin: 4px 0 8px; color: var(--text); }}
    .card-pct {{ font-size: 1.65rem; font-weight: 700; }}
    .card-reset {{ font-size: 0.78rem; color: var(--muted); margin-top: 6px; }}
    .pie-wrap {{ flex-shrink: 0; width: 72px; height: 72px; }}
    .chart-panel {{
      background: var(--panel);
      border: 1px solid var(--border);
      border-radius: 10px;
      padding: 20px;
    }}
    .chart-header {{
      display: flex;
      justify-content: space-between;
      align-items: center;
      flex-wrap: wrap;
      gap: 12px;
      margin-bottom: 12px;
    }}
    .legend {{ display: flex; flex-wrap: wrap; gap: 8px; font-size: 0.85rem; }}
    .legend-item {{
      display: flex;
      align-items: center;
      gap: 6px;
      color: var(--text);
      background: var(--bg);
      border: 1px solid var(--border);
      border-radius: 6px;
      padding: 4px 10px;
      cursor: pointer;
      user-select: none;
    }}
    .legend-item.off {{ opacity: 0.45; text-decoration: line-through; }}
    .swatch {{ width: 12px; height: 12px; border-radius: 3px; display: inline-block; }}
    .timespan-bar {{
      display: flex;
      flex-wrap: wrap;
      align-items: center;
      gap: 6px;
      margin-bottom: 12px;
    }}
    .timespan-btn {{
      background: var(--bg);
      color: var(--muted);
      border: 1px solid var(--border);
      border-radius: 6px;
      padding: 4px 10px;
      font-size: 0.8rem;
      cursor: pointer;
    }}
    .timespan-btn.active {{
      color: var(--text);
      border-color: var(--accent);
      background: rgba(56, 189, 248, 0.12);
    }}
    .timespan-custom {{
      display: inline-flex;
      align-items: center;
      gap: 6px;
      margin-left: 4px;
    }}
    .timespan-input, .timespan-select {{
      background: var(--bg);
      color: var(--text);
      border: 1px solid var(--border);
      border-radius: 6px;
      padding: 4px 8px;
      font-size: 0.8rem;
    }}
    .timespan-input {{ width: 72px; }}
    canvas {{ width: 100%; height: 340px; display: block; }}
    .chart-panel + .chart-panel {{ margin-top: 24px; }}
    .transcript-panel h4 {{ margin: 16px 0 0; font-size: 0.95rem; }}
    .transcript-panel .muted {{ color: #94a3b8; font-size: 0.9rem; }}
    table.tokens {{ width: 100%; border-collapse: collapse; margin-top: 8px; font-size: 0.9rem; }}
    table.tokens th, table.tokens td {{ text-align: right; padding: 4px 8px; border-bottom: 1px solid var(--border); }}
    table.tokens th:first-child, table.tokens td:first-child {{ text-align: left; }}
  </style>
</head>
<body>
  <div class="container">
    <header>
      <h1>AGY Usage Tracker</h1>
      <div class="meta" id="meta"></div>
    </header>
    <section class="cards" id="cards"></section>
    <section class="chart-panel">
      <div class="chart-header">
        <strong>Remaining Quota (%) Over Time</strong>
        <div class="legend" id="legend"></div>
      </div>
      <div class="timespan-bar" id="timespanBar">
        <button type="button" class="timespan-btn" data-ms="300000">5 min</button>
        <button type="button" class="timespan-btn" data-ms="1800000">30 min</button>
        <button type="button" class="timespan-btn" data-ms="3600000">1 hour</button>
        <button type="button" class="timespan-btn" data-ms="18000000">5 hours</button>
        <button type="button" class="timespan-btn" data-ms="86400000">24 hours</button>
        <button type="button" class="timespan-btn" data-ms="604800000">1 week</button>
        <button type="button" class="timespan-btn" data-ms="2592000000">1 month</button>
        <button type="button" class="timespan-btn" data-ms="31536000000">1 year</button>
        <button type="button" class="timespan-btn active" data-ms="all">All</button>
        <span class="timespan-custom">
          <input type="number" class="timespan-input" id="customSpanValue" min="1" placeholder="Custom" />
          <select class="timespan-select" id="customSpanUnit">
            <option value="60000">minutes</option>
            <option value="3600000" selected>hours</option>
            <option value="86400000">days</option>
            <option value="604800000">weeks</option>
            <option value="2592000000">months</option>
            <option value="31536000000">years</option>
          </select>
        </span>
      </div>
      <canvas id="chart"></canvas>
    </section>
    {transcript_html}
    {haiku_block}
  </div>
  <script>
    const DATA = {payload};
    const COLORS = ["#38bdf8", "#a78bfa", "#34d399", "#fbbf24", "#f87171", "#f472b6"];
    const STORAGE_KEY = "agy_dashboard_state";
    const visible = new Set(DATA.series.map((s) => s.id));
    let selectedSpanMs = null;

    const spanButtons = document.querySelectorAll(".timespan-btn");
    const customSpanValue = document.getElementById("customSpanValue");
    const customSpanUnit = document.getElementById("customSpanUnit");

    function saveState() {{
      try {{
        const hiddenIds = DATA.series.filter((s) => !visible.has(s.id)).map((s) => s.id);
        localStorage.setItem(
          STORAGE_KEY,
          JSON.stringify({{
            hiddenIds,
            spanMs: selectedSpanMs,
            customValue: customSpanValue.value,
            customUnit: customSpanUnit.value,
          }})
        );
      }} catch (_e) {{}}
    }}

    (function loadState() {{
      try {{
        const raw = localStorage.getItem(STORAGE_KEY);
        if (!raw) return;
        const state = JSON.parse(raw);
        if (Array.isArray(state.hiddenIds)) {{
          state.hiddenIds.forEach((id) => visible.delete(id));
        }}
        if (state.customValue) customSpanValue.value = state.customValue;
        if (state.customUnit) customSpanUnit.value = state.customUnit;
        if (state.spanMs === null || typeof state.spanMs === "number") {{
          selectedSpanMs = state.spanMs;
          spanButtons.forEach((b) => {{
            const rawMs = b.dataset.ms;
            const bMs = rawMs === "all" ? null : Number(rawMs);
            b.classList.toggle("active", !state.customValue && bMs === selectedSpanMs);
          }});
        }}
      }} catch (_e) {{}}
    }})();

    spanButtons.forEach((btn) => {{
      btn.addEventListener("click", () => {{
        spanButtons.forEach((b) => b.classList.remove("active"));
        btn.classList.add("active");
        customSpanValue.value = "";
        const raw = btn.dataset.ms;
        selectedSpanMs = raw === "all" ? null : Number(raw);
        saveState();
        drawChart();
      }});
    }});

    function applyCustomSpan() {{
      const val = Number(customSpanValue.value);
      if (!Number.isFinite(val) || val <= 0) return;
      spanButtons.forEach((b) => b.classList.remove("active"));
      selectedSpanMs = val * Number(customSpanUnit.value);
      saveState();
      drawChart();
    }}
    customSpanValue.addEventListener("input", applyCustomSpan);
    customSpanUnit.addEventListener("change", applyCustomSpan);

    document.getElementById("meta").textContent =
      `Snapshots: ${{DATA.snapshotCount}} | Last snapshot: ${{DATA.lastTimestamp}} | Built: ${{DATA.generatedAt}}`;

    function pieSvg(pct, color) {{
      if (pct === null) return "";
      const r = 28;
      const c = 2 * Math.PI * r;
      const filled = (Math.max(0, Math.min(100, pct)) / 100) * c;
      return `
        <svg class="pie-wrap" viewBox="0 0 72 72" aria-label="${{pct}}% remaining">
          <circle cx="36" cy="36" r="${{r}}" fill="none" stroke="#334155" stroke-width="10" />
          <circle cx="36" cy="36" r="${{r}}" fill="none" stroke="${{color}}" stroke-width="10"
            stroke-dasharray="${{filled.toFixed(2)}} ${{c.toFixed(2)}}"
            transform="rotate(-90 36 36)" />
        </svg>
      `;
    }}

    const cardsEl = document.getElementById("cards");
    function renderCards() {{
      cardsEl.innerHTML = "";
      if (!DATA.cards.length) {{
        cardsEl.innerHTML = '<div class="card">No usage snapshots found yet.</div>';
        return;
      }}
      DATA.cards.forEach((c, idx) => {{
        const color = COLORS[idx % COLORS.length];
        const div = document.createElement("div");
        div.className = "card" + (visible.has(c.id) ? "" : " hidden");
        const pctText = c.pct === null ? "N/A" : `${{c.pct}}%`;
        const resetText = c.reset_time ? `Resets: ${{new Date(c.reset_time).toLocaleString()}}` : "No active reset window";
        div.innerHTML = `
          <div class="card-info">
            <div class="card-group">${{c.group}}</div>
            <div class="card-name">${{c.name}}</div>
            <div class="card-pct">${{pctText}}</div>
            <div class="card-reset">${{resetText}}</div>
          </div>
          ${{pieSvg(c.pct, color)}}
        `;
        cardsEl.appendChild(div);
      }});
    }}

    const legendEl = document.getElementById("legend");
    DATA.series.forEach((s, idx) => {{
      const color = COLORS[idx % COLORS.length];
      const btn = document.createElement("button");
      btn.type = "button";
      btn.className = visible.has(s.id) ? "legend-item" : "legend-item off";
      btn.innerHTML = `<span class="swatch" style="background:${{color}}"></span>${{s.group}} — ${{s.name}}`;
      btn.addEventListener("click", () => {{
        if (visible.has(s.id)) {{
          visible.delete(s.id);
          btn.classList.add("off");
        }} else {{
          visible.add(s.id);
          btn.classList.remove("off");
        }}
        saveState();
        renderCards();
        drawChart();
      }});
      legendEl.appendChild(btn);
    }});

    // Draw time labels at a regular, round local-time step
    function drawTimeTicks(ctx, minT, maxT, plotW, pad, h) {{
      const spanT = Math.max(1, maxT - minT);
      const HOUR = 60;
      const DAY = 24 * HOUR;
      const steps = [1, 2, 5, 10, 15, 30, HOUR, 2 * HOUR, 3 * HOUR, 6 * HOUR, 12 * HOUR, DAY, 2 * DAY, 7 * DAY];
      const maxTicks = Math.max(2, Math.floor(plotW / 80));
      let step = steps.find((m) => spanT / (m * 60000) <= maxTicks);
      if (!step) step = DAY * Math.ceil(spanT / (DAY * 60000) / maxTicks);

      const cursor = new Date(minT);
      cursor.setHours(0, 0, 0, 0);
      const advance = () => {{
        if (step >= DAY) cursor.setDate(cursor.getDate() + step / DAY);
        else cursor.setMinutes(cursor.getMinutes() + step);
      }};
      while (cursor.getTime() < minT) advance();

      ctx.save();
      ctx.textAlign = "center";
      const baseY = h - pad.bottom;
      while (cursor.getTime() <= maxT) {{
        const x = pad.left + ((cursor.getTime() - minT) / spanT) * plotW;
        const isMidnight = cursor.getHours() === 0 && cursor.getMinutes() === 0;
        const label = isMidnight
          ? cursor.toLocaleDateString([], {{ month: "short", day: "numeric" }})
          : cursor.toLocaleTimeString([], {{ hour: "2-digit", minute: "2-digit" }});
        ctx.beginPath();
        ctx.moveTo(x, baseY);
        ctx.lineTo(x, baseY + 5);
        ctx.stroke();
        const half = ctx.measureText(label).width / 2;
        ctx.fillText(label, Math.min(Math.max(x, half), pad.left + plotW + pad.right - half), h - 10);
        advance();
      }}
      ctx.restore();
    }}

    function drawChart() {{
      const canvas = document.getElementById("chart");
      const dpr = window.devicePixelRatio || 1;
      const rect = canvas.getBoundingClientRect();
      canvas.width = rect.width * dpr;
      canvas.height = rect.height * dpr;
      const ctx = canvas.getContext("2d");
      ctx.scale(dpr, dpr);

      const w = rect.width;
      const h = rect.height;
      const pad = {{ top: 16, right: 20, bottom: 34, left: 44 }};
      const plotW = w - pad.left - pad.right;
      const plotH = h - pad.top - pad.bottom;

      ctx.clearRect(0, 0, w, h);
      ctx.strokeStyle = "#334155";
      ctx.fillStyle = "#94a3b8";
      ctx.font = "12px sans-serif";
      ctx.lineWidth = 1;

      const allTimes = DATA.series.flatMap((s) => s.points.map((p) => new Date(p.t).getTime()));
      if (!allTimes.length) {{
        ctx.fillText("No time-series data to plot.", pad.left + 12, pad.top + 24);
        return;
      }}
      const maxT = Math.max(...allTimes);
      const minT = selectedSpanMs ? maxT - selectedSpanMs : Math.min(...allTimes);
      const spanT = Math.max(1, maxT - minT);

      const visibleSeries = DATA.series
        .map((s, idx) => ({{
          s,
          idx,
          pts: visible.has(s.id)
            ? s.points.filter((p) => {{
                const t = new Date(p.t).getTime();
                return t >= minT && t <= maxT;
              }})
            : [],
        }}))
        .filter((item) => item.pts.length > 0);

      const minY = 0;
      const maxY = 100;
      const spanY = maxY - minY;

      for (let i = 0; i <= 4; i++) {{
        const pct = minY + (spanY * i) / 4;
        const y = pad.top + plotH * (1 - (pct - minY) / spanY);
        ctx.beginPath();
        ctx.moveTo(pad.left, y);
        ctx.lineTo(w - pad.right, y);
        ctx.stroke();
        ctx.fillText(`${{Math.round(pct)}}%`, 6, y + 4);
      }}

      drawTimeTicks(ctx, minT, maxT, plotW, pad, h);

      // Dotted vertical lines when a new 5-hour limit started
      ctx.save();
      ctx.strokeStyle = "#64748b";
      ctx.lineWidth = 1;
      ctx.setLineDash([2, 4]);
      (DATA.fiveHourStarts || []).forEach((iso) => {{
        const t = new Date(iso).getTime();
        if (t >= minT && t <= maxT) {{
          const x = pad.left + ((t - minT) / spanT) * plotW;
          ctx.beginPath();
          ctx.moveTo(x, pad.top);
          ctx.lineTo(x, pad.top + plotH);
          ctx.stroke();
        }}
      }});
      ctx.restore();

      // Solid vertical lines when a new week started (Monday 00:00 local time)
      ctx.save();
      ctx.strokeStyle = "#94a3b8";
      ctx.lineWidth = 1.5;
      ctx.setLineDash([]);
      const weekCursor = new Date(minT);
      weekCursor.setHours(0, 0, 0, 0);
      const daysUntilMon = (1 - weekCursor.getDay() + 7) % 7;
      weekCursor.setDate(weekCursor.getDate() + daysUntilMon);
      while (weekCursor.getTime() <= maxT) {{
        const t = weekCursor.getTime();
        if (t >= minT) {{
          const x = pad.left + ((t - minT) / spanT) * plotW;
          ctx.beginPath();
          ctx.moveTo(x, pad.top);
          ctx.lineTo(x, pad.top + plotH);
          ctx.stroke();
        }}
        weekCursor.setDate(weekCursor.getDate() + 7);
      }}
      ctx.restore();

      visibleSeries.forEach(({{ pts, idx }}) => {{
        const color = COLORS[idx % COLORS.length];
        ctx.strokeStyle = color;
        ctx.fillStyle = color;
        ctx.lineWidth = 2;
        ctx.beginPath();
        pts.forEach((p, i) => {{
          const t = new Date(p.t).getTime();
          const x = pad.left + ((t - minT) / spanT) * plotW;
          const y = pad.top + plotH * (1 - (p.v - minY) / spanY);
          if (i === 0) ctx.moveTo(x, y);
          else ctx.lineTo(x, y);
        }});
        ctx.stroke();

        pts.forEach((p) => {{
          const t = new Date(p.t).getTime();
          const x = pad.left + ((t - minT) / spanT) * plotW;
          const y = pad.top + plotH * (1 - (p.v - minY) / spanY);
          ctx.beginPath();
          ctx.arc(x, y, 3, 0, Math.PI * 2);
          ctx.fill();
        }});
      }});
    }}

    renderCards();
    drawChart();
    window.addEventListener("resize", drawChart);
  </script>
</body>
</html>
"""


def load_latest_haiku(path: Path = ROOT_DIR / "data" / "haiku.jsonl") -> dict | None:
    """Return the newest {timestamp, text} entry from the haiku log, or None."""
    if not path.exists():
        return None
    latest = None
    for line in path.read_text(encoding="utf-8").splitlines():
        try:
            entry = json.loads(line)
        except json.JSONDecodeError:
            continue
        if isinstance(entry, dict) and entry.get("text"):
            latest = entry
    return latest


def haiku_html(entry: dict | None) -> str:
    """Render the latest haiku as a footer block; empty when there is none."""
    if not entry:
        return ""
    when = str(entry.get("timestamp", ""))[:16].replace("T", " ")
    lines = "<br>".join(escape(part) for part in str(entry["text"]).splitlines())
    return f'<footer class="haiku"><p>{lines}</p><span>keepalive haiku, {when} UTC</span></footer>'


HAIKU_CSS = """
    .haiku { margin-top: 24px; padding-top: 16px; border-top: 1px solid var(--border); text-align: center; color: var(--muted); font-style: italic; }
    .haiku p { margin: 0 0 6px; }
    .haiku span { font-size: 0.75rem; font-style: normal; }
"""


def build_dashboard(data_path: Path = DATA_FILE, output_path: Path = OUTPUT_FILE) -> None:
    """Regenerate output_path from data_path and the transcript sidecars."""
    snapshots = load_snapshots(data_path)
    sync_transcripts()
    html_text = render_html(snapshots, load_panels())
    output_path.write_text(html_text, encoding="utf-8")
    print(f"Generated {output_path.name} ({len(snapshots)} snapshots)")


def watch_loop(
    data_path: Path,
    output_path: Path,
    interval: float,
    stop_event: threading.Event,
) -> None:
    """Poll data_path for mtime/size changes and rebuild output_path."""
    last_sig: tuple | None = None
    while not stop_event.is_set():
        if data_path.exists():
            stat = data_path.stat()
            data_sig = (stat.st_mtime_ns, stat.st_size)
        else:
            data_sig = (0, 0)
        sig = (data_sig, activity_signature())
        if sig != last_sig:
            build_dashboard(data_path, output_path)
            last_sig = sig
        stop_event.wait(interval)


def tracker_loop(interval: float, stop_event: threading.Event) -> None:
    """Run tracker.py immediately and then every `interval` seconds."""
    tracker_script = ROOT_DIR / "tracker.py"
    while not stop_event.is_set():
        try:
            result = subprocess.run(
                [sys.executable, str(tracker_script)],
                capture_output=True,
                text=True,
                check=False,
            )
            if result.returncode != 0:
                err = (result.stderr or result.stdout).strip()
                print(f"tracker.py exited {result.returncode}: {err}", file=sys.stderr)
        except OSError as exc:
            print(f"Failed to run tracker.py: {exc}", file=sys.stderr)
        stop_event.wait(interval)


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="Build, watch, and serve AGY usage dashboard.")
    parser.add_argument("--host", default="127.0.0.1", help="Bind address (default: 127.0.0.1; use 0.0.0.0 for LAN access)")
    parser.add_argument("--port", type=int, default=DEFAULT_PORT, help=f"HTTP port (default: {DEFAULT_PORT}, not 8000)")
    parser.add_argument("--interval", type=float, default=1.0, help="Watch poll interval in seconds (default: 1.0)")
    parser.add_argument("--poll-interval", type=float, default=300.0, help="Tracker poll interval in seconds (default: 300, 0 to disable)")
    parser.add_argument("--once", action="store_true", help="Generate dashboard.html once and exit")
    parser.add_argument("--no-serve", action="store_true", help="Watch and regenerate dashboard.html without starting HTTP server")
    return parser.parse_args()


def main() -> int:
    args = parse_args()
    if args.port == 8000:
        print("Port 8000 is disallowed; use a different port (e.g. 8765).", file=sys.stderr)
        return 1

    if args.once:
        build_dashboard(DATA_FILE, OUTPUT_FILE)
        return 0

    stop_event = threading.Event()
    if args.poll_interval > 0:
        poller = threading.Thread(
            target=tracker_loop,
            args=(args.poll_interval, stop_event),
            daemon=True,
        )
        poller.start()

    if args.no_serve:
        try:
            watch_loop(DATA_FILE, OUTPUT_FILE, args.interval, stop_event)
        except KeyboardInterrupt:
            stop_event.set()
        return 0

    watcher = threading.Thread(
        target=watch_loop,
        args=(DATA_FILE, OUTPUT_FILE, args.interval, stop_event),
        daemon=True,
    )
    watcher.start()

    handler = partial(SimpleHTTPRequestHandler, directory=str(ROOT_DIR))
    server = ThreadingHTTPServer((args.host, args.port), handler)
    print(f"Serving dashboard at http://{args.host}:{args.port}/dashboard.html (watching {DATA_FILE.name})")
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        print("\nShutting down...")
    finally:
        stop_event.set()
        server.server_close()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

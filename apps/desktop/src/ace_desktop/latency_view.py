"""Antwortzeit im HUD (PLAN §9: „P50/P95 im HUD“; §M3: P50 ≤ 1,2 s, P95 ≤ 2,5 s).

Reads what ``voice/latency.py`` writes per answered turn (``data/voice_latency.jsonl``): Ende deines Satzes →
Transkript → Entscheidung → erstes Audio am Server, plus „hörbar“ (Ace-OS meldet den ersten hörbaren Ton,
eigene Zeile je Antwort). Two places show it:

* the **System** window gets one line „Antwortzeit“ (P50/P95 of the last answers, green only when both meet
  the goal) and the button „Antwortzeit-Details“;
* the **Antwortzeit** window: one row per stage with P50, P95 and how many answers.

Honest about what it is: the goal is measured on the server; „hörbar“ adds WebRTC and buffering, but not the
loudspeaker/headset after the PC.
Pure reading; nothing here imports the voice pipeline.
"""

from __future__ import annotations

import json
import statistics
from collections import deque
from pathlib import Path
from typing import Any

LAST = 200  # the newest answers — older ones describe an Ace that no longer exists
GOAL_P50_MS = 1200
GOAL_P95_MS = 2500
MAX_LINE = 2000
TAIL_BYTES = LAST * MAX_LINE  # enough for the newest LAST lines; the file may grow for years
STAGES = (
    ("stt_ms", "Verstehen (Satzende → Text)"),
    ("brain_ms", "Denken (Text → Entscheidung)"),
    ("tts_first_audio_ms", "Stimme (→ erstes Audio)"),
    ("total_ms", "Gesamt (Satzende → erstes Audio)"),
    ("audible_ms", "Hörbar in Ace-OS (Satzende → erster Ton)"),
)


def load(path: Path, last: int = LAST) -> list[dict[str, Any]]:
    """The newest ``last`` well-formed records; broken or oversized lines are skipped, never fatal. Only the
    file's end is read (``TAIL_BYTES``) and a read error means „no measurement“ — the System window with its
    Not-Aus button must never fail because of this log (Codex round 1)."""
    try:
        with path.open("rb") as fh:
            size = fh.seek(0, 2)
            start = max(0, size - TAIL_BYTES)
            fh.seek(start)
            data = fh.read(TAIL_BYTES)
    except OSError:
        return []
    lines = data.decode("utf-8", errors="replace").split("\n")
    if start > 0:
        lines = lines[1:]  # the first line was cut in the middle
    rows: deque[dict[str, Any]] = deque(maxlen=last)
    for line in lines:
        if len(line) > MAX_LINE or not line.strip():
            continue
        try:
            row = json.loads(line)
        except (json.JSONDecodeError, RecursionError):
            continue
        if isinstance(row, dict):
            rows.append(row)
    return list(rows)


def _values(rows: list[dict[str, Any]], key: str) -> list[float]:
    out = []
    for row in rows:
        value = row.get(key)
        if isinstance(value, int | float) and not isinstance(value, bool) and 0 <= value < 600_000:
            out.append(float(value))
    return sorted(out)


def percentiles(values: list[float]) -> tuple[float, float] | None:
    """(P50, P95) — the same nearest-rank P95 as ``ace voice latency``; None without values."""
    if not values:
        return None
    ordered = sorted(values)
    p95 = ordered[min(len(ordered) - 1, round(0.95 * (len(ordered) - 1)))]
    return float(statistics.median(ordered)), float(p95)


def _seconds(ms: float) -> str:
    return f"{ms / 1000:.1f} s".replace(".", ",")


def system_item(path: Path) -> dict[str, Any]:
    """One line for the System window."""
    rows = load(path)
    total = percentiles(_values(rows, "total_ms"))
    if total is None:
        return {"id": "sys-latency", "title": "Antwortzeit", "detail": "noch keine Messung — sprich mit Ace",
                "chip": {"label": "—", "tone": "neutral"}}  # fmt: skip
    p50, p95 = total
    good = p50 <= GOAL_P50_MS and p95 <= GOAL_P95_MS
    detail = (
        f"P50 {_seconds(p50)} · P95 {_seconds(p95)} (letzte {len(_values(rows, 'total_ms'))} Antworten; "
        f"Ziel ≤ {_seconds(GOAL_P50_MS)} / ≤ {_seconds(GOAL_P95_MS)}, am Server gemessen)"
    )
    chip = {"label": "im Ziel" if good else "zu langsam", "tone": "ok" if good else "warn"}
    return {"id": "sys-latency", "title": "Antwortzeit", "detail": detail[:300], "chip": chip}


def latency_window(path: Path) -> dict[str, Any]:
    rows = load(path)
    table = []
    for key, label in STAGES:
        values = _values(rows, key)
        pair = percentiles(values)
        table.append(
            {
                "stufe": label,
                "p50": _seconds(pair[0]) if pair else "—",
                "p95": _seconds(pair[1]) if pair else "—",
                "n": str(len(values)),
            }
        )
    engines = sorted({str(r.get("engine"))[:20] for r in rows if r.get("engine")})
    note = f" · Stimmen: {', '.join(engines)}" if engines else ""
    answers = len(_values(rows, "total_ms"))  # the „hörbar“ lines are not extra answers
    return {
        "id": "app-latency",
        "type": "table",
        "title": f"Antwortzeit — letzte {answers} Antworten (Ziel P50 ≤ 1,2 s, P95 ≤ 2,5 s){note}"[:200],
        "workspace": "system",
        "monitor": "os",
        "data": {
            "columns": [
                {"key": "stufe", "label": "Stufe"},
                {"key": "p50", "label": "P50"},
                {"key": "p95", "label": "P95"},
                {"key": "n", "label": "Antworten"},
            ],
            "rows": table if rows else [],
            "empty_text": "Noch keine Messung — sprich mit Ace (gemessen am Server, ohne Lautsprecher).",
        },
        "actions": [{"id": "refresh", "label_de": "Aktualisieren"}],
    }

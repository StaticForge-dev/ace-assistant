"""Daily shop content package (M6f, ex Scheduled Task ``shop-marketing`` — PLAN §14 "alte Tasks ziehen um").

Every day (``config/marketing.yaml``, PC on) Ace puts two ready short-video pieces for the shop into
``Shopify/marketing/ausgabe/<YYYY-MM-DD>/``: ``PLAN.md`` (overview + copy-paste captions), ``01-skript.md``,
``02-skript.md``, a hook cover per piece (Noah's own ``marketing/tools/social.py``) and on Mondays
``WOCHE.md``; one line per piece in ``marketing/LOG.md``. **Nothing is posted** — Noah uploads (or plans
the clip in Ace's content window, M6d).

Same split as the Brain-Keeper: the Claude subscription CLI writes text only (no tools at all, strict JSON);
Ace's code checks it (two pieces, one shows something, known cover themes, short hooks, the profit-promise
filter from M6d flags a piece "⚠ prüfen") and writes the folder — complete or not at all, never over the
old task's folder for the same day. One package per day (journal), retried at most three times.
"""

from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
import sys
import threading
import time
import uuid
from collections.abc import Callable
from dataclasses import dataclass
from datetime import date, timedelta
from pathlib import Path
from typing import Any

from ace_core.social import _BANNED
from ace_kernel.clock import Clock, from_wire, system_clock, to_wire
from ace_kernel.db import Database

from .brain_keeper import BERLIN, BrainError, _kill_tree, _line, clean_body, popen_run
from .brain_keeper import Researcher as _CliRunner  # its kill-switch-aware CLI child process
from .limits import LOGGED_OUT, claude_path, logged_out
from .order_folders import append_log

MODEL = "sonnet"
TIMEOUT_S = 600.0
STALE = timedelta(minutes=30)
RETRY_AFTER = timedelta(hours=1)
MAX_ATTEMPTS = 3
THEMES = ("web", "trading", "content", "freelance", "studio")
PLATFORMS = ("tiktok", "instagram", "youtube")
_RUN_LOCK = threading.Lock()
_CREATE_NO_WINDOW = 0x08000000 if sys.platform == "win32" else 0
_JSON_BLOCK = re.compile(r"\{.*\}", re.S)
_SCHEMA = """
CREATE TABLE IF NOT EXISTS marketing_runs (
    day TEXT PRIMARY KEY, state TEXT NOT NULL, lease TEXT NOT NULL, attempts INTEGER NOT NULL,
    started_at TEXT NOT NULL, finished_at TEXT, content TEXT NOT NULL DEFAULT '',
    note TEXT NOT NULL DEFAULT '');
"""
BRAIN_PAGES = (
    ("concepts/Hook-Bibliothek.md", 4000),
    ("concepts/Video-Skript-Vorlage.md", 3000),
    ("concepts/Content-Vermeiden (Shadowban-Guardrails).md", 3000),
)

SYSTEM = """Du schreibst für Noah (Shop „Example Studio“: Website-Templates, Trading-Tools, Content- und
Freelancer-Kits, Dienstleistungen) das heutige Kurzvideo-Paket. Du hast keine Werkzeuge. Du postest nichts und
schreibst nie, etwas sei veröffentlicht — Noah lädt hoch.

HARTE GRENZEN: keine Gewinn- oder Renditeversprechen („so verdienst du X Euro“), keine erfundenen Zahlen,
Referenzen, Kundenstimmen oder Erfolge (hat Noah keine: Prozess-Inhalte „so baue ich das“), keine Heils-
versprechen zu Aussehen/Ernährung/Gesundheit, kein Clickbait ohne Einlösung. Prüfe gegen die Shadowban-
Guardrails unten. Fällt dir zu einem Produkt nur Werbliches ein, nimm ein anderes.
TON: Deutsch, direkt, ohne Marketing-Sprech, wie Noah redet. Kurze Sätze, keine Ausrufezeichen-Ketten.

Antworte AUSSCHLIESSLICH mit einem JSON-Objekt:
{"pieces": [ZWEI Objekte {"produkt": "<Name (SKU, Preis)>", "format": "<Talking Head|Bildschirmaufnahme|Liste|
 Storytime|Vorher-Nachher|Tutorial>", "hook_formel": "<Formel>", "zeigt": true|false,
 "hook": "<Cover-Text, max. 6 Wörter>", "sub": "<Unterzeile, max. 8 Wörter>",
 "thema": "web|trading|content|freelance|studio", "label": "<Produktname kurz>",
 "skript": "<Markdown: **Hook (0–3s)**, **Schleife (3–7s)**, **Inhalt (7–22s)**, **Abschluss (22–30s)** —
 je Satz, *Text im Bild*, *Was gezeigt wird*>",
 "captions": {"tiktok": "...", "instagram": "...", "youtube": "..."}, "hashtags": ["5–8 Stück"]}],
 "woche": ["nur wenn verlangt: 5 Themen, je ein Satz"]}
"""


class MarketingError(RuntimeError):
    """German, goes to Noah as is — never model output."""


@dataclass(frozen=True)
class MarketingSettings:
    hour: int


def load_marketing_settings(path: Path) -> MarketingSettings | None:
    import yaml

    try:
        data = yaml.safe_load(path.read_text("utf-8")) or {}
    except FileNotFoundError:
        return None
    if not isinstance(data, dict) or data.get("enabled") is not True:
        return None
    hour = data.get("hour", 9)
    if not isinstance(hour, int) or not 0 <= hour <= 23:
        raise ValueError("config/marketing.yaml: hour 0–23")
    return MarketingSettings(hour=hour)


# --- the answer ---------------------------------------------------------------------------------------------
@dataclass(frozen=True)
class Piece:
    produkt: str
    format: str
    hook_formel: str
    zeigt: bool
    hook: str
    sub: str
    thema: str
    label: str
    skript: str
    captions: dict[str, str]
    hashtags: list[str]
    warning: str


def _words(text: str, most: int) -> str:
    return " ".join(text.split()[:most])


def parse_package(text: str, monday: bool) -> tuple[list[Piece], list[str]]:
    match = _JSON_BLOCK.search(text)
    if match is None:
        raise MarketingError("Antwort ohne JSON.")
    try:
        data = json.loads(match.group(0))
    except json.JSONDecodeError:
        raise MarketingError("Antwort ist kein gültiges JSON.") from None
    raw = data.get("pieces") if isinstance(data, dict) else None
    if not isinstance(raw, list) or len(raw) != 2 or not all(isinstance(p, dict) for p in raw):
        raise MarketingError("Antwort hat nicht genau zwei Stücke.")
    pieces = []
    try:
        for p in raw:
            captions = {k: _line(str((p.get("captions") or {}).get(k, "")), 2200) for k in PLATFORMS}
            tags = [re.sub(r"[^\wäöüß]", "", str(t)) for t in (p.get("hashtags") or [])][:8]
            tags = [t for t in tags if t][:8]
            piece = Piece(
                produkt=_line(str(p.get("produkt", "")), 120),
                format=_line(str(p.get("format", "")), 60),
                hook_formel=_line(str(p.get("hook_formel", "")), 60),
                zeigt=p.get("zeigt") is True,
                hook=_words(_line(str(p.get("hook", "")), 60), 6),
                sub=_words(_line(str(p.get("sub", "")), 80), 8),
                thema=str(p.get("thema", "")),
                label=_line(str(p.get("label", "")), 40),
                skript=clean_body(str(p.get("skript", "")))[:6000],
                captions=captions,
                hashtags=tags,
                warning="",
            )
            if piece.thema not in THEMES or not piece.hook or not piece.produkt or len(piece.skript) < 200:
                raise MarketingError("Ein Stück ist unvollständig.")
            if not all(captions.values()) or len(tags) < 3:
                raise MarketingError("Captions oder Hashtags fehlen.")
            text_all = " ".join([piece.hook, piece.sub, piece.skript, *captions.values(), *tags])
            if found := _BANNED.search(text_all):
                piece = Piece(**{**piece.__dict__, "warning": f"gesperrtes Wort „{found.group(0)}“"})
            pieces.append(piece)
    except BrainError as exc:
        raise MarketingError(str(exc)) from None
    if not any(p.zeigt for p in pieces):
        raise MarketingError("Keins der Stücke zeigt etwas (Bildschirmaufnahme/Vorher-Nachher).")
    week: list[str] = []
    if monday:
        week = [_line(str(w), 200) for w in (data.get("woche") or [])][:5]
        if len(week) != 5:
            raise MarketingError("Montags braucht es 5 Wochen-Themen.")
    return pieces, week


# --- the files ----------------------------------------------------------------------------------------------
def piece_text(n: int, p: Piece) -> str:
    caps = "\n\n".join(f"**{k.capitalize() if k != 'youtube' else 'YouTube Shorts'}**\n```\n{v}\n```"
                       for k, v in p.captions.items())  # fmt: skip
    warn = f"> [!warning] Prüfen: {p.warning} — so nicht posten.\n\n" if p.warning else ""
    return (
        f"# Stück {n} — {p.label or p.produkt}\n\n{warn}"
        f"**Produkt:** {p.produkt}\n**Format:** {p.format}{' (zeigt etwas)' if p.zeigt else ''}\n"
        f"**Hook-Formel:** {p.hook_formel}\n\n---\n\n## Skript (Vier-Block-Skelett)\n\n{p.skript}\n\n---\n\n"
        f"## Captions\n\n{caps}\n\n**Hashtags:** {' '.join('#' + t for t in p.hashtags)}\n\n"
        "*Von Ace geschrieben (Claude-Abo), nicht gepostet — Noah lädt hoch.*\n"
    )


def plan_text(day: str, pieces: list[Piece], covers: list[bool]) -> str:
    rows = "\n".join(
        f"| {n} | {p.produkt} | {p.format} | {p.hook_formel} | {'✅' if p.zeigt else '—'} |"
        f"{' ⚠ ' + p.warning if p.warning else ''}"
        for n, p in enumerate(pieces, 1)
    )
    blocks = []
    for n, (p, cover) in enumerate(zip(pieces, covers, strict=True), 1):
        tags = " ".join("#" + t for t in p.hashtags)
        caps = "\n\n".join(f"### Copy-Paste — {k.capitalize() if k != 'youtube' else 'YouTube Shorts'}\n"
                           f"```\n{v} {tags}\n```" for k, v in p.captions.items())  # fmt: skip
        cover_link = (
            f"[{n:02d}-cover.jpg]({n:02d}-cover.jpg)" if cover else "Cover fehlt (Werkzeug lief nicht)"
        )
        blocks.append(
            f"## Stück {n} — {p.label or p.produkt}\n\n**Datei:** [{n:02d}-skript.md]({n:02d}-skript.md) · "
            f"**Cover:** {cover_link}\n\n**Hook:** „{p.hook}“\n\n{caps}\n"
        )
    return (
        f"# Content-Paket — {day}\n\nZwei Stücke Shop-Content (Nebenlinie, ~2 Trading : 1 Shop). Von Ace, "
        "nichts gepostet.\n\n| # | Produkt | Format | Hook-Formel | Zeigt was? |\n|---|---|---|---|---|\n"
        f"{rows}\n\n---\n\n" + "\n---\n\n".join(blocks)
    )


def make_cover(
    tool: Path, p: Piece, out: Path, go: Callable[[], bool] = lambda: True, timeout: float = 90.0
) -> bool:
    """Noah's own cover tool (story format). False when it is missing or fails — the package still counts.
    The kill switch / shutdown end it at once (with its children)."""
    python = shutil.which("py") or shutil.which("python")
    if python is None or not tool.is_file():
        return False
    argv = [python, str(tool), "--hook", p.hook, "--sub", p.sub, "--thema", p.thema, "--format", "story",
            "--label", p.label or p.produkt[:30], "--out", str(out)]  # fmt: skip
    try:
        proc = popen_run(
            argv, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, cwd=tool.parent,
            creationflags=_CREATE_NO_WINDOW,
        )  # fmt: skip
    except OSError:
        return False
    deadline = time.monotonic() + timeout
    while proc.poll() is None:
        if not go() or time.monotonic() > deadline:
            _kill_tree(proc)
            proc.wait(5)
            if not go():
                raise MarketingError("Abgebrochen.")
            return False
        time.sleep(0.2)
    return proc.returncode == 0 and out.is_file()


class MarketingDesk:
    def __init__(
        self,
        *,
        root: Path,
        vault: Any,
        db: Database,
        router: Any,
        killswitch: Any,
        clock: Clock = system_clock,
        runner: Any = None,
        cover: Callable[..., bool] = make_cover,
        hour: int = 9,
    ) -> None:
        self._root = Path(os.path.abspath(root))
        self._vault = vault
        self._db = db
        db.script(_SCHEMA)
        self._router = router
        self._kill = killswitch
        self._clock = clock
        self._runner = runner
        self._cover = cover
        self.hour = hour

    def _dir(self) -> Path:
        base = self._root / "marketing"
        out = base / "ausgabe"
        for part in (self._root, base, out):
            if part.is_symlink() or part.is_junction() or not part.is_dir():
                raise MarketingError("Marketing-Ordner nicht gefunden oder umgeleitet (config/paths.yaml).")
        return base

    def _claim(self, day: str) -> tuple[str, str] | None:
        now, lease = self._clock(), uuid.uuid4().hex
        with self._db.transaction() as conn:
            row = conn.execute("SELECT * FROM marketing_runs WHERE day=?", (day,)).fetchone()
            if row is None:
                conn.execute(
                    "INSERT INTO marketing_runs (day, state, lease, attempts, started_at) VALUES (?,?,?,1,?)",
                    (day, "running", lease, to_wire(now)),
                )
                return lease, "running"
            age = now - from_wire(row["started_at"])
            if row["state"] in ("done", "skipped") or (
                row["attempts"] >= MAX_ATTEMPTS and row["note"] != LOGGED_OUT
            ):
                return None
            if (row["state"] != "failed" and age < STALE) or (row["state"] == "failed" and age < RETRY_AFTER):
                return None
            state = "writing" if row["content"] else "running"  # never generate twice
            conn.execute(
                "UPDATE marketing_runs SET state=?, lease=?, attempts=attempts+1, started_at=? WHERE day=?",
                (state, lease, to_wire(now), day),
            )
            return lease, state

    def _mark(self, day: str, lease: str, state: str, **fields: str) -> None:
        sets = "".join(f", {k}=?" for k in fields)
        with self._db.transaction() as conn:
            conn.execute(
                f"UPDATE marketing_runs SET state=?, finished_at=?{sets} WHERE day=? AND lease=?",  # noqa: S608
                (state, to_wire(self._clock()), *fields.values(), day, lease),
            )

    def _prompt(self, today: date, base: Path) -> str:
        log = (base / "LOG.md").read_text("utf-8") if (base / "LOG.md").is_file() else ""
        since = (today - timedelta(days=14)).isoformat()
        recent = [line for line in log.splitlines() if line.startswith("## ") and line[3:13] >= since]
        prices = self._root / "PREISE.md"
        catalog = prices.read_text("utf-8")[:6000] if prices.is_file() else "(fehlt)"
        brain = ""
        for rel, limit in BRAIN_PAGES:
            text = self._vault.read(rel) if self._vault is not None else None
            if text:
                brain += f'\n<seite name="{Path(rel).stem}">\n{text[:limit]}\n</seite>\n'
        week = "\nHeute ist Montag: fülle zusätzlich \"woche\" mit 5 Themen (2 Trading : 1 Shop).\n" \
            if today.weekday() == 0 else "\nLass \"woche\" leer.\n"  # fmt: skip
        return (
            f"Heute ist {today.isoformat()}. Wähle ZWEI Stücke, deren Produkt in den letzten 14 Tagen "
            f"NICHT dran "
            "war (Log unten), rotiere Produkt, Format und Hook-Formel. Mindestens eins muss etwas ZEIGEN "
            f"(Bildschirmaufnahme oder Vorher-Nachher).{week}\n"
            f"<log_letzte_14_tage>\n{chr(10).join(recent) or '(leer)'}\n</log_letzte_14_tage>\n\n"
            f"<produkte_und_preise>\n{catalog}\n</produkte_und_preise>\n\n<brain>{brain}</brain>\n\n"
            "Gib jetzt nur das JSON-Objekt aus."
        )

    def _write(
        self, base: Path, day: str, pieces: list[Piece], week: list[str], go: Callable[[], bool]
    ) -> list[bool]:
        out = base / "ausgabe"
        final = out / day
        tmp = out / f".ace-{day}-{uuid.uuid4().hex[:8]}"
        tmp.mkdir()
        try:
            covers = []
            for n, p in enumerate(pieces, 1):
                (tmp / f"{n:02d}-skript.md").write_text(piece_text(n, p), "utf-8", newline="\n")
                self._kill.ensure_allowed()
                cover = tmp / f"{n:02d}-cover.jpg"
                covers.append(self._cover(base / "tools" / "social.py", p, cover, self._go(go)))
            (tmp / "PLAN.md").write_text(plan_text(day, pieces, covers), "utf-8", newline="\n")
            if week:
                lines = "\n".join(f"{i}. {w}" for i, w in enumerate(week, 1))
                (tmp / "WOCHE.md").write_text(f"# Woche ab {day}\n\n{lines}\n", "utf-8", newline="\n")
            self._kill.ensure_allowed()
            os.rename(tmp, final)  # never onto the old task's folder
        finally:
            if tmp.exists():
                shutil.rmtree(tmp, ignore_errors=True)
        return covers

    def _go(self, go: Callable[[], bool]) -> Callable[[], bool]:
        return lambda: go() and not self._kill.is_set()

    def run_day(self, should_continue: Callable[[], bool] = lambda: True) -> list[str] | None:
        if not _RUN_LOCK.acquire(blocking=False):
            return None
        try:
            return self._run(should_continue)
        finally:
            _RUN_LOCK.release()

    def _run(self, go: Callable[[], bool]) -> list[str]:
        base = self._dir()
        today = self._clock().astimezone(BERLIN).date()
        day = today.isoformat()
        if (base / "ausgabe" / day).exists():
            return []
        claim = self._claim(day)
        if claim is None:
            return []
        lease, state = claim
        try:
            if state == "running":
                if self._router is None or not self._router.allowed("claude_cli", "personal"):
                    raise MarketingError("Das Claude-Abo ist dafür nicht freigegeben (providers.yaml).")
                cli = _CliRunner(router=self._router, runner=self._runner, timeout_s=TIMEOUT_S)
                exe = claude_path() if self._runner is None else "claude"
                if exe is None:
                    raise MarketingError("claude-CLI nicht installiert.")
                argv = [exe, "-p", "--model", MODEL, "--setting-sources", "", "--strict-mcp-config",
                        "--mcp-config", '{"mcpServers":{}}', "--tools", "", "--no-session-persistence",
                        "--system-prompt", SYSTEM, "--output-format", "json"]  # fmt: skip
                stdout = cli._run(argv, self._prompt(today, base), go)
                try:
                    event = json.loads(stdout.strip().splitlines()[-1])
                except (json.JSONDecodeError, IndexError):
                    raise MarketingError("Die claude-CLI lieferte kein lesbares Ergebnis.") from None
                if isinstance(event, dict) and event.get("is_error") and logged_out(str(event.get("result"))):
                    raise MarketingError(LOGGED_OUT)
                if not isinstance(event, dict) or event.get("is_error"):
                    raise MarketingError("Claude meldet einen Fehler oder ein Nutzungslimit.")
                answer = str(event.get("result") or "")
                parse_package(answer, today.weekday() == 0)  # checked before it is kept
                self._mark(day, lease, "writing", content=answer)
            row = self._db.query("SELECT content FROM marketing_runs WHERE day=?", (day,))[0]
            pieces, week = parse_package(row["content"], today.weekday() == 0)
            if not go():
                raise MarketingError("Abgebrochen.")
            self._kill.ensure_allowed()
            try:
                covers = self._write(base, day, pieces, week, go)
            except FileExistsError:
                self._mark(day, lease, "skipped", note="Ordner gab es schon")
                return []
            self._mark(day, lease, "done")  # the folder is there: never a second package today
            append_log(base / "LOG.md", "".join(
                f"## {day} | {p.label or p.produkt} | {p.format} | {p.hook_formel} | "
                f"{'⚠ prüfen' if p.warning else 'bereit'} (Ace)\n" for p in pieces
            ))  # fmt: skip
            missing = "" if all(covers) else " (Cover fehlt)"
            return [f"Content-Paket {day} liegt bereit — zwei Stücke{missing}, nichts gepostet."]
        except Exception as exc:  # noqa: BLE001 — journal it; a later round retries (max. 3 tries)
            text = str(exc) if isinstance(exc, MarketingError | BrainError) else type(exc).__name__
            self._mark(day, lease, "failed", note=text[:200])
            return [f"Content-Paket: fehlgeschlagen ({text[:120]})"]

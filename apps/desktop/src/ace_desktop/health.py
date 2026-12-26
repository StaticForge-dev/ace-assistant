"""What must never fail quietly: every failure here has a graceful fallback, so nothing
looked broken, and that is why it stayed unseen. The core's pause stood still for twelve days, the
logged-out ``claude`` CLI stopped Brain, Aufträge and mail, a refused ElevenLabs key turned the voice into
Edge for eleven days. Each check says in one sentence what is wrong and what helps, or None;
``services.HealthClock`` tells Noah. Only names of problems, no content: this goes to voice and Telegram too.
"""

from __future__ import annotations

import json
import subprocess
import sys
import time
from collections.abc import Callable
from datetime import datetime
from pathlib import Path
from typing import Any

from loguru import logger

from .limits import claude_path
from .voice import tts

Check = Callable[[], "str | None"]


def claude_login(run: Callable[..., Any] = subprocess.run, *, unknown: str | None = None) -> str | None:
    """The subscription CLI's own word; no answer at all says nothing about the login (→ ``unknown``)."""
    exe = claude_path()
    if exe is None:
        return "Die Claude-CLI fehlt. Brain, Aufträge und Mail stehen."
    try:
        done = run(
            [exe, "auth", "status"], capture_output=True, text=True, encoding="utf-8", errors="replace",
            timeout=30, creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0), check=False,
        )  # fmt: skip
        logged_in = json.loads(done.stdout).get("loggedIn")
    except (OSError, ValueError, AttributeError, subprocess.TimeoutExpired):
        return unknown
    if logged_in is False:
        return "Claude ist abgemeldet, Brain, Aufträge und Mail stehen. Im Terminal: claude auth login."
    return None if logged_in is True else unknown


def core_pause(epoch: Any) -> str | None:
    """None when this PC is not enrolled at a core, or the core's authorization is fresh."""
    reason = None if epoch is None else epoch.blocks(live=False, actor="system", mutating=True)
    if not reason:
        return None
    fix = " Das behebt das Ausrollen auf den Server: sag Claude „ausrollen“." if "Policy" in reason else ""
    if "nicht erreichbar" in reason:
        fix = (
            " Meist hängt Tailscale: öffne die Tailscale-App (Startmenü), dann verbindet Ace sich von selbst."
        )
    return f"Selbstständige Arbeit pausiert: {reason}.{fix}"


def voice_refused() -> str | None:
    if "elevenlabs" in tts.REFUSED:
        return "ElevenLabs lehnt ab, ich spreche mit der Ersatz-Stimme. Bitte den Schlüssel prüfen."
    return None


def stt_fallback() -> str | None:
    """18.11.: Groq refused or failing — Ace still understands (local Whisper), only ~2 s slower, so nobody
    would see it."""
    from .voice import stt

    if "groq" in stt.REFUSED:
        return (
            "Groq lehnt ab, ich verstehe dich mit dem langsameren lokalen Modell. "
            "Bitte den Groq-Schlüssel prüfen."
        )
    tries = list(stt.CLOUD_TRIES)
    misses = tries.count(False)
    if len(tries) >= 6 and misses * 2 >= len(tries):
        return (f"Groq versteht dich oft nicht ({misses} von {len(tries)} Sätzen), ich höre lokal nach — "
                "meine Antworten kommen dadurch etwa 2 Sekunden später.")  # fmt: skip
    return None


def question_loops(now: Any = None) -> str | None:
    """18.12.: Ace asked again what Noah had already answered (the „Teufelskreis“) — measured, not felt."""
    from datetime import datetime, timedelta

    from .voice import thread

    now = now or datetime.now()
    n = sum(1 for t in thread.REPEATED if now - t < timedelta(hours=24))
    if n >= 2:
        return (f"Ich habe in den letzten 24 Stunden {n}-mal etwas gefragt, das du schon beantwortet hattest "
                "(Gesprächsfaden). Bitte melden, damit ich es behebe.")  # fmt: skip
    return None


def brain_fallback() -> str | None:
    """19.11.: the Claude-API brain failing sentence after sentence (timeouts, 5xx, a rejected request) —
    a weaker brain answers instead, nobody would notice."""
    from .voice import brain

    tries = list(brain.CLAUDE_TRIES)
    misses = tries.count(False)
    if len(tries) >= 4 and misses * 2 >= len(tries):
        return (f"Claude antwortet mir oft nicht ({misses} von {len(tries)} Sätzen), ich antworte mit einem "
                "schwächeren Ersatz-Gehirn. Bitte prüfen lassen.")  # fmt: skip
    return None


def sounds_refused() -> str | None:
    """Noah 12.11.: video sound effects — without them a video quietly has only the voice."""
    from .video_gen import SOUNDS_REFUSED

    names = (("sounds", "Sound Effects"), ("music", "Music"))
    missing = [name for key, name in names if key in SOUNDS_REFUSED]
    if missing:
        return (f"ElevenLabs verweigert für Videos: {' und '.join(missing)}. "
                "Im ElevenLabs-Schlüssel diese Berechtigung freischalten.")  # fmt: skip
    return None


CREDITS_EVERY_S = 6 * 3600.0  # the plan's balance changes slowly; one read-only call every 6 hours
_credits: dict[str, Any] = {"at": None, "said": None}


def video_credits(
    now: Callable[[], float] = time.monotonic, read: Callable[[str], Any] | None = None
) -> str | None:
    """Audit 7.02: a video costs ~3,600 ElevenLabs credits — when they run out, voice and sounds turn quietly
    into the stand-in voice. Told before that happens; unknown balance (no "User: Read") says nothing."""
    if _credits["at"] is not None and now() - _credits["at"] < CREDITS_EVERY_S:
        return _credits["said"]
    from .video_gen import VIDEO_CREDITS, eleven_credits, eleven_ready

    key = eleven_ready()
    info = (read or eleven_credits)(key) if key else None
    said = None
    if info is not None:
        used, limit, reset = info
        left = max(0, limit - used)
        if left < VIDEO_CREDITS:
            try:
                until = f" Neues Guthaben ab {datetime.fromtimestamp(reset):%d.%m.}." if reset else ""
            except (OverflowError, OSError, ValueError):
                until = ""
            said = (f"ElevenLabs-Guthaben fast leer: noch {left} Credits, ein Video braucht etwa 3.600 — "
                    f"Stimme und Geräusche fallen sonst auf die Ersatz-Stimme zurück.{until}")  # fmt: skip
    _credits.update(at=now(), said=said)
    return said


def snapshot_refused() -> str | None:
    """20.11.: the core refused every Brain snapshot for three days (its rules were older than the PC's) —
    Telegram at PC-off answered from a stale Brain and nobody knew."""
    from . import brain_snapshot

    if brain_snapshot.OUTDATED:
        return (
            "Der Server hat einen älteren Stand und nimmt mein Brain nicht an. "
            "Er braucht ein Update („ausrollen“)."
        )
    if brain_snapshot.INCOMPLETE:
        return (
            "Eine Brain-Seite ist gerade nicht lesbar — der Server behält deshalb sein älteres Brain. "
            "Details im Log (Brain-Snapshot)."
        )
    return None


def trading_config(path: Any = None) -> str | None:
    """22.11.: trading.yaml is read live, the code only at start — a new market in both left the running Ace
    refusing the file, the scanner stopped every minute, only the log knew. Checked with THIS process's
    code."""
    try:
        from ace_core.trading import load_trading_config

        from .paths import repo_root

        path = path or repo_root() / "config" / "trading.yaml"
        if not path.is_file():
            return None  # no trading set up: nothing stands
        load_trading_config(path)
    except Exception:  # noqa: BLE001 — any reason: scanner, arena and paper trades stand still
        return (
            "Meine Trading-Einstellungen lassen sich nicht lesen — Scanner und Arena stehen. "
            "Meist hilft ein Neustart von Ace, sonst ist trading.yaml kaputt."
        )
    return None


def trading_rules(vault_root: Any = None, config: Any = None) -> str | None:
    """25.11.: the arena reads Noah's Brain rulebook before every look — a missing, moved or unreadable page
    would leave it trading without his rules, and nothing would say so (Noah's „stille Rückfälle“)."""
    try:
        from . import arena
        from .paths import local_paths, repo_root

        config = config or repo_root() / "config" / "trading.yaml"
        vault_root = vault_root or local_paths().get("vault")
        if not config.is_file() or vault_root is None or not (vault_root / "wiki").is_dir():
            return None  # no trading or no Brain set up: nothing is missing
        if arena.brain_rules(vault_root)():
            return None
    except Exception:  # noqa: BLE001 — unreadable counts as missing
        pass
    return (
        "Mein Trading-Regelwerk im Brain fehlt oder ist nicht lesbar "
        "(wiki/concepts/Trading-Regelwerk (Arena).md) — die Arena tradet gerade ohne deine Regeln."
    )


def vision_unbilled() -> str | None:
    """23.11.: a picture sent to the Claude API came back without a bill — its eyes-fallback is off."""
    from . import vision

    fallback = vision.API_FALLBACK
    if fallback is None or not fallback.unbilled:
        return None
    return (
        "Ein Bild an die Claude-API kam ohne Abrechnung zurück. Wenn das Abo im Limit ist, sehe ich den "
        "Bildschirm erst nach einem Neustart wieder."
    )


REVIEW_WARN_DAYS = 7


def provider_reviews(path: Any = None, today: Any = None) -> str | None:
    """2.12.: providers.yaml blocks a provider the day after its review_by (fail-closed, on purpose) — 13.12.
    the brain, Groq and Edge would all have gone quiet at once, nothing saying why."""
    from datetime import date

    from ace_kernel.config import load_providers

    from .paths import repo_root

    try:
        entries = load_providers(path or repo_root() / "config" / "providers.yaml").entries
    except Exception:  # noqa: BLE001 — an unreadable file blocks everything; the router logs that itself
        return None
    today = today or date.today()
    due = {n: e.review_by for n, e in entries.items() if (e.review_by - today).days <= REVIEW_WARN_DAYS}
    if not due:
        return None
    parts = []  # every due date, so an old expired entry never hides the next deadline (Codex r1)
    for day in sorted(set(due.values())):
        names = ", ".join(sorted(n for n, d in due.items() if d == day))
        parts.append(f"{names} ({'abgelaufen' if day < today else f'bis {day:%d.%m.}'})")
    return (
        f"Anbieter-Freigaben in providers.yaml laufen ab: {'; '.join(parts)} — danach gesperrt. "
        "Sag Claude im Dev-Chat „Anbieter-Freigaben verlängern“."
    )


_TS_DIR = Path(r"C:\Program Files\Tailscale")
_TASKLIST = Path(r"C:\Windows\System32\tasklist.exe")
_EXPLORER = Path(r"C:\Windows\explorer.exe")
_TS_STARTED = {"done": False}


def tailscale_stuck(
    run: Callable[..., Any] = subprocess.run, start: Callable[..., Any] = subprocess.Popen
) -> str | None:
    """11./12.12.: after the PC was off Tailscale hung („NoState“) — core link, backup and snapshot stopped
    until the Tailscale app was opened. Ace opens it itself, once per hang (as Noah did by hand); a sentence
    only when that cannot help or the service wants a login."""
    exe, app = _TS_DIR / "tailscale.exe", _TS_DIR / "tailscale-ipn.exe"
    if sys.platform != "win32" or not exe.is_file():
        return None
    flags = getattr(subprocess, "CREATE_NO_WINDOW", 0)
    try:
        done = run([str(exe), "status", "--json"], capture_output=True, text=True, encoding="utf-8",
                   errors="replace", timeout=20, creationflags=flags, check=False)  # fmt: skip
        state = json.loads(done.stdout).get("BackendState")
    except (OSError, ValueError, AttributeError, subprocess.TimeoutExpired):
        return None  # no answer says nothing
    if state == "Running":
        _TS_STARTED["done"] = False
        return None
    if state == "NeedsLogin":
        return (
            "Tailscale ist abgemeldet, der Server ist nicht erreichbar. Bitte in der Tailscale-App anmelden."
        )
    if state not in ("NoState", "Starting"):
        return None
    stuck = "Tailscale hängt, der Server ist nicht erreichbar. Bitte Tailscale beenden und neu öffnen."
    if _TS_STARTED["done"] or not app.is_file() or not _EXPLORER.is_file() or not _TASKLIST.is_file():
        return stuck
    try:
        listed = run(
            [str(_TASKLIST), "/FI", "IMAGENAME eq tailscale-ipn.exe", "/FO", "CSV", "/NH"],
            capture_output=True,
            text=True,
            timeout=20,
            creationflags=flags,
            check=False,
        )
    except (OSError, subprocess.TimeoutExpired):
        return stuck  # cannot look → never start a second copy, but say it
    if listed.returncode != 0:
        return stuck
    if "tailscale-ipn.exe" in listed.stdout.lower():
        return stuck
    _TS_STARTED["done"] = True  # before the start: a failing start is not retried every round
    try:
        start([str(_EXPLORER), str(app)], creationflags=flags)
    except OSError:
        return stuck
    logger.warning("Tailscale hing — Tailscale-App gestartet")
    return None


def checks(epoch: Any) -> dict[str, Check]:
    return {"claude": claude_login, "core": lambda: core_pause(epoch), "voice": voice_refused,
            "tailscale": tailscale_stuck,
            "vision": vision_unbilled,
            "stt": stt_fallback, "brain": brain_fallback, "loops": question_loops, "sounds": sounds_refused,
            "credits": video_credits, "snapshot": snapshot_refused,
            "trading": trading_config, "trading_rules": trading_rules,
            "providers": provider_reviews}  # fmt: skip

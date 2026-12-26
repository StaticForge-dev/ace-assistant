"""`ace doctor` — shows at a glance what is missing and what Noah can do next.

Idea ported from Ace 1 (``C:/Ace/ace/doctor.py``): every red line names the next step. Runs
without starting Ace and never prints secret values. Missing keys never block — the service
just shows "nicht verbunden" (PLAN §16). ``--deep`` additionally runs the CLI smoke tests
(ADR 0002) and parses ``claude mcp list`` (PLAN §13b).
"""

from __future__ import annotations

import json
import re
import shutil
import subprocess
import sys
from collections.abc import Callable, Iterable
from dataclasses import asdict, dataclass
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import TextIO

from . import keys
from .connectors import probe
from .limits import claude_path
from .paths import local_paths, repo_root

OK, WARN, BAD = "ok", "warn", "bad"
_MARK = {OK: "  ok  ", WARN: " hmm  ", BAD: " FEHLT"}
MANIFEST_MAX_AGE = timedelta(hours=24)
SMOKE_PROMPT = "Reply with exactly: ok"


@dataclass(frozen=True)
class Finding:
    area: str
    status: str
    text: str
    hint: str = ""


Check = Callable[[], list[Finding]]


# --- Werkzeuge ---------------------------------------------------------------


@dataclass(frozen=True)
class _Tool:
    exe: str
    label: str
    version_args: tuple[str, ...]
    when_missing: str
    hint: str
    min_major: int | None = None


_TOOLS = (
    _Tool("uv", "uv", ("--version",), BAD, "winget install astral-sh.uv"),
    _Tool("node", "Node", ("--version",), BAD, "Node 24 installieren (nodejs.org)", 24),
    _Tool("pnpm", "pnpm", ("--version",), BAD, "npm i -g pnpm"),
    _Tool("git", "git", ("--version",), BAD, "winget install Git.Git"),
    _Tool("ffmpeg", "ffmpeg", ("-version",), WARN, "winget install Gyan.FFmpeg — ohne ffmpeg keine Clips"),
    _Tool(
        "claude",
        "Claude CLI",
        ("--version",),
        BAD,
        "Claude Code installieren, dann einmal `claude` einloggen",
    ),
    _Tool("codex", "Codex CLI", ("--version",), BAD, "npm i -g @openai/codex, dann `codex login`"),
)


def _run(args: list[str], stdin: str | None = None, timeout: int = 30) -> subprocess.CompletedProcess[str]:
    # Without input: DEVNULL, never the parent's stdin — inside the voice server (or a piped test host) a CLI
    # waiting on inherited stdin would hang the check until its timeout.
    extra: dict[str, object] = {"input": stdin} if stdin is not None else {"stdin": subprocess.DEVNULL}
    return subprocess.run(
        args, capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=timeout, **extra
    )


def check_tools() -> list[Finding]:
    v = sys.version_info
    new_enough = v >= (3, 13)
    found = [
        Finding(
            "Werkzeuge",
            OK if new_enough else BAD,
            f"Python {v.major}.{v.minor}.{v.micro}",
            "" if new_enough else "Ace braucht Python 3.13 (uv python install 3.13).",
        )
    ]
    for tool in _TOOLS:
        path = shutil.which(tool.exe)
        if not path:
            found.append(Finding("Werkzeuge", tool.when_missing, f"{tool.label} fehlt", tool.hint))
            continue
        try:
            done = _run([path, *tool.version_args])
        except (OSError, subprocess.SubprocessError) as exc:
            found.append(
                Finding("Werkzeuge", tool.when_missing, f"{tool.label} antwortet nicht", str(exc)[:120])
            )
            continue
        if done.returncode != 0:  # a broken install is as good as a missing one (Codex 23.16)
            found.append(
                Finding("Werkzeuge", tool.when_missing, f"{tool.label} startet mit Fehler", tool.hint)
            )
            continue
        lines = (done.stdout or done.stderr).strip().splitlines()
        version = lines[0][:60] if lines else "?"
        major = re.search(r"(\d+)\.", version)
        if tool.min_major is not None and major and int(major.group(1)) < tool.min_major:
            found.append(
                Finding(
                    "Werkzeuge", BAD, f"{tool.label} {version} ist zu alt", f"Mindestens {tool.min_major}."
                )
            )
            continue
        found.append(Finding("Werkzeuge", OK, f"{tool.label}: {version}"))
    return found


# --- Abo-Regel (ADR 0002) ----------------------------------------------------

_BILLING_KEYS = {
    "ANTHROPIC_API_KEY": "claude -p würde pro Token abrechnen statt über dein Abo",
    "ANTHROPIC_AUTH_TOKEN": "claude -p würde über ein fremdes Gateway laufen",
    "OPENAI_API_KEY": "codex exec könnte pro Token abrechnen statt über dein Abo",
}


def check_subscription_rule() -> list[Finding]:
    bad = [
        Finding("Abo-Regel", BAD, f"{name} ist gesetzt", f"{why}. Entfernen (ADR 0002).")
        for name, why in _BILLING_KEYS.items()
        if keys.is_set(name)
    ]
    return bad or [Finding("Abo-Regel", OK, "Claude/Codex laufen nur über deine Abos (ADR 0002)")]


def check_claude_login() -> list[Finding]:
    """A hard crash can log the CLI out (20.11. + 21.11.); the same check Ace announces (health.py)."""
    from .health import claude_login  # lazy: health pulls in the voice package

    if claude_path() is None:
        return []  # check_tools already names the missing CLI
    unknown = "`claude auth status` gab keine klare Antwort"
    problem = claude_login(unknown=unknown)
    if problem == unknown:  # not „ok“: an unclear check never counts as a passed one (Codex 23.17)
        return [
            Finding("Abo-Regel", WARN, "Claude-Anmeldung unklar", f"{unknown} — im Terminal `claude` öffnen")
        ]
    if problem:
        return [Finding("Abo-Regel", BAD, "Claude-CLI nicht angemeldet", problem)]
    return [Finding("Abo-Regel", OK, "Claude-CLI angemeldet")]


# --- Dienste / Schlüssel -----------------------------------------------------


def check_services() -> list[Finding]:
    """Keys as seen on this PC. Core-only keys can only be *staged* here; whether the VPS really
    has them is reported by the core's own doctor (M5), never certified from the PC."""
    found = []
    for service in keys.SERVICES:
        if service.off:
            continue
        missing = keys.missing(service)
        if missing:
            label = f"{service.label_de}: nicht verbunden" + (" (optional)" if service.optional else "")
            found.append(
                Finding(
                    "Dienste",
                    WARN,
                    label,
                    f"Fehlt: {', '.join(missing)} → in .env eintragen, dann `uv run ace keys import`",
                )
            )
        elif "desktop" in service.hosts:
            found.append(Finding("Dienste", OK, f"{service.label_de}: Schlüssel da"))
        else:
            found.append(
                Finding(
                    "Dienste",
                    OK,
                    f"{service.label_de}: Schlüssel für den VPS vorgemerkt",
                    "Ob der VPS ihn hat, prüft dort `ace doctor` (ab M5).",
                )
            )
    return found


# --- Konnektoren --------------------------------------------------------------


def _parse_ts(value: str) -> datetime:
    return datetime.fromisoformat(value.replace("Z", "+00:00"))


def check_connectors(now: datetime | None = None) -> list[Finding]:
    now = now or datetime.now(UTC)
    manifest = probe.load_manifest()
    if manifest is None:
        return [Finding("Konnektoren", WARN, "noch nie geprüft", "`ace connectors probe` ausführen")]
    found = []
    age = now - _parse_ts(manifest["generated_at"])
    if age > MANIFEST_MAX_AGE:
        hours = int(age.total_seconds() // 3600)
        found.append(Finding("Konnektoren", WARN, f"Prüfung ist {hours} h alt", "`ace connectors probe`"))
    active = [e["connector"] for e in manifest["entries"] if e["ok"]]
    if active:
        found.append(Finding("Konnektoren", OK, "aktiv: " + ", ".join(active)))
    for entry in manifest["entries"]:
        if not entry["ok"]:
            found.append(
                Finding(
                    "Konnektoren",
                    WARN,
                    f"{entry['connector']}: deaktiviert ({keys.redact(str(entry['error']))})",
                    "In claude.ai unter Einstellungen → Konnektoren neu verbinden.",
                )
            )
    for entry in manifest.get("not_probed", []):
        found.append(Finding("Konnektoren", WARN, f"{entry['connector']}: nicht prüfbar", entry["reason"]))
    return found


# --- Ordner -----------------------------------------------------------------------

_FOLDERS = {
    "vault": "AI Brain",
    "clipcutter": "ClipCutter",
    "beat_sync_editor": "Beat-Sync-Editor",
    "ace1_reference": "Ace 1 (nur lesen)",
}


def check_folders() -> list[Finding]:
    try:
        paths = local_paths()
    except (OSError, ValueError) as exc:
        return [Finding("Ordner", BAD, "config/paths.yaml unlesbar", str(exc)[:120])]
    found = []
    for key, label in _FOLDERS.items():
        path = paths.get(key)
        if path is not None and path.exists():
            found.append(Finding("Ordner", OK, f"{label}: {path}"))
        else:
            found.append(
                Finding(
                    "Ordner", WARN, f"{label} nicht gefunden", f"Pfad in config/paths.yaml prüfen ({path})"
                )
            )
    if (dest := paths.get("vault_backup")) is not None:  # M10: the Brain's daily ZIP
        zips = sorted(dest.glob("Noah-Vault-*.zip")) if dest.is_dir() else []
        if not zips:
            found.append(
                Finding("Ordner", WARN, "noch keine Vault-Sicherung", f"Ace legt sie stündlich an ({dest})")
            )
        else:
            found.append(_fresh("Ordner", "Vault-Sicherung", zips[-1], "Log: „Vault-Sicherung“"))
    return found


def _fresh(area: str, label: str, newest: Path, hint: str, now: datetime | None = None) -> Finding:
    """A daily backup older than two days means its clock fails — never „ok“ just because a file exists
    (Codex 23.14/23.15)."""
    age = (now or datetime.now(UTC)) - datetime.fromtimestamp(newest.stat().st_mtime, UTC)
    if newest.stat().st_size == 0 or age > timedelta(days=2):
        return Finding(area, WARN, f"{label} veraltet oder leer: {newest.name}", hint)
    return Finding(area, OK, f"{label}: {newest.name}")


def check_core_backup() -> list[Finding]:
    """PLAN §12: the server's daily encrypted backup on the PC (services.CoreBackupClock)."""
    from . import core_backup
    from .paths import data_dir

    data = data_dir()
    if not (data / "link.json").exists():
        return []  # not enrolled: no server, no backup
    if core_backup.identity() is None:
        return [
            Finding(
                "Server", WARN, "keine Server-Sicherung: Backup-Schlüssel fehlt", "Runbook → Server-Sicherung"
            )
        ]
    newest = core_backup.newest(data)
    if newest is None:
        return [Finding("Server", WARN, "noch keine Server-Sicherung", "`ace core-backup pull`")]
    return [
        _fresh("Server", "Server-Sicherung", newest, "Log: „Server-Sicherung“, sonst `ace core-backup pull`")
    ]


def check_plaintext_keys() -> list[Finding]:
    """PLAN §16: keys belong in the Credential Manager — say when some still lie in a file (names only)."""
    from .key_import import plaintext_names

    found = []
    for name, where in (
        (".env", "Klartext in .env"),
        (".env.example", "Werte in .env.example — die Datei ist in Git!"),
    ):
        names = plaintext_names(repo_root() / name)
        if names:
            status = BAD if name == ".env.example" else WARN
            found.append(Finding("Schlüssel", status, f"{len(names)} {where}: {', '.join(names)}"[:160],
                                 "`ace keys import` überführt sie in den Windows-Tresor"))  # fmt: skip
    return found or [Finding("Schlüssel", OK, "keine Schlüssel im Klartext")]


def check_core() -> list[Finding]:
    """PLAN §13: enrolled at the core → is its authorization fresh? (files; the HUD shows the live state)"""
    from ace_kernel.epoch import policy_hash

    from .core_status import status
    from .paths import data_dir, repo_root

    try:
        own = policy_hash(repo_root() / "config" / "policy.yaml")
    except OSError:
        own = None
    core = status(data_dir(), running=False, own_policy=own)
    level = {"ok": OK, "neutral": OK}.get(core.tone, WARN)
    # the files cannot tell whether the running Ace pauses right now — only its own window can (Codex)
    return [Finding("Server", level, core.detail[:160], "Live-Stand: Fenster „System“ → Zeile „Server“")]


def check_skills() -> list[Finding]:
    from .skills import SkillLibrary

    skills, problems = SkillLibrary().load()
    found = [Finding("Abläufe", OK if skills else WARN, f"{len(skills)} Abläufe in skills/ geladen")]
    found += [
        Finding("Abläufe", WARN, f"übersprungen: {p}"[:160], "Format: skills/README.md") for p in problems
    ]
    return found


# --- Tiefe Prüfungen (--deep) -------------------------------------------------


def check_cli_smoke() -> list[Finding]:
    found = []
    claude = claude_path()
    if claude:
        try:
            outer = probe.parse_cli_json(
                _run([claude, "-p", "--output-format", "json"], SMOKE_PROMPT, 180).stdout
            )
            ok = (
                outer is not None
                and not outer.get("is_error")
                and str(outer.get("result", "")).strip() == "ok"
            )
            detail = "" if ok else keys.redact(str((outer or {}).get("result", "keine Antwort")))[:160]
        except (OSError, subprocess.SubprocessError) as exc:
            ok, detail = False, str(exc)[:160]
        found.append(
            Finding("CLI", OK, "claude -p antwortet")
            if ok
            else Finding(
                "CLI", BAD, "claude -p antwortet nicht", detail or "`claude` einmal interaktiv einloggen"
            )
        )
    codex = shutil.which("codex")
    if codex:
        try:
            done = _run(
                [codex, "exec", "--sandbox", "read-only", "--skip-git-repo-check", "-"], SMOKE_PROMPT, 240
            )
            ok = done.returncode == 0 and "ok" in done.stdout.strip().splitlines()[-1:]
            detail = "" if ok else keys.redact((done.stderr or done.stdout).strip())[-160:]
        except (OSError, subprocess.SubprocessError) as exc:
            ok, detail = False, str(exc)[:160]
        found.append(
            Finding("CLI", OK, "codex exec antwortet")
            if ok
            else Finding("CLI", BAD, "codex exec antwortet nicht", detail or "`codex login` ausführen")
        )
    return found


def parse_mcp_list(output: str) -> list[tuple[str, str]]:
    """``claude mcp list`` lines → (name, state) with state ok | login | broken."""
    servers = []
    for line in output.splitlines():
        if ": " not in line or " - " not in line:
            continue
        name = line.split(": ", 1)[0].strip()
        status = line.rsplit(" - ", 1)[1]
        if "Connected" in status:
            servers.append((name, "ok"))
        elif "Needs authentication" in status:
            servers.append((name, "login"))
        elif "Failed" in status:
            servers.append((name, "broken"))
    return servers


def check_mcp_list() -> list[Finding]:
    claude = claude_path()
    if not claude:
        return []
    done = _run([claude, "mcp", "list"], timeout=180)
    servers = parse_mcp_list(done.stdout)
    if done.returncode != 0 or not servers:
        detail = keys.redact((done.stderr or done.stdout).strip())[-160:]
        return [
            Finding(
                "MCP", WARN, "`claude mcp list` lieferte nichts Lesbares", detail or "Später erneut prüfen."
            )
        ]
    found = [Finding("MCP", OK, "verbunden: " + ", ".join(n for n, s in servers if s == "ok"))]
    for name, state in servers:
        if state == "login":
            found.append(Finding("MCP", WARN, f"{name}: Login fehlt", "In claude.ai verbinden (optional)."))
        elif state == "broken":
            found.append(
                Finding("MCP", WARN, f"{name}: kaputt", "In claude.ai entfernen (keine MCP-Adresse).")
            )
    return found


# --- Entwicklung ----------------------------------------------------------------------


def check_dev_setup() -> list[Finding]:
    git = shutil.which("git")
    if not git:
        return []
    done = _run([git, "-C", str(repo_root()), "config", "core.hooksPath"])
    if done.stdout.strip() == ".githooks":
        return [Finding("Entwicklung", OK, "Git-Hooks aktiv (alle Tests vor jedem Commit)")]
    return [
        Finding(
            "Entwicklung", WARN, "Git-Hooks nicht aktiv", "`pnpm install` ausführen (setzt core.hooksPath)"
        )
    ]


# --- Bericht ------------------------------------------------------------------------

FAST_CHECKS: tuple[Check, ...] = (
    check_tools,
    check_subscription_rule,
    check_claude_login,
    check_services,
    check_connectors,
    check_folders,
    check_skills,
    check_plaintext_keys,
    check_core,
    check_core_backup,
    check_dev_setup,
)
DEEP_CHECKS: tuple[Check, ...] = (check_cli_smoke, check_mcp_list)


def collect(checks: Iterable[Check]) -> list[Finding]:
    found: list[Finding] = []
    for check in checks:
        try:
            found.extend(check())
        except Exception as exc:  # noqa: BLE001 — one broken check never hides the others
            area = check.__name__.removeprefix("check_")
            found.append(Finding(area, BAD, "Prüfung selbst fehlgeschlagen", str(exc)[:160]))
    return found


def render(found: list[Finding]) -> str:
    lines = ["", "  ACE DOCTOR", "  " + "-" * 66]
    previous = ""
    for f in found:
        head = f.area if f.area != previous else ""
        previous = f.area
        lines.append(f"  [{_MARK[f.status]}] {head:<12} {f.text}")
        if f.hint:
            lines.append(f"                        -> {f.hint}")
    bad = sum(f.status == BAD for f in found)
    warn = sum(f.status == WARN for f in found)
    lines.append("  " + "-" * 66)
    if bad:
        lines.append(f"  {bad} Sache(n) fehlen, {warn} Hinweis(e). Ace läuft so nicht vollständig.")
    elif warn:
        lines.append(
            f"  Alles Nötige da. {warn} Hinweis(e) — Ace läuft, betroffene Dienste zeigen „nicht verbunden“."
        )
    else:
        lines.append("  Alles in Ordnung.")
    return "\n".join(lines) + "\n"


def exit_code(found: list[Finding]) -> int:
    return 1 if any(f.status == BAD for f in found) else 0


def run(deep: bool = False, as_json: bool = False, out: TextIO | None = None) -> int:
    out = out or sys.stdout
    found = collect(FAST_CHECKS + (DEEP_CHECKS if deep else ()))
    if as_json:
        out.write(json.dumps([asdict(f) for f in found], ensure_ascii=False, indent=2) + "\n")
    else:
        out.write(render(found))
    return exit_code(found)

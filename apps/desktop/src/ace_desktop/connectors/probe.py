"""Capability manifest: one real, harmless call per connector (PLAN §13b, ADR 0002).

Only tools marked ok in ``data/connector_manifest.json`` may be enabled for agents. Runs the
official ``claude`` CLI on Noah's PC only — the VPS never holds subscription credentials (ADR 0002).
Each probe allows exactly one read-only tool (``--allowedTools`` with the full name), so a probe
can never spend credits or change anything.
"""

from __future__ import annotations

import json
import os
import re
import subprocess
import threading
import time
from collections.abc import Callable
from concurrent.futures import FIRST_EXCEPTION, ThreadPoolExecutor, wait
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import Any

from ace_protocol import utc_now

from ..keys import redact
from ..limits import claude_path
from ..paths import data_dir

MANIFEST_FILE = "connector_manifest.json"
CONNECTOR_SOURCES = "local"


def connector_cwd(path: Path) -> Path:
    """cwd of every ``CONNECTOR_SOURCES`` run. "local" reads ``<cwd>/.claude`` only (not its parents, measured
    4.11.): one there would add allow rules, hooks or plugins (Codex) — then nothing runs (fail-closed)."""
    path.mkdir(parents=True, exist_ok=True)
    if (path / ".claude").exists():
        raise OSError(f"{path} enthält .claude — Konnektor-Lauf gesperrt")
    return path


MAX_PARALLEL = 2  # PLAN §7: 1-2 concurrent runs per CLI
TIMEOUT_S = 180
# Without this framing, headless Claude may (rightly) treat a terse tool-call request as injection.
SYSTEM_PROMPT = (
    "You are the connector capability probe of Ace 2.0, Noah's personal assistant, started by Noah on "
    "his own PC. Noah authorized this read-only health check. Output only the requested JSON."
)


@dataclass(frozen=True)
class Probe:
    connector: str
    tool: str
    hint: str = "minimal arguments"


PROBES: tuple[Probe, ...] = (
    Probe("Shopify", "mcp__claude_ai_Shopify__get-shop-info"),
    Probe("Higgsfield", "mcp__claude_ai_Higgsfield__balance"),
    Probe("Lovable", "mcp__claude_ai_Lovable__get_me"),
    Probe("Gamma", "mcp__claude_ai_Gamma__get_themes"),
    Probe("Google Drive", "mcp__claude_ai_Google_Drive__list_recent_files", "the smallest page size"),
    Probe("Spotify", "mcp__claude_ai_Spotify__get_currently_playing"),
    Probe("mempalace", "mcp__plugin_mempalace_mempalace__mempalace_status"),
    Probe("OmniRoute", "mcp__omniroute__omniroute_get_health"),
    Probe("Playwright", "mcp__plugin_playwright_playwright__browser_tabs", "action list"),
)

NOT_PROBED: tuple[tuple[str, str], ...] = (
    ("Goodnotes", "hat nur Schreib-Tools (create_*), Notizen lesen ist nicht möglich"),
)


@dataclass(frozen=True)
class ProbeResult:
    connector: str
    tool: str
    location: str
    checked_at: str
    ok: bool
    error: str | None
    #: PLAN §19: "kontostand" = the real call showed a credit balance/usage (yes/no only, never the numbers);
    #: "keine" = it did not (or the probe failed) → the ledger always books the reserved maximum
    usage_reporting: str = "keine"


NO_ANSWER = "keine JSON-Antwort (Aufruf evtl. abgelehnt)"


def build_prompt(probe: Probe) -> str:
    return (
        f"Call the tool {probe.tool} exactly once with {probe.hint}. It is read-only. Then reply with only "
        'compact JSON {"ok":true,"credits_shown":true|false} or {"ok":false,"error":"short reason"}. '
        "credits_shown is true only if the tool result itself showed this account's remaining credits, "
        "balance, quota or usage. Never repeat returned data — no numbers, names or values."
    )


def parse_cli_json(stdout: str) -> dict[str, Any] | None:
    """Last JSON object line of ``claude -p --output-format json`` (warnings may precede it)."""
    for line in reversed(stdout.strip().splitlines()):
        line = line.strip()
        if line.startswith("{"):
            try:
                value = json.loads(line)
            except json.JSONDecodeError:
                return None
            return value if isinstance(value, dict) else None
    return None


def _ok_object(text: str) -> dict[str, Any] | None:
    for candidate in reversed(re.findall(r"\{[^{}]*\}", text)):
        try:
            value = json.loads(candidate)
        except json.JSONDecodeError:
            continue
        if isinstance(value, dict) and "ok" in value:
            return value
    return None


def usage_reporting(stdout: str) -> str:
    """``kontostand`` only for an ok answer with ``credits_shown: true`` (the JSON boolean) — anything else,
    unclear or missing is ``keine`` (fail-closed: then the reserved maximum is booked)."""
    outer = parse_cli_json(stdout)
    inner = _ok_object(str(outer.get("result", ""))) if outer and not outer.get("is_error") else None
    return (
        "kontostand" if inner and inner.get("ok") is True and inner.get("credits_shown") is True else "keine"
    )


def interpret(stdout: str, tool: str) -> tuple[bool, str | None]:
    """Decide ok/failed for one probe run. Anything unclear counts as failed (fail-closed)."""
    outer = parse_cli_json(stdout)
    if outer is None:
        return False, "unlesbare CLI-Ausgabe"
    if outer.get("is_error"):
        return False, redact(str(outer.get("result") or outer.get("subtype") or "CLI-Fehler"))[:200]
    if any(d.get("tool_name") == tool for d in outer.get("permission_denials") or []):
        return False, "Tool-Aufruf nicht erlaubt"
    inner = _ok_object(str(outer.get("result", "")))
    if inner is None:
        return False, NO_ANSWER
    if inner.get("ok") is True:
        return True, None
    return False, redact(str(inner.get("error") or "unbekannter Fehler"))[:200]


def run_env() -> dict[str, str]:
    """Since Noah has connected many connectors, loading every tool definition overflows the prompt
    (measured 2026-10-04: ~460k tokens). Deferred tools: the CLI loads a schema only via ToolSearch."""
    from ..video_gen import _BILLING_ENV  # the one list of paid-API logins (Codex 22.07)

    keep = {k: v for k, v in os.environ.items() if not k.upper().startswith(_BILLING_ENV)}
    return {**keep, "ENABLE_TOOL_SEARCH": "true"}  # the subscription, never per-token billing


def run_all(claude: str, workdir: Path) -> list[ProbeResult]:
    """Every probe, ``MAX_PARALLEL`` at once. The first ``CliUnavailable`` (limit, busy) stops the whole check
    at once: waiting probes give up, none that has not started yet starts, and the caller does not wait for
    the ones already running — their results would be thrown away anyway (the manifest stays as it is)."""
    stop = threading.Event()
    first: list[BaseException] = []  # what stopped the check — never a probe that only gave up because of it
    lock = threading.Lock()

    def one(p: Probe) -> ProbeResult:
        try:
            return run_probe(p, claude, workdir, stop)
        except BaseException as exc:
            with lock:
                if not stop.is_set():
                    first.append(exc)
                stop.set()  # before this worker takes the next probe: that one starts no CLI
            raise

    pool = ThreadPoolExecutor(MAX_PARALLEL)
    finished = False
    try:
        futures = [pool.submit(one, p) for p in PROBES]
        wait(futures, return_when=FIRST_EXCEPTION)
        if first:
            raise first[0]
        results = [future.result() for future in futures]
        finished = True
        return results
    finally:
        if not finished:  # any way out (also Ctrl+C): running probes end their CLI, none waits for a timeout
            stop.set()
        pool.shutdown(wait=not stop.is_set(), cancel_futures=True)


def _call(
    args: list[str], prompt: str, workdir: Path, go: Callable[[], bool]
) -> subprocess.CompletedProcess[str]:
    """``claude -p`` as a child process that a stopped check ends at once, with its children (MCP servers)."""
    from ..brain_keeper import _kill_tree, popen_run
    from ..limits import CliUnavailable

    out: dict[str, Any] = {}

    def pump() -> None:
        try:
            out["stdout"], out["stderr"] = proc.communicate(prompt)
        except BaseException as exc:  # noqa: BLE001 — handed to the caller below, never lost in this thread
            out["error"] = exc

    proc = popen_run(
        args, stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
        encoding="utf-8", errors="replace", cwd=connector_cwd(workdir), env=run_env(),
    )  # fmt: skip
    reader: threading.Thread | None = None
    try:  # from the moment the CLI exists: every way out ends it before the slot is released
        reader = threading.Thread(target=pump, daemon=True)
        deadline = time.monotonic() + TIMEOUT_S
        reader.start()
        while reader.is_alive():
            stopped = not go()
            if stopped:
                raise CliUnavailable("Konnektor-Prüfung abgebrochen.")
            if time.monotonic() > deadline:
                raise subprocess.TimeoutExpired(args, TIMEOUT_S)
            reader.join(0.5)
        if "error" in out:
            raise OSError(f"CLI-Ein-/Ausgabe fehlgeschlagen: {out['error']}")
        if proc.returncode is None:
            raise OSError("CLI-Ergebnis unklar.")
    except BaseException:
        _kill_tree(proc)  # the slot is released only after the CLI and its children are gone
        if reader is not None and reader.ident is not None:
            reader.join(5)
        raise
    return subprocess.CompletedProcess(args, proc.returncode, out.get("stdout", ""), out.get("stderr", ""))


def run_probe(probe: Probe, claude: str, workdir: Path, stop: threading.Event | None = None) -> ProbeResult:
    """A reply in prose (Gamma + Lovable, 31.10.) or a connector that was not connected yet in this headless
    run (Lovable, Gamma, Drive, 1.11.; each new run connects anew) must not switch it off for a whole day:
    those two cases are asked again, at most twice."""
    result = _probe_once(probe, claude, workdir, stop)
    for _ in range(2):
        if result.error != NO_ANSWER and "not available" not in (result.error or ""):
            break
        result = _probe_once(probe, claude, workdir, stop)
    return result


def _probe_once(probe: Probe, claude: str, workdir: Path, stop: threading.Event | None) -> ProbeResult:
    args = [
        claude,
        "-p",
        "--append-system-prompt",
        SYSTEM_PROMPT,
        "--tools",
        "ToolSearch",  # the only built-in tool: no files, no shell
        "--allowedTools",
        f"ToolSearch,{probe.tool}",  # ToolSearch only loads the tool's schema (deferred tools, see run_env)
        *(["--setting-sources", CONNECTOR_SOURCES] if probe.tool.startswith("mcp__claude_ai_") else []),
        "--max-turns",
        "4",
        "--no-session-persistence",  # the connector's full answer never lands in a local session file (22.16)
        "--output-format",
        "json",
    ]
    from ..limits import LOGGED_OUT, CliUnavailable, cli_slot, logged_out, note_cli, refuse_if_paused

    go = (lambda: not stop.is_set()) if stop is not None else (lambda: True)
    try:
        with cli_slot("claude", go):  # shared limit (plan-audit 1.14); CliUnavailable stops the whole check
            done = _call(args, build_prompt(probe), workdir, go)
            note_cli("claude", done.returncode, done.stdout, done.stderr)  # Abo-Wächter (PLAN §7)
            refuse_if_paused("claude")  # this very probe hit the limit: no „failed“ entry, the check stops
            outer = parse_cli_json(done.stdout)
            if (outer is None or outer.get("is_error")) and logged_out(f"{done.stdout}\n{done.stderr}"):
                raise CliUnavailable(LOGGED_OUT)
        ok, error = interpret(done.stdout, probe.tool)
        usage = usage_reporting(done.stdout) if ok else "keine"
    except subprocess.TimeoutExpired:
        ok, error, usage = False, f"Timeout nach {TIMEOUT_S} s", "keine"
    except OSError as exc:
        ok, error, usage = False, f"CLI nicht startbar: {exc}"[:200], "keine"
    return ProbeResult(probe.connector, probe.tool, "desktop", utc_now(), ok, error, usage)


def manifest_path() -> Path:
    return data_dir() / MANIFEST_FILE


def load_manifest(path: Path | None = None) -> dict[str, Any] | None:
    path = path or manifest_path()
    if not path.exists():
        return None
    return json.loads(path.read_text("utf-8"))


def write_manifest(results: list[ProbeResult], path: Path | None = None) -> Path:
    path = path or manifest_path()
    manifest = {
        "schema": 1,
        "generated_at": utc_now(),
        "host": "desktop",
        "entries": [asdict(r) for r in results],
        "not_probed": [{"connector": c, "reason": r} for c, r in NOT_PROBED],
    }
    tmp = path.with_suffix(".tmp")
    tmp.write_text(json.dumps(manifest, ensure_ascii=False, indent=2) + "\n", "utf-8")
    os.replace(tmp, path)
    return path


def main() -> int:
    claude = claude_path()
    if not claude:
        print("Claude CLI fehlt — Konnektoren können nicht geprüft werden.")
        return 1
    # Fixed workdir outside the repo tree's config: MCP child processes may outlive `claude`
    # and keep a handle on it, so a temp dir could not be deleted reliably on Windows.
    workdir = data_dir() / "probe-workdir"
    workdir.mkdir(exist_ok=True)
    from ..limits import CliUnavailable

    try:
        results = run_all(claude, workdir)
    except CliUnavailable as exc:
        print(f"{exc} Manifest bleibt wie es ist.")
        return 1
    path = write_manifest(results)
    for r in results:
        usage = " (meldet Kontostand)" if r.usage_reporting == "kontostand" else ""
        print(f"  [{'  ok  ' if r.ok else ' hmm  '}] {r.connector:<13} {usage if r.ok else r.error}")
    for connector, reason in NOT_PROBED:
        print(f"  [ ---  ] {connector:<13} {reason}")
    print(f"\n  Manifest: {path}")
    return 0

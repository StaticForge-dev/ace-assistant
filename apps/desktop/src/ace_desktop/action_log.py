"""What Ace really did.

Every executor call (voice, HUD, reflex, Telegram) and every background result (a video finished or
failed) lands here, in ``data/actions.jsonl``. The brain sees the newest entries in every answer — they
survive sleep, restarts and the 12-turn history window — and :mod:`ace_kernel.honesty` checks Ace's
sentences against them: a claim or a link without an entry here is never spoken.

Sensitive tools (mail, shop, CRM, trading) keep only their name and whether they worked, never their content.
"""

from __future__ import annotations

import json
import os
import re
import threading
from collections.abc import Callable
from datetime import datetime
from pathlib import Path
from typing import Any

#: Tools that only START work (the result comes later as a ``result`` entry): their call never backs a claim.
from ace_kernel.honesty import ASYNC_TOOLS, links_in  # one list, shared with the server (round 32)

_LOCK = threading.Lock()  # one lock for every ActionLog in this process (Codex M9a: not per instance)
_DID = r"\b(?:gemacht|erledigt|getan|geschafft|gebaut|gearbeitet|erreicht|geleistet|hingekriegt)\b"
_TODAY = re.compile(
    rf"\b(?:was|wie\s*viel)\b.*\b(?:hast|hattest)\s+du\b.*{_DID}"
    rf"|\b(?:was|wie\s*viel)\b(?:\s+\w+){{0,3}}\s+du\b.*{_DID}.*\b(?:hast|hattest)\b"
    r"|\b(?:zusammenfassung|überblick|rückblick|bilanz)\b(?!.*\bich\b)"
)


def _cut(text: str, width: int) -> str:
    """Never a silent cut (Codex: a „… nur simuliert“ at the end must not vanish unseen)."""
    return (
        text
        if len(text) <= width
        else text[:width] + " … (gekürzt — der Rest fehlt, nichts daraus schließen)"
    )


def asks_about_today(text: str) -> bool:
    spoken = " ".join(str(text or "").lower().split())
    return "heute" in spoken and bool(_TODAY.search(spoken))


def _valid(entry: Any) -> bool:
    return (
        isinstance(entry, dict)
        and isinstance(entry.get("tool"), str)
        and bool(entry["tool"])
        and isinstance(entry.get("ok"), bool)
        and isinstance(entry.get("links", []), list)
    )


class ActionLog:
    KEEP = 200  # entries kept on disk (the file is cut back when it doubles)
    SHOWN = 15  # entries the brain sees per answer

    def __init__(self, path: Path, clock: Callable[[], datetime] = datetime.now) -> None:
        self._path = path
        self._clock = clock
        self._lock = _LOCK
        #: an entry could not be written (full disk …): until a restart no older entry proves a claim, and
        #: the brain is told the log has a hole (Codex round 32)
        self.gap = False
        self.unreadable = 0  # torn/broken lines in the last read — the day's list may miss something

    def _lines(self) -> list[str]:
        try:  # a crash mid-write may leave broken UTF-8: replaced, the line is then skipped as unreadable
            return self._path.read_bytes().decode("utf-8", errors="replace").splitlines()
        except FileNotFoundError:
            return []

    def note(
        self,
        tool: str,
        *,
        ok: bool,
        text: str = "",
        sensitive: bool = False,
        kind: str = "result",
        status: str = "",
    ) -> None:
        """One real event: ``kind`` = ``call`` (the executor ran a tool), ``result`` (background work
        ended) or ``gate`` (a caught claim — only :data:`honesty.GATE_TEXT`, never the words)."""

        try:
            line = self._line(tool, ok=ok, text=text, sensitive=sensitive, kind=kind, status=status)
            self._write(line)
        except Exception:
            self.gap = True
            raise

    def _line(self, tool: str, *, ok: bool, text: str, sensitive: bool, kind: str, status: str) -> str:
        whole = "" if sensitive else " ".join(str(text or "").split())
        entry = {
            "ts": self._clock().isoformat(timespec="seconds"),
            "tool": tool,
            "ok": bool(ok),
            "kind": kind,
            "text": _cut(whole, 600),
            # complete links/paths from the WHOLE text: a cut text never makes a cut link trusted (Codex r2)
            "links": [] if kind == "gate" else sorted(links_in(whole)),
            **({"status": status} if status else {}),
        }
        return json.dumps(entry, ensure_ascii=False)

    def _write(self, line: str) -> None:
        with self._lock:
            self._path.parent.mkdir(parents=True, exist_ok=True)
            try:
                torn = self._path.stat().st_size > 0 and not self._path.read_bytes().endswith(b"\n")
            except FileNotFoundError:
                torn = False
            with self._path.open("a", encoding="utf-8") as f:
                f.write(("\n" if torn else "") + line + "\n")  # a torn tail never swallows this entry
            lines = self._lines()
            if len(lines) > 2 * self.KEEP:  # cut back atomically: a crash keeps the old or the new file
                tmp = self._path.with_suffix(".tmp")
                tmp.write_text("\n".join(lines[-self.KEEP :]) + "\n", "utf-8")
                os.replace(tmp, self._path)

    def recent(self, n: int = SHOWN) -> list[dict[str, Any]]:
        with self._lock:
            lines = self._lines()
        out: list[dict[str, Any]] = []
        self.unreadable = 0
        for line in lines[-min(n, self.KEEP) :]:
            try:
                entry = json.loads(line)
            except ValueError:
                entry = None
            if not _valid(entry):  # „{}“, „{\"ok\": \"false\"}“ (r2 R2.13, r3 R3.13)
                # a torn or odd line (crash mid-write, „null“) is never invented — it stays a marker: it
                # may be the newer failure that cancels an older proof, and it is said (round 32 r1)
                self.unreadable += 1
                out.append({"broken": True})
                continue
            out.append(entry)
        return out

    def facts(self, n: int = SHOWN, *, question: str = "") -> str:
        """The block the brain gets in every answer. A question about the day („Was hast du heute
        gemacht?“) gets every entry of today instead of the newest ``n`` (M9a: it must match the log)."""
        if not asks_about_today(question):
            shown = [e for e in self.recent(n) if not e.get("broken")]
            return self._block(shown, "die letzten Einträge des Protokolls") + self._holes()
        today = self._clock().date().isoformat()
        kept = self.recent(self.KEEP)
        entries = [e for e in kept if str(e.get("ts", "")).startswith(today)]
        readable = [e for e in kept if not e.get("broken")]
        what = "ALLE Einträge von heute"
        # the kept LINES decide (a broken line still filled a place), not the readable entries (round 32)
        if readable and len(entries) == len(readable) and len(kept) >= self.KEEP:
            since = str(readable[0].get("ts", ""))[11:16]
            what += f" ab {since} (falls es ältere gab, sind sie nicht mehr gespeichert — sag das)"
        return self._block(entries, what, width=160) + self._holes()

    def _holes(self) -> str:
        """Said, never hidden (round 32): a broken line or an unwritten entry means the list may be short."""
        notes = []
        if self.unreadable:
            notes.append(f"{self.unreadable} Einträge sind unlesbar (Absturz)")
        if self.gap:
            notes.append("ein Eintrag ließ sich nicht schreiben")
        return f"\nACHTUNG: {'; '.join(notes)} — die Liste kann unvollständig sein, sag das." if notes else ""

    def _block(self, entries: list[dict[str, Any]], what: str, width: int = 600) -> str:
        rows = []
        today = self._clock().date().isoformat()
        for e in entries:
            ts = str(e.get("ts", ""))
            # another day's entry shows its date: „15:02“ alone read as today (round 32)
            when = ts[11:16] if ts.startswith(today) else f"{ts[8:10]}.{ts[5:7]}. {ts[11:16]}"
            state = (
                "WARTET AUF DEINE FREIGABE"
                if e.get("status") == "pending"
                else "ok"
                if e.get("ok")
                else "FEHLGESCHLAGEN"
            )
            started = (
                " (nur gestartet, Ergebnis kommt später)"
                if e.get("kind") == "call" and e.get("tool") in ASYNC_TOOLS
                else ""
            )
            text = _cut(str(e.get("text", "")), width)
            rows.append(f"- {when} {e.get('tool')}: {state}{started} {text}".rstrip())
        head = (
            f"Was Ace wirklich getan hat ({what}, neueste zuletzt). Was du hier "
            "nicht siehst, darfst du nie behaupten — sag ehrlich, dass du es nicht belegen kannst, und biete "
            "an, es jetzt zu machen:"
        )
        return head + ("\n" + "\n".join(rows) if rows else "\n- (noch nichts)")

    def wrap(self, executor: Any, sensitive: Callable[[str], bool]) -> None:
        """Every executor call is noted once done — the call itself is untouched (same checks, audit)."""
        original = executor.execute

        def execute(name: str, args: dict[str, Any], ctx: Any) -> Any:
            try:
                outcome = original(name, args, ctx)
            except Exception as exc:
                try:  # the call blew up: that is a failure, never a silent gap (Codex M9a)
                    self.note(name, ok=False, text=type(exc).__name__, kind="call")
                except Exception:  # noqa: BLE001, S110 — the original error matters more
                    pass
                raise
            try:
                ok = bool(getattr(outcome, "ok", False))
                error = getattr(outcome, "error", None) or {}
                reason = error.get("message_de") or error.get("message")
                text = getattr(outcome, "result", None) if ok else (reason or outcome.status)
                pending = getattr(outcome, "status", "") == "needs_approval"
                self.note(
                    name,
                    ok=ok,
                    text=str(text or ""),
                    sensitive=sensitive(name),
                    kind="call",
                    status="pending" if pending else "",
                )
            except Exception:  # noqa: BLE001 — the log is a witness, never a reason for a tool to fail
                pass
            return outcome

        executor.execute = execute


_current: ActionLog | None = None


def use(log: ActionLog | None) -> None:
    """The running Ace's log (voice server); background threads report through :func:`note`."""
    global _current
    _current = log


def current() -> ActionLog | None:
    return _current


def note(tool: str, *, ok: bool, text: str = "", sensitive: bool = False) -> None:
    """A background result (video finished/failed …) — a no-op outside the voice server and in tests."""
    if _current is not None:
        try:
            _current.note(tool, ok=ok, text=text, sensitive=sensitive)
        except OSError:
            pass  # a full disk must not kill the video thread; the HUD still shows the result

"""``clipboard.*`` and ``notify.show`` (PLAN §10 „Aktionen … clipboard.* notify.*“).

* ``clipboard.read`` — the text on the Windows clipboard. Where it came from is unknown (a web page, a mail,
  a password manager), so it is foreign content: the kernel taints the job (``taint_source="web"``), its data
  class is ``sensitive`` (subscription models only, PLAN §7), known secrets/token shapes are masked.
* ``clipboard.show`` — the same text in an Ace-OS window; spoken is only that it is there (never read aloud:
  the voice may be an online service).
* ``clipboard.write`` — puts text on the clipboard; a text that contains one of Noah's keys is refused.
* ``notify.show`` — a short notice in Ace-OS (toast).
"""

from __future__ import annotations

import re
import time
from collections.abc import Callable
from typing import Any

from ace_kernel.tools import ToolRegistry

from .. import keys
from . import Spoken, ToolEnv

MAX_READ = 8_000
MAX_SCAN = 1_000_000  # masked as a whole BEFORE cutting (Codex round 1)
MAX_WRITE = 20_000
MAX_NOTICE = 300
_CONTROL = re.compile(r"[\x00-\x08\x0b\x0c\x0e-\x1f\x7f]")
TONES = ("info", "ok", "warn")


class ClipboardError(RuntimeError):
    """German, for Noah."""


def _with_clipboard(work: Callable[[Any], Any]) -> Any:
    """Open the clipboard (another program may hold it for a moment — a few short retries), run, close."""
    import win32clipboard  # pywin32, Windows only

    for attempt in range(6):
        try:
            win32clipboard.OpenClipboard()
            break
        except Exception:  # noqa: BLE001 — busy: another program has it open
            if attempt == 5:
                raise ClipboardError(
                    "Die Zwischenablage ist gerade von einem anderen Programm belegt."
                ) from None
            time.sleep(0.05)
    try:
        return work(win32clipboard)
    finally:
        win32clipboard.CloseClipboard()


def read_text() -> str | None:
    def work(cb: Any) -> str | None:
        if not cb.IsClipboardFormatAvailable(cb.CF_UNICODETEXT):
            return None
        return str(cb.GetClipboardData(cb.CF_UNICODETEXT))

    return _with_clipboard(work)


def write_text(text: str) -> None:
    def work(cb: Any) -> None:
        cb.EmptyClipboard()
        cb.SetClipboardText(text, cb.CF_UNICODETEXT)

    _with_clipboard(work)


def register(
    registry: ToolRegistry,
    env: ToolEnv,
    *,
    reader: Callable[[], str | None] = read_text,
    writer: Callable[[str], None] = write_text,
) -> None:
    def clean_read() -> str:
        text = reader()
        if text is None:
            raise ClipboardError("In der Zwischenablage ist kein Text.")
        if len(text) > MAX_SCAN:
            raise ClipboardError("Der Text in der Zwischenablage ist zu groß.")
        # mask the WHOLE text first: a key across the cut would otherwise slip through half-masked
        text = keys.redact(_CONTROL.sub("", text))
        cut = len(text) > MAX_READ
        return text[:MAX_READ] + ("\n[… gekürzt]" if cut else "")

    @registry.tool(domain="clipboard", operation="read", mutating=False, name="clipboard.read",
                   taint_source="web", data_class_out="sensitive")  # fmt: skip
    def read() -> str:
        """Liest den Text aus der Zwischenablage (fremder Inhalt; bekannte Schlüssel werden maskiert)."""
        return clean_read()

    @registry.tool(domain="clipboard", operation="show", mutating=True, name="clipboard.show",
                   taint_source="web", data_class_out="sensitive")  # fmt: skip
    def show() -> str:
        """Zeigt den Text der Zwischenablage in einem Ace-OS-Fenster (nie vorgelesen)."""
        text = clean_read()
        hub = env.hud
        if hub is None or not hub.connected:
            return Spoken("Ace-OS ist nicht verbunden.")
        env.killswitch.ensure_allowed()
        body = "```text\n" + text.replace("```", "ˋˋˋ") + "\n```"
        hub.publish({"kind": "window", "payload": {
            "id": "app-clipboard", "type": "markdown", "title": "Zwischenablage", "workspace": "system",
            "monitor": "os", "data": {"text": body[:20_000]}, "actions": [],
        }})  # fmt: skip
        return Spoken("Die Zwischenablage steht im Fenster.")

    @registry.tool(domain="clipboard", operation="write", mutating=True, name="clipboard.write")
    def write(text: str) -> str:
        """Legt Text in die Zwischenablage (höchstens 20.000 Zeichen; nie einen von Noahs Schlüsseln)."""
        text = _CONTROL.sub("", text) if isinstance(text, str) else ""
        if not text.strip() or len(text) > MAX_WRITE:  # checked AFTER cleaning: "\x07" is no text
            raise ClipboardError("Text fehlt oder ist zu lang (höchstens 20.000 Zeichen).")
        if keys.redact(text) != text:
            raise ClipboardError("Das sieht nach einem Schlüssel oder Passwort aus — das lege ich nicht ab.")
        env.killswitch.ensure_allowed()
        writer(text)
        return Spoken("Liegt in der Zwischenablage.")

    @registry.tool(domain="notify", operation="show", mutating=True, name="notify.show")
    def notify(text: str, tone: str = "info") -> str:
        """Zeigt einen kurzen Hinweis in Ace-OS (tone: info | ok | warn)."""
        raw = str(text or "")
        if len(raw) > MAX_NOTICE * 4:  # refuse instead of cutting: a cut before masking could split a key
            raise ClipboardError("Hinweis zu lang.")
        text = " ".join(keys.redact(_CONTROL.sub("", raw)).split())[:MAX_NOTICE]  # masked, THEN shortened
        if not text:
            raise ClipboardError("Hinweis ohne Text.")
        hub = env.hud
        if hub is None or not hub.connected:
            return Spoken("Ace-OS ist nicht verbunden — der Hinweis kam nicht an.")
        env.killswitch.ensure_allowed()
        hub.publish({"kind": "toast", "payload": {"tone": {"ok": "ok", "warn": "warn"}.get(tone, "live"),
                                                   "text": text}})  # fmt: skip
        return Spoken("Hinweis angezeigt.")

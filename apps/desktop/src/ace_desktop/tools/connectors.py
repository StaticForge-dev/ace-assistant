"""Connector hub as kernel tools (M6i part 2a, PLAN §13b).

* ``connectors.status`` — the HUD window „Konnektoren“ (state, classes, what costs credits).
* ``connector.ask`` — one read-only job against one connector (e.g. „Such in Google Drive nach dem Angebot“).
  Policy rule ``connector.read``; the answer goes to the HUD only — a Drive file may be ``sensitive``.
* ``connector.playlist`` — a Spotify playlist; visibility unknown, so it asks (``connector.mutate_external``).
* ``connector.drive_save`` — a text file of Noah's into his Drive, private (``connector.create_private``).
* ``connector.review_deck`` — the week's review as a Gamma deck; costs a deck, needs the Core: without it the
  outline lands in the HUD with the honest reason.

Each write is ``ConnectorDesk.call``: exactly these arguments, once. Not offered to the voice brain.
"""

from __future__ import annotations

from pathlib import Path
from typing import Any

from ace_kernel.connectors import ConnectorRefused
from ace_kernel.tools import ToolRegistry

from .. import keys
from . import Spoken, ToolEnv
from .memory import looks_like_credential

PLAYLIST_TOOL = "mcp__claude_ai_Spotify__generate_playlist"
DRIVE_TOOL = "mcp__claude_ai_Google_Drive__create_file"
DECK_TOOL = "mcp__claude_ai_Gamma__generate"
#: the worker has to repeat the text word for word in its tool call: more gets slow and expensive
MAX_DRIVE_TEXT = 8_000


def register(registry: ToolRegistry, env: ToolEnv) -> None:
    desk: Any = env.connectors
    if desk is None:
        return

    def show(window: dict[str, Any]) -> bool:
        hub = env.hud
        if hub is None or not hub.connected:
            return False
        env.killswitch.ensure_allowed()
        hub.publish({"kind": "window", "payload": window})
        return True

    @registry.tool(domain="connectors", operation="status", mutating=False, data_class_out="personal")
    def status() -> str:
        """Zeigt das Konnektoren-Fenster: was verbunden ist, was geprüft ist, was Credits kostet."""
        shown = show(desk.window())
        return Spoken("Das Konnektoren-Fenster ist offen." if shown else "Ace-OS ist nicht verbunden.")

    @registry.tool(domain="connector", operation="read", mutating=False, data_class_out="sensitive")
    def ask(connector: str, task: str) -> str:
        """Liest über EINEN Konnektor (nur Lese-Werkzeuge), z. B. connector="Google Drive", task="Angebot"."""
        text = desk.ask(connector, task, lambda: not env.killswitch.is_set())
        if not show(desk.answer_window(connector, task, text)):
            return Spoken("Fertig, aber Ace-OS ist nicht verbunden — das Ergebnis zeige ich nur dort.")
        return Spoken("Das Ergebnis steht im HUD.")

    def go() -> bool:
        return not env.killswitch.is_set()

    @registry.tool(
        domain="connector", operation="mutate_external", mutating=True, data_class_out="personal",
        name="connector.playlist",
    )  # fmt: skip
    def playlist(wish: str) -> str:
        """Erstellt eine Spotify-Playlist nach Noahs Wunsch."""
        args = {"prompt": f"erstelle eine Playlist: {' '.join(wish.split())[:300]}", "language": "de-DE"}
        text = desk.call(PLAYLIST_TOOL, args, op="mutate_external", go=go)
        show(desk.answer_window("Spotify", "Playlist", text))
        return Spoken("Die Playlist ist da.")

    @registry.tool(
        domain="connector", operation="create_private", mutating=True, data_class_out="personal",
        name="connector.drive_save", path_args=("path",),
    )  # fmt: skip
    def drive_save(path: str) -> str:
        """Legt eine Textdatei privat in Noahs Google Drive ab (höchstens 8000 Zeichen)."""
        with env.policy.open_guarded(path, "rb") as fh:
            data = fh.read(MAX_DRIVE_TEXT * 4 + 1)
        if b"\x00" in data[:8192]:
            raise ConnectorRefused("Das ist keine Textdatei — in Drive lege ich nur Text ab.")
        text = data.decode("utf-8-sig", errors="replace")
        if len(text) > MAX_DRIVE_TEXT:
            raise ConnectorRefused(f"Die Datei ist zu lang, ich nehme höchstens {MAX_DRIVE_TEXT} Zeichen.")
        if looks_like_credential(text, keys.secret_values()):
            raise ConnectorRefused("Da steht etwas wie ein Passwort oder Schlüssel drin — das bleibt hier.")
        args = {"title": Path(path).name, "textContent": text, "contentMimeType": "text/plain"}
        report = desk.call(DRIVE_TOOL, args, op="create_private", go=go)
        show(desk.answer_window("Google Drive", Path(path).name, report))
        return Spoken("Die Datei liegt in deinem Drive.")

    @registry.tool(
        domain="connector", operation="create_private", mutating=True, data_class_out="personal",
        name="connector.review_deck",
    )  # fmt: skip
    def review_deck() -> str:
        """Macht aus dem Wochen-Rückblick eine private Gamma-Präsentation (kostet ein Deck, nur mit Core)."""
        outline = desk.review_outline()
        args = {
            "inputText": outline, "format": "presentation", "numCards": 6, "textMode": "generate",
            "textOptions": {"language": "de"}, "sharingOptions": {"externalAccess": "noAccess"},
        }  # fmt: skip
        try:
            text = desk.call(DECK_TOOL, args, op="create_private", go=go)
        except ConnectorRefused as exc:
            show(desk.answer_window("Gamma", "Wochen-Review", f"**Kein Deck:** {exc}\n\n{outline}"))
            return Spoken("Der Rückblick steht im HUD — das Deck selbst geht gerade nicht.")
        show(desk.answer_window("Gamma", "Wochen-Review", text))
        return Spoken("Das Deck ist fertig, der Link steht im HUD.")

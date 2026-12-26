"""Media windows (PLAN §6 type ``media``): the desktop names LOCAL files Ace made — the HUD main process swaps
each path for an ``ace-media://`` link before a page sees the window and serves only those files
(apps/hud/src/main/media.ts). Only these suffixes are offered; anything else is left out here already.
"""

from __future__ import annotations

import re
from pathlib import Path
from typing import Any

KINDS = {
    ".png": "image", ".jpg": "image", ".jpeg": "image", ".webp": "image", ".gif": "image",
    ".mp4": "video", ".webm": "video", ".mov": "video",
    ".mp3": "audio", ".wav": "audio", ".m4a": "audio", ".ogg": "audio",
}  # fmt: skip
MAX_ITEMS = 50


_DRIVE = re.compile(r"^[A-Za-z]:\\")
_RESERVED = re.compile(r"^(?:con|prn|aux|nul|com[\d¹²³]|lpt[\d¹²³]|conin\$|conout\$)(?:\..*)?$", re.I)
_CONTROL = re.compile(r"[\x00-\x1f]")


def _local_drive(root: str) -> bool:
    """Only a local fixed or removable drive — a mapped network drive is never touched (Codex)."""
    import sys

    if sys.platform != "win32":
        return True
    import ctypes

    return ctypes.windll.kernel32.GetDriveTypeW(root) in (2, 3)  # REMOVABLE, FIXED


def ordinary_path(path: Path) -> bool:
    """A plain local drive path — the same rule the HUD main process applies (main/media.ts drivePath):
    no UNC/device namespace, no alternate data stream, no trailing dot/space, no reserved name."""
    text = str(path)
    if len(text) > 1024 or _CONTROL.search(text) or not _DRIVE.match(text):
        return False
    if ":" in text[2:] or any(c in text for c in '"<>|?*') or not _local_drive(text[:3]):
        return False
    parts = text[3:].split("\\")
    return all(
        p not in ("", ".", "..") and not p.endswith((".", " ")) and not _RESERVED.match(p) for p in parts
    )


def _leads_to_network(path: str) -> bool:
    # shared rule, imported lazily (no import cycle)
    from ace_desktop.tools.apps import _leads_to_network as check  # noqa: PLC0415

    return check(path)


def media_item(item_id: str, path: Path, title: str, caption: str = "") -> dict[str, Any] | None:
    """One picture/clip/sound — or None when it is no existing local media file."""
    kind = KINDS.get(path.suffix.lower())
    if kind is None or not ordinary_path(path) or _leads_to_network(str(path)) or not path.is_file():
        # the rule first, then links/junctions to a share (Codex 18.20, never followed), then the disk
        return None
    item: dict[str, Any] = {"id": item_id[:120], "kind": kind, "title": title[:200], "file": str(path)}
    if caption:
        item["caption"] = caption[:500]
    return item


def media_window(
    window_id: str, title: str, items: list[dict[str, Any] | None], *, workspace: str, empty_text: str
) -> dict[str, Any]:
    shown = [i for i in items if i is not None][:MAX_ITEMS]
    return {
        "id": window_id,
        "type": "media",
        "title": title[:200],
        "workspace": workspace,
        "monitor": "os",
        "data": {"items": shown, "empty_text": empty_text[:200]},
        "actions": [],
    }

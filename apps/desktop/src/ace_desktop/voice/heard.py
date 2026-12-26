"""Noah's last spoken sentences, on this PC only.

Why: a misunderstanding (the first „Schlaf ein“ that did nothing) could not be checked afterwards — Ace kept
no words, on purpose, because a sentence can hold a password. Noah chose to keep the last ``KEEP`` sentences
in ``data/heard.jsonl``: gitignored, never sent anywhere (no server, no snapshot, no model), known key values
masked (``keys.redact``), and nothing at all in Privat-Modus. A spoken password is NOT masked — it is only as
private as this PC.
"""

from __future__ import annotations

import json
import os
import tempfile
from datetime import UTC, datetime
from pathlib import Path

from loguru import logger

from .. import keys

KEEP = 200
MAX_CHARS = 500


class HeardLog:
    def __init__(self, path: Path, keep: int = KEEP) -> None:
        self._path, self._keep = path, keep
        self._lines, self._open_end = self._count()

    def _count(self) -> tuple[int, bool]:
        """(lines, the last one has no line end — a crash tore it: the next record starts on a new line)."""
        try:
            with self._path.open("rb") as fh:
                data = fh.read()
        except OSError:
            return 0, False
        torn = bool(data) and not data.endswith(b"\n")
        return data.count(b"\n") + int(torn), torn  # the torn one counts too (Codex 28.13)

    def add(self, text: str) -> None:
        """One sentence. Never raises: a full disk must not cost Noah his answer."""
        record = {
            "ts": datetime.now(UTC).isoformat(timespec="seconds"),
            "text": keys.redact(text)[:MAX_CHARS],
        }
        try:
            self._path.parent.mkdir(parents=True, exist_ok=True)
            with self._path.open("a", encoding="utf-8") as fh:
                fh.write(("\n" if self._open_end else "") + json.dumps(record, ensure_ascii=False) + "\n")
            self._open_end = False
            self._lines += 1
            if self._lines > self._keep:
                self._trim()
        except (OSError, ValueError) as exc:  # a crash-torn file (Codex): never into the voice loop
            self._open_end = (
                True  # a half-written record may remain: the next starts on a new line (Codex r3)
            )
            logger.warning(f"Satz nicht gemerkt ({type(exc).__name__})")

    def _trim(self) -> None:
        lines = self._path.read_text("utf-8", errors="replace").splitlines(keepends=True)[-self._keep :]
        fd, tmp = tempfile.mkstemp(dir=self._path.parent, prefix=".heard-")
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as fh:
                fh.writelines(lines)
            os.replace(tmp, self._path)
        except OSError:
            Path(tmp).unlink(missing_ok=True)
            raise
        self._lines = len(lines)

    def last(self, n: int = 20) -> list[dict[str, str]]:
        try:
            lines = self._path.read_text("utf-8", errors="replace").splitlines()[-n:]
        except OSError:
            return []
        out = []
        for line in lines:
            try:
                out.append(json.loads(line))
            except ValueError:
                continue  # a line torn by a crash is skipped, never fatal
        return out

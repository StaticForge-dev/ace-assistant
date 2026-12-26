"""Execution context with provenance and sticky taint (PLAN §12).

Once a job has read foreign content (web, mail, file, Telegram attachment, tool output), the whole
job stays tainted — including anything an LLM summarised from it. Only Noah can clear it. For queued
jobs the provenance is persisted with the job (``JobQueue.context_for``), so a retry on another
worker inherits it instead of starting clean.
"""

from __future__ import annotations

from collections.abc import Callable, Iterable
from dataclasses import dataclass, field
from typing import Any

from ace_protocol import utc_now

from .redaction import redact_reference

DEFAULT_TAINT_SOURCES = frozenset({"web", "mail", "file", "telegram_attachment", "tool"})
_CLASS_RANK = {"public": 0, "personal": 1, "sensitive": 2}
SOURCE_DATA_CLASS = {
    "web": "public",
    "noah": "personal",
    "system": "personal",
    "tool": "personal",
    "mail": "sensitive",
    "file": "sensitive",
    "telegram_attachment": "sensitive",
}


#: Known secret values for ``add_provenance`` (set once by ``build_kernel``) — refs are redacted with them
#: BEFORE they are cut, on the direct path too (Codex M8).
_SECRETS: list[Callable[[], Iterable[str]]] = []


def use_secret_values(source: Callable[[], Iterable[str]]) -> None:
    """Add a kernel's secret source. Sources are only ever added (redacting more never hurts) — a second
    kernel in the same process never removes the first one's secrets (Codex M8)."""
    if source not in _SECRETS:
        _SECRETS.append(source)


def _known_secrets() -> list[str]:
    found: list[str] = []
    for source in list(_SECRETS):
        try:
            found.extend(source())
        except Exception:  # noqa: BLE001 — a broken source must not stop provenance; token shapes still apply
            continue
    return found


#: provenance ``{"source": "system", "ref": CLASS_REF + "<class>"}`` = "this context has seen data of that
#: class" (a tool's ``data_class_out``) — not taint, but the router must respect it (Codex M8)
CLASS_REF = "data_class:"


def strictest_class(*classes: str) -> str:
    return max(classes, key=_CLASS_RANK.__getitem__)


@dataclass
class ExecContext:
    actor: str = "noah"
    host: str = "desktop"
    job_id: str | None = None
    correlation_id: str | None = None
    approval_id: str | None = None
    live: bool = True
    lease_owner: str | None = None  # set for queued jobs: executor checks the lease fence
    fence: int | None = None
    provenance: list[dict[str, Any]] = field(default_factory=list)
    _cleared_upto: int = 0

    def add_provenance(self, source: str, ref: str | None = None, ts: str | None = None) -> None:
        entry: dict[str, Any] = {"source": source, "ts": ts or utc_now()}
        if ref:
            entry["ref"] = redact_reference(ref, _known_secrets())[
                :2048
            ]  # token shapes out BEFORE the cut (Codex M8)
        self.provenance.append(entry)

    def is_tainted(self, taint_sources: Iterable[str]) -> bool:
        return bool(self.tainting(taint_sources))

    def tainting(self, taint_sources: Iterable[str]) -> list[dict[str, Any]]:
        """The provenance entries that taint this context now (everything since Noah last cleared it)."""
        sources = set(taint_sources)
        return [p for p in self.provenance[self._cleared_upto :] if p["source"] in sources]

    def clear_taint(self, confirmed_by: str) -> None:
        if confirmed_by != "noah":
            raise PermissionError("Nur Noah kann den Taint aufheben.")
        self._cleared_upto = len(self.provenance)

    def derived_data_class(self) -> str:
        """Strictest class of everything this context has seen (unknown sources count as sensitive)."""
        seen = [SOURCE_DATA_CLASS.get(p["source"], "sensitive") for p in self.provenance]
        for p in self.provenance:
            ref = str(p.get("ref") or "")
            if ref.startswith(CLASS_REF):
                seen.append(ref[len(CLASS_REF) :] if ref[len(CLASS_REF) :] in _CLASS_RANK else "sensitive")
        return strictest_class("public", *seen)

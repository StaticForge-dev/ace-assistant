"""Protected configuration (PLAN §7, §12): policy.yaml, providers.yaml, models.yaml.

Ace only ever reads these files; writing them is blocked by the policy's protected paths.
Loading is fail-closed: a malformed provider entry is dropped (= blocked), never guessed.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import date
from pathlib import Path
from typing import Any

import yaml

DECISIONS = ("auto", "ask", "blocked")
DATA_CLASSES = ("public", "personal", "sensitive")
HOSTS = ("desktop", "core")


class ConfigError(ValueError):
    pass


def _load_yaml(path: Path) -> dict[str, Any]:
    try:
        data = yaml.safe_load(Path(path).read_text("utf-8"))
    except (OSError, yaml.YAMLError) as exc:
        raise ConfigError(f"{path}: {exc}") from exc
    if not isinstance(data, dict):
        raise ConfigError(f"{path}: expected a mapping at the top level")
    return data


# --- policy.yaml ------------------------------------------------------------------


@dataclass(frozen=True)
class PolicyConfig:
    rules: dict[str, str]
    default: str = "ask"
    unknown_tool: str = "blocked"
    limits: dict[str, Any] = field(default_factory=dict)
    taint_sources: frozenset[str] = frozenset({"web", "mail", "file", "telegram_attachment", "tool"})
    mutating_requires_approval: bool = True
    #: Tools whose own ``taint_binding`` check may lift the taint rule for one call (PLAN §17 "Ace antwortet
    #: selbst"): BOTH this opt-in in the protected file and the tool's check must agree (fail-closed).
    taint_bound_tools: frozenset[str] = frozenset()
    protected_paths: tuple[str, ...] = ()
    #: never read either (credentials, keys, tokens — Codex 20.02); same forms as ``protected_paths``
    secret_paths: tuple[str, ...] = ()
    shell_destructive: tuple[str, ...] = ()
    shell_download_execute: tuple[str, ...] = ()
    shell_known: tuple[str, ...] = ()


def _decision(value: Any, where: str) -> str:
    if value not in DECISIONS:
        raise ConfigError(f"policy.yaml: {where} must be one of {DECISIONS}, got {value!r}")
    return str(value)


def load_policy(path: Path) -> PolicyConfig:
    data = _load_yaml(path)
    rules = {str(key): _decision(value, str(key)) for key, value in (data.get("rules") or {}).items()}
    taint = data.get("taint") or {}
    shell = data.get("shell") or {}
    return PolicyConfig(
        rules=rules,
        default=_decision(data.get("default", "ask"), "default"),
        unknown_tool=_decision(data.get("unknown_tool", "blocked"), "unknown_tool"),
        limits=dict(data.get("limits") or {}),
        taint_sources=frozenset(taint.get("sources") or PolicyConfig.taint_sources),
        mutating_requires_approval=bool(taint.get("mutating_requires_approval", True)),
        taint_bound_tools=frozenset(str(t) for t in taint.get("bound_tools") or ()),
        protected_paths=tuple(str(p) for p in data.get("protected_paths") or ()),
        secret_paths=tuple(str(p) for p in data.get("secret_paths") or ()),
        shell_destructive=tuple(shell.get("destructive") or ()),
        shell_download_execute=tuple(shell.get("download_execute") or ()),
        shell_known=tuple(shell.get("known") or ()),
    )


# --- providers.yaml -------------------------------------------------------------------


@dataclass(frozen=True)
class ProviderEntry:
    name: str
    kind: str
    hosts: frozenset[str]
    allowed_data_classes: frozenset[str]
    review_by: date


@dataclass(frozen=True)
class ProvidersConfig:
    entries: dict[str, ProviderEntry]
    problems: tuple[str, ...] = ()


def load_providers(path: Path) -> ProvidersConfig:
    """Missing file → empty config → every provider blocked (fail-closed)."""
    try:
        data = _load_yaml(path)
    except ConfigError as exc:
        return ProvidersConfig({}, (str(exc),))
    entries: dict[str, ProviderEntry] = {}
    problems: list[str] = []
    for name, raw in (data.get("providers") or {}).items():
        try:
            review = raw["review_by"]
            entry = ProviderEntry(
                name=str(name),
                kind=str(raw["kind"]),
                hosts=frozenset(raw["hosts"]),
                allowed_data_classes=frozenset(raw["allowed_data_classes"]),
                review_by=review if isinstance(review, date) else date.fromisoformat(str(review)),
            )
        except (KeyError, TypeError, ValueError) as exc:
            problems.append(f"{name}: unvollständig ({exc}) — gesperrt")
            continue
        if not entry.hosts <= set(HOSTS) or not entry.allowed_data_classes <= set(DATA_CLASSES):
            problems.append(f"{name}: unbekannter Host oder Datenklasse — gesperrt")
            continue
        entries[entry.name] = entry
    return ProvidersConfig(entries, tuple(problems))


# --- models.yaml -----------------------------------------------------------------------


@dataclass(frozen=True)
class Candidate:
    provider: str
    model: str


def load_models(path: Path) -> dict[str, tuple[Candidate, ...]]:
    data = _load_yaml(path)
    stages: dict[str, tuple[Candidate, ...]] = {}
    for stage, candidates in (data.get("stages") or {}).items():
        try:
            stages[str(stage)] = tuple(Candidate(str(c["provider"]), str(c["model"])) for c in candidates)
        except (KeyError, TypeError) as exc:
            raise ConfigError(f"models.yaml: stage {stage}: {exc}") from exc
    return stages

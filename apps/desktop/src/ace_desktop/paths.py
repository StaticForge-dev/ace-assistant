"""Where things live. No hard-coded user paths in code (Ace-1 lesson): they come from config/paths.yaml."""

from __future__ import annotations

import os
from pathlib import Path

import yaml


def repo_root() -> Path:
    override = os.environ.get("ACE_ROOT")
    if override:
        return Path(override)
    # apps/desktop/src/ace_desktop/paths.py -> repo root is four levels up
    return Path(__file__).resolve().parents[4]


def data_dir() -> Path:
    path = repo_root() / "data"
    path.mkdir(exist_ok=True)
    return path


def local_paths() -> dict[str, Path]:
    """Noah's local folders (vault, ClipCutter, ...) from ``config/paths.yaml``."""
    raw = yaml.safe_load((repo_root() / "config" / "paths.yaml").read_text("utf-8")) or {}
    if not isinstance(raw, dict):
        raise ValueError("config/paths.yaml must be a mapping")
    return {str(key): Path(str(value)) for key, value in raw.items()}

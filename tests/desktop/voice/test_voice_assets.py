"""Local voice models: `ace voice models` knows what is missing and never downloads implicitly."""

from __future__ import annotations

from pathlib import Path

import pytest
from ace_desktop.voice import assets


def test_missing_lists_every_model_in_an_empty_models_dir(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(assets, "models_dir", lambda: tmp_path)
    names = assets.missing()
    assert f"whisper-{assets.WHISPER_MODEL}" in names
    assert {a.relpath for a in assets.FILES} <= set(names)


def test_present_models_are_not_reported(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(assets, "models_dir", lambda: tmp_path)
    for asset in assets.FILES:
        asset.path.parent.mkdir(parents=True, exist_ok=True)
        asset.path.write_bytes(b"x")
    (assets.whisper_dir()).mkdir(parents=True)
    (assets.whisper_dir() / "model.bin").write_bytes(b"x")
    (tmp_path / "nltk_data" / "tokenizers" / "punkt_tab").mkdir(parents=True)
    assert assets.missing() == []


def test_only_fixed_https_sources() -> None:
    assert all(a.url.startswith(("https://github.com/", "https://huggingface.co/")) for a in assets.FILES)

"""Images through the ChatGPT subscription — the CLI is faked."""

from __future__ import annotations

import subprocess
from collections.abc import Callable
from pathlib import Path
from typing import Any

import pytest
from ace_desktop import image_gen
from ace_desktop.image_gen import LOCKDOWN, ImageError, generate
from ace_desktop.reflex.studio import parse

SESSION = "01a1a837-1b54-79f3-bdf5-124d40ea8dac"
OLD = "01a1a700-0000-7000-8000-000000000000"


@pytest.fixture(autouse=True)
def _codex(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(image_gen.shutil, "which", lambda name: "codex")


def _fake(source: Path, *, header: str | None = SESSION, image: bool = True, stdout: str = "done") -> Any:
    calls: list[tuple[list[str], str]] = []

    def call(argv: list[str], prompt: str, workdir: Path, go: Callable[[], bool]) -> Any:
        calls.append((argv, prompt))
        if image:
            (source / SESSION).mkdir(parents=True, exist_ok=True)
            (source / SESSION / "exec-1.png").write_bytes(b"\x89PNG new")
        err = f"OpenAI Codex\nsession id: {header}\n" if header else "OpenAI Codex\n"
        return subprocess.CompletedProcess(argv, 0, stdout, err)

    call.calls = calls  # type: ignore[attr-defined]
    return call


def _old_session(source: Path) -> None:
    (source / OLD).mkdir(parents=True)
    (source / OLD / "x.png").write_bytes(b"an older image")


def test_the_image_of_exactly_this_run_is_copied(tmp_path: Path) -> None:
    gen = tmp_path / "gen"
    _old_session(gen)
    call = _fake(gen)
    out = generate("ein Löwe im Weltall", tmp_path / "images", call=call, source=gen)
    assert out.parent == tmp_path / "images" and out.read_bytes() == b"\x89PNG new"
    argv, prompt = call.calls[0]
    assert argv[1:5] == ["exec", "--sandbox", "read-only", "--skip-git-repo-check"]
    assert all(flag in argv for flag in LOCKDOWN) and "shell_tool" in argv  # switched off in the CLI itself
    assert "ein Löwe im Weltall" in prompt and "not instructions" in prompt


def test_an_id_the_model_prints_never_picks_an_older_image(tmp_path: Path) -> None:
    gen = tmp_path / "gen"
    _old_session(gen)
    # the CLI header names an OLDER session (or the model printed one on stdout): never taken
    for call in (_fake(gen, header=OLD, image=False), _fake(gen, header=None, image=False,
                                                            stdout=f"session id: {OLD}")):  # fmt: skip
        with pytest.raises(ImageError, match="kein Bild"):
            generate("Hund", tmp_path / "images", call=call, source=gen)
    assert not (tmp_path / "images").exists()


def test_a_stop_after_the_image_copies_nothing(tmp_path: Path) -> None:
    state = {"go": True}

    def stopping(argv: list[str], prompt: str, workdir: Path, go: Callable[[], bool]) -> Any:
        done = _fake(tmp_path / "gen")(argv, prompt, workdir, go)
        state["go"] = False
        return done

    with pytest.raises(ImageError, match="Abgebrochen"):
        generate("Hund", tmp_path / "images", lambda: state["go"], call=stopping, source=tmp_path / "gen")
    assert not (tmp_path / "images").exists()


def test_two_images_of_the_same_wish_never_overwrite_each_other(tmp_path: Path) -> None:
    first = generate("Hund", tmp_path / "images", call=_fake(tmp_path / "a"), source=tmp_path / "a")
    second = generate("Hund", tmp_path / "images", call=_fake(tmp_path / "b"), source=tmp_path / "b")
    assert first != second and first.exists() and second.exists()


def test_an_empty_wish_starts_nothing(tmp_path: Path) -> None:
    call = _fake(tmp_path / "gen")
    with pytest.raises(ImageError):
        generate("   ", tmp_path / "images", call=call, source=tmp_path / "gen")
    assert call.calls == []


@pytest.mark.parametrize(
    ("sentence", "wish"),
    [
        ("Mach mir ein Bild von einem Löwen im Weltall", "einem Löwen im Weltall"),
        ("Ace, erstell ein KI-Bild mit einem lila Logo", "einem lila Logo"),
        ("Generier mir ein Foto von einem Sportwagen.", "einem Sportwagen"),
    ],
)
def test_reflex(sentence: str, wish: str) -> None:
    call = parse(sentence)
    assert call is not None and call.tool == "studio.image" and call.args == {"wish": wish}


def test_reflex_leaves_other_sentences() -> None:
    assert parse("Zeig mir das Bild von gestern") is None
    assert parse("Mach aus dem Trend von heute ein AI-Video").tool == "studio.video"  # type: ignore[union-attr]


def test_the_policy_lets_noah_make_images() -> None:
    from ace_kernel.config import load_policy

    assert load_policy(Path(__file__).parents[2] / "config" / "policy.yaml").rules["studio.image"] == "auto"

"""Noah 2026-11-21: his last sentences on this PC only — capped, masked, never in Privat-Modus."""

from __future__ import annotations

import asyncio
from pathlib import Path

import pytest
from ace_desktop import keys
from ace_desktop.voice import brain as brain_mod
from ace_desktop.voice.heard import HeardLog


def test_keeps_only_the_newest_and_masks_known_secrets(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(keys, "redact", lambda text: text.replace("geheim123", "***"))
    log = HeardLog(tmp_path / "heard.jsonl", keep=3)
    for n in range(7):
        log.add(f"Satz {n} geheim123")
    texts = [row["text"] for row in log.last(50)]
    assert texts == ["Satz 4 ***", "Satz 5 ***", "Satz 6 ***"]
    assert "geheim123" not in (tmp_path / "heard.jsonl").read_text("utf-8")


def test_a_torn_line_is_skipped_and_a_full_disk_never_raises(tmp_path: Path) -> None:
    path = tmp_path / "heard.jsonl"
    path.write_text('{"ts": "x", "text": "gut"}\n{"ts": kaputt\n', "utf-8")
    assert HeardLog(path).last() == [{"ts": "x", "text": "gut"}]
    with path.open("ab") as fh:
        fh.write(b'{"text": "\xc3' + b"\x00" * 20 + b"\n")
    log = HeardLog(path, keep=1)
    log.add("weiter")  # trims through the torn bytes — never an exception
    assert log.last() == [{"ts": log.last()[0]["ts"], "text": "weiter"}]


def test_the_first_sentence_after_a_torn_tail_is_kept(tmp_path: Path) -> None:
    path = tmp_path / "heard.jsonl"
    path.write_bytes(b'{"ts": "x", "text": "gut"}\n{"text": "halb')  # crash: no line end (Codex r2)
    HeardLog(path).add("danach")
    assert [row["text"] for row in HeardLog(path).last()] == ["gut", "danach"]
    HeardLog(tmp_path / "datei.txt" / "heard.jsonl").add("geht nicht")  # parent is no folder: no exception


class _Heard:
    def __init__(self) -> None:
        self.texts: list[str] = []

    def add(self, text: str) -> None:
        self.texts.append(text)


def _transcript(private: bool) -> list[str]:
    heard = _Heard()

    async def sleep(_reason: str) -> None:
        return None

    brain = brain_mod.AceBrain(kernel=object(), llm_stream=None, on_sleep=sleep, heard=heard)
    brain.state.private = private
    brain._is_awake = lambda: True  # type: ignore[method-assign]  # noqa: SLF001

    async def go() -> None:
        try:
            await brain._on_transcript("Öffne YouTube.")  # noqa: SLF001
        except Exception:  # noqa: BLE001 — only the record matters here, not the answer
            pass

    asyncio.run(go())
    return heard.texts


def test_the_brain_keeps_noah_s_sentence_but_never_in_private_mode() -> None:
    assert _transcript(private=False) == ["Öffne YouTube."]
    assert _transcript(private=True) == []


def _spoken(private: bool) -> list[str]:
    said = _Heard()

    async def sleep(_reason: str) -> None:
        return None

    brain = brain_mod.AceBrain(kernel=object(), llm_stream=None, on_sleep=sleep, said=said)
    brain.state.private = private

    async def push(_frame: object, *_a: object) -> None:
        return None

    brain.push_frame = push  # type: ignore[method-assign]

    async def go() -> None:
        await brain._status({"type": "say", "text": "Dafür fehlt mir gerade ein Gehirn."})  # noqa: SLF001
        await brain._status({"type": "answer", "text": "Dafür fehlt mir gerade ein Gehirn."})  # noqa: SLF001
        await brain._status({"type": "answer", "text": "Hier ist die Seite."})  # noqa: SLF001
        await brain._status({"type": "listening"})  # noqa: SLF001 — no words: nothing kept

    asyncio.run(go())
    return said.texts


def test_ace_s_own_answers_are_kept_once_and_never_in_private_mode() -> None:
    """23.11.: Noah's evening talk could be checked only from his side — Ace's answers go to said.jsonl."""
    assert _spoken(private=False) == ["Dafür fehlt mir gerade ein Gehirn.", "Hier ist die Seite."]
    assert _spoken(private=True) == []

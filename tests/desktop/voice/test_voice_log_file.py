"""20.11.: the voice server's warnings go to data/logs/voice.log too — and every line (file and console) is
masked, the traceback included (Codex: a key inside an error text must never be printed)."""

from __future__ import annotations

from pathlib import Path

import pytest
from ace_desktop import keys
from ace_desktop.voice import server
from loguru import logger

SECRET = "sk-live-0123456789abcdefghij"


@pytest.fixture(autouse=True)
def _secret(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(keys, "secret_values", lambda: [SECRET])


def _log_some() -> None:
    logger.info("nur eine Info")
    logger.warning(f"Groq lehnt ab: https://api.example/v1?key={SECRET} {{kein Format}}")
    try:
        raise ValueError(f"Schlüssel {SECRET} abgelehnt")
    except ValueError:
        logger.exception("Reflex fehlgeschlagen")


def test_warnings_reach_the_file_masked_with_their_traceback(tmp_path: Path) -> None:
    path = tmp_path / "logs" / "voice.log"
    sink = server.log_to_file(path)
    assert sink is not None
    try:
        _log_some()
    finally:
        logger.remove(sink)
    text = path.read_text("utf-8")
    assert "nur eine Info" not in text and SECRET not in text
    assert "Groq lehnt ab" in text and "{kein Format}" in text
    assert "Reflex fehlgeschlagen" in text and "ValueError: Schlüssel" in text  # the reason stays, masked


def test_a_failing_write_neither_breaks_the_caller_nor_prints_the_record(
    capsys: pytest.CaptureFixture[str],
) -> None:
    logger.remove()  # only the failing sink: another test's console sink must not print here (suite order)
    sink = logger.add(server._masked(lambda text: 1 / 0), level="WARNING")  # noqa: SLF001
    try:
        logger.warning(f"Schlüssel {SECRET}")  # no exception reaches Ace
    finally:
        logger.remove(sink)
        logger.add(lambda text: __import__("sys").stderr.write(text))
    assert SECRET not in capsys.readouterr().err


def test_the_console_is_masked_too(capsys: pytest.CaptureFixture[str]) -> None:
    try:
        server.mask_console()
        _log_some()
    finally:
        logger.remove()
        # loguru's console back for the other tests — resolved per line, never capsys' closed stream (Codex)
        logger.add(lambda text: __import__("sys").stderr.write(text))
    err = capsys.readouterr().err
    assert SECRET not in err and "Groq lehnt ab" in err and "nur eine Info" in err

"""PLAN §16: `.env` → Windows Credential Manager (`ace keys import`) — names in the output, never values."""

from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest
from ace_desktop import cli, doctor, key_import
from ace_desktop.key_import import import_file, plaintext_names

FAKE = "fake-groq-1234567890abcdef"  # test values only, never real keys


class Vault:
    def __init__(self, **start: str) -> None:
        self.data = dict(start)
        self.broken: set[str] = set()

    def get(self, name: str) -> str | None:
        return self.data.get(name)

    def set(self, name: str, value: str) -> None:
        if name in self.broken:
            raise RuntimeError(f"Tresor kaputt: {value}")  # an error that would echo the value
        self.data[name] = value


def env(tmp_path: Path, text: str, name: str = ".env") -> Path:
    path = tmp_path / name
    path.write_bytes(text.encode("utf-8"))
    return path


def run(path: Path, vault: Vault, **kwargs: Any) -> key_import.ImportResult:
    return import_file(path, vault_get=vault.get, vault_set=vault.set, **kwargs)


def test_known_keys_move_after_read_back_and_everything_else_stays(tmp_path: Path) -> None:
    text = (
        f"# Ace\nGROQ_API_KEY={FAKE}\nexport TELEGRAM_BOT_TOKEN='tg-fake-token-xyz'\n"
        "MEIN_EIGENES=wert\nOPENAI_API_KEY=sk-fake-openai\nELEVENLABS_VOICE_ID=voice-fake\n"
    )
    path = env(tmp_path, text)
    vault = Vault()
    result = run(path, vault)
    assert sorted(result.moved) == ["ELEVENLABS_VOICE_ID", "GROQ_API_KEY", "TELEGRAM_BOT_TOKEN"]
    assert vault.data["GROQ_API_KEY"] == FAKE and vault.data["TELEGRAM_BOT_TOKEN"] == "tg-fake-token-xyz"
    assert result.foreign == ["OPENAI_API_KEY"] and result.unknown == ["MEIN_EIGENES"]
    assert path.read_text("utf-8") == "# Ace\nMEIN_EIGENES=wert\nOPENAI_API_KEY=sk-fake-openai\n"


def test_a_different_value_in_the_vault_is_never_overwritten_unasked(tmp_path: Path) -> None:
    path = env(tmp_path, f"GROQ_API_KEY={FAKE}\nGEMINI_API_KEY=gem-fake\n")
    vault = Vault(GROQ_API_KEY="older-fake-value", GEMINI_API_KEY="gem-fake")
    result = run(path, vault)
    assert result.conflict == ["GROQ_API_KEY"] and result.already == ["GEMINI_API_KEY"]
    assert vault.data["GROQ_API_KEY"] == "older-fake-value"
    assert path.read_text("utf-8") == f"GROQ_API_KEY={FAKE}\n"  # the conflicting line stays
    assert run(path, vault, overwrite=True).moved == ["GROQ_API_KEY"] and vault.data["GROQ_API_KEY"] == FAKE


def test_a_vault_error_keeps_the_line_and_never_shows_the_value(tmp_path: Path) -> None:
    path = env(tmp_path, f"GROQ_API_KEY={FAKE}\n")
    vault = Vault()
    vault.broken.add("GROQ_API_KEY")
    result = run(path, vault)
    assert result.failed == ["GROQ_API_KEY"] and FAKE in path.read_text("utf-8")
    assert FAKE not in result.text(".env")


def test_a_read_back_that_differs_counts_as_failed(tmp_path: Path) -> None:
    path = env(tmp_path, f"GROQ_API_KEY={FAKE}\n")
    result = import_file(path, vault_get=lambda n: None, vault_set=lambda n, v: None)
    assert result.failed == ["GROQ_API_KEY"] and FAKE in path.read_text("utf-8")


def test_repeated_or_multiline_entries_are_left_alone(tmp_path: Path) -> None:
    path = env(tmp_path, f'GROQ_API_KEY=a-fake\nGROQ_API_KEY={FAKE}\nMAIL_PASSWORD="zeile1\nzeile2"\n')
    vault = Vault()
    result = run(path, vault)
    assert sorted(result.failed) == ["GROQ_API_KEY", "MAIL_PASSWORD"] and vault.data == {}


def test_the_example_file_keeps_its_names_and_crlf(tmp_path: Path) -> None:
    path = env(tmp_path, f"# Vorlage\r\nGROQ_API_KEY={FAKE}\r\nTELEGRAM_BOT_TOKEN=\r\n", ".env.example")
    result = run(path, Vault(), blank=True)
    assert result.moved == ["GROQ_API_KEY"]
    assert path.read_bytes() == b"# Vorlage\r\nGROQ_API_KEY=\r\nTELEGRAM_BOT_TOKEN=\r\n"


def test_doctor_names_plaintext_keys_but_never_values(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    env(tmp_path, f"GROQ_API_KEY={FAKE}\nMEIN_EIGENES=x\n")
    env(tmp_path, "TELEGRAM_BOT_TOKEN=tg-fake-token-xyz\n", ".env.example")
    monkeypatch.setattr(doctor, "repo_root", lambda: tmp_path)
    assert plaintext_names(tmp_path / ".env") == ["GROQ_API_KEY"]
    found = doctor.check_plaintext_keys()
    assert [f.status for f in found] == [doctor.WARN, doctor.BAD]
    assert all(FAKE not in f.text and "tg-fake" not in f.text for f in found)
    (tmp_path / ".env").unlink()
    (tmp_path / ".env.example").unlink()
    assert doctor.check_plaintext_keys()[0].status == doctor.OK


def test_the_cli_moves_and_prints_only_names(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    env(tmp_path, f"GROQ_API_KEY={FAKE}\n")
    env(tmp_path, "TELEGRAM_BOT_TOKEN=tg-fake-token-xyz\n", ".env.example")
    monkeypatch.setenv("ACE_ROOT", str(tmp_path))
    vault = Vault()
    monkeypatch.setattr(key_import, "_vault_get", vault.get)
    monkeypatch.setattr(key_import, "_vault_set", vault.set)
    assert cli.main(["keys", "import"]) == 0
    out = capsys.readouterr().out
    assert "GROQ_API_KEY" in out and "ace keys import --example" in out and FAKE not in out
    assert "tg-fake" not in out and (tmp_path / ".env").read_text("utf-8") == ""
    assert cli.main(["keys", "import", "--example"]) == 0
    assert (tmp_path / ".env.example").read_text("utf-8") == "TELEGRAM_BOT_TOKEN=\n"
    assert cli.main(["keys", "status"]) == 0
    status = capsys.readouterr().out
    assert "Windows-Tresor" in status and FAKE not in status and "tg-fake" not in status


def test_an_empty_duplicate_never_hides_a_plaintext_secret(tmp_path: Path) -> None:
    """Codex round 1: dotenv keeps only the LAST assignment — every one is looked at."""
    path = env(tmp_path, f"GROQ_API_KEY={FAKE}\nGROQ_API_KEY=\n", ".env.example")
    assert plaintext_names(path) == ["GROQ_API_KEY"]
    result = run(path, Vault(), blank=True)
    assert result.failed == ["GROQ_API_KEY"] and FAKE in path.read_text("utf-8")  # said, not silently ok


def test_a_key_used_by_another_line_stays(tmp_path: Path) -> None:
    """Codex round 1: removing NAME would empty ${NAME} elsewhere — so NAME is not moved."""
    path = env(tmp_path, f"GROQ_API_KEY={FAKE}\nMEIN_TOKEN=${{GROQ_API_KEY}}\nGEMINI_API_KEY=${{ANDERES}}\n")
    vault = Vault()
    result = run(path, vault)
    assert sorted(result.failed) == ["GEMINI_API_KEY", "GROQ_API_KEY"] and vault.data == {}


def test_a_failed_replace_leaves_no_secret_copy(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Codex round 1: the temp file holds the secrets that stay — it must never be left behind."""
    path = env(tmp_path, f"GROQ_API_KEY={FAKE}\nMAIL_PASSWORD=bleibt-fake\n")
    vault = Vault(MAIL_PASSWORD="anderer-fake")  # conflict: stays in the file (and in the temp file)

    def locked(src: Any, dst: Any) -> None:
        raise PermissionError("gesperrt")

    monkeypatch.setattr(key_import.os, "replace", locked)
    with pytest.raises(PermissionError):
        run(path, vault)
    assert sorted(p.name for p in tmp_path.iterdir()) == [".env"]  # no .env.ace-tmp left
    assert FAKE in path.read_text("utf-8")  # untouched


def test_temp_files_are_ignored_by_git() -> None:
    import subprocess

    repo = Path(__file__).resolve().parents[2]
    for name in (".env.ace-tmp", ".env.example.ace-tmp"):
        done = subprocess.run(["git", "-C", str(repo), "check-ignore", "-q", name], check=False)
        assert done.returncode == 0, name


def test_odd_line_breaks_and_blank_lines_never_confuse_the_rewrite(tmp_path: Path) -> None:
    """Codex round 2: no editing by line numbers — the parser's own pieces are put back together."""
    path = env(
        tmp_path, f"# a b\n\n\nGROQ_API_KEY={FAKE}\r\n  GEMINI_API_KEY=gem-fake\n# ende", ".env.example"
    )
    result = run(path, Vault(), blank=True)
    assert sorted(result.moved) == ["GEMINI_API_KEY", "GROQ_API_KEY"]
    assert path.read_text("utf-8", newline="") == "# a b\n\n\nGROQ_API_KEY=\r\nGEMINI_API_KEY=\n# ende"
    assert FAKE not in path.read_text("utf-8")


def test_a_temp_file_that_is_not_ours_is_neither_used_nor_deleted(tmp_path: Path) -> None:
    """Codex round 2: another run's temp file stays; this run changes nothing and says so by failing."""
    path = env(tmp_path, f"GROQ_API_KEY={FAKE}\n")
    other = tmp_path / ".env.ace-tmp"
    other.write_text("fremd", "utf-8")
    with pytest.raises(FileExistsError):
        run(path, Vault())
    assert other.read_text("utf-8") == "fremd" and FAKE in path.read_text("utf-8")

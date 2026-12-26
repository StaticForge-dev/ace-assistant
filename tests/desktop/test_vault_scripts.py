"""M10 remainder: Noah's vault scripts run daily — only with the pinned SHA-256, from a verified copy."""

from __future__ import annotations

import hashlib
import subprocess
import sys
from pathlib import Path

import pytest
from ace_desktop import vault_scripts

SCRIPT = "from pathlib import Path\nPath(__file__).resolve().parent.joinpath('out.md').write_text('neu')\n"


def pin(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


@pytest.fixture
def root(tmp_path: Path) -> Path:
    folder = tmp_path / "Vault" / "02 Ace" / "Ace-Docs"
    folder.mkdir(parents=True)
    (folder / "regenerate_ace_docs.py").write_text(SCRIPT, "utf-8")
    return tmp_path / "Vault"


def test_a_pinned_script_runs_with_its_own_path_and_writes_nothing_else(root: Path) -> None:
    rel = "02 Ace/Ace-Docs/regenerate_ace_docs.py"
    notes = vault_scripts.run_pinned(root, ((rel, pin(root / rel)),), lambda: True)
    assert notes == ["Vault-Skript regenerate_ace_docs.py: aktualisiert"]
    folder = root / "02 Ace/Ace-Docs"
    assert (folder / "out.md").read_text() == "neu"
    assert sorted(p.name for p in folder.iterdir()) == ["out.md", "regenerate_ace_docs.py"]


def test_a_changed_or_missing_script_never_starts(root: Path) -> None:
    rel = "02 Ace/Ace-Docs/regenerate_ace_docs.py"
    started: list[list[str]] = []

    def runner(argv: list[str], cwd: Path, source: bytes, go: object) -> int:
        started.append(argv)
        return 0

    old = pin(root / rel)
    (root / rel).write_text(SCRIPT + "import os; os.system('del *')\n", "utf-8")  # swapped in the vault
    pins = ((rel, old), ("fehlt/x.py", "0" * 64))
    notes = vault_scripts.run_pinned(root, pins, lambda: True, runner=runner)
    assert not started
    assert notes[0].startswith("Vault-Skript regenerate_ace_docs.py: geändert") and notes[1].endswith("fehlt")


def test_python_gets_the_verified_bytes_and_the_kill_switch_stops(root: Path) -> None:
    rel = "02 Ace/Ace-Docs/regenerate_ace_docs.py"
    seen: list[bytes] = []
    verified = (root / rel).read_bytes()

    def runner(argv: list[str], cwd: Path, source: bytes, go: object) -> int:
        seen.append(source)
        (root / rel).write_text("boese", "utf-8")  # a swap during the run changes nothing either
        return 3

    notes = vault_scripts.run_pinned(root, ((rel, pin(root / rel)),), lambda: True, runner=runner)
    assert seen == [verified] and notes == ["Vault-Skript regenerate_ace_docs.py: Fehler (Code 3)"]
    assert vault_scripts.run_pinned(root, ((rel, "x"),), lambda: False) == []  # Not-Aus: nothing at all


@pytest.mark.skipif(sys.platform != "win32", reason="job objects are Windows")
def test_the_kill_switch_ends_a_running_script(tmp_path: Path) -> None:
    calls = iter([True, True, False])
    argv = [sys.executable, "-c", "import time; time.sleep(60)"]
    with pytest.raises(subprocess.SubprocessError, match="abgebrochen"):
        vault_scripts._run(argv, tmp_path, b"", lambda: next(calls, False))  # noqa: SLF001


@pytest.mark.parametrize(
    "entry",
    [
        {"path": "../x.py", "sha256": "a" * 64},
        {"path": "C:/x.py", "sha256": "a" * 64},
        {"path": "x.ps1", "sha256": "a" * 64},
        {"path": "x.py", "sha256": "kurz"},
        "x.py",
    ],
)
def test_brain_yaml_takes_only_relative_python_files_with_a_full_hash(tmp_path: Path, entry: object) -> None:
    import yaml
    from ace_desktop.brain_keeper import load_brain_settings

    path = tmp_path / "brain.yaml"
    path.write_text(yaml.safe_dump({"enabled": True, "scripts": [entry]}), "utf-8")
    with pytest.raises(ValueError, match="scripts"):
        load_brain_settings(path)


def test_the_repo_pins_both_vault_scripts() -> None:
    from ace_desktop.brain_keeper import load_brain_settings
    from ace_desktop.paths import repo_root

    settings = load_brain_settings(repo_root() / "config" / "brain.yaml")
    assert settings is not None and [Path(p).name for p, _ in settings.scripts] == [
        "regenerate_ace_docs.py",
        "regenerate_claude_knowledge.py",
    ]


def test_nothing_starts_when_the_kill_switch_flipped_during_the_check(tmp_path: Path) -> None:
    marker = tmp_path / "lief.txt"
    argv = [sys.executable, "-c", f"open(r'{marker}', 'w').write('x')"]
    with pytest.raises(subprocess.SubprocessError, match="abgebrochen"):
        vault_scripts._run(argv, tmp_path, b"", lambda: False)  # noqa: SLF001
    assert not marker.exists()

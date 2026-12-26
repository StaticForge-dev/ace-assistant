"""The build-session bash guard blocks the known-destructive patterns (CLAUDE.md hard rules)."""

from __future__ import annotations

import importlib.util
from pathlib import Path

import pytest

_SPEC = importlib.util.spec_from_file_location(
    "bash_guard", Path(__file__).resolve().parents[2] / ".claude" / "hooks" / "bash_guard.py"
)
assert _SPEC and _SPEC.loader
guard = importlib.util.module_from_spec(_SPEC)
_SPEC.loader.exec_module(guard)


@pytest.mark.parametrize(
    "command",
    [
        "git reset --hard HEAD~1",
        "git push --force origin main",
        "git commit --no-verify -m x",
        "rm -rf /",
        "cat .env",
        "Get-Content C:\\Ace2.0-public\\.env.local",
        "type %USERPROFILE%\\.claude\\.credentials.json",
        "Remove-Item C:\\Ace\\ace\\doctor.py",
        "git -C C:\\Ace commit -am x",
        "echo x > C:/Ace/notes.txt",
        "Write-Output $env:TELEGRAM_BOT_TOKEN",
        "echo $GROQ_API_KEY",
        "echo %GEMINI_API_KEY%",
        "[Environment]::GetEnvironmentVariable('ANTHROPIC_API_KEY')",
        "printenv",
        "env | sort",
        "Get-ChildItem env:",
        "python -c \"print(open('.env').read())\"",
        "node -e \"require('dotenv').config(); console.log(process.env)\"",
        "python -c \"import keyring; print(keyring.get_password('ace2','GROQ_API_KEY'))\"",
    ],
)
def test_blocked(command: str) -> None:
    assert guard.check(command)


@pytest.mark.parametrize(
    "command",
    [
        "git -C C:\\Ace log --oneline",
        "Get-Content C:\\Ace\\ace\\doctor.py",
        "Remove-Item C:\\Ace2.0-public\\data\\tmp.json",
        "cat .env.example",
        "uv run pytest",
        "uv venv",
        "uv run python packages/protocol/gen/generate.py --check",
        "echo $env:ACE_ROOT",
        "Set-Location C:\\Ace2.0-public",
        '"exit=$LASTEXITCODE"',
        "git commit -m 'M0: protocol'",
    ],
)
def test_allowed(command: str) -> None:
    assert guard.check(command) is None

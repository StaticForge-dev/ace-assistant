"""PreToolUse guard for Bash/PowerShell in the build session (PLAN §5 hooks, CLAUDE.md hard rules).

Exit code 2 blocks the command and shows the reason to Claude. Deliberately small and
deterministic: it catches the known-destructive and secret-revealing patterns. It is defense in
depth, not a security boundary — secrets stay out of reach because they live in the credential
store / .env and every stored or displayed error text goes through ``keys.redact``.
"""

from __future__ import annotations

import json
import re
import sys

_ACE1_PATH = r"(?:[a-z]:[\\/]+|/[a-z]/)ace(?=[\\/\"'\s]|$)"
_MUTATING = (
    r"\b(rm|del|erase|rmdir|mv|move|move-item|remove-item|rename-item|ren|set-content|add-content|"
    r"out-file|new-item|copy-item|cp|tee)\b"
    r"|\bgit\b.*\b(commit|checkout|reset|add|restore|clean|stash|push|merge|rebase|apply)\b"
    r"|>|\bsed\s+-i\b"
)
_SECRET_FILE = r"(\.env(?![\w.])|\.env\.(?!example\b)\w+|\.credentials\.json|auth\.json)"
_READERS = r"\b(cat|type|get-content|gc|more|less|head|tail|bat|nl|strings|xxd)\b"
_SECRET_NAME = r"[A-Za-z0-9_]*(?:KEY|TOKEN|SECRET|PASSWORD|PASSWD|CREDENTIAL)[A-Za-z0-9_]*"
_NO_SECRETS = "Secrets nie in den Chat: keine Secret-Variablen, .env oder Credentials ausgeben."

RULES: tuple[tuple[re.Pattern[str], str], ...] = (
    (
        re.compile(r"\bgit\s+reset\s+--hard\b", re.I),
        "git reset --hard ist gesperrt (Ace-1-Lehre). Nutze einen neuen Commit.",
    ),
    (re.compile(r"\bgit\s+push\b.*(--force\b|\s-f\b)", re.I), "Force-Push ist gesperrt."),
    (re.compile(r"--no-verify\b|--no-gpg-sign\b", re.I), "Hooks/Signatur überspringen ist gesperrt."),
    (
        re.compile(r"\brm\s+-\w*r\w*\s+(/|~|[a-z]:[\\/]?)(\s|$)", re.I),
        "Rekursives Löschen von Laufwerk/Home ist gesperrt.",
    ),
    (re.compile(_READERS + r"[^|;&\n]*" + _SECRET_FILE, re.I), _NO_SECRETS),
    (re.compile(r"\$env:" + _SECRET_NAME, re.I), _NO_SECRETS),
    (re.compile(r"\$\{?" + _SECRET_NAME + r"\b", re.I), _NO_SECRETS),
    (re.compile(r"%" + _SECRET_NAME + r"%", re.I), _NO_SECRETS),
    (re.compile(r"getenvironmentvariable\(\s*['\"]" + _SECRET_NAME, re.I), _NO_SECRETS),
    (
        re.compile(r"(^|[\s;|&(])(printenv|env|set)\s*($|[|;&>)])|\b(get-childitem|gci|dir|ls)\s+env:", re.I),
        "Die komplette Umgebung nicht ausgeben (enthält Secrets).",
    ),
    (
        re.compile(
            r"\b(python3?|py|node|deno|bun|ruby|perl|pwsh|powershell)\b[^\n]*"
            r"(\.env(?![\w.])|\.credentials\.json|auth\.json|dotenv|keyring)",
            re.I,
        ),
        _NO_SECRETS,
    ),
)


def check(command: str) -> str | None:
    for pattern, reason in RULES:
        if pattern.search(command):
            return reason
    if re.search(_ACE1_PATH, command, re.I) and re.search(_MUTATING, command, re.I):
        return "Ace 1 (C:\\Ace) ist nur lesbar — keine ändernden Befehle dort."
    return None


def main() -> int:
    try:
        event = json.load(sys.stdin)
    except json.JSONDecodeError:
        return 0
    reason = check(str(event.get("tool_input", {}).get("command", "")))
    if reason:
        print(f"Blockiert vom Ace-Bash-Guard: {reason}", file=sys.stderr)
        return 2
    return 0


if __name__ == "__main__":
    sys.exit(main())

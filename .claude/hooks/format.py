"""PostToolUse formatter: ruff for Python, prettier for TS/JS/JSON/CSS. Never blocks."""

from __future__ import annotations

import json
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
GENERATED = {
    ROOT / "packages/protocol/python/src/ace_protocol/models.py",
    ROOT / "packages/protocol/ts/src/generated.ts",
}
PRETTIER_SUFFIXES = {".ts", ".tsx", ".js", ".mjs", ".json", ".css", ".html"}


def main() -> int:
    try:
        event = json.load(sys.stdin)
    except json.JSONDecodeError:
        return 0
    raw = event.get("tool_input", {}).get("file_path")
    if not raw:
        return 0
    path = Path(raw).resolve()
    if path in GENERATED or ROOT not in path.parents or "node_modules" in path.parts:
        return 0
    if path.suffix == ".py":
        tool = ROOT / ".venv" / "Scripts" / "ruff.exe"
        cmd = [str(tool), "format", "--quiet", str(path)]
    elif path.suffix in PRETTIER_SUFFIXES and "fixtures" not in path.parts:
        tool = ROOT / "node_modules" / ".bin" / "prettier.cmd"
        cmd = [str(tool), "--write", "--log-level", "warn", str(path)]
    else:
        return 0
    if tool.exists():
        subprocess.run(cmd, cwd=ROOT, timeout=60, check=False)
    return 0


if __name__ == "__main__":
    sys.exit(main())

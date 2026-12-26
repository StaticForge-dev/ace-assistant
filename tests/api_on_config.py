"""A copy of ``config/`` with the paid Claude API switched back on for the PC (as it was 6.–24.11.).

Noah 2026-11-24 („nur mein Abo“) turned it off in the real ``providers.yaml``/``models.yaml``; the API path
stays tested here so „wieder an“ is one line away and still works. Same for the billed Gemini fallback (Noah
2026-12-03 „Gemini raus“, Codex 35.01): back in after Groq, as it was since 2026-09-21.
"""

from __future__ import annotations

import re
import shutil
import tempfile
from pathlib import Path

REAL = Path(__file__).resolve().parents[1] / "config"
SUB_FIRST = (
    "    - { provider: claude_cli, model: default }\n"
    "    - { provider: anthropic_api_desktop, model: claude-haiku-5-5 }"
)


def api_on_config() -> Path:
    target = Path(tempfile.mkdtemp(prefix="ace-api-on-")) / "config"
    shutil.copytree(REAL, target)
    providers = (target / "providers.yaml").read_text("utf-8")
    for name, host in (("anthropic_api_desktop", "desktop"), ("anthropic_api", "core")):
        block = re.search(rf"\n  {name}:\n(?:    .*\n)+", providers)
        assert block is not None and "    hosts: []\n" in block.group(0), name
        providers = providers.replace(
            block.group(0), block.group(0).replace("    hosts: []\n", f"    hosts: [{host}]\n", 1), 1
        )
    (target / "providers.yaml").write_text(providers, "utf-8")
    models = (target / "models.yaml").read_text("utf-8")
    for line in (
        SUB_FIRST,
        "    - { provider: claude_cli, model: default } # Noah 2026-11-24: subscription only\n",
    ):
        assert line in models, line
    models = models.replace(
        SUB_FIRST,
        "    - { provider: anthropic_api_desktop, model: claude-haiku-5-5 }",
        1,
    ).replace("    - { provider: claude_cli, model: default } # Noah 2026-11-24: subscription only\n", "", 1)
    gemini = "    - { provider: gemini_free, model: gemini-2.5-flash }\n"
    cerebras = "    - { provider: cerebras, model: gpt-oss-120b }\n"
    assert models.count(cerebras) == 2 and "gemini_free" not in models
    models = models.replace(cerebras, gemini + cerebras)  # both voice stages: after Groq, before Cerebras
    worker = re.search(r"\n  public_worker:.*\n", models)
    assert worker is not None
    models = models.replace(worker.group(0), worker.group(0) + gemini, 1)
    (target / "models.yaml").write_text(models, "utf-8")
    return target

"""Voice brain on Noah's Claude subscription through the official ``claude`` CLI (ADR 0002: allowed on the
PC for every data class; never on the VPS).

Measured 2026-09-16 on Noah's PC: a normal ``claude -p`` call takes 11–14 s (plugins, MCP servers,
hooks load every time), a slim call ~5.5 s. So Ace keeps ONE headless process alive in stream-json mode
— no settings sources, no MCP servers, no tools, the fast model — and only sends each new sentence:
first word after ~2 s, and follow-up questions keep their context.

The process never gets tools: in the voice conversation Claude only talks. Actions stay with the reflex
layer and the kernel executor.
"""

from __future__ import annotations

import asyncio
import json
from collections.abc import AsyncIterator
from pathlib import Path

from loguru import logger

from ..limits import claude_path

MODEL = "haiku"
TURN_TIMEOUT_S = 45.0
#: one whole request at most (start, send, every event) — a CLI that keeps sending progress never holds
#: the session forever (Codex 40.06)
REQUEST_TIMEOUT_S = 180.0
_LINE_LIMIT = 1 << 22  # the init event lists capabilities; keep generous line buffers


class ClaudeSession:
    def __init__(
        self,
        system_prompt: str,
        *,
        cwd: Path | None = None,
        model: str = MODEL,
        argv: list[str] | None = None,  # tests: a fake CLI speaking the same protocol
    ) -> None:
        self._system_prompt = system_prompt
        self._cwd = cwd or Path.home()
        self._model = model
        self._argv = argv
        self._proc: asyncio.subprocess.Process | None = None
        self._lock = asyncio.Lock()
        self._unfinished = False  # a turn was abandoned (barge-in) before its result arrived

    def argv(self) -> list[str]:
        if self._argv is not None:
            return self._argv
        executable = claude_path()
        if executable is None:
            raise RuntimeError("Die claude-CLI ist nicht installiert.")
        return [
            executable, "-p",
            "--model", self._model,
            "--setting-sources", "",
            "--strict-mcp-config", "--mcp-config", '{"mcpServers":{}}',
            "--tools", "",
            "--system-prompt", self._system_prompt,
            "--no-session-persistence",
            "--input-format", "stream-json", "--output-format", "stream-json",
            "--include-partial-messages", "--verbose",
        ]  # fmt: skip

    @property
    def running(self) -> bool:
        return self._proc is not None and self._proc.returncode is None

    async def start(self) -> None:
        if self.running:
            return
        self._proc = await asyncio.create_subprocess_exec(
            *self.argv(),
            stdin=asyncio.subprocess.PIPE,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.DEVNULL,
            cwd=str(self._cwd),
            limit=_LINE_LIMIT,
        )
        self._unfinished = False

    async def close(self) -> None:
        proc, self._proc = self._proc, None
        if proc is None:
            return
        if proc.stdin is not None and not proc.stdin.is_closing():
            proc.stdin.close()
        if proc.returncode is None:
            proc.kill()
        await proc.wait()

    async def warm_up(self) -> None:
        """One throwaway turn so the CLI's first-message initialisation is not paid by Noah's question."""
        try:
            async for _ in self.ask("Antworte nur mit: bereit"):
                pass
        except Exception as exc:  # noqa: BLE001 — a failed warm-up only means the first answer is slower
            logger.debug(f"Claude-Aufwärmen fehlgeschlagen: {exc}")

    async def _event(self, deadline: float) -> dict:
        assert self._proc is not None and self._proc.stdout is not None
        left = deadline - asyncio.get_running_loop().time()
        line = await asyncio.wait_for(self._proc.stdout.readline(), max(0.0, min(TURN_TIMEOUT_S, left)))
        if not line:
            await self.close()
            raise RuntimeError("Die claude-CLI hat sich beendet.")
        try:
            return json.loads(line)
        except json.JSONDecodeError:
            return {}

    def _abandon(self) -> None:
        """A turn was cut off (barge-in, cancelled task): kill the process at once instead of reading the rest
        of the old answer away — that could take many seconds before Noah's next question. The next ``ask``
        starts a fresh process; Claude's side of the conversation context is lost with it."""
        proc, self._proc, self._unfinished = self._proc, None, False
        if proc is not None and proc.returncode is None:
            try:
                proc.kill()
            except ProcessLookupError:
                pass
            asyncio.get_running_loop().create_task(proc.wait())  # reap without blocking the voice

    async def ask(self, text: str) -> AsyncIterator[str]:
        async with self._lock:
            deadline = asyncio.get_running_loop().time() + REQUEST_TIMEOUT_S
            try:
                await asyncio.wait_for(self.start(), REQUEST_TIMEOUT_S)
                self._unfinished = True  # from here on any failure kills the process (finally below)
                assert self._proc is not None and self._proc.stdin is not None
                message = {"type": "user", "message": {"role": "user", "content": text}}
                from ..limits import WATCH, note_cli

                generation = WATCH.generation("claude")  # read BEFORE the request goes out (Codex)
                self._proc.stdin.write((json.dumps(message, ensure_ascii=False) + "\n").encode("utf-8"))
                left = deadline - asyncio.get_running_loop().time()  # 40.06: one absolute deadline for all
                await asyncio.wait_for(self._proc.stdin.drain(), max(0.0, min(TURN_TIMEOUT_S, left)))
                while True:
                    try:
                        event = await self._event(deadline)
                    except TimeoutError:
                        logger.warning("Claude antwortet nicht — Prozess wird neu gestartet")
                        raise RuntimeError("Claude hat nicht rechtzeitig geantwortet.") from None
                    kind = event.get("type")
                    if kind == "stream_event":
                        delta = event.get("event", {})
                        if (
                            delta.get("type") == "content_block_delta"
                            and delta.get("delta", {}).get("type") == "text_delta"
                        ):
                            yield delta["delta"]["text"]
                    elif kind == "result":
                        self._unfinished = False
                        # the Abo-Wächter (PLAN §7): the CLI's own result event — an error marked is_error
                        # (limit/login) shows in the status bar, a good answer clears it
                        failed = event.get("is_error") is True
                        said = {"is_error": failed, "result": str(event.get("result") or "")[:4000]}
                        note_cli("claude", 1 if failed else 0, json.dumps(said), generation=generation)
                        if event.get("is_error"):
                            raise RuntimeError(
                                f"Claude meldet einen Fehler: {str(event.get('result'))[:200]}"
                            )
                        return
            finally:
                if self._unfinished:  # cancelled, closed early or timed out mid-answer
                    self._abandon()

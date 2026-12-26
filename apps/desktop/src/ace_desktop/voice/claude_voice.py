"""Claude over the API as Ace's voice brain on the PC (M9b, Noah 2026-11-06: „so gut wie immer Claude“ —
Sonnet 5.5 for almost everything, Opus 5.5 for complex orders; fast, smart, never lying).

* Official ``anthropic`` SDK, async streaming; text pieces go to the voice as they come, tool calls come back
  as the same ``brain_tools.ToolCalls`` Groq sends, so the kernel executor runs them as always.
* The key is ``ACE_SERVER_ANTHROPIC_KEY`` from the Windows vault (Noah's one Anthropic key) — never
  ``ANTHROPIC_API_KEY`` (the subscription CLI would switch to API billing), never in a log line.
* Money: ``SpendGuard`` (``budget.yaml`` → ``anthropic_api_desktop``) books the worst case BEFORE sending and
  settles to the real usage afterwards; cap used up → the provider is unavailable and Ace tells Noah.
* Prompt caching: tools + the fixed persona are one cached prefix; time and facts follow uncached.
* No server-side fallback (Codex M9b: it bills attempts one reservation does not cover); a refusal is said.
"""

from __future__ import annotations

import json
import re
from collections.abc import AsyncIterator
from typing import Any

PROVIDER = "anthropic_api_desktop"
KEY = "ACE_SERVER_ANTHROPIC_KEY"
CACHE_READ_USD_PER_MTOK = 0.20  # Opus 5.5; Sonnet may be lower — the higher price never undercounts
#: a 1-hour cache write costs 2× the input price (5 min: 1.25×) — every write is priced at the higher one
CACHE_WRITE = 2.0
OVERHEAD_TOKENS = 2000  # the API's injected tool-use prompt and framing, not in our serialised bytes
#: HTTP answers that come before any model work (no retries: max_retries=0) → the reservation is released
_REJECTED_BEFORE_WORK = frozenset({400, 402, 404, 413, 429})
_MONEY_WORDS = ("credit", "billing", "spend limit", "spending limit", "spend cap", "balance")
TIMEOUT_S = 30.0
FIRST_WORD_S = 15.0  # a tool-only answer streams no text before its end; Opus thinks a little first
MAX_TOKENS = {"opus": 4096, "default": 2048}
TURN_STATS: dict[str, int] = {}

_COMPLEX = re.compile(
    r"\b(?:plan\w*|strategie\w*|analysier\w*|analyse|vergleich\w*|recherchier\w*|serie|folgen|mehrere"
    r"|schritt\w*|konzept\w*|programmier\w*|code|skript\w*|ausf(?:ü|ue)hrlich\w*|businessplan|optimier\w*"
    r"|bewert\w*|warum genau|wie funktioniert|erkl(?:ä|ae)r\w* mir genau|zusammenfass\w*|auftrag)\b",
    re.I,
)


def is_complex(text: str) -> bool:
    words = len((text or "").split())
    return words >= 30 or bool(_COMPLEX.search(text or ""))


def tools(offered: list[dict[str, Any]] | None) -> list[dict[str, Any]]:
    """OpenAI ``tools`` (``brain_tools.schemas``) → Anthropic tool definitions, order kept (cache prefix)."""
    out = []
    for t in offered or []:
        fn = t.get("function") or {}
        out.append(
            {
                "name": fn["name"],
                "description": fn.get("description") or "",
                "input_schema": fn.get("parameters") or {"type": "object", "properties": {}},
            }
        )
    return out


def messages(history: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """The OpenAI-shaped conversation (user/assistant text, ``tool_calls``, ``tool`` results) → Anthropic."""
    out: list[dict[str, Any]] = []

    def add(role: str, content: Any) -> None:
        if out and out[-1]["role"] == role:  # tool results after tool results, or user after user: one turn
            prev = out[-1]["content"]
            prev = prev if isinstance(prev, list) else [{"type": "text", "text": prev}]
            more = content if isinstance(content, list) else [{"type": "text", "text": content}]
            out[-1]["content"] = prev + more
        else:
            out.append({"role": role, "content": content})

    for m in history:
        role = m.get("role")
        if role == "assistant" and m.get("tool_calls"):
            said = m.get("content")
            blocks: list[dict[str, Any]] = (
                [{"type": "text", "text": said}] if isinstance(said, str) and said else []
            )
            for c in m["tool_calls"]:
                try:
                    data = json.loads((c.get("function") or {}).get("arguments") or "{}")
                except ValueError:
                    data = {}
                blocks.append(
                    {
                        "type": "tool_use",
                        "id": c["id"],
                        "name": (c.get("function") or {}).get("name", ""),
                        "input": data if isinstance(data, dict) else {},
                    }
                )
            add("assistant", blocks)
        elif role == "tool":
            add("user", [{"type": "tool_result", "tool_use_id": m["tool_call_id"], "content": m["content"]}])
        elif role in ("user", "assistant") and isinstance(m.get("content"), str) and m["content"]:
            add(role, m["content"])
    while out and out[0]["role"] != "user":  # the API needs a user turn first
        out.pop(0)
    return out


def _note_cache(usage: Any) -> None:
    """The sentence's first round only: the wait before Noah hears anything."""
    if usage is None or "cache_read" in TURN_STATS:
        return
    TURN_STATS.update(
        cache_read=int(getattr(usage, "cache_read_input_tokens", 0) or 0),
        cache_write=int(getattr(usage, "cache_creation_input_tokens", 0) or 0),
        fresh_in=int(getattr(usage, "input_tokens", 0) or 0),
    )


def _note_early(stream: Any) -> None:
    """The input counts arrive with message_start, before Noah hears the first word (Codex 20.11.); a log line
    never breaks an answer."""
    if "cache_read" in TURN_STATS:
        return
    try:
        _note_cache(stream.current_message_snapshot.usage)
    except Exception:  # noqa: BLE001
        pass


def _input_bytes(system: list[dict[str, Any]], msgs: list[dict[str, Any]], defs: list[dict[str, Any]]) -> int:
    """UTF-8 bytes bound the input tokens from above (SpendGuard books the worst case before sending)."""
    return len(json.dumps([system, msgs, defs], ensure_ascii=False).encode("utf-8"))


async def stream(
    client: Any,
    *,
    model: str,
    persona: str,
    dynamic: str,
    history: list[dict[str, Any]],
    offered: list[dict[str, Any]] | None,
    spend: Any,
    errors: tuple[type[Exception], type[Exception], type[Exception]],
) -> AsyncIterator[Any]:
    """Text pieces, then possibly one ``ToolCalls``. ``errors`` = (ProviderUnavailable, ProviderRefused,
    BudgetDenied) of the voice brain: raised before any text so the next provider can answer.

    Codex M9b r1: no server-side fallback (it bills attempts that one reservation does not cover), never a
    call without a working SpendGuard, cache reads at their own price, a tool call cut off by ``max_tokens``
    never runs, a refusal is said instead of swallowed, a request rejected before any work is released."""
    import anthropic

    from . import brain_tools

    unavailable, refused, denied = errors
    if spend is None:  # fail closed: a paid call is never sent unbooked
        raise refused("Claude-API ohne Kostenwächter")
    system = [
        {"type": "text", "text": persona, "cache_control": {"type": "ephemeral", "ttl": "1h"}},
        {"type": "text", "text": dynamic or "-"},
    ]
    msgs = messages(history)
    defs = tools(offered)
    opus = "opus" in model
    max_tokens = MAX_TOKENS["opus" if opus else "default"]
    # bytes bound the tokens; + the API's own tool prompt, everything priced as a 1-hour cache write (2×)
    worst = spend.worst(
        PROVIDER, round(_input_bytes(system, msgs, defs) * CACHE_WRITE) + OVERHEAD_TOKENS, max_tokens
    )
    month = spend.reserve(PROVIDER, worst)
    if month is None:
        raise denied("Monatsdeckel reicht nicht oder Ledger nicht schreibbar")
    kwargs: dict[str, Any] = {
        "model": model,
        "max_tokens": max_tokens,
        "system": system,
        "messages": msgs,
        # Sonnet: low effort = little thinking = a fast first word; Opus (complex): medium, its default
        "output_config": {"effort": "medium" if opus else "low"},
    }
    if "sonnet" in model:
        kwargs["thinking"] = {"type": "between_tools"}
    elif "haiku" in model:
        kwargs["thinking"] = {"type": "disabled"}
    if defs:
        kwargs["tools"] = defs
    final = None
    released = False
    try:
        async with client.messages.stream(**kwargs) as s:
            yield ""  # the API answered: a tool-only reply streams no text but is alive (no first-word cut)
            async for text in s.text_stream:
                if text:
                    _note_early(s)
                    yield text
            final = await s.get_final_message()
    except (anthropic.AuthenticationError, anthropic.PermissionDeniedError) as exc:
        spend.settle(PROVIDER, worst, 0.0, month)  # rejected before any work: nothing billed
        released = True
        raise refused(f"Claude-API: {type(exc).__name__}") from None
    except anthropic.APIStatusError as exc:
        status = int(getattr(exc, "status_code", 0) or 0)
        if status in _REJECTED_BEFORE_WORK:  # 400/402/404/413/429: no work was done, nothing billed
            spend.settle(PROVIDER, worst, 0.0, month)
            released = True
        message = str(getattr(exc, "message", "")).lower()
        if status == 402 or any(word in message for word in _MONEY_WORDS):
            raise refused(f"Claude-API: Geld ({status})") from None
        raise unavailable(f"Claude-API: {type(exc).__name__} {status}") from None  # 5xx: reservation stays
    except anthropic.APIConnectionError as exc:
        raise unavailable(f"Claude-API: {type(exc).__name__}") from None  # bill unknown: reservation stays
    finally:
        usage = getattr(final, "usage", None) if final is not None else None
        if usage is not None and not released:  # billed even when unusable: settle to the real cost
            cached_in = int(getattr(usage, "cache_read_input_tokens", 0) or 0)
            written = int(getattr(usage, "cache_creation_input_tokens", 0) or 0)
            plain_in = int(getattr(usage, "input_tokens", 0) or 0)
            out_tokens = int(getattr(usage, "output_tokens", 0) or 0)
            _note_cache(usage)  # a tool-only reply has no text: its counts come here
            billed = str(getattr(final, "model", model))
            actual = spend.cost(PROVIDER, billed, plain_in + round(written * CACHE_WRITE), out_tokens)
            actual += cached_in * CACHE_READ_USD_PER_MTOK / 1_000_000  # $0.20/MTok on Sonnet + Opus 5.5
            spend.settle(PROVIDER, worst, actual, month)
    stop = getattr(final, "stop_reason", None)
    if stop == "refusal":
        yield "Dabei kann ich dir leider nicht helfen."  # said, never a silent end of the turn
        return
    if stop != "tool_use":  # end_turn, or cut off by max_tokens: a half-written call never runs
        if stop == "max_tokens" and any(
            getattr(b, "type", None) == "tool_use" for b in getattr(final, "content", None) or []
        ):
            yield " Das war mir zu lang auf einmal — sag es bitte kürzer oder in Schritten."
        return
    calls = [
        brain_tools.ToolCall(block.id, block.name, json.dumps(block.input or {}, ensure_ascii=False))
        for block in getattr(final, "content", None) or []
        if getattr(block, "type", None) == "tool_use"
    ]
    if calls:
        yield brain_tools.ToolCalls(tuple(calls))

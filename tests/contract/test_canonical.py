"""Canonical JSON, approval binding and the audit hash chain (Codex M0 review, PLAN §12)."""

from __future__ import annotations

import pytest
from ace_protocol import CanonicalError, ChainError, args_hash, canonical_json, event_hash, verify_chain


@pytest.mark.parametrize(
    ("value", "expected"),
    [
        (0.1, "0.1"),
        (1e-7, "1e-7"),
        (1e-6, "0.000001"),
        (2.5e-5, "0.000025"),
        (123.456, "123.456"),
        (-0.0, "0"),
        (100.0, "100"),
        (5e-324, "5e-324"),
        (-12.5, "-12.5"),
        (True, "true"),
        (None, "null"),
        ("ä\n ", '"ä\\n "'),
    ],
)
def test_scalars_match_javascript(value: object, expected: str) -> None:
    assert canonical_json(value) == expected


def test_keys_sort_by_utf16_code_units() -> None:
    assert canonical_json({"b": 1, "a": 2, "😀": 3, "ｚ": 4, "A": 5}) == '{"A":5,"a":2,"b":1,"😀":3,"ｚ":4}'


# Every double >= 2**53 is integral, so huge floats (1.5e300) fall outside the safe range in both runtimes.
@pytest.mark.parametrize(
    "value", [float("nan"), float("inf"), 2**53, 2.0**53, 1.5e300, "\ud800", {1: 2}, object()]
)
def test_values_javascript_cannot_mirror_are_rejected(value: object) -> None:
    with pytest.raises(CanonicalError):
        canonical_json(value)


def test_args_hash_binds_exact_arguments() -> None:
    base = args_hash("shopify.update_price", "core", {"product": "hoodie", "price": 29})
    assert base == args_hash("shopify.update_price", "core", {"price": 29, "product": "hoodie"})
    assert base != args_hash("shopify.update_price", "core", {"product": "hoodie", "price": 28})
    assert base != args_hash("shopify.update_price", "desktop", {"product": "hoodie", "price": 29})
    assert base != args_hash("shopify.update_discount", "core", {"product": "hoodie", "price": 29})


def _chain(length: int, chain: str = "core") -> list[dict]:
    events, previous = [], None
    for index in range(length):
        event = {
            "id": f"evt-{index}",
            "chain": chain,
            "index": index,
            "ts": "2026-09-13T10:00:00.000Z",
            "payload_redacted": {"step": index},
            "prev_hash": previous,
        }
        event["hash"] = event_hash(event)
        events.append(event)
        previous = event["hash"]
    return events


def _rehash(event: dict) -> None:
    event["hash"] = event_hash(event)


def test_intact_chain_verifies() -> None:
    verify_chain(_chain(4))


def test_tampered_content_is_detected() -> None:
    events = _chain(3)
    events[1]["payload_redacted"] = {"step": 99}
    with pytest.raises(ChainError, match="hash does not match"):
        verify_chain(events)


def test_rehashed_forgery_breaks_the_link() -> None:
    events = _chain(3)
    events[1]["payload_redacted"] = {"step": 99}
    _rehash(events[1])
    with pytest.raises(ChainError, match="prev_hash"):
        verify_chain(events)


def test_removed_event_is_a_gap() -> None:
    events = _chain(3)
    with pytest.raises(ChainError, match="gap"):
        verify_chain([events[0], events[2]])


def test_genesis_must_not_have_a_predecessor() -> None:
    events = _chain(1)
    events[0]["prev_hash"] = "0" * 64
    _rehash(events[0])
    with pytest.raises(ChainError, match="genesis"):
        verify_chain(events)


def test_segment_needs_the_trusted_anchor() -> None:
    events = _chain(4)
    verify_chain(events[2:], anchor_hash=events[1]["hash"])
    with pytest.raises(ChainError, match="anchor"):
        verify_chain(events[2:], anchor_hash=events[0]["hash"])


def test_events_of_another_chain_are_rejected() -> None:
    first, other = _chain(2), _chain(2, chain="desktop-noah")
    with pytest.raises(ChainError):
        verify_chain([first[0], other[1]])

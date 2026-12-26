"""Ace 2.0 wire protocol: models generated from ``packages/protocol/schema`` plus helpers."""

from .canonical import (
    CanonicalError,
    ChainError,
    args_hash,
    canonical_json,
    event_hash,
    sha256_hex,
    verify_chain,
)
from .models import ENVELOPE_KINDS, MODELS, PROTOCOL_VERSION, Envelope, EnvelopeAdapter
from .wire import dump, dump_json, parse_envelope, utc_now

__all__ = [
    "ENVELOPE_KINDS",
    "MODELS",
    "PROTOCOL_VERSION",
    "CanonicalError",
    "ChainError",
    "Envelope",
    "EnvelopeAdapter",
    "args_hash",
    "canonical_json",
    "dump",
    "dump_json",
    "event_hash",
    "parse_envelope",
    "sha256_hex",
    "utc_now",
    "verify_chain",
]

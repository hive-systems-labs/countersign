"""Canonical JSON, hashing and audit-chain verification (contract section 3)."""

from __future__ import annotations

import hashlib
import json
from typing import Any

GENESIS_HASH = "0" * 64
MAX_SAFE_INTEGER = 2**53 - 1
# Containers nested deeper than MAX_DEPTH cannot be hashed. Input (a case, the arguments of
# a proposal) is held to the lower limit so it still fits once wrapped in an audit entry.
MAX_DEPTH = 64
MAX_INPUT_DEPTH = 32
MAX_TEXT_DEPTH = 100
MAX_AMOUNT_CENTS = 10**12

_UNSET: Any = object()


class CanonicalError(ValueError):
    """The value cannot be written as canonical JSON."""


def _check(value: Any, room: int) -> None:
    if value is None or isinstance(value, bool):
        return
    if isinstance(value, int):
        if abs(value) > MAX_SAFE_INTEGER:
            raise CanonicalError("only safe integers are allowed")
    elif isinstance(value, str):
        try:
            value.encode("utf-8")
        except UnicodeEncodeError:
            raise CanonicalError("string is not well-formed Unicode") from None
    elif isinstance(value, (list, dict)):
        if room <= 0:
            raise CanonicalError("nested too deeply")
        if isinstance(value, list):
            for item in value:
                _check(item, room - 1)
        else:
            for key, item in value.items():
                if not isinstance(key, str):
                    raise CanonicalError("object keys must be strings")
                _check(key, 0)
                _check(item, room - 1)
    else:
        raise CanonicalError(f"unsupported value of type {type(value).__name__}")


def canonical_json(value: Any, max_depth: int = MAX_DEPTH) -> str:
    """Sorted keys, no whitespace, integers only, non-ASCII written raw."""
    _check(value, max_depth)
    return json.dumps(value, sort_keys=True, separators=(",", ":"), ensure_ascii=False)


def sha256_hex(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def clone(value: Any) -> Any:
    """Deep copy of JSON-shaped data."""
    if isinstance(value, dict):
        return {key: clone(item) for key, item in value.items()}
    if isinstance(value, list):
        return [clone(item) for item in value]
    return value


ENTRY_FIELDS = ("seq", "ts", "case_id", "type", "data", "prev")


def is_entry_shaped(entry: Any) -> bool:
    """An entry has exactly the six hashed fields and `hash`, so nothing can ride along unhashed."""
    return isinstance(entry, dict) and set(entry) == {*ENTRY_FIELDS, "hash"}


def hash_entry(entry: dict) -> str:
    """SHA-256 of prev + canonical JSON of the entry's six hashed fields."""
    body = {name: entry[name] for name in ENTRY_FIELDS}
    return sha256_hex(entry["prev"] + canonical_json(body))


def verify_chain(entries: list, expected_head: Any = _UNSET) -> dict:
    """Walk the log from the genesis hash; see contract section 3.2.

    `expected_head` is compared only when it is passed, so that a missing value
    and an explicit null stay distinguishable, as they are in the reference.
    """
    prev = GENESIS_HASH
    for position, entry in enumerate(entries, start=1):
        reason = None
        if not is_entry_shaped(entry):
            reason = "entry_malformed"
        elif type(entry["seq"]) is not int or entry["seq"] != position:
            reason = "seq_mismatch"
        elif entry.get("prev") != prev:
            reason = "prev_mismatch"
        else:
            try:
                actual = hash_entry(entry)
            except (CanonicalError, TypeError, KeyError):
                actual = None
            if actual is None or actual != entry.get("hash"):
                reason = "hash_mismatch"
        if reason:
            return {"ok": False, "broken_seq": position, "reason": reason, "head": prev, "length": len(entries)}
        prev = entry["hash"]
    if expected_head is not _UNSET and expected_head != prev:
        return {"ok": False, "broken_seq": len(entries) + 1, "reason": "head_mismatch", "head": prev, "length": len(entries)}
    return {"ok": True, "broken_seq": None, "reason": None, "head": prev, "length": len(entries)}

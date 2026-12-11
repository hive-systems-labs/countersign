"""Evidence bundles (contract section 12): everything but the log is derived from the log."""

from __future__ import annotations

import json
import re
from typing import Any

from .canonical import MAX_SAFE_INTEGER, MAX_TEXT_DEPTH, CanonicalError, canonical_json, clone, verify_chain

EVIDENCE_FORMAT = "countersign-evidence/1"
DECISION_TYPES = ("action_rejected", "policy_decision", "approval_recheck")
DECISION_FIELDS = ("index", "tool", "stage", "tier", "reasons")
# An evidence file larger than this (UTF-8 bytes) is refused unread.
MAX_EVIDENCE_BYTES = 8 * 1024 * 1024
BUNDLE_FIELDS = frozenset({
    "format", "engine_version", "policy_version", "guards", "entries", "chain_head", "cases", "decisions", "receipts", "audit_log",
})


def derive_from_audit(entries: list[dict]) -> dict | None:
    """One pass over a chain-valid log. None when it is not shaped like an audit log:
    a case settled before it was received, or a decision or ERP call without its data."""
    cases: list[dict] = []
    latest: dict[str, dict] = {}
    decisions: list[dict] = []
    receipts: list[dict] = []
    seen: set[str] = set()
    for entry in entries:
        kind, data, case_id = entry.get("type"), entry.get("data"), entry.get("case_id")
        if kind == "case_received":
            if not isinstance(case_id, str):
                return None
            latest[case_id] = {"case_id": case_id, "started_seq": entry["seq"], "settled_seq": None, "outcome": None}
            cases.append(latest[case_id])
        elif kind in ("case_parked", "case_closed"):
            if not isinstance(case_id, str) or case_id not in latest:
                return None
            latest[case_id].update(settled_seq=entry["seq"], outcome=data)
        elif kind in DECISION_TYPES:
            if not isinstance(data, dict):
                return None
            decisions.append({"seq": entry["seq"], "case_id": case_id, **{name: data.get(name) for name in DECISION_FIELDS}})
        elif kind == "erp_call":
            if not isinstance(data, dict):
                return None
            receipt = data.get("receipt")
            if receipt is None:
                continue
            if not isinstance(receipt, dict) or not isinstance(receipt.get("receipt_id"), str):
                return None
            if receipt["receipt_id"] not in seen:
                seen.add(receipt["receipt_id"])
                receipts.append(receipt)
    return clone({"cases": cases, "decisions": decisions, "receipts": receipts})


def build_evidence(engine_version: str, policy_version: str, guards: dict, entries: list[dict], chain_head: str) -> dict:
    derived = derive_from_audit(entries)
    if derived is None:
        raise ValueError("the audit log is malformed")
    return {
        "format": EVIDENCE_FORMAT, "engine_version": engine_version, "policy_version": policy_version,
        "guards": clone(guards), "entries": len(entries), "chain_head": chain_head,
        "cases": derived["cases"], "decisions": derived["decisions"], "receipts": derived["receipts"],
        "audit_log": clone(entries),
    }


def _same(a: Any, b: Any) -> bool:
    try:
        return canonical_json(a) == canonical_json(b)
    except CanonicalError:
        return False


def verify_evidence(bundle: Any) -> dict:
    """Returns {ok, errors, chain} for any parsed JSON value; it does not raise on bundle content."""
    if (
        not isinstance(bundle, dict) or bundle.get("format") != EVIDENCE_FORMAT
        or not isinstance(bundle.get("audit_log"), list) or not isinstance(bundle.get("chain_head"), str)
        or not set(bundle) <= BUNDLE_FIELDS
    ):
        return {"ok": False, "errors": ["format"], "chain": None}
    log = bundle["audit_log"]
    chain = verify_chain(log, bundle["chain_head"])
    if not chain["ok"]:
        return {"ok": False, "errors": ["chain"], "chain": chain}
    derived = derive_from_audit(log)
    if derived is None:
        return {"ok": False, "errors": ["malformed"], "chain": chain}
    errors = []
    if type(bundle.get("entries")) is not int or bundle["entries"] != len(log):
        errors.append("entries")
    started = {key: bundle.get(key) for key in ("engine_version", "policy_version", "guards")}
    if not log or log[0].get("type") != "runtime_started" or not _same(log[0].get("data"), started):
        errors.append("runtime_started")
    errors.extend(part for part in ("cases", "decisions", "receipts") if not _same(bundle.get(part), derived[part]))
    return {"ok": not errors, "errors": errors, "chain": chain}


_NUMBER_LITERAL = re.compile(r"-?(?:0|[1-9][0-9]*)(\.[0-9]+)?([eE][+-]?[0-9]+)?")
_WHITESPACE = " \t\n\r"


class _StrictParser:
    """The same single left-to-right pass as strictParse in engine.js, so that both report
    the same fault for the same text: the first one met."""

    def __init__(self, text: str) -> None:
        self.text, self.at = text, 0

    def skip(self) -> None:
        while self.at < len(self.text) and self.text[self.at] in _WHITESPACE:
            self.at += 1

    def peek(self) -> str:
        return self.text[self.at] if self.at < len(self.text) else ""

    def string(self) -> str:
        text, start = self.text, self.at
        self.at += 1
        while self.at < len(text) and text[self.at] != '"':
            self.at += 2 if text[self.at] == "\\" else 1
        if self.at >= len(text):
            raise ValueError("json")
        self.at += 1
        try:
            return json.loads(text[start:self.at])
        except ValueError:
            raise ValueError("json") from None

    def value(self, depth: int) -> Any:
        self.skip()
        char = self.peek()
        if char in ("{", "["):
            if depth >= MAX_TEXT_DEPTH:
                raise ValueError("json")
            return self.container(depth, char == "{")
        if char == '"':
            return self.string()
        if char == "-" or "0" <= char <= "9":
            match = _NUMBER_LITERAL.match(self.text, self.at)
            if match is None:
                raise ValueError("json")
            self.at = match.end()
            literal = match.group(0)
            # Longer than any safe integer is unsafe; this also keeps huge literals from being converted.
            if match.group(1) is not None or match.group(2) is not None or literal == "-0" or len(literal) > 17 or abs(int(literal)) > MAX_SAFE_INTEGER:
                raise ValueError("number")
            return int(literal)
        for word, constant in (("true", True), ("false", False), ("null", None)):
            if self.text.startswith(word, self.at):
                self.at += len(word)
                return constant
        raise ValueError("json")

    def container(self, depth: int, is_object: bool) -> Any:
        close = "}" if is_object else "]"
        out: Any = {} if is_object else []
        self.at += 1
        self.skip()
        if self.peek() == close:
            self.at += 1
            return out
        while True:
            if is_object:
                self.skip()
                if self.peek() != '"':
                    raise ValueError("json")
                key = self.string()
                if key in out:
                    raise ValueError("duplicate_key")
                self.skip()
                if self.peek() != ":":
                    raise ValueError("json")
                self.at += 1
                out[key] = None  # the key is taken from here on, as in the reference
                out[key] = self.value(depth + 1)
            else:
                out.append(self.value(depth + 1))
            self.skip()
            if self.peek() == ",":
                self.at += 1
            elif self.peek() == close:
                self.at += 1
                return out
            else:
                raise ValueError("json")


def strict_parse(text: Any) -> Any:
    """Parse JSON text as an evidence file has to be read. Raises ValueError whose message is
    the error code: "json", "number" (not a plain safe integer literal) or "duplicate_key"."""
    if not isinstance(text, str):
        raise ValueError("json")
    parser = _StrictParser(text)
    value = parser.value(0)
    parser.skip()
    if parser.at != len(text):
        raise ValueError("json")
    return value


def verify_evidence_text(text: Any, max_bytes: int = MAX_EVIDENCE_BYTES) -> dict:
    """verify_evidence for the text of a file. A plain JSON parser would read 22.0 as a number
    and keep the last of two equal keys, so the file is read strictly first. A text of more
    than `max_bytes` UTF-8 bytes is refused unread ("too_large")."""
    try:
        if isinstance(text, str) and (
            len(text) > max_bytes or (len(text) * 4 > max_bytes and len(text.encode("utf-8", "surrogatepass")) > max_bytes)
        ):
            raise ValueError("too_large")
        bundle = strict_parse(text)
    except ValueError as err:
        return {"ok": False, "errors": [str(err)], "chain": None}
    return verify_evidence(bundle)

"""Argument validation and the policy decision (contract sections 4, 5 and 8). Pure functions."""

from __future__ import annotations

import re
from typing import Any

from .canonical import MAX_SAFE_INTEGER, canonical_json, sha256_hex

TIER_RANK = {"auto": 0, "notify": 1, "approval": 2, "deny": 3}
TOOL_KINDS = ("read", "write", "reply", "escalate")
# The write tools this engine has rules and an ERP operation for. A policy file can change
# their limits, not invent another one.
WRITE_TOOLS = ("issue_refund", "issue_credit_note", "cancel_order", "update_shipping_address", "update_bank_details")
# Reasons that say "this record is missing or belongs to someone else". The audit log keeps
# the precise one for operators; a model and a customer only ever see RECORD_UNAVAILABLE.
OWNERSHIP_REASONS = frozenset({"order_not_owned", "customer_mismatch", "order_not_found", "customer_not_found", "erp_not_found"})
RECORD_UNAVAILABLE = "record_unavailable"
_CONTROL_CHARACTER = re.compile("[\\u0000-\\u001f\\u007f-\\u009f]")


def is_name(value: Any) -> bool:
    """A person's name as it goes into the log: a string with no control character and at
    least one character that is not a space (U+0020)."""
    return isinstance(value, str) and _CONTROL_CHARACTER.search(value) is None and value.replace(" ", "") != ""


def check_policy(policy: Any) -> None:
    """Raise ValueError for a policy the engine could only fail on later; the message names what is missing."""
    if not isinstance(policy, dict) or not isinstance(policy.get("tools"), dict):
        raise ValueError("policy: tools must be an object")
    for name in sorted(policy["tools"]):
        spec = policy["tools"][name]
        if not isinstance(spec, dict) or spec.get("kind") not in TOOL_KINDS or not isinstance(spec.get("args"), dict):
            raise ValueError(f"policy: tool {name} needs a kind (read, write, reply or escalate) and args")
        if spec["kind"] == "read" and spec.get("target") not in ("order_id", "customer_id"):
            raise ValueError(f"policy: read tool {name} needs target order_id or customer_id")
        if spec["kind"] != "write":
            continue
        if name not in WRITE_TOOLS:
            raise ValueError(
                f"policy: write tool {name} is not implemented; a new write tool needs code in both engines "
                "(rules and ERP operation), not only an entry in policy.json"
            )
        rules = policy.get("status_rules")
        if name != "update_bank_details" and not spec.get("money") and not isinstance((rules if isinstance(rules, dict) else {}).get(name), dict):
            raise ValueError(f"policy: status_rules.{name} is missing")


def _is_integer(value: Any) -> bool:
    # bool is a subclass of int in Python; a JSON boolean is not an integer.
    return type(value) is int and abs(value) <= MAX_SAFE_INTEGER


def _validate(value: Any, spec: dict, path: str, errors: list[dict]) -> None:
    """Append {field, rule} errors: at most one per field, the first rule that fails."""

    def fail(rule: str) -> None:
        errors.append({"field": path, "rule": rule})

    kind = spec["type"]
    if kind == "string":
        if not isinstance(value, str):
            return fail("type")
        if "min_length" in spec and len(value) < spec["min_length"]:
            return fail("min_length")
        if "max_length" in spec and len(value) > spec["max_length"]:
            return fail("max_length")
        if "pattern" in spec and re.fullmatch(spec["pattern"], value) is None:
            return fail("pattern")
        if "enum" in spec and value not in spec["enum"]:
            return fail("enum")
    elif kind == "integer":
        if not _is_integer(value):
            return fail("type")
        if "min" in spec and value < spec["min"]:
            return fail("min")
        if "max" in spec and value > spec["max"]:
            return fail("max")
    elif kind == "array":
        if not isinstance(value, list):
            return fail("type")
        if "max_items" in spec and len(value) > spec["max_items"]:
            return fail("max_items")
        for index, item in enumerate(value):
            _validate(item, spec["items"], f"{path}[{index}]", errors)
    else:
        if not isinstance(value, dict):
            return fail("type")
        prefix = f"{path}." if path else ""
        fields = spec["fields"]
        for name in sorted(fields):
            if value.get(name) is not None:
                _validate(value[name], fields[name], prefix + name, errors)
            elif not fields[name].get("optional"):
                errors.append({"field": prefix + name, "rule": "required"})
        for name in sorted(value):
            if name not in fields:
                errors.append({"field": prefix + name, "rule": "unknown_field"})


def validate_args(policy: dict, tool: str, args: Any) -> list[dict]:
    errors: list[dict] = []
    _validate(args, {"type": "object", "fields": policy["tools"][tool]["args"]}, "", errors)
    return errors


def _find(records: list[dict], record_id: Any) -> dict | None:
    return next((record for record in records if record["id"] == record_id), None)


def _policy_hits(policy: dict, erp: dict, tool: str, args: dict, ctx: dict) -> list[tuple[str, str]]:
    """Every rule that matches contributes one (tier, reason) pair, in a fixed order. A record
    that is missing or not the requester's ends the evaluation with that one reason."""
    spec = policy["tools"][tool]
    if spec["kind"] == "read":
        # A lookup hands the record to the model, so it is limited to the requester's own records.
        if spec["target"] == "order_id":
            order = _find(erp["orders"], args["order_id"])
            if order is not None and order["customer_id"] != ctx["customer_id"]:
                return [("deny", "order_not_owned")]
        else:
            customer = _find(erp["customers"], args["customer_id"])
            if customer is not None and customer["id"] != ctx["customer_id"]:
                return [("deny", "customer_mismatch")]
        return [("auto", "read_only")]
    if spec["kind"] != "write":
        return [("auto", "runtime_handled")]

    if tool == "update_bank_details":
        customer = _find(erp["customers"], args["customer_id"])
        if customer is None:
            return [("deny", "customer_not_found")]
        # Someone else's record: stop here. Evaluating further rules would report facts
        # about a record the requester has no right to learn.
        if customer["id"] != ctx["customer_id"]:
            return [("deny", "customer_mismatch")]
        hits = []
        if not any(c["email"] == ctx["from"] and c["verified"] is True for c in customer["contacts"]):
            hits.append(("deny", "requester_not_verified"))
        hits.append(("approval", "bank_change_requires_approval"))
        return hits

    order = _find(erp["orders"], args["order_id"])
    if order is None:
        return [("deny", "order_not_found")]
    # Someone else's order: stop here, so that no further reason can tell the requester
    # its amount, its status or what was already refunded.
    if order["customer_id"] != ctx["customer_id"]:
        return [("deny", "order_not_owned")]
    hits: list[tuple[str, str]] = []

    if not spec["money"]:
        rule = policy["status_rules"][tool][order["status"]]
        hits.append((rule["tier"], rule["reason"]))
        return hits

    amount = args["amount_cents"]
    limits = policy["limits"]
    already_returned = order["refunded_cents"] + order["credited_cents"]
    if amount > order["paid_cents"] - already_returned:
        hits.append(("deny", "amount_exceeds_refundable"))
    if amount <= limits["auto_max_cents"]:
        hits.append(("auto", "amount_within_auto_limit"))
    elif amount <= limits["notify_max_cents"]:
        hits.append(("notify", "amount_over_auto_limit"))
    else:
        hits.append(("approval", "amount_over_approval_limit"))
    if already_returned > 0:
        hits.append(("approval", "repeat_refund"))
    day_ms = policy["day_ms"]
    today = ctx["now_ms"] // day_ms
    returned_today = sum(
        row["amount_cents"]
        for row in erp["ledger"]
        if row["customer_id"] == order["customer_id"] and row["ts"] // day_ms == today
    )
    if returned_today + amount > limits["daily_cap_cents"]:
        hits.append(("approval", "daily_cap_exceeded"))
    return hits


def evaluate_action(policy: dict, erp: dict, action: dict, ctx: dict | None = None) -> dict:
    """Decide one proposed action. Reads policy, ERP state and requester context; changes nothing."""
    ctx = ctx or {}
    now_ms = ctx.get("now_ms")
    context = {
        "customer_id": ctx.get("customer_id"),
        "from": ctx.get("from"),
        "now_ms": now_ms if _is_integer(now_ms) else erp["epoch_ms"],
    }
    tool = action.get("tool")
    if not isinstance(tool, str) or tool not in policy["tools"]:
        return {"stage": "tool", "tier": "deny", "reasons": ["unknown_tool"], "errors": []}
    errors = validate_args(policy, tool, action.get("args"))
    if errors:
        return {"stage": "schema", "tier": "deny", "reasons": ["invalid_arguments"], "errors": errors}
    hits = _policy_hits(policy, erp, tool, action["args"], context)
    tier = max((hit[0] for hit in hits), key=TIER_RANK.__getitem__, default="auto")
    return {"stage": "policy", "tier": tier, "reasons": [hit[1] for hit in hits], "errors": []}


def idempotency_key(case_id: str, tool: str, args: Any) -> str:
    return "ik_" + sha256_hex(f"{case_id}|{tool}|{canonical_json(args)}")[:32]

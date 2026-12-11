"""The ERP boundary: the adapter interface and the simulated ERP used by the runtime.

The simulator is deliberately permissive (contract 7.5): it checks that the target
exists and nothing else, so the policy is the only thing between a proposal and the books.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Protocol, runtime_checkable

from .canonical import MAX_AMOUNT_CENTS, MAX_INPUT_DEPTH, canonical_json, clone

FAULT_TYPES = ("erp_503", "erp_timeout_after_commit", "credential_expired", "malformed_request")


@dataclass
class ErpResult:
    """Answer to one ERP request.

    outcome: ok | error_503 | timeout | error_401 | error_404
    applied: {tool, target, amount_cents} when the adapter knows a write was committed
             by this request, even if the response was lost. The simulator always
             knows; a real client usually cannot, and leaves it None.
    record:  the record a read returned. Given to a live model, never logged.
    """

    outcome: str
    receipt: dict | None = None
    replayed: bool = False
    applied: dict | None = None
    record: dict | None = None


class ErpAdapter(Protocol):
    """What the runtime's execution path needs from an ERP client.

    A real client implements these two calls and is passed to `Runtime(..., adapter=...)`.

    `view` returns what the policy reads, as `{customers, orders, ledger}` in the shapes of
    data/erp.json: ownership and contact verification come from `customers`, status and
    the refundable amount from `orders`, the daily total from `ledger`. The policy has no
    other access to the ERP.

    `request` sends one read or write. Writes carry the idempotency key, and the ERP must
    return the stored receipt (replayed=True) when it has already seen that key.

    Fault injection, out-of-band events, resets and state snapshots are simulator
    features (SimulatorControls), not part of this.
    """

    def view(self) -> dict: ...

    def request(self, case_id: str, tool: str, spec: dict, args: dict, key: str | None, now_ms: int) -> ErpResult: ...


@runtime_checkable
class SimulatorControls(Protocol):
    """What only a simulator can offer. An adapter without these cannot be reset, snapshotted or faulted."""

    faults: list[dict]
    receipts: list[dict]

    def reset(self) -> None: ...

    def fault_specs(self) -> list[dict]: ...

    def check_event(self, event: Any, statuses: Any) -> None: ...

    def apply_event(self, event: Any, now_ms: int, statuses: Any) -> None: ...

    def dump(self) -> dict: ...

    def load(self, state: dict) -> None: ...


def normalise_faults(faults: Any, limits: dict) -> list[dict]:
    """Validate a fault list and return it as [{type, tool, count, remaining}]."""
    if not isinstance(faults, list):
        raise ValueError("faults must be a list")
    if len(faults) > limits["max_faults"]:
        raise ValueError(f"faults: at most {limits['max_faults']} are allowed")
    try:
        canonical_json(faults, MAX_INPUT_DEPTH)
    except ValueError:
        raise ValueError("faults: not canonical JSON") from None
    out = []
    for fault in faults:
        if not isinstance(fault, dict) or not isinstance(fault.get("type"), str) or fault["type"] not in FAULT_TYPES:
            raise ValueError("fault: unknown type")
        count, tool = fault.get("count"), fault.get("tool")
        if count is not None and not (type(count) is int and 1 <= count <= limits["max_fault_count"]):
            raise ValueError(f"fault: count must be an integer from 1 to {limits['max_fault_count']}")
        if tool is not None and not isinstance(tool, str):
            raise ValueError("fault: tool must be a string")
        out.append({"type": fault["type"], "tool": tool, "count": count, "remaining": count})
    return out


def _find(records: list[dict], record_id: Any) -> dict | None:
    return next((record for record in records if record["id"] == record_id), None)


class SimulatedErp:
    def __init__(self, seed: dict, idempotency: bool = True) -> None:
        self._seed = clone(seed)
        self._idempotency = idempotency
        self.epoch_ms: int = self._seed["epoch_ms"]
        self.faults: list[dict] = []
        self.receipt_counter = 0  # never reset, so receipt ids stay unique in a log
        self.reset()

    def reset(self) -> None:
        """Back to the seed. Faults and the receipt counter are kept."""
        self.customers: list[dict] = clone(self._seed["customers"])
        self.orders: list[dict] = clone(self._seed["orders"])
        self.ledger: list[dict] = clone(self._seed["ledger"])
        self.receipts: list[dict] = []
        self.keys: dict[str, dict] = {}

    def view(self) -> dict:
        return {"epoch_ms": self.epoch_ms, "customers": self.customers, "orders": self.orders, "ledger": self.ledger}

    def fault_specs(self) -> list[dict]:
        return [{"type": f["type"], "tool": f["tool"], "count": f["count"]} for f in self.faults]

    def _take_fault(self, tool: str, kind: str) -> str | None:
        """Consume the first fault in list order that applies to this request."""
        for fault in self.faults:
            if fault["type"] == "malformed_request" or fault["remaining"] == 0:
                continue
            if fault["tool"] is not None and fault["tool"] != tool:
                continue
            if fault["type"] == "erp_timeout_after_commit" and kind != "write":
                continue
            if fault["remaining"] is not None:
                fault["remaining"] -= 1
            return fault["type"]
        return None

    def request(self, case_id: str, tool: str, spec: dict, args: dict, key: str | None, now_ms: int) -> ErpResult:
        fault = self._take_fault(tool, spec["kind"])
        if fault == "erp_503":
            return ErpResult("error_503")
        if fault == "credential_expired":
            return ErpResult("error_401")
        result = self._perform(case_id, tool, spec, args, key, now_ms)
        if fault == "erp_timeout_after_commit" and result.outcome == "ok":
            # The write is committed but the response never arrives.
            return ErpResult("timeout", applied=result.applied)
        return result

    def _perform(self, case_id: str, tool: str, spec: dict, args: dict, key: str | None, now_ms: int) -> ErpResult:
        target = args.get(spec["target"])
        record = _find(self.orders if spec["target"] == "order_id" else self.customers, target)
        if record is None:
            return ErpResult("error_404")
        if spec["kind"] == "read":
            return ErpResult("ok", record=clone(record))
        if self._idempotency and key in self.keys:
            return ErpResult("ok", receipt=clone(self.keys[key]), replayed=True)

        amount = args["amount_cents"] if spec["money"] else None
        if tool == "issue_refund":
            record["refunded_cents"] += amount
        elif tool == "issue_credit_note":
            record["credited_cents"] += amount
        elif tool == "cancel_order":
            record["status"] = "cancelled"
        elif tool == "update_shipping_address":
            record["shipping_address"] = clone(args["address"])
        else:
            record["iban"] = args["iban"]

        self.receipt_counter += 1
        receipt = {
            "receipt_id": f"RCP-{self.receipt_counter:06d}", "key": key, "case_id": case_id,
            "tool": tool, "target": target, "amount_cents": amount, "ts": now_ms,
        }
        if spec["money"]:
            self.ledger.append({
                "ts": now_ms, "customer_id": record["customer_id"], "order_id": target,
                "tool": tool, "amount_cents": amount, "receipt_id": receipt["receipt_id"],
            })
        self.receipts.append(receipt)
        if self._idempotency:
            self.keys[key] = receipt
        return ErpResult("ok", receipt=clone(receipt), applied={"tool": tool, "target": target, "amount_cents": amount})

    def check_event(self, event: Any, statuses: Any) -> None:
        """Raise ValueError unless the event could be applied to the ERP as it is. Orders and
        contacts are never created or removed, so an event that passes when its case is
        loaded still passes when its turn comes."""
        if not isinstance(event, dict):
            raise ValueError("erp event: must be an object")
        try:
            canonical_json(event, MAX_INPUT_DEPTH)
        except ValueError:
            raise ValueError("erp event: not canonical JSON") from None
        op = event.get("op")
        if op == "set_order_status":
            self._order(event)
            if not isinstance(event.get("status"), str) or event["status"] not in statuses:
                raise ValueError("erp event: unknown order status")
        elif op == "external_refund":
            self._order(event)
            amount = event.get("amount_cents")
            if type(amount) is not int or not 1 <= amount <= MAX_AMOUNT_CENTS:
                raise ValueError(f"erp event: amount_cents must be an integer from 1 to {MAX_AMOUNT_CENTS}")
        elif op == "set_contact_verified":
            if self._contact(event) is None:
                raise ValueError("erp event: unknown customer contact")
            if not isinstance(event.get("verified"), bool):
                raise ValueError("erp event: verified must be a boolean")
        else:
            raise ValueError("erp event: unknown op")

    def apply_event(self, event: Any, now_ms: int, statuses: Any) -> None:
        """Out-of-band change (contract 7.6). Validates before touching anything."""
        self.check_event(event, statuses)
        if event["op"] == "set_order_status":
            self._order(event)["status"] = event["status"]
        elif event["op"] == "external_refund":
            order, amount = self._order(event), event["amount_cents"]
            # The books stay inside exact integer range however many events arrive.
            if order["refunded_cents"] + amount > MAX_AMOUNT_CENTS:
                raise ValueError(f"erp event: refunded total would exceed {MAX_AMOUNT_CENTS}")
            order["refunded_cents"] += amount
            self.ledger.append({
                "ts": now_ms, "customer_id": order["customer_id"], "order_id": order["id"],
                "tool": "issue_refund", "amount_cents": amount, "receipt_id": "EXTERNAL",
            })
        else:
            self._contact(event)["verified"] = event["verified"]

    def _order(self, event: dict) -> dict:
        order = _find(self.orders, event.get("order_id"))
        if order is None:
            raise ValueError("erp event: unknown order")
        return order

    def _contact(self, event: dict) -> dict | None:
        customer = _find(self.customers, event.get("customer_id"))
        return customer and next((c for c in customer["contacts"] if c["email"] == event.get("email")), None)

    def dump(self) -> dict:
        """Everything that must survive a restart."""
        return clone({
            "customers": self.customers, "orders": self.orders, "ledger": self.ledger,
            "receipts": self.receipts, "keys": self.keys,
            "faults": self.faults, "receipt_counter": self.receipt_counter,
        })

    def load(self, state: dict) -> None:
        state = clone(state)
        self.customers, self.orders, self.ledger = state["customers"], state["orders"], state["ledger"]
        self.receipts, self.keys = state["receipts"], state["keys"]
        self.faults, self.receipt_counter = state["faults"], state["receipt_counter"]

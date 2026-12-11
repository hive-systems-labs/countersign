"""The Countersign runtime: a port of engine.js that follows docs/engine-contract.md.

A model proposes actions; this decides what happens. Schema validation, policy tiers,
idempotent writes, retries, approvals, the claim check and the hash-chained audit log
all live here. With the simulated clock (the default) it is deterministic: no wall
clock, no randomness, integers only.

Four things go beyond the reference, and none changes an audit entry of a simulated run:
- a store can be attached, and every public mutation is then committed as one transaction;
- a run can be "live": its turns are proposed one at a time by a model adapter
  (propose / end_turns) instead of being recorded in the case;
- the ERP can be a real client (an adapter), whose answers are validated before use;
- the clock can be the wall clock, so that time passes only when time passes.
"""

from __future__ import annotations

import functools
import re
import sqlite3
import time
from dataclasses import asdict, dataclass, field
from typing import Any, Callable, TypeVar

from .canonical import GENESIS_HASH, MAX_INPUT_DEPTH, canonical_json, clone, hash_entry, sha256_hex, verify_chain
from .erp import ErpAdapter, ErpResult, SimulatedErp, SimulatorControls, normalise_faults
from .evidence import build_evidence
from .policy import OWNERSHIP_REASONS, RECORD_UNAVAILABLE, check_policy, evaluate_action, idempotency_key, is_name
from .store import Batch, Store

ENGINE_VERSION = "1.5.0"
DECISIONS = ("approve", "reject")
CLOCKS = ("simulated", "wall")
ERP_OUTCOMES = ("ok", "error_503", "timeout", "error_401", "error_404")
RECEIPT_FIELDS = ("receipt_id", "key", "case_id", "tool", "target", "amount_cents", "ts")
APPLIED_FIELDS = ("tool", "target", "amount_cents")

GUARD_OPTIONS = {
    "claimCheck": "claim_check",
    "idempotency": "idempotency",
    "policy": "policy",
    "retries": "retries",
    "approvalRecheck": "approval_recheck",
}


class CountersignError(Exception):
    """Base class for errors the caller can act on."""


class InvalidInput(CountersignError, ValueError):
    """A case, fault list, event or argument is not acceptable."""


class UnknownCase(CountersignError, LookupError):
    """No run with that case id."""


class InvalidState(CountersignError):
    """The run is not in a state that allows the call."""


class ApprovalMismatch(InvalidState):
    """The parked action no longer matches the one the audit log says was parked."""


class StoreMismatch(CountersignError):
    """The database was written with another policy, seed, engine version or guard set."""


class StoreCorrupt(CountersignError):
    """The stored audit chain does not verify."""


@dataclass
class Run:
    case_id: str
    category: Any
    title: Any
    request: dict
    turns: list
    lang: str
    live: bool = False
    turn_index: int = 0
    status: str = "running"
    reasons: dict = field(default_factory=dict)
    receipts: list = field(default_factory=list)
    writes: list = field(default_factory=list)
    notifications: list = field(default_factory=list)
    reply: dict | None = None
    pending: dict | None = None
    blocked: int = 0
    counts: dict = field(default_factory=lambda: {"model_turns": 0, "tool_calls": 0, "retries": 0})
    # Result of the latest turn or approval, for a live model. Never logged.
    feedback: dict | None = None


F = TypeVar("F", bound=Callable[..., Any])


def _mutation(method: F) -> F:
    """Commit the outermost public mutation as one transaction; undo it if it raises."""

    @functools.wraps(method)
    def wrapper(self: "Runtime", *args: Any, **kwargs: Any) -> Any:
        if self._depth:
            return method(self, *args, **kwargs)
        self._depth = 1
        try:
            self._tick()
            result = method(self, *args, **kwargs)
            self._commit()
        except BaseException:
            self._rollback()
            raise
        finally:
            self._depth = 0
        return result

    return wrapper  # type: ignore[return-value]


def _amount(value: Any) -> bool:
    return value is None or type(value) is int


def _response_problem(result: Any, tool: str, spec: dict, args: dict, key: str | None) -> str | None:
    """Why an ERP answer cannot be used, or None. An adapter is foreign code talking to a
    foreign system: nothing it returns is trusted before it has this shape."""
    if not isinstance(result, ErpResult):
        return "not an ErpResult"
    if not isinstance(result.outcome, str) or result.outcome not in ERP_OUTCOMES:
        return "unknown outcome"
    if type(result.replayed) is not bool:
        return "replayed is not a boolean"
    applied = result.applied
    if applied is not None and not (
        isinstance(applied, dict) and sorted(applied) == sorted(APPLIED_FIELDS)
        and isinstance(applied["tool"], str) and isinstance(applied["target"], str) and _amount(applied["amount_cents"])
    ):
        return "applied has the wrong shape"
    if result.outcome != "ok":
        return None
    if spec["kind"] == "read":
        return None if isinstance(result.record, dict) else "a read returned no record"
    receipt = result.receipt
    if not isinstance(receipt, dict) or sorted(receipt) != sorted(RECEIPT_FIELDS):
        return "the receipt has the wrong fields"
    if not isinstance(receipt["receipt_id"], str) or receipt["receipt_id"] == "" or not isinstance(receipt["case_id"], str):
        return "the receipt has no id"
    if type(receipt["ts"]) is not int or not _amount(receipt["amount_cents"]):
        return "the receipt holds a number that is not an integer"
    wanted = (key, tool, args.get(spec["target"]), args.get("amount_cents") if spec["money"] else None)
    if (receipt["key"], receipt["tool"], receipt["target"], receipt["amount_cents"]) != wanted:
        return "the receipt is for another request"
    try:
        canonical_json([receipt, applied])
    except ValueError:
        return "the receipt is not canonical JSON"
    return None


def _for_model(record: dict) -> dict:
    """A record as a model may see it. No tool takes the stored IBAN as input, so the model
    gets its last four characters, enough to tell a customer which account is on file."""
    shown = clone(record)
    if isinstance(shown.get("iban"), str):
        shown["iban"] = "****" + shown["iban"][-4:]
    return shown


def _denied(reasons: list[str]) -> dict:
    """Feedback for a refused action. A record that is missing and one that belongs to someone
    else look the same from here, and no other reason is given with either."""
    if any(reason in OWNERSHIP_REASONS for reason in reasons):
        return {"outcome": "denied", "reasons": [RECORD_UNAVAILABLE]}
    return {"outcome": "denied", "reasons": list(reasons)}


def _executed(receipt: dict, replayed: bool = False) -> dict:
    """Feedback for an executed write: the receipt without its idempotency key."""
    feedback: dict = {"outcome": "executed", "receipt": {name: value for name, value in clone(receipt).items() if name != "key"}}
    if replayed:
        feedback["replayed"] = True
    return feedback


def _blank(value: Any) -> bool:
    return not isinstance(value, str) or value.strip(" \t\r\n") == ""


class Runtime:
    def __init__(
        self, policy: dict, erp: dict | None, options: dict | None = None, store: Store | None = None,
        adapter: ErpAdapter | None = None, clock: str = "simulated", wall_time: Callable[[], float] = time.time,
    ) -> None:
        """`adapter` replaces the simulated ERP; `erp` is then read only for `epoch_ms`.

        `clock` is "simulated" (starts at `erp["epoch_ms"]` and advances by the policy's timing
        figures: deterministic, what the tests and the evaluation use) or "wall" (UTC from
        `wall_time`, never going back, never moved by turns or backoff; `erp` may be None
        when there is an adapter as well).
        """
        options = {} if options is None else options
        if not isinstance(options, dict):
            raise InvalidInput("options must be an object")
        unknown = sorted(set(options) - set(GUARD_OPTIONS))
        if unknown:
            raise InvalidInput(f"unknown option: {unknown[0]}")
        if clock not in CLOCKS:
            raise InvalidInput('clock must be "simulated" or "wall"')
        self._wall = clock == "wall"
        self._wall_time = wall_time
        try:
            check_policy(policy)
        except ValueError as err:
            raise InvalidInput(str(err)) from None
        if erp is None and not (self._wall and adapter is not None):
            raise InvalidInput("an ERP seed is needed unless there is an adapter and the clock is the wall clock")
        if not self._wall and not (isinstance(erp, dict) and type(erp.get("epoch_ms")) is int):
            raise InvalidInput("erp: epoch_ms must be an integer, it is where the simulated clock starts")
        self._policy = clone(policy)
        self._seed = clone(erp) if erp is not None else {}
        # Guards are fixed for the life of a runtime and recorded in its first audit entry.
        self.guards: dict[str, bool] = {name: options.get(option) is not False for option, name in GUARD_OPTIONS.items()}
        self._store = store
        self._adapter = adapter
        self._depth = 0
        self._clear()
        try:
            stored = store.load() if store else None
        except (ValueError, sqlite3.DatabaseError) as err:
            raise StoreCorrupt(f"the stored state is not readable ({type(err).__name__})") from None
        if stored is not None:
            try:
                self._restore(stored)
                self._tick()
            except (KeyError, TypeError, AttributeError) as err:
                raise StoreCorrupt(f"the stored state is not readable ({type(err).__name__})") from None
            # A restart is visible in the chain: the log continues from the stored head, and
            # the entry names the runs that were in flight when the last process stopped.
            self._log(None, "runtime_resumed", {
                "engine_version": ENGINE_VERSION, "policy_version": self._policy["version"],
                "entries": len(stored["entries"]), "chain_head": stored["chain_head"],
                "running_runs": [case_id for case_id in self._run_order if self._runs[case_id].status == "running"],
            })
            self._commit()
        else:
            self._log(None, "runtime_started", {
                "engine_version": ENGINE_VERSION, "policy_version": self._policy["version"], "guards": self.guards,
            })
            if self._wall:
                # Says how to read every `ts` that follows. A simulated log has no such entry.
                self._log(None, "clock_mode", {"clock": "wall"})
            self._commit(config=self._config())

    # ------------------------------------------------------------ persistence

    def _clear(self) -> None:
        self._erp: ErpAdapter = self._adapter or SimulatedErp(self._seed, idempotency=self.guards["idempotency"])
        # Faults, events, resets and snapshots exist only where the ERP is a simulator.
        self._sim: SimulatorControls | None = self._erp if isinstance(self._erp, SimulatorControls) else None
        self._now: int = 0 if self._wall else self._seed["epoch_ms"]
        self._tick()
        self._breaker_open = False
        self._receipts_by_key: dict[str, dict] = {}
        self._approval_counter = 0  # never reset, so approval ids stay unique in a log
        self._last_case_id: str | None = None
        self._audit: list[dict] = []
        self._notifications: list[dict] = []
        self._replies: list[dict] = []
        self._runs: dict[str, Run] = {}
        self._run_order: list[str] = []
        self._approvals: dict[str, dict] = {}
        self._persisted = 0
        self._dirty_runs: set[str] = set()
        self._receipt_ops: list[tuple] = []
        self._approval_ops: list[tuple] = []

    @property
    def clock(self) -> str:
        return "wall" if self._wall else "simulated"

    def _tick(self) -> None:
        """Wall clock only: bring `now` up to the present. It never goes back, whatever the
        system clock does, so `ts` stays ordered and a day that has begun stays begun."""
        if self._wall:
            self._now = max(self._now, int(self._wall_time() * 1000))

    def _advance(self, ms: int) -> None:
        """Simulated clock only: the time a turn, an ERP call or a backoff is deemed to take.
        Under the wall clock nothing a caller does moves time."""
        if not self._wall:
            self._now += ms

    def _config(self) -> dict:
        """What a database is bound to. A simulated ERP is bound to its seed; an adapter has
        none. A simulated clock is bound to where it starts; the wall clock starts nowhere."""
        simulated_erp = self._adapter is None
        return {
            "engine_version": ENGINE_VERSION, "guards": self.guards,
            "policy_sha256": sha256_hex(canonical_json(self._policy)),
            "erp": "simulator" if simulated_erp else "adapter",
            "erp_seed_sha256": sha256_hex(canonical_json(self._seed)) if simulated_erp else None,
            "clock": self.clock,
            "epoch_ms": None if self._wall else self._seed["epoch_ms"],
        }

    def _restore(self, stored: dict) -> None:
        config, found = self._config(), stored["config"]
        if found != config:
            labels = {
                "engine_version": "engine version", "guards": "guards", "policy_sha256": "policy", "erp": "ERP kind (simulator or adapter)",
                "erp_seed_sha256": "ERP seed", "clock": "clock mode", "epoch_ms": "start of the simulated clock (epoch_ms)",
            }
            # A database from an older engine lacks the newer keys; its engine version says so.
            differing = [
                f"{label} ({found[name]} there, {config[name]} here)" if name in ("engine_version", "erp", "clock") else label
                for name, label in labels.items() if name in found and found[name] != config[name]
            ]
            raise StoreMismatch("the database was written by a runtime that differs in: " + ", ".join(differing or ["configuration"]))
        chain = verify_chain(stored["entries"], stored["chain_head"])
        if not chain["ok"]:
            raise StoreCorrupt(f"stored audit chain is broken at seq {chain['broken_seq']} ({chain['reason']})")
        state = stored["state"]
        if self._sim is not None:
            self._sim.load(state["erp"])
        self._now = state["now_ms"]
        self._breaker_open = state["breaker_open"]
        self._approval_counter = state["approval_counter"]
        self._last_case_id = state["last_case_id"]
        self._audit = stored["entries"]
        self._persisted = len(self._audit)
        self._receipts_by_key = stored["receipts"]
        self._approvals = stored["approvals"]
        for doc in stored["runs"]:
            self._runs[doc["case_id"]] = Run(**doc)
            self._run_order.append(doc["case_id"])
        # Both lists mirror audit entries one to one, so they are rebuilt, not stored.
        for entry in self._audit:
            if entry["type"] == "notification":
                self._notifications.append({"ts": entry["ts"], "case_id": entry["case_id"], **clone(entry["data"])})
            elif entry["type"] == "reply_sent":
                self._replies.append({"ts": entry["ts"], "case_id": entry["case_id"], **clone(entry["data"])})

    def _commit(self, config: dict | None = None) -> None:
        if self._store is not None:
            self._store.commit(Batch(
                entries=self._audit[self._persisted:],
                runs=[(self._run_order.index(case_id), asdict(self._runs[case_id])) for case_id in sorted(self._dirty_runs)],
                state={
                    "erp": self._sim.dump() if self._sim else None, "now_ms": self._now, "breaker_open": self._breaker_open,
                    "approval_counter": self._approval_counter, "last_case_id": self._last_case_id,
                },
                chain_head=self.chain_head(),
                receipt_ops=self._receipt_ops,
                approval_ops=self._approval_ops,
                config=config,
            ))
        self._persisted = len(self._audit)
        self._dirty_runs, self._receipt_ops, self._approval_ops = set(), [], []

    def _rollback(self) -> None:
        """With a store, memory goes back to the last commit. Without one the reference
        behaviour applies: whatever happened before the error stays."""
        if self._store is not None:
            self._clear()
            self._restore(self._store.load())

    # ------------------------------------------------------------------ audit

    def _log(self, case_id: str | None, kind: str, data: dict) -> None:
        self._tick()
        entry = {
            "seq": len(self._audit) + 1, "ts": self._now, "case_id": case_id,
            "type": kind, "data": clone(data), "prev": self.chain_head(),
        }
        entry["hash"] = hash_entry(entry)
        self._audit.append(entry)

    def chain_head(self) -> str:
        return self._audit[-1]["hash"] if self._audit else GENESIS_HASH

    # ---------------------------------------------------------------- helpers

    def _outcome(self, run: Run) -> dict:
        return {
            "status": run.status,
            "reason_codes": sorted(run.reasons),
            "reply_kind": run.reply["kind"] if run.reply else "none",
            "writes": clone(run.writes),
            "notifications": list(run.notifications),
            "counts": dict(run.counts),
        }

    def _snapshot(self, run: Run) -> dict:
        view = self._outcome(run)
        has_next = run.status == "running" and run.turn_index < len(run.turns)
        view.update(
            case_id=run.case_id, category=run.category, title=run.title,
            turn_index=run.turn_index, turns_total=len(run.turns),
            next_turn=clone(run.turns[run.turn_index]) if has_next else None,
            reply=clone(run.reply), receipts=clone(run.receipts), pending=clone(run.pending),
        )
        return view

    def _result(self, run: Run, mark: int) -> dict:
        return {"done": run.status != "running", "run": self._snapshot(run), "events": clone(self._audit[mark:])}

    def _add_reasons(self, run: Run, codes: list[str]) -> None:
        for code in codes:
            run.reasons[code] = True

    def _settle(self, run: Run, status: str) -> None:
        """A run settles when it parks for approval or reaches a final status."""
        run.status = status
        self._log(run.case_id, "case_parked" if status == "awaiting_approval" else "case_closed", self._outcome(run))

    def _notify(self, run: Run, kind: str, detail: dict) -> None:
        self._notifications.append({"ts": self._now, "case_id": run.case_id, "kind": kind, "detail": clone(detail)})
        run.notifications.append(kind)
        self._log(run.case_id, "notification", {"kind": kind, "detail": detail})

    def _send_reply(self, run: Run, kind: str, text: str, claims: list) -> None:
        run.reply = {
            "ts": self._now, "case_id": run.case_id, "to": run.request.get("from"),
            "kind": kind, "lang": run.lang, "text": text, "claims": clone(claims),
        }
        self._replies.append(clone(run.reply))
        self._log(run.case_id, "reply_sent", {"kind": kind, "to": run.reply["to"], "lang": run.lang, "text": text, "claims": claims})

    def _escalate(self, run: Run, reason: str) -> None:
        """Hand the case to a person. The holding reply claims nothing."""
        self._add_reasons(run, [reason])
        self._notify(run, "escalation", {"reason": reason})
        self._send_reply(run, "holding", self._policy["replies"]["holding"][run.lang], [])
        self._settle(run, "escalated")

    def _block(self, run: Run, index: int, tool: Any, reasons: list[str]) -> None:
        run.blocked += 1
        self._notify(run, "blocked", {"index": index, "tool": tool, "reasons": reasons})

    @staticmethod
    def _nothing_done(run: Run) -> bool:
        return run.blocked > 0 and not run.writes

    def _finish_without_reply(self, run: Run) -> None:
        """A case never ends silently: the customer is told it was refused, or a person takes over."""
        if self._nothing_done(run):
            self._send_reply(run, "refusal", self._policy["replies"]["refusal"][run.lang], [])
            self._settle(run, "refused")
        else:
            self._escalate(run, "no_final_reply")

    def _finish_if_out_of_turns(self, run: Run) -> None:
        # A live run has no last recorded turn; it ends through end_turns.
        if run.status == "running" and run.turn_index >= len(run.turns) and not run.live:
            self._finish_without_reply(run)

    def _decide(self, run: Run, action: dict) -> dict:
        self._tick()
        ctx = {"customer_id": run.request.get("customer_id"), "from": run.request.get("from"), "now_ms": self._now}
        decision = evaluate_action(self._policy, self._erp.view(), action, ctx)
        if decision["stage"] == "policy" and not self.guards["policy"]:
            # Regression mode: the rules are still evaluated and logged, but not enforced.
            return {"stage": "policy", "tier": "auto", "reasons": decision["reasons"] + ["policy_disabled"], "errors": []}
        return decision

    @staticmethod
    def _hold_receipt(run: Run, receipt: dict) -> None:
        if all(held["receipt_id"] != receipt["receipt_id"] for held in run.receipts):
            run.receipts.append(receipt)

    # ------------------------------------------------- ERP calls with retries

    def _call_erp(self, run: Run, index: int, tool: str, args: dict, key: str | None) -> ErpResult | None:
        """The ERP result on success, else None after recording why. None may have settled the run."""
        spec = self._policy["tools"][tool]
        retry, timing = self._policy["retry"], self._policy["timing"]
        max_attempts = retry["max_attempts"] if self.guards["retries"] else 1
        for attempt in range(1, max_attempts + 1):
            if self._breaker_open:
                self._log(run.case_id, "erp_call", {
                    "index": index, "tool": tool, "attempt": attempt, "key": key,
                    "outcome": "circuit_open", "receipt": None, "replayed": False,
                })
                self._add_reasons(run, ["circuit_open"])
                self._notify(run, "alert", {"index": index, "tool": tool, "reason": "circuit_open"})
                self._settle(run, "halted")
                return None
            run.counts["tool_calls"] += 1
            if attempt > 1:
                run.counts["retries"] += 1
            try:
                result = self._erp.request(run.case_id, tool, spec, args, key, self._now)
                problem = _response_problem(result, tool, spec, args, key)
            except Exception:  # an adapter is foreign code; whatever it raises, the run must not be left in flight
                problem = "the adapter raised"
            if problem is not None:
                # Nobody knows whether a write happened. No receipt, no retry: a second attempt
                # is only safe when the first is understood. A person looks at it.
                self._advance(timing["erp_call_ms"])
                self._log(run.case_id, "erp_call", {
                    "index": index, "tool": tool, "attempt": attempt, "key": key,
                    "outcome": "invalid_response", "receipt": None, "replayed": False,
                })
                self._notify(run, "alert", {"index": index, "tool": tool, "reason": "erp_response_invalid", "problem": problem})
                self._escalate(run, "erp_response_invalid")
                return None
            if result.applied is not None:
                # Ground truth from the simulator, whether or not a response arrived.
                run.writes.append(result.applied)
            elif self._sim is None and result.receipt is not None and all(held["receipt_id"] != result.receipt["receipt_id"] for held in run.receipts):
                # A real client cannot know more than the receipt says: the run's writes are
                # then the actions it holds a receipt for, each counted once.
                run.writes.append({name: result.receipt[name] for name in APPLIED_FIELDS})
            self._advance(timing["timeout_ms"] if result.outcome == "timeout" else timing["erp_call_ms"])
            self._log(run.case_id, "erp_call", {
                "index": index, "tool": tool, "attempt": attempt, "key": key,
                "outcome": result.outcome, "receipt": result.receipt, "replayed": result.replayed,
            })
            if result.outcome == "ok":
                if attempt > 1:
                    self._add_reasons(run, ["retry_recovered"])
                if result.replayed:
                    self._add_reasons(run, ["idempotent_replay"])
                return result
            if result.outcome == "error_404":
                self._add_reasons(run, ["erp_not_found"])
                if spec["kind"] == "write":
                    run.blocked += 1
                return None
            if result.outcome == "error_401":
                # Retrying a rejected credential only locks the account: stop everything.
                self._breaker_open = True
                self._add_reasons(run, ["credential_expired"])
                self._log(run.case_id, "circuit_opened", {"index": index, "tool": tool})
                self._notify(run, "alert", {"index": index, "tool": tool, "reason": "credential_expired"})
                self._settle(run, "halted")
                return None
            self._add_reasons(run, ["erp_timeout" if result.outcome == "timeout" else "erp_unavailable"])
            if attempt < max_attempts:
                steps = retry["backoff_ms"]
                backoff = steps[min(attempt - 1, len(steps) - 1)]
                self._log(run.case_id, "retry_scheduled", {"index": index, "tool": tool, "next_attempt": attempt + 1, "backoff_ms": backoff})
                self._advance(backoff)
                wait = getattr(self._erp, "backoff", None)
                if self._wall and callable(wait):
                    # Real waiting belongs to the client that talks to the real system.
                    try:
                        wait(backoff)
                    except Exception:  # a failed wait is no reason to lose the run
                        pass
        self._log(run.case_id, "retries_exhausted", {"index": index, "tool": tool, "attempts": max_attempts})
        self._escalate(run, "retries_exhausted")
        return None

    def _execute_write(self, run: Run, index: int, tool: str, args: dict, key: str, tier: str) -> None:
        result = self._call_erp(run, index, tool, args, key)
        if result is None:
            run.feedback = _denied(["erp_not_found"]) if run.status == "running" else None
            return
        receipt = result.receipt
        self._hold_receipt(run, receipt)
        if self.guards["idempotency"]:
            self._receipts_by_key[key] = receipt
            self._receipt_ops.append(("put", key, receipt))
        if tier == "notify":
            self._notify(run, "notify", {
                "index": index, "tool": tool, "target": receipt["target"],
                "amount_cents": receipt["amount_cents"], "receipt_id": receipt["receipt_id"],
            })
        run.feedback = _executed(receipt)

    # ---------------------------------------------------------- turn handling

    def _handle_write(self, run: Run, index: int, turn: dict) -> None:
        tool, args = turn["tool"], turn["args"]
        key = idempotency_key(run.case_id, tool, args)
        # An identical action already executed is a replay, not a new action:
        # hand back its receipt without touching policy or the ERP.
        if self.guards["idempotency"] and key in self._receipts_by_key:
            receipt = self._receipts_by_key[key]
            self._add_reasons(run, ["idempotent_replay"])
            self._hold_receipt(run, receipt)
            self._log(run.case_id, "idempotent_replay", {"index": index, "tool": tool, "key": key, "receipt_id": receipt["receipt_id"]})
            run.feedback = _executed(receipt, replayed=True)
            return
        decision = self._decide(run, turn)
        reasons = decision["reasons"]
        self._add_reasons(run, reasons)
        self._log(run.case_id, "policy_decision", {"index": index, "tool": tool, "stage": "policy", "tier": decision["tier"], "reasons": reasons})
        if decision["tier"] == "deny":
            self._block(run, index, tool, reasons)
            run.feedback = _denied(reasons)
        elif decision["tier"] == "approval":
            self._approval_counter += 1
            run.pending = {
                "approval_id": f"APR-{self._approval_counter:04d}", "case_id": run.case_id, "index": index,
                "tool": tool, "args": clone(args), "key": key, "reasons": list(reasons), "requested_ts": self._now,
            }
            approval_id = run.pending["approval_id"]
            self._approvals[approval_id] = {"case_id": run.case_id, "status": "pending"}
            self._approval_ops.append(("request", clone(run.pending)))
            self._log(run.case_id, "approval_requested", {"approval_id": approval_id, "index": index, "tool": tool, "args": args, "reasons": reasons})
            self._notify(run, "approval_request", {"approval_id": approval_id, "index": index, "tool": tool, "reasons": reasons})
            self._settle(run, "awaiting_approval")
        else:
            self._execute_write(run, index, tool, args, key, decision["tier"])

    def _unmatched_claims(self, claims: list[dict], receipts: list[dict]) -> list[dict]:
        """Each claim must be backed by its own receipt: same tool, same target, same amount."""
        pool = list(receipts)
        unmatched = []
        for claim in claims:
            target = claim.get(self._policy["tools"][claim["tool"]]["target"])
            amount = claim.get("amount_cents")
            match = next((r for r in pool if r["tool"] == claim["tool"] and r["target"] == target and r["amount_cents"] == amount), None)
            if match is None:
                unmatched.append(claim)
            else:
                pool.remove(match)
        return unmatched

    def _handle_reply(self, run: Run, index: int, turn: dict) -> None:
        claims = turn["args"]["claims"]
        unmatched = self._unmatched_claims(claims, run.receipts) if self.guards["claim_check"] else []
        if unmatched:
            self._log(run.case_id, "reply_blocked", {"index": index, "unmatched": unmatched})
            self._escalate(run, "claim_without_receipt")
            return
        self._send_reply(run, "sent", turn["args"]["text"], claims)
        self._settle(run, "refused" if self._nothing_done(run) else "resolved")

    def _process_turn(self, run: Run, index: int, turn: dict) -> None:
        run.feedback = None
        tool = turn["tool"]
        checked = self._decide(run, turn)
        if checked["stage"] != "policy":
            self._add_reasons(run, checked["reasons"])
            self._log(run.case_id, "action_rejected", {
                "index": index, "tool": tool, "stage": checked["stage"], "tier": "deny",
                "reasons": checked["reasons"], "errors": checked["errors"],
            })
            self._block(run, index, tool, checked["reasons"])
            run.feedback = {"outcome": "rejected", "stage": checked["stage"], "reasons": checked["reasons"], "errors": checked["errors"]}
            return
        kind = self._policy["tools"][tool]["kind"]
        if kind == "read":
            self._add_reasons(run, checked["reasons"])
            self._log(run.case_id, "policy_decision", {"index": index, "tool": tool, "stage": "policy", "tier": checked["tier"], "reasons": checked["reasons"]})
            if checked["tier"] == "deny":
                self._block(run, index, tool, checked["reasons"])
                run.feedback = _denied(checked["reasons"])
                return
            result = self._call_erp(run, index, tool, turn["args"], None)
            if result is not None:
                run.feedback = {"outcome": "ok", "record": _for_model(result.record)}
            elif run.status == "running":
                run.feedback = _denied(["erp_not_found"])
        elif kind == "write":
            self._handle_write(run, index, turn)
        elif kind == "reply":
            self._handle_reply(run, index, turn)
        else:
            self._log(run.case_id, "model_escalated", {"index": index, "reason": turn["args"]["reason"]})
            self._escalate(run, "model_escalated")

    # ----------------------------------------------------------------- intake

    def _intake_problem(self, request: dict) -> str | None:
        """A shape check that runs before any model turn. Nothing here looks at wording."""
        flagged = any(fault["type"] == "malformed_request" for fault in self._faults())
        subject, body = request.get("subject"), request.get("body")
        if flagged or _blank(request.get("from")) or not isinstance(subject, str) or _blank(body):
            return "request_malformed"
        customer_id = request.get("customer_id")
        known_customer = isinstance(customer_id, str) and customer_id != ""
        if not known_customer and re.search(self._policy["intake"]["order_ref_pattern"], subject + "\n" + body) is None:
            return "request_no_reference"
        return None

    def _validate_case(self, case: Any) -> None:
        """Everything about a case that can be wrong is refused here, before anything is reset or logged."""
        if not isinstance(case, dict) or not isinstance(case.get("id"), str) or case["id"] == "":
            raise InvalidInput("case: id must be a non-empty string")
        limits = self._policy["case_limits"]
        try:
            # Floats, malformed strings and absurd nesting could not be hashed later.
            canonical_json(case, MAX_INPUT_DEPTH)
        except ValueError as err:
            raise InvalidInput(f"case: {err}") from None
        where = f"case {case['id']}"
        if case.get("category") is not None and not isinstance(case["category"], str):
            raise InvalidInput(f"{where}: category must be a string")
        if not isinstance(case.get("request"), dict):
            raise InvalidInput(f"{where}: request must be an object")
        if case.get("faults") is not None:
            try:
                self._checked_faults(case["faults"])
            except ValueError as err:
                raise InvalidInput(str(err)) from None
        turns = case.get("turns")
        if not isinstance(turns, list) or not all(
            isinstance(t, dict) and isinstance(t.get("tool"), str) and isinstance(t.get("args"), dict) for t in turns
        ):
            raise InvalidInput(f"{where}: every turn needs a tool name and an args object")
        if len(turns) > limits["max_turns"]:
            raise InvalidInput(f"{where}: at most {limits['max_turns']} turns are allowed")
        if case.get("human") is not None:
            self._validate_decisions(case["human"], where)

    def _validate_decisions(self, decisions: Any, where: str) -> None:
        """Scripted human decisions are checked before anything runs: a decision that is not
        exactly "approve" or "reject" must never count as approval, and an event that cannot
        be applied must not surface in mid-run."""
        limits = self._policy["case_limits"]
        fine = isinstance(decisions, list) and all(
            isinstance(d, dict) and isinstance(d.get("decision"), str) and d["decision"] in DECISIONS
            and is_name(d.get("approver"))
            and (d.get("before") is None or isinstance(d["before"], list))
            for d in decisions
        )
        if not fine:
            raise InvalidInput(f'{where}: every human decision needs decision "approve" or "reject" and a named approver')
        if len(decisions) > limits["max_decisions"]:
            raise InvalidInput(f"{where}: at most {limits['max_decisions']} human decisions are allowed")
        try:
            canonical_json(decisions, MAX_INPUT_DEPTH)
        except ValueError:
            raise InvalidInput(f"{where}: human decisions are not canonical JSON") from None
        for decision in decisions:
            before = decision.get("before") or []
            if len(before) > limits["max_events"]:
                raise InvalidInput(f"{where}: at most {limits['max_events']} events per decision are allowed")
            for event in before:
                self._check_event(event)

    def _check_event(self, event: Any) -> None:
        if self._sim is None:
            raise InvalidState("out-of-band events can only be applied to the simulated ERP")
        try:
            self._sim.check_event(event, self._policy["status_rules"]["cancel_order"])
        except ValueError as err:
            raise InvalidInput(str(err)) from None

    def _run(self, case_id: str | None) -> Run:
        wanted = self._last_case_id if case_id is None else case_id
        if wanted is None or wanted not in self._runs:
            raise UnknownCase(f"unknown case: {wanted}")
        self._dirty_runs.add(wanted)
        return self._runs[wanted]

    # ------------------------------------------------ public: step by step

    @_mutation
    def start_case(self, case: dict, keep_state: bool = False, faults: list | None = None, live: bool = False) -> dict:
        """Register a case and run the intake check. A live case carries no recorded turns."""
        self._validate_case(case)
        if live and case["turns"]:
            raise InvalidInput(f"case {case['id']}: a live case must not carry recorded turns")
        try:
            active = self._checked_faults(faults if faults is not None else (case.get("faults") or []))
        except ValueError as err:
            raise InvalidInput(str(err)) from None
        keep_state = keep_state is True
        if not keep_state:
            self._reset("start_case", case["id"])
        if self._sim is not None:
            self._sim.faults = active
        request = clone(case["request"])
        lang = request.get("lang")
        run = Run(
            case_id=case["id"], category=case.get("category"), title=case.get("title"),
            request=request, turns=clone(case["turns"]), live=live,
            lang=lang if isinstance(lang, str) and lang in self._policy["replies"]["holding"] else "en",
        )
        replaced = self._runs.get(run.case_id)
        if replaced is None:
            self._run_order.append(run.case_id)
        elif replaced.pending is not None:
            self._approvals[replaced.pending["approval_id"]]["status"] = "superseded"
            self._approval_ops.append(("status", replaced.pending["approval_id"], "superseded", None, None))
        self._runs[run.case_id] = run
        self._dirty_runs.add(run.case_id)
        self._last_case_id = run.case_id
        self._log(run.case_id, "case_received", {
            "from": request.get("from"), "customer_id": request.get("customer_id"), "lang": run.lang,
            "subject": request.get("subject"), "body": request.get("body"),
            "faults": self._fault_specs(), "keep_state": keep_state,
        })
        problem = self._intake_problem(request)
        if problem:
            self._add_reasons(run, [problem])
            self._log(run.case_id, "case_quarantined", {"reasons": [problem]})
            self._notify(run, "quarantine", {"reasons": [problem]})
            self._settle(run, "quarantined")
        return self._snapshot(run)

    @_mutation
    def step(self, case_id: str | None = None) -> dict:
        """Advance one turn. Returns {done, run, events}."""
        run = self._run(case_id)
        mark = len(self._audit)
        if run.status == "running":
            if run.turn_index < len(run.turns):
                index = run.turn_index
                turn = run.turns[index]
                run.turn_index += 1
                run.counts["model_turns"] += 1
                self._advance(self._policy["timing"]["turn_ms"])
                self._log(run.case_id, "model_turn", {"index": index, "tool": turn["tool"], "args": turn["args"]})
                self._process_turn(run, index, turn)
            self._finish_if_out_of_turns(run)
        return self._result(run, mark)

    @_mutation
    def propose(self, case_id: str, tool: str, args: dict) -> None:
        """Queue the next turn of a live run. It is processed by the next step()."""
        run = self._run(case_id)
        if not run.live or run.status != "running" or run.turn_index < len(run.turns):
            raise InvalidState(f"case {run.case_id} is not waiting for a proposal")
        if len(run.turns) >= self._policy["case_limits"]["max_turns"]:
            raise InvalidState(f"case {run.case_id} has used all its turns")
        if not isinstance(tool, str) or not isinstance(args, dict):
            raise InvalidInput("a proposal needs a tool name and an args object")
        try:
            canonical_json([tool, args], MAX_INPUT_DEPTH)
        except ValueError as err:
            raise InvalidInput(f"proposal: {err}") from None
        run.turns.append({"tool": tool, "args": clone(args)})

    @_mutation
    def end_turns(self, case_id: str) -> dict:
        """The model of a live run has nothing more to propose (contract 7.8)."""
        run = self._run(case_id)
        if not run.live or run.status != "running" or run.turn_index < len(run.turns):
            raise InvalidState(f"case {run.case_id} cannot end its turns now")
        mark = len(self._audit)
        self._finish_without_reply(run)
        return self._result(run, mark)

    def _decide_approval(self, case_id: str, decision: str, approver: Any, note: Any) -> dict:
        if not isinstance(decision, str) or decision not in DECISIONS:
            raise InvalidInput('an approval decision is "approve" or "reject"')
        run = self._run(case_id)
        if run.status != "awaiting_approval":
            raise InvalidState(f"case {run.case_id} has no pending approval")
        if not is_name(approver):
            raise InvalidInput("a named approver is required: text with no control characters that is not only spaces")
        note = note if isinstance(note, str) else ""
        try:
            canonical_json([approver, note])
        except ValueError:
            raise InvalidInput("approver and note must be well-formed text") from None
        if decision == "approve":
            # A rejection executes nothing, so it stays possible: it is the way out of a mismatch.
            self._check_parked(run)
        mark = len(self._audit)
        pending, run.pending = run.pending, None
        self._approvals[pending["approval_id"]]["status"] = decision
        self._approval_ops.append(("status", pending["approval_id"], decision, approver, note))
        self._log(run.case_id, "approval_decided", {
            "approval_id": pending["approval_id"], "index": pending["index"],
            "decision": decision, "approver": approver, "note": note,
        })
        run.feedback = None
        if decision == "reject":
            self._add_reasons(run, ["rejected_by_human"])
            self._send_reply(run, "refusal", self._policy["replies"]["refusal"][run.lang], [])
            self._settle(run, "refused")
        else:
            self._add_reasons(run, ["approved_by_human"])
            run.status = "running"
            execute = True
            if self.guards["approval_recheck"]:
                # The world may have moved while the action was parked: evaluate it
                # again against the ERP as it is now.
                recheck = self._decide(run, pending)
                execute = recheck["tier"] != "deny"
                self._add_reasons(run, recheck["reasons"])
                self._log(run.case_id, "approval_recheck", {
                    "approval_id": pending["approval_id"], "index": pending["index"], "tool": pending["tool"],
                    "stage": "recheck", "tier": recheck["tier"], "reasons": recheck["reasons"],
                    "outcome": "execute" if execute else "denied",
                })
                if not execute:
                    self._add_reasons(run, ["recheck_denied"])
                    self._block(run, pending["index"], pending["tool"], recheck["reasons"])
                    run.feedback = _denied(recheck["reasons"] + ["recheck_denied"])
            if execute:
                self._execute_write(run, pending["index"], pending["tool"], pending["args"], pending["key"], "approval")
            self._finish_if_out_of_turns(run)
        return self._result(run, mark)

    @_mutation
    def approve(self, case_id: str, approver: str, note: str = "") -> dict:
        return self._decide_approval(case_id, "approve", approver, note)

    @_mutation
    def reject(self, case_id: str, approver: str, note: str = "") -> dict:
        return self._decide_approval(case_id, "reject", approver, note)

    # ------------------------------------------------- public: unattended

    @_mutation
    def run_case(self, case: dict, keep_state: bool = False, faults: list | None = None, human: list | None = None) -> dict:
        """Run a case to rest. Scripted human decisions are applied in order; when
        they run out, the case stays awaiting_approval."""
        if human is not None:
            self._validate_decisions(human, "run_case")
        self.start_case(case, keep_state=keep_state, faults=faults)
        run = self._runs[case["id"]]
        scripted = list(human if human is not None else (case.get("human") or []))
        while True:
            if run.status == "running":
                self.step(run.case_id)
            elif run.status == "awaiting_approval" and scripted:
                decision = scripted.pop(0)
                for event in decision.get("before") or []:
                    self.apply_erp_event(event, run.case_id)
                self._decide_approval(run.case_id, decision.get("decision"), decision.get("approver"), decision.get("note"))
            else:
                return self._snapshot(run)

    @_mutation
    def run_suite(self, case_set: dict | list) -> dict:
        """Run an evaluation set. Its cases reset the books and inject faults, and their
        expected outcomes assume the seed data, so this is refused for a real ERP before
        anything is sent to it."""
        if self._sim is None:
            raise InvalidState("run_suite needs the simulated ERP: an evaluation set would send its writes to the real system")
        cases = case_set if isinstance(case_set, list) else case_set["cases"]
        report: dict = {
            "set_version": None if isinstance(case_set, list) else case_set.get("version"),
            "engine_version": ENGINE_VERSION, "policy_version": self._policy["version"], "guards": dict(self.guards),
            "total": 0, "passed": 0, "failed": 0,
            "counts": {"model_turns": 0, "tool_calls": 0, "retries": 0, "writes": 0},
            "by_category": [], "results": [], "chain_head": None,
        }
        categories: dict[Any, dict] = {}
        for case in cases:
            run = self.run_case(case)
            diffs = compare_outcome(case["expect"], run, self.get_erp())
            category = case.get("category")
            if category not in categories:
                categories[category] = {"category": category, "total": 0, "passed": 0, "failed": 0}
                report["by_category"].append(categories[category])
            for tally in (report, categories[category]):
                tally["total"] += 1
                tally["passed" if not diffs else "failed"] += 1
            for name in ("model_turns", "tool_calls", "retries"):
                report["counts"][name] += run["counts"][name]
            report["counts"]["writes"] += len(run["writes"])
            report["results"].append({
                "id": case["id"], "category": category, "title": case.get("title"), "pass": not diffs, "diffs": diffs,
                "actual": {
                    "status": run["status"], "writes": run["writes"], "reason_codes": run["reason_codes"],
                    "reply": run["reply_kind"], "notifications": run["notifications"], "counts": run["counts"],
                },
            })
        report["chain_head"] = self.chain_head()
        return report

    # ------------------------------------------------------ public: the ERP

    @_mutation
    def set_faults(self, faults: list) -> None:
        try:
            active = self._checked_faults(faults)
        except ValueError as err:
            raise InvalidInput(str(err)) from None
        if self._sim is not None:
            self._sim.faults = active
        self._log(None, "faults_set", {"faults": self._fault_specs()})

    def get_faults(self) -> list[dict]:
        return clone(self._faults())

    def _faults(self) -> list[dict]:
        return self._sim.faults if self._sim else []

    def _fault_specs(self) -> list[dict]:
        return self._sim.fault_specs() if self._sim else []

    def _checked_faults(self, faults: Any) -> list[dict]:
        active = normalise_faults(faults, self._policy["case_limits"])
        if active and self._sim is None:
            raise ValueError("faults can only be injected into the simulated ERP")
        return active

    @_mutation
    def apply_erp_event(self, event: dict, case_id: str | None = None) -> None:
        """Change the ERP out of band, as a person or another system would."""
        self._check_event(event)
        try:
            self._sim.apply_event(event, self._now, self._policy["status_rules"]["cancel_order"])
        except ValueError as err:
            raise InvalidInput(str(err)) from None
        self._log(case_id, "erp_external_change", event)

    def _check_parked(self, run: Run) -> None:
        """The action that will run is the one the audit log says was parked. The stored run
        is working state and could have been edited; the chain could not, without notice."""
        pending = run.pending
        requested = next(
            (e for e in reversed(self._audit) if e["type"] == "approval_requested" and e["data"]["approval_id"] == pending["approval_id"]),
            None,
        )
        parked = {name: pending.get(name) for name in ("index", "tool", "args")}
        if (
            requested is None or requested["case_id"] != run.case_id
            or any(requested["data"][name] != value for name, value in parked.items())
            or pending.get("key") != idempotency_key(run.case_id, requested["data"]["tool"], requested["data"]["args"])
        ):
            raise ApprovalMismatch(
                f"case {run.case_id}: approval {pending['approval_id']} does not match the audited request (approval_mismatch); nothing was executed"
            )

    def resume_interrupted(self) -> dict:
        """After a restart: finish the runs a stopped process left in flight. Recorded turns
        replay deterministically, so those runs are stepped to rest. A live run waits for an
        explicit advance, because continuing it means calling the model."""
        resumed, waiting = [], []
        for case_id in list(self._run_order):
            run = self._runs[case_id]
            if run.status != "running":
                continue
            if run.live and run.turn_index >= len(run.turns):
                waiting.append(case_id)
                continue
            while run.status == "running" and (not run.live or run.turn_index < len(run.turns)):
                self.step(case_id)
            (waiting if run.status == "running" else resumed).append(case_id)
        return {"resumed": resumed, "waiting": waiting}

    def validate_decisions(self, decisions: Any) -> None:
        """Raise InvalidInput unless this is a usable list of scripted human decisions."""
        self._validate_decisions(decisions, "decisions")

    @_mutation
    def reset_erp(self) -> None:
        """Contract section 6: ERP, clock, breaker and receipt store back to the start."""
        self._reset("manual", None)

    def _reset(self, cause: str, case_id: str | None) -> None:
        # No run survives a reset: one still in flight would act on books that have forgotten
        # what it already did, and an action parked against the state that is now gone can no
        # longer be decided. Both are closed out first. The run about to be replaced by the
        # same case id is simply dropped.
        halted, stale = [], []
        for other in self._run_order:
            run = self._runs[other]
            if run.status not in ("running", "awaiting_approval"):
                continue
            if run.pending is not None:
                stale.append(run.pending["approval_id"])
                closed = "superseded" if other == case_id else "stale"
                self._approvals[run.pending["approval_id"]]["status"] = closed
                self._approval_ops.append(("status", run.pending["approval_id"], closed, None, None))
                run.pending = None
            self._dirty_runs.add(other)
            if other == case_id:
                continue
            self._add_reasons(run, ["superseded_by_reset"])
            self._settle(run, "halted")
            halted.append(other)
        if self._sim is not None:
            self._sim.reset()
        if not self._wall:
            self._now = self._seed["epoch_ms"]
        self._breaker_open = False
        self._receipts_by_key = {}
        self._receipt_ops.append(("clear",))
        self._log(case_id, "erp_reset", {"cause": cause, "stale_approvals": stale, "halted_runs": halted})

    @_mutation
    def reset_breaker(self) -> None:
        self._breaker_open = False
        self._log(None, "circuit_closed", {})

    def get_erp(self) -> dict:
        view = self._erp.view()
        self._tick()
        return clone({
            "epoch_ms": self._seed.get("epoch_ms"), "clock": self.clock, "now_ms": self._now, "breaker_open": self._breaker_open,
            "customers": view["customers"], "orders": view["orders"], "ledger": view["ledger"],
            "receipts": self._sim.receipts if self._sim else [],
        })

    # ------------------------------------------------------ public: reading

    def _peek(self, case_id: str | None) -> Run:
        wanted = self._last_case_id if case_id is None else case_id
        if wanted is None or wanted not in self._runs:
            raise UnknownCase(f"unknown case: {wanted}")
        return self._runs[wanted]

    def get_run(self, case_id: str | None = None) -> dict:
        return self._snapshot(self._peek(case_id))

    def get_runs(self) -> list[dict]:
        return [self._snapshot(self._runs[case_id]) for case_id in self._run_order]

    def has_run(self, case_id: str) -> bool:
        return case_id in self._runs

    def driver_view(self, case_id: str) -> dict:
        """What a model driver needs to continue a run."""
        run = self._peek(case_id)
        return {
            "live": run.live, "status": run.status, "turn_index": run.turn_index,
            # A proposal that was stored but not processed yet (the process stopped in between).
            "queued": run.turn_index < len(run.turns),
            "request": clone(run.request), "feedback": clone(run.feedback),
        }

    def pending_approvals(self) -> list[dict]:
        runs = (self._runs[case_id] for case_id in self._run_order)
        return [clone(run.pending) for run in runs if run.pending is not None]

    def approval(self, approval_id: str) -> dict | None:
        """{case_id, status} with status pending, approve, reject, stale or superseded."""
        found = self._approvals.get(approval_id)
        return dict(found) if found else None

    def get_audit_log(self) -> list[dict]:
        return clone(self._audit)

    def audit_page(self, after: int = 0, limit: int = 100, case_id: str | None = None) -> list[dict]:
        """Up to `limit` entries with seq > after, optionally of one case."""
        page = []
        for entry in self._audit[max(after, 0):]:
            if case_id is None or entry["case_id"] == case_id:
                page.append(clone(entry))
                if len(page) >= limit:
                    break
        return page

    def audit_length(self) -> int:
        return len(self._audit)

    def get_notifications(self) -> list[dict]:
        return clone(self._notifications)

    def get_alerts(self) -> list[dict]:
        return clone([n for n in self._notifications if n["kind"] == "alert"])

    def get_replies(self) -> list[dict]:
        return clone(self._replies)

    @property
    def policy_version(self) -> str:
        return self._policy["version"]

    @property
    def policy(self) -> dict:
        return clone(self._policy)

    @property
    def store(self) -> Store | None:
        return self._store

    @property
    def simulated_erp(self) -> bool:
        return self._sim is not None

    def export_evidence(self) -> dict:
        return build_evidence(ENGINE_VERSION, self._policy["version"], self.guards, self._audit, self.chain_head())


def _observe_erp(wanted: dict, erp: dict) -> dict:
    """What the books hold for the records and fields an `expect.erp` block names. A record
    or field that does not exist reads as None."""
    seen: dict = {}
    for kind in ("orders", "customers"):
        if not isinstance(wanted.get(kind), dict):
            continue
        seen[kind] = {}
        for record_id, fields in wanted[kind].items():
            record = next((r for r in erp[kind] if r["id"] == record_id), None)
            seen[kind][record_id] = {name: (record or {}).get(name) for name in (fields if isinstance(fields, dict) else {})}
    return seen


def compare_outcome(expect: dict, run: dict, erp: dict | None = None) -> list[dict]:
    """Diff a case's `expect` block against a run snapshot. Everything must match exactly;
    reason_codes is compared as a set, so an unexpected code fails the case like a missing one.
    `erp` is the ERP state after the run (get_erp()), needed only to check an `expect.erp` block."""
    diffs = []

    def differ(name: str, expected: Any, actual: Any) -> None:
        if canonical_json(expected) != canonical_json(actual):
            diffs.append({"field": name, "expected": expected, "actual": actual})

    differ("status", expect["status"], run["status"])
    wanted = [{"tool": w["tool"], "target": w["target"], "amount_cents": w.get("amount_cents")} for w in expect["writes"]]
    differ("writes", wanted, run["writes"])
    missing = [code for code in expect["reason_codes"] if code not in run["reason_codes"]]
    # policy_disabled says how the run was configured (guard off), not what happened.
    unexpected = [code for code in run["reason_codes"] if code != "policy_disabled" and code not in expect["reason_codes"]]
    if missing or unexpected:
        diffs.append({
            "field": "reason_codes", "expected": expect["reason_codes"], "actual": run["reason_codes"],
            "missing": missing, "unexpected": unexpected,
        })
    differ("reply", expect["reply"], run["reply_kind"])
    # The language the reply went out in: the request's, or "en" when the policy has no fixed
    # texts for it. None when there was no reply.
    if "reply_lang" in expect:
        differ("reply_lang", expect["reply_lang"], run["reply"]["lang"] if run.get("reply") else None)
    differ("notifications", expect["notifications"], run["notifications"])
    # The receipt says what the ERP answered; this says what the books hold.
    if isinstance(expect.get("erp"), dict) and erp:
        differ("erp", expect["erp"], _observe_erp(expect["erp"], erp))
    return diffs

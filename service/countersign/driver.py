"""Drives a run forward: asks the model for the next proposal and lets the runtime judge it."""

from __future__ import annotations

import contextlib
from typing import Any, ContextManager

from .models import Model
from .runtime import InvalidInput, Runtime

DEFAULT_MAX_TURNS = 12


def drive(
    runtime: Runtime,
    model: Model | None,
    case_id: str,
    *,
    max_turns: int = DEFAULT_MAX_TURNS,
    lock: ContextManager[Any] | None = None,
    single: bool = False,
) -> list[dict]:
    """Advance a run until it rests (or by one turn with `single`); returns the audit entries written.

    A run with recorded turns is stepped by the runtime alone. A live run asks `model`
    for each turn, and is closed without a reply (contract 7.8) when the model has
    nothing more to propose or the turn cap is reached. `lock` guards the runtime calls
    only, so a slow model call does not block other users of the runtime. A ModelError
    leaves the run as it is, still running, to be driven again later.
    """
    guard = lock if lock is not None else contextlib.nullcontext()
    events: list[dict] = []
    while True:
        with guard:
            view = runtime.driver_view(case_id)
            if view["status"] != "running":
                return events
            asks = view["live"] and not view["queued"] and view["turn_index"] < max_turns
            if not view["live"] or view["queued"]:
                # Recorded turns, or a live proposal that was stored but never processed.
                events += runtime.step(case_id)["events"]
            elif not asks:
                events += runtime.end_turns(case_id)["events"]
        if asks:
            if model is None:
                raise ValueError(f"case {case_id} is live and needs a model")
            proposal = model.next_turn(case_id, view["request"], view["turn_index"], view["feedback"])
            with guard:
                if proposal is None:
                    events += runtime.end_turns(case_id)["events"]
                else:
                    try:
                        runtime.propose(case_id, proposal.tool, proposal.args)
                    except InvalidInput:
                        # Whatever a model sends, the run goes on: an unusable proposal is
                        # recorded as an invalid call, which the runtime rejects and logs.
                        runtime.propose(case_id, "invalid_tool_call", {})
                    events += runtime.step(case_id)["events"]
        if single:
            return events


def run_live_case(runtime: Runtime, model: Model, case: dict, *, human: list | None = None, max_turns: int = DEFAULT_MAX_TURNS, **start: Any) -> dict:
    """Like Runtime.run_case, but every turn comes from `model`. Recorded turns in the case are ignored."""
    if human is not None:
        runtime.validate_decisions(human)
    runtime.start_case({**case, "turns": []}, live=True, **start)
    case_id = case["id"]
    scripted = list(human or [])
    while True:
        drive(runtime, model, case_id, max_turns=max_turns)
        run = runtime.get_run(case_id)
        if run["status"] != "awaiting_approval" or not scripted:
            return run
        decision = scripted.pop(0)
        for event in decision.get("before") or []:
            runtime.apply_erp_event(event, case_id)
        decide = {"approve": runtime.approve, "reject": runtime.reject}[decision["decision"]]
        decide(case_id, decision.get("approver"), decision.get("note"))

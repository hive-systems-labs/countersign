"""Command line: eval, serve, verify, run-case. Run as `python -m countersign` from the service directory."""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import re
import sqlite3
import sys
from pathlib import Path
from typing import Any

from .driver import DEFAULT_MAX_TURNS, run_live_case
from .evidence import MAX_EVIDENCE_BYTES, verify_evidence_text
from .models import DEFAULT_BASE_URL, DEFAULT_MODEL, ClaudeModel, Model, ModelError, RecordedModel
from .runtime import GUARD_OPTIONS, CountersignError, Runtime, compare_outcome
from .server import DEFAULT_MAX_BODY, DEFAULT_MAX_CONNECTIONS, check_token, serve
from .store import Store, StoreBusy

DEFAULT_DATA_DIR = Path(__file__).resolve().parents[2] / "data"
# What each data file must hold at the top for anything to run; the engine checks the rest.
DATA_SHAPE = {
    "policy.json": {
        "version": str, "limits": dict, "case_limits": dict, "day_ms": int, "status_rules": dict, "retry": dict,
        "timing": dict, "intake": dict, "replies": dict, "tools": dict,
    },
    "erp.json": {"epoch_ms": int, "customers": list, "orders": list},
    "cases.json": {"cases": list},
}


def load_data(data_dir: Path) -> tuple[dict, dict, dict]:
    """(policy, erp seed, case set) from a data directory. Raises ValueError, naming the
    file and the field, for a file that is not JSON or not of the expected shape."""
    loaded = []
    for name, shape in DATA_SHAPE.items():
        try:
            doc = json.loads((data_dir / name).read_text(encoding="utf-8"))
        except ValueError:
            raise ValueError(f"{data_dir / name}: not valid UTF-8 JSON") from None
        if not isinstance(doc, dict):
            raise ValueError(f"{data_dir / name}: must be a JSON object")
        for field, kind in shape.items():
            if type(doc.get(field)) is not kind:
                raise ValueError(f"{data_dir / name}: '{field}' is missing or is not of type {kind.__name__}")
        loaded.append(doc)
    return tuple(loaded)  # type: ignore[return-value]


def policy_fingerprint(policy: dict) -> str:
    """SHA-256 of the policy as scripts/build_data.py computes it for `written_for_policy`."""
    return hashlib.sha256(json.dumps(policy, sort_keys=True, separators=(",", ":"), ensure_ascii=False).encode("utf-8")).hexdigest()


def _policy_note(policy: dict, case_set: dict) -> None:
    """One line when the case set was written for another policy: its failures may mean nothing more."""
    written = case_set.get("written_for_policy")
    if isinstance(written, dict) and written.get("sha256") != policy_fingerprint(policy):
        print(
            f"note: the case set was written for policy {written.get('version')}, and this policy.json (version {policy['version']}) differs from it. "
            "Expected outcomes assume the shipped policy, so cases may fail for that reason alone (docs/api.md, Changing the policy).",
            file=sys.stderr,
        )


def _write_json(path: str, value: Any) -> None:
    Path(path).write_text(json.dumps(value, ensure_ascii=False, indent=1), encoding="utf-8")


def _claude(policy: dict, args: argparse.Namespace, sessions: Any = None) -> ClaudeModel:
    return ClaudeModel(
        policy,
        model=args.model_id or os.environ.get("COUNTERSIGN_MODEL", DEFAULT_MODEL),
        base_url=os.environ.get("ANTHROPIC_BASE_URL", DEFAULT_BASE_URL),
        sessions=sessions,
        refusal_fallback=os.environ.get("COUNTERSIGN_MODEL_FALLBACK", "1") != "0",
    )


def cmd_eval(args: argparse.Namespace) -> int:
    policy, erp, case_set = load_data(args.data)
    _policy_note(policy, case_set)
    runtime = Runtime(policy, erp, {name: False for name in args.off})
    report = runtime.run_suite(case_set)
    if args.evidence:
        _write_json(args.evidence, runtime.export_evidence())
    if args.json:
        print(json.dumps(report, ensure_ascii=False, indent=1))
        return 0 if report["failed"] == 0 else 1
    off = ", ".join(args.off) or "none"
    print(f"Countersign eval: engine {report['engine_version']}, policy {report['policy_version']}, case set {report['set_version']}, guards off: {off}")
    for row in report["by_category"]:
        print(f"  {row['category']:<24}{row['passed']:>3}/{row['total']}{'' if row['failed'] == 0 else '  FAIL'}")
    for result in report["results"]:
        if not result["pass"]:
            print(f"FAIL {result['id']} {result['title']}")
            for diff in result["diffs"]:
                print(f"     {diff['field']}: expected {json.dumps(diff['expected'])}, got {json.dumps(diff['actual'])}")
    counts = report["counts"]
    print(
        f"{report['passed']} of {report['total']} passed | {counts['model_turns']} model turns, {counts['tool_calls']} ERP calls, "
        f"{counts['retries']} retries, {counts['writes']} writes | {runtime.audit_length()} audit entries"
    )
    print(f"chain head {report['chain_head']}")
    return 0 if report["failed"] == 0 else 1


def cmd_verify(args: argparse.Namespace) -> int:
    try:
        if Path(args.evidence).stat().st_size > args.max_bytes:
            # Not read at all: a file of any size costs the same to refuse.
            print(f"FAILED: too_large (the file is larger than {args.max_bytes} bytes; see --max-bytes)")
            return 1
        text = Path(args.evidence).read_bytes().decode("utf-8")
    except OSError as err:
        print(f"cannot read {args.evidence}: {err.strerror or type(err).__name__}", file=sys.stderr)
        return 2
    except UnicodeDecodeError:
        text = None
    # The file is read strictly: 22.0 is not an integer and a repeated key is not a field.
    result = verify_evidence_text(text, args.max_bytes)
    chain = result["chain"]
    if result["ok"] and args.expect_head and chain["head"] != args.expect_head:
        result = {"ok": False, "errors": ["expected_head"], "chain": chain}
    if result["ok"]:
        print(f"OK: {chain['length']} entries, chain head {chain['head']}")
        return 0
    detail = f" (chain broken at seq {chain['broken_seq']}: {chain['reason']})" if chain and not chain["ok"] else ""
    print(f"FAILED: {', '.join(result['errors'])}{detail}")
    return 1


def _describe(entry: dict) -> str:
    data = entry["data"]
    keys = ("cause", "stale_approvals", "index", "tool", "tier", "outcome", "attempt", "kind", "decision", "approver", "status", "reasons", "reason_codes")
    return " ".join(f"{key}={json.dumps(data[key], ensure_ascii=False)}" for key in keys if key in data)


def cmd_run_case(args: argparse.Namespace) -> int:
    policy, erp, case_set = load_data(args.data)
    case = next((c for c in case_set["cases"] if c["id"] == args.case_id), None)
    if case is None:
        print(f"no case with id {args.case_id} in {args.data / 'cases.json'}", file=sys.stderr)
        return 2
    try:
        model: Model = _claude(policy, args) if args.model == "claude" else RecordedModel(case["turns"])
    except ModelError as err:
        print(f"cannot use the live model: {err}", file=sys.stderr)
        return 2
    runtime = Runtime(policy, erp)
    # A live model answers for itself, so scripted approvals apply to the recorded turns only.
    human = case.get("human") if args.model == "recorded" else None
    try:
        run = run_live_case(runtime, model, case, human=human, max_turns=args.max_turns)
    except ModelError as err:
        print(f"the live model failed ({err.code}): {err}", file=sys.stderr)
        return 3
    print(f"{case['id']} [{case['category']}] {case['title']} (model: {model.name})")
    for entry in runtime.get_audit_log()[1:]:
        print(f"  {entry['seq']:>4} {entry['ts'] - erp['epoch_ms']:>7} ms  {entry['type']:<20} {_describe(entry)}")
    print(f"status {run['status']} | reply {run['reply_kind']} | writes {json.dumps(run['writes'])}")
    print(f"chain head {runtime.chain_head()}")
    if args.evidence:
        _write_json(args.evidence, runtime.export_evidence())
    if args.model == "claude":
        return 0
    diffs = compare_outcome(case["expect"], run, runtime.get_erp())
    print("matches the expected outcome" if not diffs else f"DIFFERS from the expected outcome: {json.dumps(diffs, ensure_ascii=False)}")
    return 0 if not diffs else 1


def cmd_serve(args: argparse.Namespace) -> int:
    policy, erp, case_set = load_data(args.data)
    if os.environ.get("COUNTERSIGN_TOKEN"):
        check_token(os.environ["COUNTERSIGN_TOKEN"])  # before the database is opened and locked
    store = Store(args.db) if args.db else None
    try:
        try:
            runtime = Runtime(policy, erp, store=store, clock=args.clock)
            model = _claude(policy, args, sessions=store) if os.environ.get("ANTHROPIC_API_KEY", "").strip() else None
        except (CountersignError, ModelError) as err:
            print(f"cannot start: {err}", file=sys.stderr)
            return 2
        if store:
            print(f"database file: {args.db}")
        try:
            return serve(
                runtime, model=model, host=args.host, port=args.port, erp_seed=erp, case_set=case_set, open_reads=args.open_reads,
                max_body=args.max_body, max_turns=args.max_turns, max_connections=args.max_connections,
            )
        except ValueError as err:
            print(f"cannot start: {err}", file=sys.stderr)
            return 2
    finally:
        if store:
            store.close()


def _bounded(low: int, high: int) -> Any:
    def parse(text: str) -> int:
        value = int(text)
        if not low <= value <= high:
            raise argparse.ArgumentTypeError(f"must be from {low} to {high}")
        return value

    parse.__name__ = "integer"
    return parse


def _head(text: str) -> str:
    if not re.fullmatch(r"[0-9a-f]{64}", text):
        raise argparse.ArgumentTypeError("must be 64 lowercase hex characters")
    return text


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="countersign", description="Countersign: the model proposes, the runtime decides.")
    commands = parser.add_subparsers(dest="command", required=True)

    def add(name: str, handler: Any, text: str) -> argparse.ArgumentParser:
        sub = commands.add_parser(name, help=text, description=text)
        sub.set_defaults(handler=handler)
        if name != "verify":
            sub.add_argument("--data", type=Path, default=DEFAULT_DATA_DIR, help="directory with policy.json, erp.json and cases.json")
        return sub

    sub = add("eval", cmd_eval, "Run every case of the evaluation set; exit 1 if any fails.")
    sub.add_argument("--off", action="append", default=[], choices=sorted(GUARD_OPTIONS), help="switch a guard off (regression mode); repeatable")
    sub.add_argument("--json", action="store_true", help="print the full report as JSON")
    sub.add_argument("--evidence", metavar="FILE", help="write the evidence bundle of the run")

    sub = add("run-case", cmd_run_case, "Run one case of the set and print its audit trail.")
    sub.add_argument("case_id")
    sub.add_argument("--model", choices=("recorded", "claude"), default="recorded", help="who proposes the turns (default: the recorded turns)")
    sub.add_argument("--model-id", help=f"Claude model id (default {DEFAULT_MODEL})")
    sub.add_argument("--max-turns", type=_bounded(1, 40), default=DEFAULT_MAX_TURNS, help="hard cap on model turns for the case")
    sub.add_argument("--evidence", metavar="FILE", help="write the evidence bundle of the run")

    sub = add("verify", cmd_verify, "Verify an evidence bundle: hash chain, head and derived sections.")
    sub.add_argument("evidence", help="path of an evidence bundle (JSON)")
    sub.add_argument("--expect-head", metavar="HASH", type=_head, help="chain head obtained from somewhere other than the bundle")
    sub.add_argument("--max-bytes", type=_bounded(1, 1024 ** 3), default=MAX_EVIDENCE_BYTES,
                     help=f"largest file that is read (default {MAX_EVIDENCE_BYTES})")

    sub = add("serve", cmd_serve, "Serve the HTTP API (docs/api.md).")
    sub.add_argument("--host", default="127.0.0.1", help="name or address to listen on; an IPv6 address without brackets (::1)")
    sub.add_argument("--port", type=_bounded(0, 65535), default=8787)
    sub.add_argument("--db", type=Path, help="SQLite database file; without it the state is kept in memory")
    sub.add_argument("--max-body", type=_bounded(1, 64 * 1024 * 1024), default=DEFAULT_MAX_BODY, help="request body limit in bytes")
    sub.add_argument("--max-turns", type=_bounded(1, 40), default=DEFAULT_MAX_TURNS, help="hard cap on live model turns per case")
    sub.add_argument("--model-id", help=f"Claude model id (default {DEFAULT_MODEL})")
    sub.add_argument("--max-connections", type=_bounded(1, 4096), default=DEFAULT_MAX_CONNECTIONS,
                     help="connections served at once; one more is answered 503 and closed")
    sub.add_argument("--clock", choices=("wall", "simulated"), default="wall",
                     help="wall (default): timestamps and the daily cap follow real UTC time. simulated: time advances with turns and ERP calls, for demos and tests")
    sub.add_argument("--open-reads", action="store_true",
                     help="let GET requests through without the bearer token. This shows every ERP record, bank details included, "
                          "to anyone who can reach the port: simulated data only (refused unless --host is loopback)")
    return parser


def main(argv: list[str] | None = None) -> int:
    for stream in (sys.stdout, sys.stderr):
        if hasattr(stream, "reconfigure"):
            stream.reconfigure(encoding="utf-8", errors="replace")
    args = build_parser().parse_args(argv)
    try:
        return args.handler(args)
    except (CountersignError, StoreBusy, sqlite3.Error, OSError, OverflowError, ValueError) as err:
        # Bad paths, a port in use, an unreadable or foreign database: one line, no traceback.
        print(f"error: {str(err) or type(err).__name__}", file=sys.stderr)
        return 2


if __name__ == "__main__":
    sys.exit(main())

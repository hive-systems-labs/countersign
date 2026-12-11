"""HTTP API over one runtime. JSON in, JSON out, standard library only. See docs/api.md.

Concurrency: requests are served on threads, and every access to the runtime happens
under one lock. A live model call is made outside the lock; the run it belongs to is
marked busy meanwhile, so a second request cannot advance the same run. An ERP call is
made inside the lock: with a slow real ERP every other request, reads included, waits
for it (docs/api.md, "A real ERP").
"""

from __future__ import annotations

import hmac
import io
import json
import os
import queue
import re
import secrets
import socket
import sys
import threading
import time
import traceback
import urllib.parse
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any, Callable

from .canonical import MAX_AMOUNT_CENTS, MAX_TEXT_DEPTH, CanonicalError, canonical_json, verify_chain
from .driver import DEFAULT_MAX_TURNS, drive
from .erp import normalise_faults
from .models import Model, ModelError
from .policy import is_name
from .runtime import ENGINE_VERSION, GUARD_OPTIONS, ApprovalMismatch, InvalidInput, InvalidState, Runtime, UnknownCase
from .store import Store

DEFAULT_MAX_BODY = 1024 * 1024
DRAIN_LIMIT = 8 * 1024 * 1024
# After an answer that closes the connection: how much more the client may send, and for how
# long it may stay silent, before the socket is closed regardless.
LINGER_BYTES = 1024 * 1024
LINGER_SECONDS = 2
# A request line and its headers must arrive within this many seconds in total; it is also how
# long an idle keep-alive connection is kept. A body gets BODY_SECONDS more.
HEADER_SECONDS = 5
BODY_SECONDS = 30
# Connections served at once. One more is answered 503 at once and closed.
DEFAULT_MAX_CONNECTIONS = 64
# A connection over the limit is told so within this time; at most this many wait to be told.
REFUSAL_SECONDS = 0.5
REFUSAL_QUEUE = 64
MIN_TOKEN_LENGTH = 16
MAX_PAGE = 500
LOOPBACK_HOSTS = ("127.0.0.1", "localhost", "::1")


class ApiError(Exception):
    def __init__(self, status: int, code: str, message: str, **extra: Any) -> None:
        super().__init__(message)
        self.status, self.code, self.message, self.extra = status, code, message, extra


def _reject_float(text: str) -> Any:
    raise ApiError(400, "non_integer_number", "numbers must be integers (amounts are in cents, times in milliseconds)")


def _reject_constant(text: str) -> Any:
    raise ApiError(400, "invalid_json", "the request body is not valid JSON")


def _unique_keys(pairs: list[tuple[str, Any]]) -> dict:
    out = dict(pairs)
    if len(out) != len(pairs):
        raise ApiError(400, "invalid_json", "the request body repeats an object key")
    return out


def parse_body(raw: bytes) -> dict:
    """Strict JSON: UTF-8, an object at the top, no duplicate keys, no NaN, integers only."""
    if not raw:
        return {}
    try:
        body = json.loads(raw.decode("utf-8"), parse_float=_reject_float, parse_constant=_reject_constant, object_pairs_hook=_unique_keys)
    except (UnicodeDecodeError, ValueError, RecursionError):
        raise ApiError(400, "invalid_json", "the request body is not valid JSON") from None
    if not isinstance(body, dict):
        raise ApiError(400, "invalid_body", "the request body must be a JSON object")
    try:
        # Lone surrogates, integers beyond 2^53 and absurd nesting stop here, for every endpoint.
        canonical_json(body, MAX_TEXT_DEPTH)
    except CanonicalError as err:
        raise ApiError(400, "invalid_json", f"the request body cannot be used: {err}") from None
    return body


def _fields(body: dict, spec: dict[str, tuple[type, bool]], where: str = "body") -> None:
    """Check `body` against {name: (type, required)}; unknown names are an error."""
    for name in body:
        if name not in spec:
            raise ApiError(400, "unknown_field", f"{where}: unknown field '{name}'")
    for name, (kind, required) in spec.items():
        value = body.get(name)
        if value is None:
            if required:
                raise ApiError(400, "missing_field", f"{where}: '{name}' is required")
        elif type(value) is not kind:
            raise ApiError(400, "invalid_field", f"{where}: '{name}' must be of type {kind.__name__}")


def _text(body: dict, name: str, limit: int) -> str:
    value = body[name].strip()
    if not value or len(value) > limit:
        raise ApiError(400, "invalid_field", f"'{name}' must be a non-empty string of at most {limit} characters")
    return value


class App:
    """The API's operations. Each returns (status, payload); problems are raised as ApiError."""

    def __init__(
        self,
        runtime: Runtime,
        *,
        token: str,
        policy: dict,
        erp_seed: dict | None = None,
        case_set: dict | None = None,
        store: Store | None = None,
        model: Model | None = None,
        max_body: int = DEFAULT_MAX_BODY,
        max_turns: int = DEFAULT_MAX_TURNS,
    ) -> None:
        self.runtime, self.store, self.model = runtime, store, model
        self.token, self.max_body, self.max_turns = token, max_body, max_turns
        self._policy, self._erp_seed, self._case_set = policy, erp_seed, case_set
        self._lock = threading.RLock()
        self._busy: set[str] = set()

    def authorised(self, header: str | None) -> bool:
        scheme, _, given = (header or "").partition(" ")
        return scheme.lower() == "bearer" and hmac.compare_digest(given.strip().encode("utf-8"), self.token.encode("utf-8"))

    # ---------------------------------------------------------------- helpers

    def _view(self, case_id: str) -> dict:
        return {"run": self.runtime.get_run(case_id), "live": self.runtime.driver_view(case_id)["live"]}

    def _advance(self, case_id: str, single: bool = False) -> list[dict]:
        """Drive one run; raises ModelError when a live run's model cannot be asked."""
        with self._lock:
            view = self.runtime.driver_view(case_id)
            if view["status"] == "running" and view["live"] and self.model is None:
                raise ModelError("model_not_configured", "this run needs the live model, which is not configured")
            if case_id in self._busy:
                raise ApiError(409, "run_busy", "another request is advancing this run")
            self._busy.add(case_id)
        try:
            return drive(self.runtime, self.model, case_id, max_turns=self.max_turns, lock=self._lock, single=single)
        finally:
            with self._lock:
                self._busy.discard(case_id)

    def _advance_into(self, payload: dict, case_id: str) -> None:
        """Advance after a submit or a decision. What was committed before is always returned:
        a model failure, or another request already advancing the run, is reported in the payload."""
        try:
            payload["events"] += self._advance(case_id)
        except ModelError as err:
            payload["model_error"] = _model_error(err)
        except ApiError as err:
            if err.code != "run_busy":
                raise
            payload["advance"] = "run_busy"
        except Exception as err:  # the case or decision is committed: say so, and say the advance failed
            print(f"advance of {case_id!a} failed: {type(err).__name__}", file=sys.stderr)
            payload["advance"] = "failed"
        with self._lock:
            payload.update(self._view(case_id))

    # ------------------------------------------------------------- endpoints

    def health(self, query: dict, body: dict) -> tuple[int, dict]:
        with self._lock:
            return 200, {
                "status": "ok", "engine_version": ENGINE_VERSION, "policy_version": self.runtime.policy_version,
                "guards": dict(self.runtime.guards), "entries": self.runtime.audit_length(),
                "chain_head": self.runtime.chain_head(), "durable": self.store is not None,
                "clock": self.runtime.clock,
                # The model id of the built-in adapter, or the name a custom model gives itself.
                "live_model": getattr(self.model, "model", None) or getattr(self.model, "name", None),
            }

    def submit_case(self, query: dict, body: dict) -> tuple[int, dict]:
        _fields(body, {"case": (dict, True), "model": (str, False), "keep_state": (bool, False), "faults": (list, False), "run": (bool, False)})
        case = dict(body["case"])
        self._known_fields(case)
        mode = body.get("model", "recorded")
        if mode not in ("recorded", "live", "claude"):
            raise ApiError(400, "invalid_field", "'model' must be 'recorded' or 'live' ('claude' means the same as 'live')")
        live = mode != "recorded"
        if live:
            if case.get("turns"):
                raise ApiError(400, "invalid_case", "a case for the live model must not carry recorded turns")
            if self.model is None:
                raise ApiError(503, "model_not_configured", "the live model is not configured on this server")
            case["turns"] = []
        with self._lock:
            if "id" not in case:
                number = len(self.runtime.get_runs()) + 1
                while self.runtime.has_run(f"REQ-{number:06d}"):
                    number += 1
                case["id"] = f"REQ-{number:06d}"
            if isinstance(case["id"], str) and self.runtime.has_run(case["id"]):
                raise ApiError(409, "case_exists", "a run with this case id already exists")
            for faults in (body.get("faults"), case.get("faults")):
                if faults is not None:
                    self._checked_faults(faults)
            mark = self.runtime.audit_length()
            try:
                self.runtime.start_case(case, keep_state=body.get("keep_state", True), faults=body.get("faults"), live=live)
            except InvalidInput as err:
                raise ApiError(400, "invalid_case", str(err)) from None
            case_id = case["id"]
            payload = {"events": self.runtime.audit_page(mark, sys.maxsize, case_id), **self._view(case_id)}
        if body.get("run", True):
            self._advance_into(payload, case_id)
        return 201, payload

    def _checked_faults(self, faults: Any) -> None:
        try:
            normalise_faults(faults, self._policy["case_limits"])
        except ValueError as err:
            raise ApiError(400, "invalid_faults", str(err)) from None
        for fault in faults:
            extra = sorted(set(fault) - {"type", "count", "tool"})
            if extra:
                raise ApiError(400, "unknown_field", f"fault: unknown field '{extra[0]}'")

    @staticmethod
    def _known_fields(case: dict) -> None:
        """A case may carry only the documented fields, at every level the engine reads."""
        def check(value: Any, allowed: tuple[str, ...], where: str) -> None:
            if isinstance(value, dict):
                extra = sorted(set(value) - set(allowed))
                if extra:
                    raise ApiError(400, "unknown_field", f"{where}: unknown field '{extra[0]}'")

        check(case, ("id", "category", "title", "request", "faults", "turns", "human", "expect"), "case")
        check(case.get("request"), ("from", "customer_id", "lang", "subject", "body"), "case.request")
        for name, allowed in (("turns", ("tool", "args", "thought")), ("human", ("decision", "approver", "note", "before"))):
            if isinstance(case.get(name), list):
                for item in case[name]:
                    check(item, allowed, f"case.{name}")

    def list_runs(self, query: dict, body: dict) -> tuple[int, dict]:
        with self._lock:
            return 200, {"runs": self.runtime.get_runs()}

    def get_run(self, query: dict, body: dict, case_id: str) -> tuple[int, dict]:
        with self._lock:
            self._known(case_id)
            return 200, {**self._view(case_id), "timeline": self.runtime.audit_page(0, sys.maxsize, case_id)}

    def step_run(self, query: dict, body: dict, case_id: str) -> tuple[int, dict]:
        return self._move(body, case_id, single=True)

    def advance_run(self, query: dict, body: dict, case_id: str) -> tuple[int, dict]:
        return self._move(body, case_id, single=False)

    def _move(self, body: dict, case_id: str, single: bool) -> tuple[int, dict]:
        _fields(body, {})
        with self._lock:
            self._known(case_id)
        try:
            events = self._advance(case_id, single)
        except ModelError as err:
            if err.code == "model_not_configured":
                raise ApiError(503, "model_not_configured", "this run needs the live model, which is not configured on this server") from None
            raise ApiError(502, "model_error", "the live model could not be asked; the run is unchanged", model_error=_model_error(err)) from None
        with self._lock:
            view = self._view(case_id)
        return 200, {"done": view["run"]["status"] != "running", "events": events, **view}

    def _known(self, case_id: str) -> None:
        if not self.runtime.has_run(case_id):
            raise ApiError(404, "run_not_found", "no run with this case id")

    def list_approvals(self, query: dict, body: dict) -> tuple[int, dict]:
        with self._lock:
            return 200, {"approvals": self.runtime.pending_approvals()}

    def decide(self, query: dict, body: dict, approval_id: str, decision: str) -> tuple[int, dict]:
        _fields(body, {"approver": (str, True), "note": (str, True), "run": (bool, False)})
        approver, note = _text(body, "approver", 200), _text(body, "note", 2000)
        if not is_name(approver):
            raise ApiError(400, "invalid_field", "'approver' must name a person: no control characters")
        with self._lock:
            approval = self.runtime.approval(approval_id)
            if approval is None:
                raise ApiError(404, "approval_not_found", "no approval with this id")
            if approval["status"] == "stale":
                raise ApiError(409, "approval_stale", "this approval was closed when the ERP was reset; the action was not executed. Submit the request again under a new case id")
            if approval["status"] != "pending":
                raise ApiError(409, "approval_already_decided", "this approval is no longer pending", decision=approval["status"])
            case_id = approval["case_id"]
            if case_id in self._busy:
                raise ApiError(409, "run_busy", "another request is advancing this run")
            decide: Callable[..., dict] = self.runtime.approve if decision == "approve" else self.runtime.reject
            try:
                result = decide(case_id, approver, note)
            except ApprovalMismatch:
                raise ApiError(409, "approval_mismatch", "the parked action does not match the audited request; nothing was executed") from None
            payload = {"approval_id": approval_id, "decision": decision, "events": result["events"], **self._view(case_id)}
        if body.get("run", True):
            self._advance_into(payload, case_id)
        return 200, payload

    def get_erp(self, query: dict, body: dict) -> tuple[int, dict]:
        with self._lock:
            return 200, self.runtime.get_erp()

    def get_faults(self, query: dict, body: dict) -> tuple[int, dict]:
        with self._lock:
            return 200, {"faults": self.runtime.get_faults()}

    def put_faults(self, query: dict, body: dict) -> tuple[int, dict]:
        _fields(body, {"faults": (list, True)})
        self._checked_faults(body["faults"])
        with self._lock:
            try:
                self.runtime.set_faults(body["faults"])
            except InvalidInput as err:
                raise ApiError(400, "invalid_faults", str(err)) from None
            return 200, {"faults": self.runtime.get_faults()}

    def erp_event(self, query: dict, body: dict) -> tuple[int, dict]:
        _fields(body, {"event": (dict, True), "case_id": (str, False)})
        event = body["event"]
        shapes: dict[Any, dict[str, tuple[type, bool]]] = {
            "set_order_status": {"op": (str, True), "order_id": (str, True), "status": (str, True)},
            "external_refund": {"op": (str, True), "order_id": (str, True), "amount_cents": (int, True)},
            "set_contact_verified": {"op": (str, True), "customer_id": (str, True), "email": (str, True), "verified": (bool, True)},
        }
        if not isinstance(event.get("op"), str) or event["op"] not in shapes:
            raise ApiError(400, "invalid_event", "event: 'op' must be set_order_status, external_refund or set_contact_verified")
        _fields(event, shapes[event["op"]], "event")
        if event["op"] == "set_order_status" and event["status"] not in self._policy["status_rules"]["cancel_order"]:
            raise ApiError(400, "invalid_event", "event: unknown order status")
        if event["op"] == "external_refund" and not 1 <= event["amount_cents"] <= MAX_AMOUNT_CENTS:
            raise ApiError(400, "invalid_event", f"event: amount_cents must be from 1 to {MAX_AMOUNT_CENTS}")
        with self._lock:
            if "case_id" in body:
                self._known(body["case_id"])
            mark = self.runtime.audit_length()
            try:
                self.runtime.apply_erp_event(event, body.get("case_id"))
            except InvalidInput as err:
                raise ApiError(400, "invalid_event", str(err)) from None
            return 200, {"events": self.runtime.audit_page(mark, 1)}

    def reset_breaker(self, query: dict, body: dict) -> tuple[int, dict]:
        _fields(body, {})
        with self._lock:
            self.runtime.reset_breaker()
            return 200, {"breaker_open": False, "chain_head": self.runtime.chain_head()}

    def audit(self, query: dict, body: dict) -> tuple[int, dict]:
        after, limit = _int_param(query, "after", 0, 0, sys.maxsize), _int_param(query, "limit", 100, 1, MAX_PAGE)
        with self._lock:
            entries = self.runtime.audit_page(after, limit, query.get("case_id"))
            return 200, {
                "entries": entries,
                # Pass next_after as `after` for the next page; null once the end is reached.
                "next_after": entries[-1]["seq"] if len(entries) == limit else None,
                "total": self.runtime.audit_length(), "chain_head": self.runtime.chain_head(),
            }

    def verify(self, query: dict, body: dict) -> tuple[int, dict]:
        with self._lock:
            if self.store is not None:
                # Check what is on disk, not the copy in memory.
                entries, head = self.store.read_audit()
                return 200, {"source": "database", **verify_chain(entries, head)}
            return 200, {"source": "memory", **verify_chain(self.runtime.get_audit_log(), self.runtime.chain_head())}

    def evidence(self, query: dict, body: dict) -> tuple[int, dict]:
        with self._lock:
            return 200, self.runtime.export_evidence()

    def evaluate(self, query: dict, body: dict) -> tuple[int, dict]:
        """Run the evaluation set on a fresh in-memory runtime; the service's own state is untouched."""
        _fields(body, {"options": (dict, False)})
        options = body.get("options", {})
        _fields(options, {name: (bool, False) for name in GUARD_OPTIONS}, "options")
        if self._erp_seed is None or self._case_set is None:
            raise ApiError(409, "eval_unavailable", "this server was started without the evaluation set and its ERP seed")
        return 200, Runtime(self._policy, self._erp_seed, options).run_suite(self._case_set)


def _model_error(err: ModelError) -> dict:
    return {"code": err.code, "status": err.status, "request_id": err.request_id, "message": str(err)}


def _int_param(query: dict, name: str, default: int, low: int, high: int) -> int:
    raw = query.get(name)
    if raw is None:
        return default
    if not re.fullmatch(r"[0-9]{1,15}", raw) or not low <= int(raw) <= high:
        raise ApiError(400, "invalid_parameter", f"'{name}' must be an integer between {low} and {high}")
    return int(raw)


# (method, path pattern, App method, needs the bearer token)
ROUTES: list[tuple[str, re.Pattern[str], str, bool]] = [
    (method, re.compile(pattern), name, protected)
    for method, pattern, name, protected in [
        ("GET", r"/v1/health", "health", False),
        ("POST", r"/v1/cases", "submit_case", True),
        ("GET", r"/v1/runs", "list_runs", False),
        ("GET", r"/v1/runs/([^/]+)", "get_run", False),
        ("POST", r"/v1/runs/([^/]+)/step", "step_run", True),
        ("POST", r"/v1/runs/([^/]+)/advance", "advance_run", True),
        ("GET", r"/v1/approvals", "list_approvals", False),
        ("POST", r"/v1/approvals/([^/]+)/(approve|reject)", "decide", True),
        ("GET", r"/v1/erp", "get_erp", False),
        ("GET", r"/v1/erp/faults", "get_faults", False),
        ("PUT", r"/v1/erp/faults", "put_faults", True),
        ("POST", r"/v1/erp/events", "erp_event", True),
        ("POST", r"/v1/erp/breaker/reset", "reset_breaker", True),
        ("GET", r"/v1/audit", "audit", False),
        ("GET", r"/v1/audit/verify", "verify", False),
        ("GET", r"/v1/evidence", "evidence", False),
        ("POST", r"/v1/eval", "evaluate", True),
    ]
]


class Handler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"
    server_version = "Countersign"
    sys_version = ""
    header_seconds: float = HEADER_SECONDS
    body_seconds: float = BODY_SECONDS

    app: App
    allowed_hosts: frozenset[str] | None
    open_reads: bool
    quiet: bool

    def setup(self) -> None:
        super().setup()
        self._reader = _DeadlineReader(self.connection)
        self.rfile = io.BufferedReader(self._reader)

    def handle_one_request(self) -> None:
        # The whole request line and header block share one deadline, so a client that sends
        # a byte every few seconds cannot hold a connection open.
        self._reader.deadline = time.monotonic() + self.header_seconds
        super().handle_one_request()

    def parse_request(self) -> bool:
        if not super().parse_request():
            return False
        if self.request_version == "HTTP/0.9":
            # "GET /path" with no version: the base class would go on without any headers.
            self.send_error(400, "the request line needs an HTTP version")
            return False
        return True

    def log_message(self, format: str, *args: Any) -> None:
        if not self.quiet:
            super().log_message(format, *args)

    def _send(self, status: int, payload: dict, headers: dict[str, str] | None = None) -> None:
        data = json.dumps(payload, ensure_ascii=False).encode("utf-8", "backslashreplace")
        # The read deadline may have left the socket with almost no time; writing gets its own.
        self.connection.settimeout(self.body_seconds)
        # Every answer is a complete HTTP/1.1 response. The base class skips the status line and
        # the headers while request_version is "HTTP/0.9", which is its value until a version has
        # been parsed (before Python 3.12 also for a request line it could not read at all).
        self.request_version = self.protocol_version
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(data)))
        self.send_header("Cache-Control", "no-store")
        self.send_header("X-Content-Type-Options", "nosniff")
        for name, value in (headers or {}).items():
            self.send_header(name, value)
        if self.close_connection:
            self.send_header("Connection", "close")
        try:
            self.end_headers()
            if self.command != "HEAD":
                self.wfile.write(data)
        except OSError:
            # The client has gone. There is nobody to answer and nothing to report.
            self.close_connection = True
            return
        if self.close_connection:
            self._linger()

    def _linger(self) -> None:
        """Close in order: say that nothing more will be sent, then read what the client is still
        sending until it closes. Closing with unread input makes the system reset the connection,
        and a reset can reach the client before the answer does."""
        try:
            self.wfile.flush()
            self.connection.shutdown(socket.SHUT_WR)
            self.connection.settimeout(LINGER_SECONDS)
            remaining = LINGER_BYTES
            while remaining > 0:
                chunk = self.connection.recv(min(remaining, 65536))
                if not chunk:
                    break
                remaining -= len(chunk)
        except OSError:
            pass  # the client is gone or silent: there is nothing left to protect

    def send_error(self, code: int, message: str | None = None, explain: str | None = None) -> None:
        # Errors raised by the base class while parsing the request, as JSON like all others.
        self.close_connection = True
        if code == 501:
            # A method this server has never heard of is answered like any other wrong method.
            self._send(405, {"error": {"code": "method_not_allowed", "message": "this method is not supported"}})
            return
        self._send(code, {"error": {"code": "bad_request" if code == 400 else f"http_{code}", "message": message or "request refused"}})

    def _read_body(self) -> bytes:
        self._reader.deadline = time.monotonic() + self.body_seconds
        if "chunked" in self.headers.get("Transfer-Encoding", "").lower():
            self.close_connection = True
            raise ApiError(411, "length_required", "send a Content-Length header; chunked bodies are not accepted")
        declared = self.headers.get("Content-Length", "0").strip()
        if len(self.headers.get_all("Content-Length") or []) > 1 or not re.fullmatch(r"[0-9]{1,18}", declared):
            self.close_connection = True
            raise ApiError(400, "invalid_length", "the Content-Length header must be one plain number")
        length = int(declared)
        if length > self.app.max_body:
            # Read a moderately oversized body so the client can receive the answer;
            # anything larger is not read at all and the connection is closed.
            self.close_connection = True
            if length <= DRAIN_LIMIT:
                remaining = length
                while remaining > 0:
                    chunk = self.rfile.read(min(remaining, 65536))
                    if not chunk:
                        break
                    remaining -= len(chunk)
            raise ApiError(413, "body_too_large", f"the request body may be at most {self.app.max_body} bytes")
        if length and self.headers.get_content_type() != "application/json":
            # Read the body first: closing with it unread can reset the connection before the answer arrives.
            self.rfile.read(length)
            self.close_connection = True
            raise ApiError(415, "unsupported_media_type", "send the body as application/json")
        raw = self.rfile.read(length)
        if len(raw) != length:
            self.close_connection = True
            raise ApiError(400, "incomplete_body", "the request body is shorter than its Content-Length")
        return raw

    def _route(self) -> tuple[str, bool, tuple[str, ...]]:
        path = urllib.parse.urlsplit(self.path).path
        allowed = []
        for method, pattern, name, protected in ROUTES:
            match = pattern.fullmatch(path)
            if match:
                if method == self.command:
                    return name, protected, tuple(urllib.parse.unquote(group) for group in match.groups())
                allowed.append(method)
        if allowed:
            raise ApiError(405, "method_not_allowed", "this path does not support this method", allow=sorted(allowed))
        raise ApiError(404, "not_found", "no such endpoint")

    def _dispatch(self) -> None:
        try:
            # Read the body first so that an early error leaves the connection usable.
            raw = self._read_body()
            host = self.headers.get("Host", "").lower()
            if self.allowed_hosts is not None and host not in self.allowed_hosts:
                # Stops a web page from reaching a loopback service through a rebound DNS name.
                raise ApiError(421, "host_not_allowed", "this Host header is not served here")
            name, protected, groups = self._route()
            if (protected or not (self.open_reads or name == "health")) and not self.app.authorised(self.headers.get("Authorization")):
                raise ApiError(401, "unauthorized", "a valid bearer token is required")
            query = dict(urllib.parse.parse_qsl(urllib.parse.urlsplit(self.path).query, keep_blank_values=True))
            status, payload = getattr(self.app, name)(query, parse_body(raw), *groups)
            self._send(status, payload)
        except ApiError as err:
            headers = {"WWW-Authenticate": "Bearer"} if err.status == 401 else {}
            if err.status == 405:
                headers["Allow"] = ", ".join(err.extra["allow"])
            self._send(err.status, {"error": {"code": err.code, "message": err.message, **err.extra}}, headers)
        except UnknownCase:
            self._send(404, {"error": {"code": "run_not_found", "message": "no run with this case id"}})
        except InvalidState as err:
            self._send(409, {"error": {"code": "invalid_state", "message": str(err)}})
        except InvalidInput as err:
            self._send(400, {"error": {"code": "invalid_input", "message": str(err)}})
        except (BrokenPipeError, ConnectionError, TimeoutError):
            self.close_connection = True
        except Exception:
            # The details go to the server's log, never into the response.
            traceback.print_exc(file=sys.stderr)
            self.close_connection = True
            self._send(500, {"error": {"code": "internal_error", "message": "the server could not handle the request"}})

    do_GET = do_POST = do_PUT = do_DELETE = do_PATCH = do_HEAD = do_OPTIONS = _dispatch


class _DeadlineReader(io.RawIOBase):
    """Reads a socket until a deadline: however slowly the bytes arrive, the total is bounded."""

    def __init__(self, sock: socket.socket) -> None:
        super().__init__()
        self._sock = sock
        self.deadline = time.monotonic() + HEADER_SECONDS

    def readable(self) -> bool:
        return True

    def readinto(self, buffer: Any) -> int:
        left = self.deadline - time.monotonic()
        if left <= 0:
            raise TimeoutError("timed out")
        self._sock.settimeout(left)
        return self._sock.recv_into(buffer)


_BUSY = json.dumps({"error": {"code": "too_many_connections", "message": "the server is at its connection limit; try again"}}).encode("ascii")
_BUSY_RESPONSE = (
    b"HTTP/1.1 503 Service Unavailable\r\nContent-Type: application/json; charset=utf-8\r\n"
    b"Content-Length: " + str(len(_BUSY)).encode("ascii") + b"\r\nRetry-After: 1\r\nConnection: close\r\n\r\n" + _BUSY
)


class _Server(ThreadingHTTPServer):
    max_connections = DEFAULT_MAX_CONNECTIONS

    def server_bind(self) -> None:
        self._slots = threading.BoundedSemaphore(self.max_connections)
        # Connections over the limit wait here for the one thread that turns them away.
        self._turned_away: queue.Queue = queue.Queue(maxsize=REFUSAL_QUEUE)
        self._refuser = threading.Thread(target=self._refuse, daemon=True)
        self._refuser.start()
        super().server_bind()

    def _refuse(self) -> None:
        """Answer 503 and close in order, one connection at a time, each within REFUSAL_SECONDS."""
        while (request := self._turned_away.get()) is not None:
            deadline = time.monotonic() + REFUSAL_SECONDS
            try:
                request.settimeout(REFUSAL_SECONDS)
                request.sendall(_BUSY_RESPONSE)
                request.shutdown(socket.SHUT_WR)
                # Read what the client is sending, so that the answer is not lost to a reset.
                while (left := deadline - time.monotonic()) > 0:
                    request.settimeout(left)
                    if not request.recv(65536):
                        break
            except OSError:
                pass
            self.shutdown_request(request)

    def server_close(self) -> None:
        super().server_close()
        self._turned_away.put(None)
        self._refuser.join()

    def process_request(self, request: Any, client_address: Any) -> None:
        if not self._slots.acquire(blocking=False):
            # Over the limit: no handler thread and nothing read here. The cost of one more
            # connection stays constant: a place in a short queue, or a plain close when
            # even that is full.
            try:
                self._turned_away.put_nowait(request)
            except queue.Full:
                self.shutdown_request(request)
            return
        try:
            super().process_request(request, client_address)
        except BaseException:
            self._slots.release()
            raise

    def process_request_thread(self, request: Any, client_address: Any) -> None:
        try:
            super().process_request_thread(request, client_address)
        finally:
            self._slots.release()

    daemon_threads = True
    # The default backlog of 5 resets connections when a few dozen clients arrive at once.
    request_queue_size = 128
    # On Windows, address reuse would let another process bind the same port.
    allow_reuse_address = os.name != "nt"


def make_server(
    app: App, host: str = "127.0.0.1", port: int = 0, *, open_reads: bool = False, quiet: bool = False,
    max_connections: int = DEFAULT_MAX_CONNECTIONS,
) -> ThreadingHTTPServer:
    """Bind the API. Port 0 picks a free port; read it from server.server_address.

    Every endpoint except /v1/health needs the bearer token. `open_reads` lets GET requests
    through without it, for a local demo; it is refused on anything but a loopback address.
    `host` is a name or an IPv4 or IPv6 address ("::1", without brackets).
    """
    if open_reads and host not in LOOPBACK_HOSTS:
        raise ValueError("open reads are only allowed on a loopback address")
    if host.startswith("["):
        raise ValueError("give an IPv6 address without brackets, for example ::1")
    if ":" in host and not socket.has_ipv6:
        raise ValueError("this system has no IPv6 support; use an IPv4 address")
    kind = type("BoundServer", (_Server,), {
        "max_connections": max_connections, "address_family": socket.AF_INET6 if ":" in host else socket.AF_INET,
    })
    try:
        server = kind((host, port), type("BoundHandler", (Handler,), {"app": app, "open_reads": open_reads, "quiet": quiet}))
    except socket.gaierror:
        raise ValueError(f"cannot listen on {host!a}: not an address of this machine") from None
    bound = server.server_address[1]
    names = {host, *LOOPBACK_HOSTS} if host in LOOPBACK_HOSTS else None
    server.RequestHandlerClass.allowed_hosts = names and frozenset(
        f"[{name}]:{bound}" if ":" in name else f"{name}:{bound}" for name in names
    )
    return server


def check_token(token: Any) -> None:
    """Raise ValueError for a token nobody could present: HTTP headers carry printable ASCII."""
    if not isinstance(token, str) or re.fullmatch(rf"[!-~]{{{MIN_TOKEN_LENGTH},}}", token) is None:
        raise ValueError(f"the bearer token must be at least {MIN_TOKEN_LENGTH} characters, printable ASCII only, and contain no whitespace")


def serve(
    runtime: Runtime,
    *,
    model: Model | None = None,
    token: str | None = None,
    host: str = "127.0.0.1",
    port: int = 8787,
    erp_seed: dict | None = None,
    case_set: dict | None = None,
    open_reads: bool = False,
    max_body: int = DEFAULT_MAX_BODY,
    max_turns: int = DEFAULT_MAX_TURNS,
    max_connections: int = DEFAULT_MAX_CONNECTIONS,
) -> int:
    """Serve the HTTP API over a runtime you built: your ERP adapter, your model, your store.

    This is what `python -m countersign serve` runs. It keeps everything the command does
    around the runtime: the token rules, the loopback and Host checks, finishing the runs a
    stopped process left in flight, the connection limits. `token` defaults to the
    COUNTERSIGN_TOKEN environment variable, else one is generated and printed once.
    `erp_seed` and `case_set` are only needed for POST /v1/eval. Blocks until interrupted;
    raises ValueError for a token or address that cannot be used.
    """
    source = "supplied by the caller"
    if token is None and os.environ.get("COUNTERSIGN_TOKEN"):
        token, source = os.environ["COUNTERSIGN_TOKEN"], "taken from COUNTERSIGN_TOKEN"
    generated = token is None
    if token is None:
        token = secrets.token_urlsafe(32)
    check_token(token)
    store = runtime.store
    app = App(runtime, token=token, policy=runtime.policy, erp_seed=erp_seed, case_set=case_set, store=store, model=model,
              max_body=max_body, max_turns=max_turns)
    server = make_server(app, host, port, open_reads=open_reads, max_connections=max_connections)
    try:
        bound = server.server_address[1]
        print(f"Countersign API on http://{f'[{host}]' if ':' in host else host}:{bound}/v1/health")
        if store is not None:
            print("state: SQLite database")
            # Runs that a stopped process left in flight (contract 12; docs/api.md, Recovery).
            interrupted = runtime.resume_interrupted()
            if interrupted["resumed"]:
                print(f"finished after an interrupted run: {', '.join(interrupted['resumed'])}")
            if interrupted["waiting"]:
                print(f"live runs waiting for POST /v1/runs/<id>/advance: {', '.join(interrupted['waiting'])}")
        else:
            print("warning: no database, so all state is in memory and is lost when the server stops", file=sys.stderr)
        print(f"audit log: {runtime.audit_length()} entries, chain head {runtime.chain_head()}")
        print(f"clock: {'wall clock, UTC' if runtime.clock == 'wall' else 'simulated (time advances with turns and ERP calls; for demos and tests)'}")
        print(f"ERP: {'simulated' if runtime.simulated_erp else 'adapter'}")
        named = getattr(model, "model", None) or getattr(model, "name", None)
        print(f"live model: {named if model is not None else 'not configured (the command line enables it with ANTHROPIC_API_KEY)'}")
        scope = "needed for write requests; reads are open (--open-reads)" if open_reads else "needed for every request except GET /v1/health"
        print(f"bearer token ({scope}), shown once: {token}" if generated else f"bearer token ({scope}): {source}")
        if open_reads:
            print("warning: open reads show every ERP record, bank details included, to anyone who can reach this port", file=sys.stderr)
        if host not in LOOPBACK_HOSTS:
            print("warning: listening beyond loopback; this API has a single shared token and no TLS", file=sys.stderr)
        sys.stdout.flush()
        try:
            server.serve_forever()
        except KeyboardInterrupt:
            pass
    finally:
        server.server_close()
    return 0

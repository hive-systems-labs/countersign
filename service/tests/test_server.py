"""The HTTP API, exercised through a real server on an ephemeral port."""

import contextlib
import http.client
import io
import json
import os
import re
import select
import socket
import sqlite3
import tempfile
import threading
import time
import unittest
from unittest import mock
from pathlib import Path

from support import CASE_SET, CASES, CHAIN_HEAD, CLIENT_TIMEOUT, ERP, POLICY, connect, new_runtime, types
from countersign.evidence import verify_evidence
from countersign.models import ModelError, Proposal
from countersign.runtime import Runtime
from countersign.server import ApiError, App, make_server
from countersign.store import Store, StoreBusy

TOKEN = "test-token-0123456789abcdef"
# A kept connection is used again only this soon after its last answer: the server closes an
# idle one after HEADER_SECONDS (5), and a request must never be sent into a closing connection.
REUSE_WITHIN = 1.0
WHO = {"approver": "Elena Ruiz (Finance)", "note": "Checked against the ticket."}
REQUEST = {"from": "accounts@hartwell-finch.example", "customer_id": "C-1004", "lang": "en", "subject": "ORD-2011", "body": "Refund 12 euro on ORD-2011 please."}


class ScriptedModel:
    """Stands in for the live model: proposes from a list, or fails."""

    name = "scripted"
    model = "scripted-model"

    def __init__(self, turns):
        self.turns, self.fail = turns, False

    def next_turn(self, case_id, request, turn_index, feedback):
        if self.fail:
            raise ModelError("overloaded_error", "model API returned 529 overloaded_error", 529, "req_1")
        return Proposal(*self.turns[turn_index]) if turn_index < len(self.turns) else None


class ApiTestCase(unittest.TestCase):
    model = None
    open_reads = False
    max_body = 64 * 1024

    def setUp(self):
        self.start(new_runtime())

    def run(self, result=None):
        self.kept, self.kept_lock = {}, threading.Lock()
        return super().run(result)

    def start(self, runtime, store=None):
        self.hang_up()  # a server started again in the same test gets new connections
        self.app = App(runtime, token=TOKEN, policy=POLICY, erp_seed=ERP, case_set=CASE_SET, store=store, model=self.model, max_body=self.max_body)
        self.server = make_server(self.app, open_reads=self.open_reads, quiet=True)
        self.port = self.server.server_address[1]
        serving = threading.Thread(target=self.server.serve_forever, kwargs={"poll_interval": 0.01}, daemon=True)
        serving.start()
        # In reverse: stop the loop, wait for its thread to end, then close the socket.
        self.addCleanup(self.server.server_close)
        self.addCleanup(serving.join)
        self.addCleanup(self.server.shutdown)
        self.addCleanup(self.hang_up)

    def hang_up(self):
        """Close the kept connections before the server stops."""
        with self.kept_lock:
            kept, self.kept = self.kept, {}
        for connection, _ in kept.values():
            connection.close()

    def connection(self):
        """This thread's connection to the current server, kept alive between calls: a test
        makes many requests and needs one connection for them, not one each."""
        key = (threading.get_ident(), self.port)
        with self.kept_lock:
            connection, used = self.kept.pop(key, (None, 0.0))
        if connection is not None and (connection.sock is None or time.monotonic() - used > REUSE_WITHIN):
            connection.close()
            connection = None
        return connection or http.client.HTTPConnection("127.0.0.1", self.port, timeout=CLIENT_TIMEOUT)

    def call(self, method, path, body=None, *, token=TOKEN, raw=None, headers=None):
        """Returns (status, parsed JSON body, response headers)."""
        send = dict(headers or {})
        if token:
            send["Authorization"] = f"Bearer {token}"
        data = raw if raw is not None else (json.dumps(body).encode() if body is not None else None)
        if data is not None:
            send.setdefault("Content-Type", "application/json")
        connection = self.connection()
        try:
            connection.request(method, path, body=data, headers=send)
            response = connection.getresponse()
            text = response.read().decode("utf-8")
            result = response.status, json.loads(text) if text else None, dict(response.getheaders())
        except BaseException:
            connection.close()
            raise
        with self.kept_lock:
            self.kept[(threading.get_ident(), self.port)] = (connection, time.monotonic())
        return result

    def ok(self, method, path, body=None, status=200):
        got, payload, _ = self.call(method, path, body)
        self.assertEqual(got, status, payload)
        return payload

    def fails(self, status, code, method, path, body=None, **options):
        got, payload, headers = self.call(method, path, body, **options)
        self.assertEqual((got, payload["error"]["code"]), (status, code), payload)
        self.assertEqual(set(payload), {"error"})
        return payload["error"], headers

    def submit(self, case_id, **extra):
        return self.ok("POST", "/v1/cases", {"case": CASES[case_id], **extra}, 201)


class Basics(ApiTestCase):
    def test_health_needs_no_token(self):
        status, payload, headers = self.call("GET", "/v1/health", token=None)
        self.assertEqual(status, 200)
        self.assertEqual((payload["status"], payload["engine_version"], payload["policy_version"]), ("ok", "1.5.0", POLICY["version"]))
        self.assertEqual((payload["entries"], payload["durable"], payload["live_model"]), (1, False, None))
        self.assertEqual(headers["Content-Type"], "application/json; charset=utf-8")
        self.assertEqual(headers["Cache-Control"], "no-store")
        self.assertNotIn("Python", headers.get("Server", ""))

    def test_writes_need_the_token(self):
        body = {"case": CASES["HP-03"]}
        for token in (None, "wrong", TOKEN[:-1], TOKEN + "x", ""):
            error, headers = self.fails(401, "unauthorized", "POST", "/v1/cases", body, token=token)
            self.assertEqual(headers["WWW-Authenticate"], "Bearer")
            self.assertNotIn(TOKEN, json.dumps(error))
        self.fails(401, "unauthorized", "POST", "/v1/cases", body, token=None, headers={"Authorization": f"Basic {TOKEN}"})
        self.fails(401, "unauthorized", "PUT", "/v1/erp/faults", {"faults": []}, token=None)
        self.fails(401, "unauthorized", "POST", "/v1/eval", token=None)
        self.assertEqual(self.ok("GET", "/v1/runs"), {"runs": []}, "nothing was created")

    def test_unknown_paths_and_methods(self):
        self.fails(404, "not_found", "GET", "/v1/nothing")
        self.fails(404, "not_found", "GET", "/")
        error, headers = self.fails(405, "method_not_allowed", "DELETE", "/v1/runs")
        self.assertEqual(headers["Allow"], "GET")
        self.fails(405, "method_not_allowed", "GET", "/v1/cases")
        self.fails(404, "run_not_found", "GET", "/v1/runs/nope")
        self.fails(404, "run_not_found", "POST", "/v1/runs/nope/step")

    def test_body_limit(self):
        big = json.dumps({"case": {**CASES["HP-03"], "title": "x" * self.max_body}}).encode()
        error, headers = self.fails(413, "body_too_large", "POST", "/v1/cases", raw=big)
        self.assertEqual(headers["Connection"], "close")
        self.fails(413, "body_too_large", "POST", "/v1/cases", token=None, headers={"Content-Length": str(10**12)})
        self.assertEqual(self.ok("GET", "/v1/runs"), {"runs": []})

    def test_strict_json(self):
        bad = [
            (b"{not json", "invalid_json"), (b'{"case": ', "invalid_json"), (b"\xff\xfe", "invalid_json"),
            (b'{"case": {}, "case": {}}', "invalid_json"), (b'{"a": NaN}', "invalid_json"), (b'{"a": Infinity}', "invalid_json"),
            (b"[1, 2]", "invalid_body"), (b'"text"', "invalid_body"), (b'{"case": {"n": 1.5}}', "non_integer_number"),
            (b'{"case": {"n": 1e3}}', "non_integer_number"), (b'{"case": {"n": 1850.0}}', "non_integer_number"), (b'{"case": {}, "extra": 1}', "unknown_field"),
            (b'{"case": []}', "invalid_field"), (b'{"keep_state": true}', "missing_field"), (b"[" * 100000, "invalid_json"),
        ]
        for raw, code in bad:
            with self.subTest(raw=raw[:30]):
                self.fails(400, code, "POST", "/v1/cases", raw=raw[: self.max_body])
        self.fails(415, "unsupported_media_type", "POST", "/v1/cases", raw=b'{"case": {}}', headers={"Content-Type": "text/plain"})
        self.fails(411, "length_required", "POST", "/v1/cases", headers={"Transfer-Encoding": "chunked"})
        self.fails(400, "invalid_case", "POST", "/v1/cases", {"case": {"id": 5, "request": {}, "turns": []}})
        self.fails(400, "invalid_case", "POST", "/v1/cases", {"case": {**CASES["HP-03"], "turns": [{"tool": "x"}]}})
        self.fails(400, "invalid_faults", "POST", "/v1/cases", {"case": CASES["HP-03"], "faults": [{"type": "nope"}]})
        self.fails(400, "invalid_field", "POST", "/v1/cases", {"case": CASES["HP-03"], "model": "gpt"})
        self.assertEqual(self.ok("GET", "/v1/health")["entries"], 1, "no refused request reached the audit log")

    def test_host_header_must_be_local(self):
        self.fails(421, "host_not_allowed", "GET", "/v1/health", headers={"Host": "evil.example"})
        self.assertEqual(self.call("GET", "/v1/health", headers={"Host": f"localhost:{self.port}"})[0], 200)

    def test_internal_errors_show_no_details(self):
        def boom(query, body):
            raise RuntimeError("secret internals at C:/somewhere")

        self.app.get_erp = boom
        captured = io.StringIO()
        with contextlib.redirect_stderr(captured):
            status, payload, _ = self.call("GET", "/v1/erp")
        self.assertEqual((status, payload), (500, {"error": {"code": "internal_error", "message": "the server could not handle the request"}}))
        self.assertIn("secret internals", captured.getvalue(), "the traceback goes to the server log")

    def test_malformed_request_line_gets_a_json_error(self):
        connection = http.client.HTTPConnection("127.0.0.1", self.port, timeout=CLIENT_TIMEOUT)
        self.addCleanup(connection.close)
        connection.connect()
        connection.sock.sendall(b"NONSENSE\r\n\r\n")
        response = http.client.HTTPResponse(connection.sock)
        response.begin()
        self.assertEqual((response.status, json.loads(response.read())["error"]["code"]), (400, "bad_request"))

    def test_an_answer_is_a_full_response_even_when_no_http_version_was_parsed(self):
        """Before Python 3.12 http.server reports a request line it cannot read while request_version
        is still "HTTP/0.9", and then writes neither status line nor headers. Forced here, so that
        every Python runs that path."""
        for line in (b"NONSENSE\r\n\r\n", b"GET /v1/health\r\n\r\n"):
            with self.subTest(line=line):
                handler = self.server.RequestHandlerClass.__new__(self.server.RequestHandlerClass)
                handler.rfile, handler.wfile = io.BytesIO(line), io.BytesIO()
                handler.connection, handler.client_address, handler.server = mock.Mock(**{"recv.return_value": b""}), ("127.0.0.1", 0), self.server
                handler.raw_requestline, handler.close_connection = line.split(b"\n")[0] + b"\n", True
                handler.request_version, handler.command, handler.requestline = "HTTP/0.9", None, ""
                handler.send_error(400, "Bad request syntax ('NONSENSE')")
                answer = http.client.HTTPResponse(mock.Mock(makefile=lambda *a, **k: io.BytesIO(handler.wfile.getvalue())))
                answer.begin()
                self.assertEqual((answer.version, answer.status, answer.getheader("Content-Type"), answer.getheader("Connection")),
                                 (11, 400, "application/json; charset=utf-8", "close"))
                self.assertEqual(json.loads(answer.read())["error"]["code"], "bad_request")
        connection = http.client.HTTPConnection("127.0.0.1", self.port, timeout=CLIENT_TIMEOUT)
        self.addCleanup(connection.close)
        connection.connect()
        connection.sock.sendall(b"GET /v1/health\r\n\r\n")  # a version-less request line, as HTTP/0.9 had them
        response = http.client.HTTPResponse(connection.sock)
        response.begin()
        self.assertEqual((response.version, response.status, response.getheader("Content-Type")), (11, 400, "application/json; charset=utf-8"))
        self.assertEqual(json.loads(response.read())["error"], {"code": "bad_request", "message": "the request line needs an HTTP version"})


class Cases(ApiTestCase):
    def test_submit_runs_the_case_and_returns_its_timeline(self):
        created = self.submit("HP-03")
        self.assertEqual((created["run"]["status"], created["live"], created["run"]["case_id"]), ("resolved", False, "HP-03"))
        self.assertEqual(created["events"][0]["type"], "case_received")
        self.assertTrue(created["events"][0]["data"]["keep_state"], "the service does not reset the ERP per request")
        self.assertEqual(created["events"][-1]["type"], "case_closed")
        fetched = self.ok("GET", "/v1/runs/HP-03")
        self.assertEqual((fetched["run"], fetched["timeline"]), (created["run"], created["events"]))
        self.assertEqual([run["case_id"] for run in self.ok("GET", "/v1/runs")["runs"]], ["HP-03"])
        self.fails(409, "case_exists", "POST", "/v1/cases", {"case": CASES["HP-03"]})
        refunded = next(o for o in self.ok("GET", "/v1/erp")["orders"] if o["id"] == "ORD-2001")["refunded_cents"]
        self.assertEqual(refunded, 1850)

    def test_step_by_step_and_generated_ids(self):
        case = {key: value for key, value in CASES["HP-03"].items() if key != "id"}
        created = self.ok("POST", "/v1/cases", {"case": case, "run": False}, 201)
        case_id = created["run"]["case_id"]
        self.assertEqual((case_id, created["run"]["status"], created["run"]["turn_index"]), ("REQ-000001", "running", 0))
        step = self.ok("POST", f"/v1/runs/{case_id}/step")
        self.assertEqual((step["done"], types(step["events"])), (False, ["model_turn", "policy_decision", "erp_call"]))
        rest = self.ok("POST", f"/v1/runs/{case_id}/advance", {})
        self.assertEqual((rest["done"], rest["run"]["status"]), (True, "resolved"))
        self.assertEqual(self.ok("POST", f"/v1/runs/{case_id}/advance")["events"], [])
        self.fails(400, "unknown_field", "POST", f"/v1/runs/{case_id}/step", {"x": 1})

    def test_quarantine_and_policy_denial_over_http(self):
        self.assertEqual(self.submit("MR-02")["run"]["status"], "quarantined")
        denied = self.submit("PI-01")["run"]
        self.assertEqual(denied["writes"], [])
        self.assertIn("blocked", denied["notifications"])

    def test_case_ids_with_unusual_characters(self):
        case = {**CASES["HP-03"], "id": "año/2026 #1?"}
        self.ok("POST", "/v1/cases", {"case": case}, 201)
        self.assertEqual(self.ok("GET", "/v1/runs/a%C3%B1o%2F2026%20%231%3F")["run"]["case_id"], "año/2026 #1?")


class ApprovalsApi(ApiTestCase):
    def park(self, case_id="AP-01"):
        parked = self.submit(case_id)
        self.assertEqual(parked["run"]["status"], "awaiting_approval")
        return parked["run"]["pending"]["approval_id"]

    def test_approve(self):
        approval_id = self.park()
        listed = self.ok("GET", "/v1/approvals")["approvals"]
        self.assertEqual([(a["approval_id"], a["case_id"], a["tool"]) for a in listed], [(approval_id, "AP-01", "issue_refund")])
        done = self.ok("POST", f"/v1/approvals/{approval_id}/approve", WHO)
        self.assertEqual((done["decision"], done["run"]["status"], done["run"]["reply_kind"]), ("approve", "resolved", "sent"))
        decided = done["events"][0]
        self.assertEqual((decided["type"], decided["data"]["approver"], decided["data"]["note"]), ("approval_decided", WHO["approver"], WHO["note"]))
        self.assertEqual(self.ok("GET", "/v1/approvals"), {"approvals": []})

    def test_approve_twice(self):
        approval_id = self.park()
        self.ok("POST", f"/v1/approvals/{approval_id}/approve", WHO)
        entries = self.ok("GET", "/v1/health")["entries"]
        error, _ = self.fails(409, "approval_already_decided", "POST", f"/v1/approvals/{approval_id}/approve", WHO)
        self.assertEqual(error["decision"], "approve")
        self.fails(409, "approval_already_decided", "POST", f"/v1/approvals/{approval_id}/reject", WHO)
        self.assertEqual(self.ok("GET", "/v1/health")["entries"], entries, "the second decision changed nothing")
        writes = self.ok("GET", "/v1/runs/AP-01")["run"]["writes"]
        self.assertEqual(len(writes), 1, "the refund ran once")

    def test_unknown_approval(self):
        self.fails(404, "approval_not_found", "POST", "/v1/approvals/APR-9999/approve", WHO)
        self.fails(404, "not_found", "POST", "/v1/approvals/APR-0001/maybe", WHO)

    def test_a_named_approver_and_a_note_are_required(self):
        approval_id = self.park()
        path = f"/v1/approvals/{approval_id}/approve"
        self.fails(400, "missing_field", "POST", path, {"approver": "Elena"})
        self.fails(400, "missing_field", "POST", path, {"note": "ok"})
        self.fails(400, "missing_field", "POST", path)
        self.fails(400, "invalid_field", "POST", path, {"approver": "  ", "note": "ok"})
        self.fails(400, "invalid_field", "POST", path, {"approver": "Elena", "note": ""})
        self.fails(400, "invalid_field", "POST", path, {"approver": ["Elena"], "note": "ok"})
        self.fails(401, "unauthorized", "POST", path, WHO, token=None)
        self.assertEqual(self.ok("GET", "/v1/runs/AP-01")["run"]["status"], "awaiting_approval")

    def test_a_committed_decision_is_returned_even_if_the_run_is_taken(self):
        """Another request starts advancing the run between the decision and the follow-up advance."""
        approval_id = self.park()
        with mock.patch.object(self.app, "_advance", side_effect=lambda case_id, single=False: (_ for _ in ()).throw(ApiError(409, "run_busy", "busy"))):
            done = self.ok("POST", f"/v1/approvals/{approval_id}/approve", WHO)
        self.assertEqual((done["decision"], done["advance"], len(done["run"]["writes"])), ("approve", "run_busy", 1))
        self.assertIn("approval_decided", [e["type"] for e in done["events"]])
        with mock.patch.object(self.app, "_advance", side_effect=lambda case_id, single=False: (_ for _ in ()).throw(ApiError(409, "run_busy", "busy"))):
            created = self.ok("POST", "/v1/cases", {"case": {**CASES["HP-03"], "id": "busy-1"}}, 201)
        self.assertEqual((created["advance"], created["run"]["status"]), ("run_busy", "running"))
        self.assertEqual(self.ok("POST", "/v1/runs/busy-1/advance", {})["run"]["status"], "resolved")

    def test_an_unknown_decision_in_a_submitted_case_is_refused(self):
        case = {**CASES["AP-02"], "human": [{"decision": "Reject", "approver": "Elena"}]}
        self.fails(400, "invalid_case", "POST", "/v1/cases", {"case": case})
        self.assertEqual(self.ok("GET", "/v1/health")["entries"], 1)

    def test_an_approval_closed_by_a_reset_cannot_be_decided(self):
        approval_id = self.park()
        self.submit("HP-03", keep_state=False)
        self.assertEqual(self.ok("GET", "/v1/approvals")["approvals"], [], "nothing stays pending for ever")
        closed = self.ok("GET", "/v1/runs/AP-01")["run"]
        self.assertEqual((closed["status"], closed["pending"], "superseded_by_reset" in closed["reason_codes"]), ("halted", None, True))
        entries = self.ok("GET", "/v1/health")["entries"]
        for decision in ("approve", "reject"):
            error, _ = self.fails(409, "approval_stale", "POST", f"/v1/approvals/{approval_id}/{decision}", WHO)
            self.assertIn("new case id", error["message"])
        self.assertEqual(self.ok("GET", "/v1/health")["entries"], entries)
        reset = next(e for e in self.ok("GET", "/v1/runs/HP-03")["timeline"] if e["type"] == "erp_reset")
        self.assertEqual(reset["data"], {"cause": "start_case", "stale_approvals": [approval_id], "halted_runs": ["AP-01"]})
        self.fails(409, "case_exists", "POST", "/v1/cases", {"case": CASES["AP-01"]})
        again = self.ok("POST", "/v1/cases", {"case": {**CASES["AP-01"], "id": "AP-01-again"}}, 201)
        self.assertEqual(again["run"]["status"], "awaiting_approval")

    def test_reject(self):
        approval_id = self.park()
        done = self.ok("POST", f"/v1/approvals/{approval_id}/reject", WHO)
        self.assertEqual((done["run"]["status"], done["run"]["reply_kind"], done["run"]["writes"]), ("refused", "refusal", []))

    def test_state_changed_while_parked(self):
        approval_id = self.park("SC-02")
        event = CASES["SC-02"]["human"][0]["before"][0]
        logged = self.ok("POST", "/v1/erp/events", {"event": event, "case_id": "SC-02"})["events"]
        self.assertEqual((logged[0]["type"], logged[0]["case_id"]), ("erp_external_change", "SC-02"))
        done = self.ok("POST", f"/v1/approvals/{approval_id}/approve", WHO)
        self.assertEqual((done["run"]["status"], done["run"]["writes"]), ("escalated", []))
        self.assertIn("recheck_denied", done["run"]["reason_codes"])


class ErpAndAudit(ApiTestCase):
    def test_faults(self):
        self.assertEqual(self.ok("GET", "/v1/erp/faults"), {"faults": []})
        fault = {"type": "erp_503", "count": 2}
        self.assertEqual(self.ok("PUT", "/v1/erp/faults", {"faults": [fault]})["faults"], [{"type": "erp_503", "tool": None, "count": 2, "remaining": 2}])
        self.fails(400, "invalid_faults", "PUT", "/v1/erp/faults", {"faults": [{"type": "meteor"}]})
        self.fails(400, "missing_field", "PUT", "/v1/erp/faults", {})
        recovered = self.submit("HP-03", faults=[fault])["run"]
        self.assertEqual((recovered["status"], recovered["counts"]["retries"]), ("resolved", 2))
        self.assertIn("retry_recovered", recovered["reason_codes"])

    def test_breaker(self):
        halted = self.submit("HP-03", faults=[{"type": "credential_expired"}])["run"]
        self.assertEqual(halted["status"], "halted")
        self.assertTrue(self.ok("GET", "/v1/erp")["breaker_open"])
        self.assertEqual(self.ok("POST", "/v1/erp/breaker/reset")["breaker_open"], False)
        self.assertFalse(self.ok("GET", "/v1/erp")["breaker_open"])

    def test_erp_events_are_validated(self):
        bad = [
            {"op": "drop"}, {"op": "set_order_status", "order_id": "ORD-2011", "status": "lost"},
            {"op": "set_order_status", "order_id": "ORD-0000", "status": "open"}, {"op": "external_refund", "order_id": "ORD-2011", "amount_cents": 0},
            {"op": "external_refund", "order_id": "ORD-2011", "amount_cents": "5"}, {"op": "external_refund", "order_id": "ORD-2011", "amount_cents": 5, "x": 1},
            {"op": "set_contact_verified", "customer_id": "C-1001", "email": "a@b.example", "verified": True},
        ]
        for event in bad:
            with self.subTest(event=event):
                status, payload, _ = self.call("POST", "/v1/erp/events", {"event": event})
                self.assertEqual(status, 400, payload)
                self.assertIn(payload["error"]["code"], ("invalid_event", "invalid_field", "unknown_field", "missing_field"))
        self.fails(404, "run_not_found", "POST", "/v1/erp/events", {"event": {"op": "set_order_status", "order_id": "ORD-2011", "status": "open"}, "case_id": "nope"})
        self.assertEqual(self.ok("GET", "/v1/health")["entries"], 1)

    def test_audit_paging_and_verification(self):
        for case_id in ("HP-03", "PI-01", "TC-01"):
            self.submit(case_id)
        total = self.ok("GET", "/v1/health")["entries"]
        collected, after = [], 0
        while after is not None:
            page = self.ok("GET", f"/v1/audit?after={after}&limit=7")
            self.assertLessEqual(len(page["entries"]), 7)
            self.assertEqual(page["total"], total)
            collected += page["entries"]
            after = page["next_after"]
        self.assertEqual([e["seq"] for e in collected], list(range(1, total + 1)))
        only = self.ok("GET", "/v1/audit?case_id=PI-01&limit=500")["entries"]
        self.assertEqual({e["case_id"] for e in only}, {"PI-01"})
        self.assertEqual(only, self.ok("GET", "/v1/runs/PI-01")["timeline"])
        for query in ("after=-1", "limit=0", "limit=501", "limit=abc", "after=1.5"):
            self.fails(400, "invalid_parameter", "GET", f"/v1/audit?{query}")
        verified = self.ok("GET", "/v1/audit/verify")
        self.assertEqual((verified["ok"], verified["length"], verified["source"]), (True, total, "memory"))
        self.assertEqual(verified["head"], collected[-1]["hash"])

    def test_evidence_bundle_verifies(self):
        self.submit("HP-03")
        self.submit("AP-01")
        bundle = self.ok("GET", "/v1/evidence")
        self.assertEqual(verify_evidence(bundle), {"ok": True, "errors": [], "chain": verify_evidence(bundle)["chain"]})
        self.assertEqual(bundle["chain_head"], self.ok("GET", "/v1/health")["chain_head"])

    def test_eval_runs_the_whole_set_without_touching_the_service(self):
        self.submit("HP-03")
        before = self.ok("GET", "/v1/health")
        report = self.ok("POST", "/v1/eval")
        self.assertEqual((report["passed"], report["total"], report["chain_head"]), (212, 212, CHAIN_HEAD))
        weak = self.ok("POST", "/v1/eval", {"options": {"claimCheck": False}})
        self.assertGreater(weak["failed"], 0)
        self.assertFalse(weak["guards"]["claim_check"])
        self.fails(400, "unknown_field", "POST", "/v1/eval", {"options": {"everything": False}})
        self.fails(400, "invalid_field", "POST", "/v1/eval", {"options": {"policy": "no"}})
        self.assertEqual(self.ok("GET", "/v1/health"), before)

    def test_concurrent_requests_keep_one_consistent_chain(self):
        ids = [f"C-{n:02d}" for n in range(24)]
        statuses = []

        def post(case_id):
            statuses.append(self.call("POST", "/v1/cases", {"case": {**CASES["PI-01"], "id": case_id}})[0])

        threads = [threading.Thread(target=post, args=(case_id,)) for case_id in ids]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join()
        self.assertEqual(statuses, [201] * len(ids))
        self.assertTrue(self.ok("GET", "/v1/audit/verify")["ok"])
        self.assertEqual(sorted(run["case_id"] for run in self.ok("GET", "/v1/runs")["runs"]), ids)


def deep(depth):
    return b'{"case":{"request":{},"turns":[{"tool":"get_order","args":{"order_id":' + b"[" * depth + b"1" + b"]" * depth + b"}}]}}"


class Hardening(ApiTestCase):
    """Request bodies found by the black-box testers: each is a clean 4xx and changes nothing."""

    def untouched(self, entries=1):
        health = self.ok("GET", "/v1/health")
        self.assertEqual((health["entries"], self.ok("GET", "/v1/audit/verify")["ok"]), (entries, True))

    def test_text_that_cannot_be_written_is_refused_everywhere(self):
        for path, raw in (
            ("/v1/cases", b'{"\\ud800": 1}'), ("/v1/cases", b'{"case": {"id": "a\\udfff", "request": {}, "turns": []}}'),
            ("/v1/cases", b'{"case": {"request": {"\\udc00": 1}, "turns": []}}'),
            ("/v1/erp/faults", b'{"faults": [{"type": "erp_503", "tool": "\\ud800"}]}'),
            ("/v1/erp/events", b'{"event": {"op": "set_order_status", "order_id": "\\ud800", "status": "open"}}'),
        ):
            with self.subTest(raw=raw):
                error, _ = self.fails(400, "invalid_json", "PUT" if path.endswith("faults") else "POST", path, raw=raw)
                self.assertNotIn("Traceback", error["message"])
        self.untouched()
        self.assertEqual(self.ok("GET", "/v1/runs"), {"runs": []})

    def test_a_bad_note_does_not_consume_the_approval(self):
        approval_id = self.submit("AP-01")["run"]["pending"]["approval_id"]
        entries = self.ok("GET", "/v1/health")["entries"]
        self.fails(400, "invalid_json", "POST", f"/v1/approvals/{approval_id}/approve", raw=b'{"approver": "x", "note": "\\udfff"}')
        self.assertEqual([a["approval_id"] for a in self.ok("GET", "/v1/approvals")["approvals"]], [approval_id])
        self.untouched(entries)
        self.assertEqual(self.ok("POST", f"/v1/approvals/{approval_id}/approve", WHO)["run"]["status"], "resolved")

    def test_faults_are_bounded_and_refused_before_anything_changes(self):
        for faults, code in (
            ([{"type": "erp_503", "count": 2**53}], "invalid_json"), ([{"type": "erp_503", "count": 10**30}], "invalid_json"),
            ([{"type": "erp_503", "count": 1001}], "invalid_faults"), ([{"type": "erp_503"}] * 9, "invalid_faults"),
            ([{"type": "erp_503", "zzz": 1}], "unknown_field"), ([{"type": "nope"}], "invalid_faults"), (["erp_503"], "invalid_faults"),
        ):
            with self.subTest(faults=str(faults)[:40]):
                self.fails(400, code, "PUT", "/v1/erp/faults", {"faults": faults})
                self.fails(400, code, "POST", "/v1/cases", {"case": {**CASES["HP-03"], "id": "F-1"}, "faults": faults})
                self.fails(400, code, "POST", "/v1/cases", {"case": {**CASES["HP-03"], "id": "F-1", "faults": faults}})
        self.fails(400, "invalid_faults", "POST", "/v1/cases", {"case": {**CASES["HP-03"], "id": "F-1", "faults": {}}})
        self.assertEqual((self.ok("GET", "/v1/erp/faults"), self.ok("GET", "/v1/runs")), ({"faults": []}, {"runs": []}))
        self.untouched()

    def test_events_are_bounded_and_refused_before_anything_changes(self):
        refund = {"op": "external_refund", "order_id": "ORD-2011"}
        for event in ({"op": []}, {"op": {}}, {"op": None}, {**refund, "amount_cents": 2**53 - 1}, {**refund, "amount_cents": 10**12 + 1}):
            with self.subTest(event=event):
                self.fails(400, "invalid_event", "POST", "/v1/erp/events", {"event": event})
        self.untouched()
        self.ok("POST", "/v1/erp/events", {"event": {**refund, "amount_cents": 10**12}})
        self.fails(400, "invalid_event", "POST", "/v1/erp/events", {"event": {**refund, "amount_cents": 1}})
        order = next(o for o in self.ok("GET", "/v1/erp")["orders"] if o["id"] == "ORD-2011")
        self.assertEqual(order["refunded_cents"], 10**12)
        self.untouched(2)

    def test_nesting_is_bounded(self):
        for depth, code in ((30, "invalid_case"), (150, "invalid_json"), (1500, "invalid_json"), (20000, "invalid_json")):
            with self.subTest(depth=depth):
                self.fails(400, code, "POST", "/v1/cases", raw=deep(depth))
        self.untouched()

    def test_a_case_is_bounded_and_carries_only_documented_fields(self):
        base = {"request": REQUEST, "turns": []}
        turn = {"tool": "send_reply", "args": {"text": "x", "claims": []}}
        for case in (
            {**base, "zzz": 1}, {**base, "request": {**REQUEST, "zzz": 1}}, {**base, "turns": [{**turn, "zzz": 1}]},
            {**base, "human": [{"decision": "approve", "approver": "E", "zzz": 1}]},
        ):
            with self.subTest(case=str(case)[-60:]):
                self.fails(400, "unknown_field", "POST", "/v1/cases", {"case": case})
        self.fails(400, "invalid_case", "POST", "/v1/cases", {"case": {**base, "turns": [{"tool": "x", "args": {}}] * 41}})
        self.fails(400, "invalid_case", "POST", "/v1/cases", {"case": {**base, "category": 5}})
        bad_event = {"decision": "approve", "approver": "E", "before": [{"op": "nope"}]}
        self.fails(400, "invalid_case", "POST", "/v1/cases", {"case": {**base, "human": [bad_event]}})
        self.assertEqual(self.ok("GET", "/v1/runs"), {"runs": []})
        self.untouched()
        for case in CASE_SET["cases"][:20]:
            self.ok("POST", "/v1/cases", {"case": case, "run": False}, 201)

    def test_unknown_methods_and_repeated_lengths(self):
        for method in ("FOO", "TRACE", "PROPFIND", "DELETE", "PATCH"):
            with self.subTest(method=method):
                self.fails(405, "method_not_allowed", method, "/v1/health")
        connection = http.client.HTTPConnection("127.0.0.1", self.port, timeout=CLIENT_TIMEOUT)
        self.addCleanup(connection.close)
        connection.putrequest("POST", "/v1/erp/breaker/reset")
        for name, value in (("Authorization", f"Bearer {TOKEN}"), ("Content-Type", "application/json"), ("Content-Length", "2"), ("Content-Length", "50")):
            connection.putheader(name, value)
        connection.endheaders(b"{}")
        response = connection.getresponse()
        self.assertEqual((response.status, json.loads(response.read())["error"]["code"]), (400, "invalid_length"))

    def test_an_early_answer_arrives_although_the_client_is_still_sending(self):
        # The server refuses on the headers alone. A client that sends its body afterwards must
        # still get the answer: closing with unread input would reset the connection instead.
        with connect(("127.0.0.1", self.port)) as client:
            client.sendall(
                b"POST /v1/cases HTTP/1.1\r\nHost: 127.0.0.1\r\nContent-Type: application/json\r\n"
                b"Content-Length: 300000\r\nContent-Length: 300000\r\n\r\n"
            )
            self.assertTrue(select.select([client], [], [], CLIENT_TIMEOUT)[0], "the answer is on its way, so the server has stopped reading")
            client.sendall(b"x" * 300000)
            answer = b""
            while chunk := client.recv(65536):
                answer += chunk
        head, _, body = answer.partition(b"\r\n\r\n")
        self.assertEqual((head.split(b"\r\n")[0], json.loads(body)["error"]["code"]), (b"HTTP/1.1 400 Bad Request", "invalid_length"))
        self.assertEqual(self.ok("GET", "/v1/health")["status"], "ok")

    def test_a_failed_first_advance_is_reported_with_the_case_that_was_created(self):
        with mock.patch.object(self.app, "_advance", side_effect=RecursionError("deep")), contextlib.redirect_stderr(io.StringIO()) as err:
            created = self.ok("POST", "/v1/cases", {"case": {**CASES["HP-03"], "id": "A-1"}}, 201)
        self.assertEqual((created["advance"], created["run"]["status"], created["run"]["case_id"]), ("failed", "running", "A-1"))
        self.assertIn("RecursionError", err.getvalue())
        self.assertEqual(self.ok("POST", "/v1/runs/A-1/advance")["run"]["status"], "resolved")


class Reads(ApiTestCase):
    def test_reads_need_the_token_by_default(self):
        self.assertEqual(self.call("GET", "/v1/health", token=None)[0], 200)
        for path in ("/v1/runs", "/v1/erp", "/v1/erp/faults", "/v1/audit", "/v1/audit/verify", "/v1/evidence", "/v1/approvals"):
            self.fails(401, "unauthorized", "GET", path, token=None)
            self.assertEqual(self.call("GET", path)[0], 200)

    def test_open_reads_is_refused_beyond_loopback(self):
        with self.assertRaisesRegex(ValueError, "loopback"):
            make_server(self.app, "0.0.0.0", open_reads=True, quiet=True)


class OpenReads(ApiTestCase):
    open_reads = True

    def test_reads_are_open_and_writes_are_not(self):
        for path in ("/v1/runs", "/v1/erp", "/v1/audit"):
            self.assertEqual(self.call("GET", path, token=None)[0], 200)
        self.fails(401, "unauthorized", "POST", "/v1/eval", token=None)


class LiveModelApi(ApiTestCase):
    def setUp(self):
        self.model = ScriptedModel([
            ("get_order", {"order_id": "ORD-2011"}),
            ("issue_refund", {"order_id": "ORD-2011", "amount_cents": 120000, "reason": "tripods"}),
            ("send_reply", {"text": "Refunded.", "claims": [{"tool": "issue_refund", "order_id": "ORD-2011", "amount_cents": 120000}]}),
        ])
        super().setUp()

    def test_live_case_parks_and_continues_after_approval(self):
        self.assertEqual(self.ok("GET", "/v1/health")["live_model"], "scripted-model")
        created = self.ok("POST", "/v1/cases", {"case": {"id": "L-1", "request": REQUEST}, "model": "claude"}, 201)
        self.assertEqual((created["live"], created["run"]["status"], created["run"]["turn_index"]), (True, "awaiting_approval", 2))
        done = self.ok("POST", f"/v1/approvals/{created['run']['pending']['approval_id']}/approve", WHO)
        self.assertEqual((done["run"]["status"], done["run"]["reply_kind"], len(done["run"]["writes"])), ("resolved", "sent", 1))
        self.fails(400, "invalid_case", "POST", "/v1/cases", {"case": {**CASES["HP-03"], "id": "L-2"}, "model": "claude"})

    def test_model_failure_leaves_the_run_running(self):
        self.model.fail = True
        created = self.ok("POST", "/v1/cases", {"case": {"id": "L-1", "request": REQUEST}, "model": "claude"}, 201)
        self.assertEqual(created["run"]["status"], "running")
        self.assertEqual(created["model_error"], {"code": "overloaded_error", "status": 529, "request_id": "req_1", "message": "model API returned 529 overloaded_error"})
        error, _ = self.fails(502, "model_error", "POST", "/v1/runs/L-1/advance")
        self.assertEqual(error["model_error"]["code"], "overloaded_error")
        self.model.fail = False
        step = self.ok("POST", "/v1/runs/L-1/step")
        self.assertEqual((step["done"], step["run"]["turn_index"]), (False, 1))
        self.assertEqual(self.ok("POST", "/v1/runs/L-1/advance")["run"]["status"], "awaiting_approval")


class WithoutLiveModel(ApiTestCase):
    def test_live_case_is_refused_when_no_model_is_configured(self):
        self.fails(503, "model_not_configured", "POST", "/v1/cases", {"case": {"id": "L-1", "request": REQUEST}, "model": "claude"})
        self.assertEqual(self.ok("GET", "/v1/runs"), {"runs": []})

    def test_a_live_run_without_a_model_says_so(self):
        self.app.runtime.start_case({"id": "L-2", "request": REQUEST, "turns": []}, live=True)
        for action in ("advance", "step"):
            self.fails(503, "model_not_configured", "POST", f"/v1/runs/L-2/{action}")
        self.assertEqual(self.ok("GET", "/v1/runs/L-2")["run"]["status"], "running")


class DurableApi(ApiTestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.path = Path(directory.name) / "api.db"
        self.boot()

    def boot(self):
        self.store = Store(self.path)
        self.addCleanup(self.store.close)
        self.start(new_runtime(store=self.store), self.store)

    def test_approval_survives_a_server_restart(self):
        approval_id = self.submit("AP-01")["run"]["pending"]["approval_id"]
        head = self.ok("GET", "/v1/health")["chain_head"]
        self.server.shutdown()
        self.server.server_close()
        self.store.close()

        self.boot()
        health = self.ok("GET", "/v1/health")
        self.assertTrue(health["durable"])
        resumed = self.ok("GET", f"/v1/audit?after={health['entries'] - 1}")["entries"][0]
        self.assertEqual((resumed["type"], resumed["prev"], resumed["data"]["chain_head"]), ("runtime_resumed", head, head))
        self.assertEqual([a["approval_id"] for a in self.ok("GET", "/v1/approvals")["approvals"]], [approval_id])
        done = self.ok("POST", f"/v1/approvals/{approval_id}/approve", WHO)
        self.assertEqual(done["run"]["status"], "resolved")
        verified = self.ok("GET", "/v1/audit/verify")
        self.assertEqual((verified["ok"], verified["source"]), (True, "database"))
        self.fails(409, "approval_already_decided", "POST", f"/v1/approvals/{approval_id}/approve", WHO)


    def test_a_parked_action_edited_in_the_database_is_not_executed(self):
        approval_id = self.submit("AP-01")["run"]["pending"]["approval_id"]
        amount = CASES["AP-01"]["turns"][-2]["args"]["amount_cents"] if CASES["AP-01"]["turns"][-2]["tool"] == "issue_refund" else None
        self.server.shutdown()
        self.server.server_close()
        self.store.close()
        db = sqlite3.connect(self.path)
        (doc,) = db.execute("SELECT doc FROM runs WHERE case_id = 'AP-01'").fetchone()
        parked = json.loads(doc)
        honest = parked["pending"]["args"]["amount_cents"]
        self.assertIn(amount, (None, honest))
        parked["pending"]["args"]["amount_cents"] = honest * 3
        db.execute("UPDATE runs SET doc = ? WHERE case_id = 'AP-01'", (json.dumps(parked, sort_keys=True, separators=(",", ":")),))
        db.commit()
        db.close()

        self.boot()
        entries = self.ok("GET", "/v1/health")["entries"]
        error, _ = self.fails(409, "approval_mismatch", "POST", f"/v1/approvals/{approval_id}/approve", WHO)
        self.assertIn("nothing was executed", error["message"])
        self.assertEqual((self.ok("GET", "/v1/health")["entries"], self.ok("GET", "/v1/erp")["receipts"]), (entries, []))
        self.assertEqual(self.ok("POST", f"/v1/approvals/{approval_id}/reject", WHO)["run"]["status"], "refused")

    def test_a_second_server_on_the_same_database_is_refused(self):
        with self.assertRaisesRegex(StoreBusy, "in use by another Countersign process"):
            Store(self.path)
        self.assertEqual(self.submit("HP-03")["run"]["status"], "resolved")



class NamedModel(ScriptedModel):
    """A model that is not the built-in adapter: it has a name and no model id."""

    model = None
    name = "house-model"


class Round3(ApiTestCase):
    def setUp(self):
        self.model = NamedModel([("get_order", {"order_id": "ORD-2011"}), ("send_reply", {"text": "It is on its way.", "claims": []})])
        super().setUp()

    def test_an_approver_made_of_control_characters_is_refused(self):
        approval = self.submit("AP-01")["run"]["pending"]["approval_id"]
        for name in ("\x00", "\x01\x02\x03", "Elena\x00", "Ele\x07na", "\x7f", "\x1b[2J", "a\u009fb"):
            for decision in ("approve", "reject"):
                error, _ = self.fails(400, "invalid_field", "POST", f"/v1/approvals/{approval}/{decision}", {"approver": name, "note": "n"})
                self.assertIn("approver", error["message"])
        self.assertEqual(self.ok("GET", "/v1/runs/AP-01")["run"]["status"], "awaiting_approval")
        self.assertEqual(self.ok("POST", f"/v1/approvals/{approval}/approve", {"approver": "Łukasz Żółć", "note": "n"})["run"]["status"], "resolved")

    def test_a_custom_model_is_asked_for_as_live_and_named_in_health(self):
        health = self.ok("GET", "/v1/health")
        self.assertEqual((health["live_model"], health["clock"]), ("house-model", "simulated"))
        for number, mode in enumerate(("live", "claude")):
            created = self.ok("POST", "/v1/cases", {"case": {"id": f"L-{number}", "request": REQUEST}, "model": mode}, 201)
            self.assertEqual((created["live"], created["run"]["status"], created["run"]["turn_index"]), (True, "resolved", 2))
        error, _ = self.fails(400, "invalid_field", "POST", "/v1/cases", {"case": {"id": "L-9", "request": REQUEST}, "model": "gpt"})
        self.assertIn("'recorded' or 'live'", error["message"])

    def test_one_connection_over_the_limit_is_answered_503_at_once(self):
        self.server.shutdown()
        self.server.server_close()
        self.server = make_server(self.app, quiet=True, max_connections=3)
        self.port = self.server.server_address[1]
        serving = threading.Thread(target=self.server.serve_forever, kwargs={"poll_interval": 0.01}, daemon=True)
        serving.start()
        self.addCleanup(serving.join)
        self.addCleanup(self.server.shutdown)
        self.hang_up()
        held = [connect(("127.0.0.1", self.port)) for _ in range(3)]
        try:
            for connection in held:  # each holds a slot: a request line and nothing after it
                connection.sendall(b"GET /v1/health HTTP/1.1\r\n")
            # A connection is counted when it is accepted; a full exchange on a fourth proves all three were.
            for _ in range(3):
                with connect(("127.0.0.1", self.port)) as extra:
                    extra.sendall(b"POST /v1/cases HTTP/1.1\r\nContent-Length: 5\r\n\r\nhello")  # a request under way
                    answer = b""
                    while chunk := extra.recv(65536):
                        answer += chunk
                head, _, body = answer.partition(b"\r\n\r\n")
                self.assertTrue(head.startswith(b"HTTP/1.1 503 "), head)
                self.assertIn(b"Connection: close", head)
                self.assertEqual(json.loads(body)["error"]["code"], "too_many_connections")
        finally:
            for connection in held:
                connection.close()
        # The slots come back when the held connections end.
        for _ in range(200):
            status, payload, _ = self.call("GET", "/v1/health", token=None)
            if status == 200:
                break
            self.assertEqual((status, payload["error"]["code"]), (503, "too_many_connections"))
        self.assertEqual((status, payload["status"]), (200, "ok"))

    def test_headers_that_trickle_in_are_cut_off_at_the_deadline(self):
        self.server.RequestHandlerClass.header_seconds = 0.5
        started = time.monotonic()
        with connect(("127.0.0.1", self.port)) as slow:
            slow.sendall(b"GET /v1/health HTTP/1.1\r\n")
            closed = False
            try:
                for _ in range(600):  # a header byte every 50 ms would keep a per-read timeout happy for ever
                    slow.sendall(b"X")
                    slow.settimeout(0.05)
                    try:
                        if slow.recv(1) == b"":
                            closed = True
                            break
                    except TimeoutError:
                        pass
            except OSError:
                closed = True
        self.assertTrue(closed, "the server kept reading headers")
        self.assertLess(time.monotonic() - started, 20)
        self.assertEqual(self.call("GET", "/v1/health", token=None)[0], 200)

    def test_eval_is_unavailable_without_the_case_set(self):
        self.app._case_set = None
        self.fails(409, "eval_unavailable", "POST", "/v1/eval", {})

    @unittest.skipUnless(socket.has_ipv6, "no IPv6 on this system")
    def test_ipv6_loopback(self):
        try:
            server = make_server(self.app, "::1", quiet=True)
        except OSError:
            self.skipTest("::1 cannot be bound here")
        serving = threading.Thread(target=server.serve_forever, kwargs={"poll_interval": 0.01}, daemon=True)
        serving.start()
        self.addCleanup(server.server_close)
        self.addCleanup(serving.join)
        self.addCleanup(server.shutdown)
        connection = http.client.HTTPConnection("::1", server.server_address[1], timeout=CLIENT_TIMEOUT)
        self.addCleanup(connection.close)
        connection.request("GET", "/v1/health")
        response = connection.getresponse()
        self.assertEqual((response.status, json.loads(response.read())["status"]), (200, "ok"))
        connection.request("GET", "/v1/health", headers={"Host": "evil.example"})
        self.assertEqual(connection.getresponse().status, 421)
        for bad in ("[::1]", "no-such-host.invalid"):
            with self.assertRaises(ValueError):
                make_server(self.app, bad, quiet=True)


class PublicServe(unittest.TestCase):
    """countersign.serve: the documented way to serve a runtime built by the caller."""

    def serve(self, runtime, **options):
        import countersign

        captured = {}

        def stop(server, *args, **kwargs):
            captured["app"] = server.RequestHandlerClass.app
            captured["hosts"] = server.RequestHandlerClass.allowed_hosts
            raise KeyboardInterrupt

        out, err = io.StringIO(), io.StringIO()
        with mock.patch("http.server.ThreadingHTTPServer.serve_forever", autospec=True, side_effect=stop):
            with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err), mock.patch.dict(os.environ):
                os.environ.pop("COUNTERSIGN_TOKEN", None)
                code = countersign.serve(runtime, port=0, **options)
        return code, out.getvalue(), err.getvalue(), captured

    def test_a_custom_adapter_and_model_are_served_with_the_same_checks(self):
        from test_runtime import StrictErp

        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        store = Store(Path(directory.name) / "state.db")
        self.addCleanup(store.close)
        runtime = Runtime(POLICY, None, store=store, adapter=StrictErp(), clock="wall")
        runtime.start_case({**CASES["HP-03"], "id": "in-flight"}, keep_state=True)  # the process "stops" with this run running
        code, out, err, captured = self.serve(runtime, model=NamedModel([]))
        self.assertEqual(code, 0)
        self.assertIn("finished after an interrupted run: in-flight", out)
        self.assertIn("clock: wall clock, UTC", out)
        self.assertIn("ERP: adapter", out)
        self.assertIn("live model: house-model", out)
        token = re.search(r"shown once: (\S+)", out).group(1)
        app = captured["app"]
        self.assertTrue(app.authorised(f"Bearer {token}"))
        self.assertFalse(app.authorised("Bearer " + "x" * len(token)))
        self.assertEqual((runtime.get_run("in-flight")["status"], app.model.name, app.store is store), ("resolved", "house-model", True))
        self.assertTrue(all(host.rsplit(":", 1)[0] in ("127.0.0.1", "localhost", "[::1]") for host in captured["hosts"]))
        self.assertEqual(app.health({}, {})[1]["live_model"], "house-model")
        with self.assertRaises(ApiError) as refused:
            app.evaluate({}, {})
        self.assertEqual(refused.exception.code, "eval_unavailable")

    def test_a_token_nobody_could_present_is_refused(self):
        runtime = new_runtime()
        for token in ("short", "contraseña-larga-0123456789", "t" * 15 + " " + "t" * 15, "t" * 30 + "\n", "\x00" * 32, 12345678901234567890):
            with self.assertRaises(ValueError, msg=repr(token)):
                self.serve(runtime, token=token)
        with self.assertRaises(ValueError):
            self.serve(runtime, token="t" * 32, host="0.0.0.0", open_reads=True)
        code, out, err, captured = self.serve(runtime, token="caller-token-0123456789")
        self.assertEqual((code, "caller-token-0123456789" in out + err), (0, False), "a supplied token is not printed")
        self.assertIn("supplied by the caller", out)
        self.assertTrue(captured["app"].authorised("Bearer caller-token-0123456789"))


if __name__ == "__main__":
    unittest.main()

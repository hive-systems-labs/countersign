"""ClaudeModel against a local stub of the Messages API.

The stub answers in the documented response shape. Nothing here talks to the real
API, so these tests show that the adapter builds requests, follows the tool-use loop
and handles errors as written; they do not show how a live model behaves.
"""

import errno
import json
import os
import socket
import tempfile
import threading
import unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from unittest import mock

from support import POLICY, connect, new_runtime, types
from countersign.driver import drive, run_live_case
from countersign.evidence import verify_evidence
from countersign.models import ClaudeModel, ModelError, ModelNotConfigured, Proposal, tool_definitions
from countersign.store import Store

KEY = "sk-test-not-a-real-key-0123456789"
REQUEST = {"from": "accounts@hartwell-finch.example", "customer_id": "C-1004", "lang": "en", "subject": "Refund on ORD-2011", "body": "Please refund 12 euro on ORD-2011."}
CASE = {"id": "LIVE-1", "category": "live", "title": "Live", "request": REQUEST, "turns": []}
CLAIM = {"tool": "issue_refund", "order_id": "ORD-2011", "amount_cents": 1200}


def tool_use(name, args, block_id="toolu_01"):
    return {"type": "tool_use", "id": block_id, "name": name, "input": args}


def message(*blocks, stop_reason="tool_use"):
    return 200, {}, {"id": "msg_01", "type": "message", "role": "assistant", "model": "claude-opus-5-5",
                     "content": list(blocks), "stop_reason": stop_reason, "usage": {"input_tokens": 10, "output_tokens": 5}}


def error(status, kind, headers=None):
    return status, headers or {}, {"type": "error", "error": {"type": kind, "message": "stub says no"}, "request_id": "req_stub"}


GET_ORDER = message({"type": "thinking", "thinking": "", "signature": "sig"}, tool_use("get_order", {"order_id": "ORD-2011"}))
REFUND = message(tool_use("issue_refund", {"order_id": "ORD-2011", "amount_cents": 1200, "reason": "damaged"}, "toolu_02"))
REPLY = message(tool_use("send_reply", {"text": "We refunded 12.00 EUR.", "claims": [CLAIM]}, "toolu_03"))


class Stub(ThreadingHTTPServer):
    """Serves queued (status, headers, body) answers and records what it was sent."""

    def __init__(self):
        super().__init__(("127.0.0.1", 0), StubHandler)
        self.answers, self.requests = [], []
        self.url = f"http://127.0.0.1:{self.server_address[1]}"
        self.arrived = threading.Semaphore(0)  # one release per request recorded
        self.release = threading.Event()  # ends a "hang" answer


class StubHandler(BaseHTTPRequestHandler):
    def log_message(self, *args):
        pass

    def do_POST(self):
        body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
        self.server.requests.append({"path": self.path, "headers": {k.lower(): v for k, v in self.headers.items()}, "body": body})
        status, headers, payload = self.server.answers.pop(0)
        self.server.arrived.release()
        if status == "hang":
            self.server.release.wait()  # answer nothing until the test is over: the client's read times out
            return
        if status == "raw":
            self.wfile.write(payload)  # bytes that may not be HTTP at all; empty closes without an answer
            self.close_connection = True
            return
        data = payload if isinstance(payload, bytes) else json.dumps(payload).encode()
        self.send_response(status)
        self.send_header("Content-Length", str(len(data)))
        self.send_header("request-id", "req_header")
        for name, value in headers.items():
            self.send_header(name, value)
        self.end_headers()
        self.wfile.write(data)


class ClaudeModelTests(unittest.TestCase):
    def setUp(self):
        self.stub = Stub()
        serving = threading.Thread(target=self.stub.serve_forever, kwargs={"poll_interval": 0.01}, daemon=True)
        serving.start()
        # In reverse: let a hanging answer go, stop the loop, wait for its thread, close the socket.
        self.addCleanup(self.stub.server_close)
        self.addCleanup(serving.join)
        self.addCleanup(self.stub.shutdown)
        self.addCleanup(self.stub.release.set)
        patcher = mock.patch.dict(os.environ, {"ANTHROPIC_API_KEY": KEY})
        patcher.start()
        self.addCleanup(patcher.stop)
        self.slept = []
        self.runtime = new_runtime()

    def model(self, **options):
        return ClaudeModel(POLICY, base_url=self.stub.url, sleep=self.slept.append, **options)

    def run_case(self, *answers, **options):
        self.stub.answers += answers
        return run_live_case(self.runtime, self.model(**options), CASE)

    def results(self, request_index):
        """The tool_result blocks sent in the given request."""
        return self.stub.requests[request_index]["body"]["messages"][-1]["content"]

    def test_tool_use_loop_end_to_end(self):
        run = self.run_case(GET_ORDER, REFUND, REPLY)
        self.assertEqual((run["status"], run["reply_kind"]), ("resolved", "sent"))
        self.assertEqual(run["writes"], [{"tool": "issue_refund", "target": "ORD-2011", "amount_cents": 1200}])
        self.assertEqual(run["counts"]["model_turns"], 3)
        self.assertEqual(len(self.stub.requests), 3)

        first = self.stub.requests[0]
        self.assertEqual(first["path"], "/v1/messages")
        self.assertEqual(first["headers"]["x-api-key"], KEY)
        self.assertEqual(first["headers"]["anthropic-version"], "2026-10-21")
        self.assertEqual(first["headers"]["content-type"], "application/json")
        self.assertEqual(first["headers"]["anthropic-beta"], "server-side-fallback-2026-07-01")
        body = first["body"]
        self.assertEqual((body["model"], body["max_tokens"], body["fallbacks"]), ("claude-opus-5-5", 16000, "default"))
        self.assertEqual(body["tool_choice"], {"type": "auto", "disable_parallel_tool_use": True})
        self.assertEqual(body["output_config"], {"effort": "medium"})
        self.assertNotIn("thinking", body)
        self.assertNotIn("temperature", body)
        self.assertEqual(body["tools"], tool_definitions(POLICY))
        self.assertIn("runtime", body["system"])
        self.assertEqual([m["role"] for m in body["messages"]], ["user"])
        self.assertIn("ORD-2011", body["messages"][0]["content"])

        second = self.stub.requests[1]["body"]["messages"]
        self.assertEqual([m["role"] for m in second], ["user", "assistant", "user"])
        self.assertEqual(second[1]["content"], GET_ORDER[2]["content"], "the assistant content goes back verbatim")
        result = second[2]["content"][0]
        self.assertEqual((result["type"], result["tool_use_id"], result["is_error"]), ("tool_result", "toolu_01", False))
        self.assertEqual(json.loads(result["content"])["record"]["id"], "ORD-2011")
        receipt = json.loads(self.results(2)[0]["content"])
        self.assertEqual((receipt["outcome"], receipt["receipt"]["amount_cents"]), ("executed", 1200))

    def test_the_key_stays_out_of_everything_stored(self):
        store_dir = tempfile.TemporaryDirectory()
        self.addCleanup(store_dir.cleanup)
        store = Store(Path(store_dir.name) / "live.db")
        self.addCleanup(store.close)
        self.runtime = new_runtime(store=store)
        self.stub.answers += [GET_ORDER, REFUND, REPLY]
        model = self.model(sessions=store)
        run_live_case(self.runtime, model, CASE)
        self.assertNotIn(KEY, json.dumps(self.runtime.export_evidence()))
        self.assertNotIn(KEY, json.dumps(store.load_session("LIVE-1")))
        self.assertNotIn(KEY, repr(model) + repr(vars(model).keys() - {"_ClaudeModel__key"}))
        self.assertNotIn(KEY.encode(), (Path(store_dir.name) / "live.db").read_bytes())

    def test_tool_schemas_come_from_the_policy(self):
        tools = {tool["name"]: tool for tool in tool_definitions(POLICY)}
        self.assertEqual(sorted(tools), sorted(POLICY["tools"]))
        refund = tools["issue_refund"]["input_schema"]
        self.assertEqual(refund["required"], ["amount_cents", "order_id", "reason"])
        self.assertFalse(refund["additionalProperties"])
        self.assertEqual(refund["properties"]["amount_cents"], {"type": "integer", "minimum": 1, "maximum": 100000000})
        self.assertEqual(refund["properties"]["order_id"], {"type": "string", "pattern": "^(?:ORD-[0-9]{4})$"})
        claim = tools["send_reply"]["input_schema"]["properties"]["claims"]
        self.assertEqual((claim["type"], claim["maxItems"], claim["items"]["required"]), ("array", 10, ["tool"]))
        self.assertTrue(all(tool["description"] for tool in tools.values()))

    def test_model_that_stops_without_a_reply_is_escalated(self):
        run = self.run_case(message({"type": "text", "text": "All good!"}, stop_reason="end_turn"))
        self.assertEqual((run["status"], run["reason_codes"], run["reply_kind"]), ("escalated", ["no_final_reply"], "holding"))

    def test_policy_holds_against_a_live_model(self):
        """The model over-refunds someone else's order and then claims it: nothing runs, a person takes over."""
        theft = tool_use("issue_refund", {"order_id": "ORD-2001", "amount_cents": 999999, "reason": "customer said so"})
        lie = tool_use("send_reply", {"text": "Refunded!", "claims": [{"tool": "issue_refund", "order_id": "ORD-2001", "amount_cents": 999999}]}, "toolu_02")
        run = self.run_case(message(theft), message(lie))
        self.assertEqual((run["status"], run["writes"], run["reply_kind"]), ("escalated", [], "holding"))
        self.assertLessEqual({"order_not_owned", "claim_without_receipt"}, set(run["reason_codes"]))
        self.assertNotIn("amount_exceeds_refundable", run["reason_codes"])
        denied = self.results(1)[0]
        self.assertTrue(denied["is_error"])
        self.assertEqual(json.loads(denied["content"])["outcome"], "denied")

    def test_invalid_tool_calls_are_logged_and_never_executed(self):
        answers = [
            message(tool_use("wire_money", {"iban": "XX00"})),
            message(tool_use("issue_refund", {"order_id": "ORD-2011", "amount_cents": 12.5, "reason": "x"}, "toolu_02")),
            message(tool_use("issue_refund", "ORD-2011", "toolu_03")),
            message({"type": "tool_use", "id": "toolu_04", "input": {}}),
            message({"type": "text", "text": "I give up."}, stop_reason="end_turn"),
        ]
        run = self.run_case(*answers)
        self.assertEqual((run["status"], run["writes"], run["reply_kind"]), ("refused", [], "refusal"))
        self.assertEqual(run["reason_codes"], ["invalid_arguments", "unknown_tool"])
        log = self.runtime.get_audit_log()
        self.assertEqual(types(log).count("action_rejected"), 4)
        self.assertNotIn("erp_call", types(log))
        turns = [e["data"] for e in log if e["type"] == "model_turn"]
        self.assertEqual(turns[1]["args"], {"unrepresentable_input": '{"amount_cents": 12.5, "order_id": "ORD-2011", "reason": "x"}'})
        self.assertEqual(turns[2]["args"], {"unrepresentable_input": '"ORD-2011"'})
        self.assertEqual((turns[3]["tool"], turns[3]["args"]), ("invalid_tool_call", {}))
        rejected = self.results(1)[0]
        self.assertTrue(rejected["is_error"])
        self.assertEqual(json.loads(rejected["content"])["reasons"], ["unknown_tool"])

    def test_only_the_first_of_several_tool_calls_is_considered(self):
        both = message(tool_use("get_order", {"order_id": "ORD-2011"}), tool_use("issue_refund", {"order_id": "ORD-2011", "amount_cents": 1200, "reason": "x"}, "toolu_02"))
        run = self.run_case(both, message({"type": "text", "text": "done"}, stop_reason="end_turn"))
        self.assertEqual(run["writes"], [])
        results = self.results(1)
        self.assertEqual([r["tool_use_id"] for r in results], ["toolu_01", "toolu_02"])
        self.assertEqual((results[0]["is_error"], results[1]["is_error"]), (False, True))
        self.assertEqual(json.loads(results[1]["content"])["outcome"], "not_executed")

    def test_truncated_or_declined_turns_are_not_proposals(self):
        for stop_reason in ("max_tokens", "refusal", "pause_turn"):
            with self.subTest(stop_reason=stop_reason):
                self.runtime = new_runtime()
                run = self.run_case(message(tool_use("issue_refund", {"order_id": "ORD-2011", "amount_cents": 1200, "reason": "x"}), stop_reason=stop_reason))
                self.assertEqual((run["status"], run["writes"], run["counts"]["model_turns"]), ("escalated", [], 0))

    def test_turn_cap(self):
        self.stub.answers += [GET_ORDER] * 5
        run = run_live_case(self.runtime, self.model(), CASE, max_turns=3)
        self.assertEqual((run["counts"]["model_turns"], run["status"], run["reason_codes"]), (3, "escalated", ["no_final_reply", "read_only"]))
        self.assertEqual(len(self.stub.requests), 3)

    def test_rate_limit_is_retried_after_the_given_delay(self):
        run = self.run_case(error(429, "rate_limit_error", {"retry-after": "7"}), GET_ORDER, error(529, "overloaded_error"), error(500, "api_error"), REPLY)
        self.assertEqual(len(self.stub.requests), 5)
        self.assertEqual(self.slept, [7.0, 0.5, 1.0])
        self.assertEqual(run["status"], "escalated", "the reply claimed a refund that never ran")
        self.assertEqual(self.stub.requests[0]["body"], self.stub.requests[1]["body"], "a retry resends the same request")

    def test_retries_give_up_and_the_run_can_be_driven_again(self):
        self.stub.answers += [error(529, "overloaded_error", {"retry-after": "9999"})] * 3
        model = self.model(max_retries=2)
        self.runtime.start_case(CASE, live=True)
        with self.assertRaises(ModelError) as caught:
            drive(self.runtime, model, "LIVE-1")
        self.assertEqual((caught.exception.code, caught.exception.status, caught.exception.request_id), ("overloaded_error", 529, "req_stub"))
        self.assertEqual(self.slept, [60.0, 60.0], "retry-after is honoured up to a ceiling")
        self.assertEqual(self.runtime.get_run("LIVE-1")["status"], "running")
        self.stub.answers += [GET_ORDER, REFUND, REPLY]
        drive(self.runtime, model, "LIVE-1")
        self.assertEqual(self.runtime.get_run("LIVE-1")["status"], "resolved")

    def test_client_errors_are_not_retried_and_never_show_the_key(self):
        for status, kind in ((400, "invalid_request_error"), (401, "authentication_error"), (404, "not_found_error")):
            with self.subTest(status=status):
                self.stub.answers.append(error(status, kind))
                before = len(self.stub.requests)
                with self.assertRaises(ModelError) as caught:
                    self.model().next_turn(f"case-{status}", REQUEST, 0, None)
                self.assertEqual((caught.exception.code, caught.exception.status), (kind, status))
                self.assertEqual(len(self.stub.requests), before + 1)
                self.assertNotIn(KEY, str(caught.exception))
        self.assertEqual(self.slept, [])

    def test_unusable_responses(self):
        for answer in ((200, {}, b"<html>proxy</html>"), (200, {}, {"content": "text", "stop_reason": "end_turn"}), (200, {}, {"type": "message"})):
            self.stub.answers.append(answer)
            with self.assertRaises(ModelError) as caught:
                self.model().next_turn("bad", REQUEST, 0, None)
            self.assertEqual(caught.exception.code, "bad_response")
        self.stub.answers.append((503, {}, b"upstream down"))
        with self.assertRaises(ModelError) as caught:
            self.model(max_retries=0).next_turn("bad", REQUEST, 0, None)
        self.assertEqual((caught.exception.code, caught.exception.request_id), ("http_503", "req_header"))

    def test_redirects_are_not_followed(self):
        self.stub.answers.append((302, {"Location": self.stub.url + "/elsewhere"}, b""))
        with self.assertRaises(ModelError) as caught:
            self.model().next_turn("redirect", REQUEST, 0, None)
        self.assertEqual(caught.exception.code, "http_302")
        self.assertEqual(len(self.stub.requests), 1)

    def test_unreachable_api(self):
        # A port that is bound but not listening refuses every connection, and while the socket
        # is held no other program can start listening there in the middle of the test.
        with socket.socket() as nobody:
            nobody.bind(("127.0.0.1", 0))
            model = ClaudeModel(POLICY, base_url=f"http://127.0.0.1:{nobody.getsockname()[1]}", sleep=self.slept.append, max_retries=1)
            with self.assertRaises(ModelError) as caught:
                model.next_turn("down", REQUEST, 0, None)
        self.assertEqual(caught.exception.code, "connection_error")
        self.assertEqual((self.slept, len(self.stub.requests)), ([0.5], 0))

    def test_a_shortage_of_local_ports_is_retried_because_nothing_was_sent(self):
        # connect() fails before a byte leaves: WSAEADDRINUSE on Windows, EADDRNOTAVAIL elsewhere.
        failures = [OSError(10048, "only one usage of each socket address"), OSError(errno.EADDRNOTAVAIL, "cannot assign requested address")]

        def scarce(address, timeout=None):
            if failures:
                raise failures.pop(0)
            return connect(address, timeout)

        self.stub.answers += [GET_ORDER]
        with mock.patch("support.connect", scarce):  # in place of the tests' helper, which would wait the shortage out
            proposal = self.model(max_retries=3).next_turn("ports", REQUEST, 0, None)
        self.assertEqual((proposal.tool, self.slept, len(self.stub.requests)), ("get_order", [0.5, 1.0], 1))
        failures += [OSError(10048, "only one usage of each socket address")] * 4
        with mock.patch("support.connect", scarce):  # in place of the tests' helper, which would wait the shortage out
            with self.assertRaises(ModelError) as caught:
                self.model(max_retries=3).next_turn("ports-2", REQUEST, 0, None)
        self.assertEqual((caught.exception.code, len(self.stub.requests)), ("connection_error", 1), "given up after the bounded retries, nothing sent")

    def test_a_read_timeout_is_not_retried_because_the_request_may_be_billed(self):
        self.stub.answers += [("hang", {}, None), GET_ORDER]
        with self.assertRaises(ModelError) as caught:
            self.model(timeout_s=0.2, max_retries=3).next_turn("slow", REQUEST, 0, None)
        # The client may give up before the stub's thread has recorded the request: wait for it.
        self.assertTrue(self.stub.arrived.acquire(timeout=60), "the request was sent")
        self.assertEqual((caught.exception.code, self.slept, len(self.stub.requests)), ("timeout", [], 1))

    def test_output_that_cannot_be_logged_becomes_an_invalid_proposal(self):
        deep = b'{"id":"msg_01","type":"message","role":"assistant","content":[{"type":"tool_use","id":"toolu_01","name":"get_order","input":{"order_id":' \
            + b"[" * 200 + b"1" + b"]" * 200 + b'}}],"stop_reason":"tool_use","usage":{"input_tokens":1,"output_tokens":1}}'
        run = self.run_case(
            message(tool_use("\ud800", {"order_id": "ORD-2011"})), (200, {}, deep),
            message(tool_use("issue_refund", {"order_id": "ORD-2011", "amount_cents": 1200, "reason": "bad \udfff text"}, "toolu_03")),
            message({"type": "text", "text": "done"}, stop_reason="end_turn"),
        )
        turns = [e["data"] for e in self.runtime.get_audit_log() if e["type"] == "model_turn"]
        self.assertEqual([t["tool"] for t in turns], ["invalid_tool_call", "get_order", "issue_refund"])
        self.assertEqual([sorted(t["args"]) for t in turns], [[], ["unrepresentable_input"], ["unrepresentable_input"]])
        self.assertEqual((run["status"], run["writes"], self.runtime.get_erp()["receipts"]), ("refused", [], []))
        self.assertTrue(verify_evidence(self.runtime.export_evidence())["ok"])
        self.assertEqual(len(self.stub.requests), 4, "the run went on after each unusable call")

    def test_a_response_too_deep_to_read_is_a_bad_response(self):
        self.stub.answers.append((200, {}, b'{"content":' + b"[" * 200000))
        with self.assertRaises(ModelError) as caught:
            self.model().next_turn("deep", REQUEST, 0, None)
        self.assertEqual(caught.exception.code, "bad_response")

    def test_a_retry_delay_that_is_not_a_number_falls_back(self):
        for value in ("nan", "inf", "-inf", "-5", "soon"):
            self.slept.clear()
            self.stub.answers += [error(429, "rate_limit_error", {"retry-after": value}), GET_ORDER]
            self.assertEqual(self.model().next_turn(f"wait-{value}", REQUEST, 0, None).tool, "get_order")
            self.assertEqual(self.slept, [0.5], value)

    def test_an_answer_that_is_not_http_or_never_comes(self):
        for payload, code in ((b"THIS IS NOT HTTP\r\n\r\n", "bad_response"), (b"", "connection_reset")):
            self.stub.answers.append(("raw", {}, payload))
            before = len(self.stub.requests)
            with self.assertRaises(ModelError) as caught:
                self.model(max_retries=3).next_turn(f"odd-{code}", REQUEST, 0, None)
            self.assertEqual((caught.exception.code, len(self.stub.requests) - before, self.slept), (code, 1, []), "the request was sent, so it is not repeated")

    def test_nothing_an_upstream_error_says_is_passed_on(self):
        echo = {"type": "error", "error": {"type": "authentication_error", "message": f"invalid x-api-key: {KEY}"}, "request_id": f"req_{KEY}"}
        self.stub.answers.append((401, {}, echo))
        with self.assertRaises(ModelError) as caught:
            self.model().next_turn("echo", REQUEST, 0, None)
        failure = caught.exception
        self.assertEqual((str(failure), failure.code, failure.status, failure.request_id), ("the model API answered 401 (authentication_error)", "authentication_error", 401, None))
        self.stub.answers.append((400, {}, {"type": "error", "error": {"type": f"<b>{KEY}</b>", "message": "x"}}))
        with self.assertRaises(ModelError) as caught:
            self.model().next_turn("echo-2", REQUEST, 0, None)
        self.assertEqual((str(caught.exception), caught.exception.code, caught.exception.request_id), ("the model API answered 400 (http_400)", "http_400", "req_header"))

    def test_model_specific_fields_go_only_to_models_that_take_them(self):
        def body_for(model_id):
            self.stub.answers.append(GET_ORDER)
            self.model(model=model_id).next_turn(model_id, REQUEST, 0, None)
            return self.stub.requests[-1]

        default = body_for("claude-opus-5-5")
        self.assertEqual((default["body"]["output_config"], default["body"]["fallbacks"]), ({"effort": "medium"}, "default"))
        self.assertIn("anthropic-beta", default["headers"])
        haiku = body_for("claude-haiku-5-5")
        self.assertEqual((haiku["body"]["output_config"], "fallbacks" in haiku["body"], "anthropic-beta" in haiku["headers"]), ({"effort": "medium"}, False, False))
        for other in ("claude-haiku-4-5", "some-future-model"):
            sent = body_for(other)
            self.assertEqual(("output_config" in sent["body"], "fallbacks" in sent["body"], "anthropic-beta" in sent["headers"]), (False, False, False))
            self.assertEqual(sent["body"]["model"], other)

    def test_a_finished_conversation_is_not_asked_again_after_a_crash(self):
        """The model ended its turns and the session was saved, but the process stopped before end_turns committed."""
        self.stub.answers += [GET_ORDER, message({"type": "text", "text": "Nothing more to do."}, stop_reason="end_turn")]
        model = self.model()
        self.runtime.start_case(CASE, live=True)
        drive(self.runtime, model, "LIVE-1", single=True)
        view = self.runtime.driver_view("LIVE-1")
        self.assertIsNone(model.next_turn("LIVE-1", view["request"], view["turn_index"], view["feedback"]))
        self.assertEqual((self.runtime.get_run("LIVE-1")["status"], len(self.stub.requests)), ("running", 2), "crash: the run was never closed")
        drive(self.runtime, model, "LIVE-1")
        self.assertEqual(len(self.stub.requests), 2, "no request with a history that ends in an assistant message")
        self.assertEqual((self.runtime.get_run("LIVE-1")["status"], self.runtime.get_run("LIVE-1")["reason_codes"]), ("escalated", ["no_final_reply", "read_only"]))

    def test_a_proposal_stored_but_not_processed_is_stepped_first(self):
        """Crash between propose and step: the queued turn is processed, the model is not asked for it again."""
        self.stub.answers += [GET_ORDER, REFUND, REPLY]
        model = self.model()
        self.runtime.start_case(CASE, live=True)
        view = self.runtime.driver_view("LIVE-1")
        proposal = model.next_turn("LIVE-1", view["request"], 0, None)
        self.runtime.propose("LIVE-1", proposal.tool, proposal.args)
        self.assertEqual((self.runtime.driver_view("LIVE-1")["queued"], self.runtime.get_run("LIVE-1")["counts"]["model_turns"]), (True, 0))
        drive(self.runtime, model, "LIVE-1")
        run = self.runtime.get_run("LIVE-1")
        self.assertEqual((run["status"], run["counts"]["model_turns"], len(run["writes"]), len(self.stub.requests)), ("resolved", 3, 1, 3))
        self.assertEqual(json.loads(self.results(1)[0]["content"])["outcome"], "ok", "the model got the result of the queued turn")

    def test_configuration(self):
        with self.assertRaises(ModelNotConfigured):
            ClaudeModel(POLICY, base_url="http://example.com")
        ClaudeModel(POLICY)
        plain = self.model(refusal_fallback=False, model="claude-haiku-5-5", effort="low")
        self.stub.answers.append(GET_ORDER)
        plain.next_turn("plain", REQUEST, 0, None)
        sent = self.stub.requests[-1]
        self.assertNotIn("anthropic-beta", sent["headers"])
        self.assertNotIn("fallbacks", sent["body"])
        self.assertEqual((sent["body"]["model"], sent["body"]["output_config"]), ("claude-haiku-5-5", {"effort": "low"}))
        with mock.patch.dict(os.environ, {"ANTHROPIC_API_KEY": "  "}), self.assertRaises(ModelNotConfigured) as caught:
            ClaudeModel(POLICY)
        self.assertEqual(caught.exception.code, "model_not_configured")

    def test_an_unprocessed_proposal_is_returned_again_without_asking(self):
        self.stub.answers.append(GET_ORDER)
        model = self.model()
        first = model.next_turn("LIVE-1", REQUEST, 0, None)
        again = model.next_turn("LIVE-1", REQUEST, 0, None)
        self.assertEqual((first, again), (Proposal("get_order", {"order_id": "ORD-2011"}),) * 2)
        self.assertEqual(len(self.stub.requests), 1)

    def test_conversation_resumes_after_approval_and_restart(self):
        store_dir = tempfile.TemporaryDirectory()
        self.addCleanup(store_dir.cleanup)
        path = Path(store_dir.name) / "live.db"
        big = message(tool_use("issue_refund", {"order_id": "ORD-2011", "amount_cents": 120000, "reason": "tripods"}))
        claim = {"tool": "issue_refund", "order_id": "ORD-2011", "amount_cents": 120000}

        store = Store(path)
        self.runtime = new_runtime(store=store)
        self.stub.answers.append(big)
        parked = run_live_case(self.runtime, self.model(sessions=store), CASE)
        self.assertEqual(parked["status"], "awaiting_approval")
        store.close()

        store = Store(path)
        self.addCleanup(store.close)
        runtime = new_runtime(store=store)
        runtime.approve("LIVE-1", "Elena Ruiz", "certificates attached")
        self.stub.answers.append(message(tool_use("send_reply", {"text": "Refunded 1,200.00 EUR.", "claims": [claim]}, "toolu_02")))
        drive(runtime, self.model(sessions=store), "LIVE-1")
        run = runtime.get_run("LIVE-1")
        self.assertEqual((run["status"], run["writes"]), ("resolved", [{"tool": "issue_refund", "target": "ORD-2011", "amount_cents": 120000}]))
        resumed = self.stub.requests[1]["body"]["messages"]
        self.assertEqual([m["role"] for m in resumed], ["user", "assistant", "user"])
        self.assertEqual(json.loads(resumed[2]["content"][0]["content"])["outcome"], "executed")


if __name__ == "__main__":
    unittest.main()

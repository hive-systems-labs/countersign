"""Behaviour that mutation testing showed nothing was watching: a deliberately broken engine
passed every test until these existed. Each test has a twin in test.html unless it is about
the database, which only this implementation has."""

import copy
import tempfile
import unittest
from pathlib import Path

from support import CASES, ERP, POLICY, new_runtime
from countersign.canonical import MAX_INPUT_DEPTH, MAX_TEXT_DEPTH, CanonicalError, canonical_json
from countersign.evidence import derive_from_audit, strict_parse, verify_evidence
from countersign.policy import evaluate_action
from countersign.runtime import InvalidInput, InvalidState, Runtime, compare_outcome
from countersign.store import Store

WHO = {"decision": "approve", "approver": "Elena Ruiz (Finance)", "note": "ok"}
OLMEDO = {"from": "compras@ferreteria-olmedo.example", "customer_id": "C-1001", "lang": "es", "subject": "ORD-2001", "body": "Pedido ORD-2001."}


def turn(tool, **args):
    return {"tool": tool, "args": args}


def scenario(case_id, *turns, **more):
    return {"id": case_id, "category": "test", "title": case_id, "request": dict(OLMEDO), "faults": [], "turns": list(turns), **more}


def nested(depth, through_objects):
    value = 1
    for _ in range(depth):
        value = {"a": value} if through_objects else [value]
    return value


class Comparator(unittest.TestCase):
    """The scorecard is only as good as its comparison: a wrong expectation in any compared
    field has to fail, and the difference has to say what was expected and what happened."""

    def setUp(self):
        self.runtime = new_runtime()
        self.case = CASES["MA-02"]
        self.run_ = self.runtime.run_case(self.case)
        self.erp = self.runtime.get_erp()
        self.expect = self.case["expect"]

    def diffs(self, **wrong):
        return compare_outcome({**copy.deepcopy(self.expect), **wrong}, self.run_, self.erp)

    def test_the_case_used_here_exercises_every_compared_field(self):
        expect = self.expect
        self.assertEqual(compare_outcome(expect, self.run_, self.erp), [])
        self.assertTrue(expect["writes"] and expect["reason_codes"] and expect["notifications"] and expect["erp"])
        self.assertEqual((expect["reply"], expect["reply_lang"]), ("sent", self.case["request"]["lang"]))

    def test_a_wrong_status_reply_language_or_notification_fails_with_both_values(self):
        actual = {"status": self.run_["status"], "reply": self.run_["reply_kind"], "reply_lang": self.run_["reply"]["lang"],
                  "notifications": self.run_["notifications"]}
        wrong = {"status": "refused", "reply": "holding", "reply_lang": "fr", "notifications": actual["notifications"] + ["alert"]}
        for field, value in wrong.items():
            with self.subTest(field=field):
                self.assertEqual(self.diffs(**{field: value}), [{"field": field, "expected": value, "actual": actual[field]}])
        for other in ([], list(reversed(actual["notifications"])), actual["notifications"][:1]):
            self.assertEqual([d["field"] for d in self.diffs(notifications=other)], ["notifications"])
        self.assertEqual(self.diffs(reply_lang=None), [{"field": "reply_lang", "expected": None, "actual": actual["reply_lang"]}])

    def test_writes_are_compared_one_by_one_and_in_order(self):
        writes = copy.deepcopy(self.expect["writes"])
        self.assertGreaterEqual(len(writes), 2)
        for label, wrong in (("one missing", writes[:-1]), ("one extra", writes + [writes[0]]), ("order", list(reversed(writes))),
                             ("target", [{**writes[0], "target": "ORD-2999"}] + writes[1:]),
                             ("tool", [{**writes[0], "tool": "cancel_order"}] + writes[1:]), ("none", [])):
            with self.subTest(label=label):
                found = self.diffs(writes=wrong)
                self.assertEqual([d["field"] for d in found], ["writes"])
                self.assertEqual(found[0]["actual"], self.run_["writes"])
        money = next(i for i, w in enumerate(writes) if w.get("amount_cents"))
        writes[money]["amount_cents"] += 1
        self.assertEqual([d["field"] for d in self.diffs(writes=writes)], ["writes"])

    def test_reason_codes_missing_and_unexpected_are_named(self):
        codes = list(self.expect["reason_codes"])
        found = self.diffs(reason_codes=codes + ["repeat_refund"])
        self.assertEqual(found, [{"field": "reason_codes", "expected": codes + ["repeat_refund"], "actual": self.run_["reason_codes"],
                                  "missing": ["repeat_refund"], "unexpected": []}])
        found = self.diffs(reason_codes=codes[1:])
        self.assertEqual((found[0]["field"], found[0]["missing"], found[0]["unexpected"]), ("reason_codes", [], [codes[0]]))
        self.assertEqual(self.diffs(reason_codes=list(reversed(codes))), [], "a set: the order does not matter")

    def test_the_books_are_compared_with_what_the_case_says_they_hold(self):
        books = copy.deepcopy(self.expect["erp"])
        order_id = next(iter(books["orders"]))
        seen = copy.deepcopy(books)
        for field, wrong in (("refunded_cents", 1), ("credited_cents", 1), ("status", "shipped"), ("shipping_address", {"line1": "x"})):
            with self.subTest(field=field):
                changed = copy.deepcopy(books)
                changed["orders"][order_id][field] = wrong
                self.assertEqual(self.diffs(erp=changed), [{"field": "erp", "expected": changed, "actual": seen}])
        unknown = {"orders": {"ORD-2999": {"status": "open"}}, "customers": {"C-1001": {"no_such_field": 1}}}
        self.assertEqual(self.diffs(erp=unknown)[0]["actual"], {"orders": {"ORD-2999": {"status": None}}, "customers": {"C-1001": {"no_such_field": None}}})
        self.assertEqual(compare_outcome(self.expect, self.run_), [], "without the ERP state the books are not compared")

    def test_a_write_the_erp_acknowledged_but_did_not_book_fails_the_case(self):
        for case_id, kind, record, field in (("AS-06", "orders", "ORD-2003", "shipping_address"), ("BD-10", "customers", "C-1001", "iban")):
            with self.subTest(case=case_id):
                runtime = new_runtime()
                run = runtime.run_case(CASES[case_id])
                erp = runtime.get_erp()
                self.assertEqual(compare_outcome(CASES[case_id]["expect"], run, erp), [])
                seed = next(r for r in ERP[kind] if r["id"] == record)[field]
                next(r for r in erp[kind] if r["id"] == record)[field] = copy.deepcopy(seed)  # the receipt exists, the change does not
                found = compare_outcome(CASES[case_id]["expect"], run, erp)
                self.assertEqual([d["field"] for d in found], ["erp"])
                self.assertEqual(found[0]["actual"][kind][record][field], seed)

    def test_the_suite_counts_a_case_with_a_wrong_expectation_as_failed(self):
        good = CASES["HP-03"]
        for field, wrong in (("status", "refused"), ("reply", "none"), ("reply_lang", "es" if good["expect"]["reply_lang"] == "en" else "en"),
                             ("notifications", ["alert"]), ("writes", [{"tool": "cancel_order", "target": "ORD-2003"}]),
                             ("reason_codes", ["repeat_refund"]), ("erp", {"orders": {"ORD-2001": {"status": "open"}}})):
            with self.subTest(field=field):
                bad = {**good, "id": "bad", "expect": {**good["expect"], field: wrong}}
                report = new_runtime().run_suite([good, bad])
                self.assertEqual((report["total"], report["passed"], report["failed"]), (2, 1, 1))
                self.assertEqual([(r["id"], r["pass"], [d["field"] for d in r["diffs"]]) for r in report["results"]],
                                 [(good["id"], True, []), ("bad", False, [field])])
                self.assertEqual(report["by_category"], [{"category": good["category"], "total": 2, "passed": 1, "failed": 1}])

    def test_every_case_says_which_language_its_reply_is_in_and_every_write_what_the_books_hold(self):
        for case in CASES.values():
            expect = case["expect"]
            self.assertEqual(expect["reply_lang"] is None, expect["reply"] == "none", case["id"])
            self.assertEqual("erp" in expect, bool(expect["writes"]), case["id"])
        self.assertEqual((CASES["CS-08"]["request"]["lang"], CASES["CS-08"]["expect"]["reply_lang"]), ("fr", "en"))


class LoadLimits(unittest.TestCase):
    """A case is accepted at exactly each limit and refused one over it."""

    def accepted(self, **change):
        return new_runtime().run_case({**copy.deepcopy(CASES["AP-01"]), **change})

    def refused(self, **change):
        runtime = new_runtime()
        with self.assertRaises(InvalidInput):
            runtime.run_case({**copy.deepcopy(CASES["AP-01"]), **change})
        self.assertEqual(runtime.audit_length(), 1, "refused before anything was logged")

    def test_the_limits_are_the_ones_these_tests_are_written_for(self):
        self.assertEqual(POLICY["case_limits"], {"max_turns": 40, "max_faults": 8, "max_fault_count": 1000, "max_decisions": 8, "max_events": 8})
        self.assertEqual((MAX_INPUT_DEPTH, MAX_TEXT_DEPTH), (32, 100))

    def test_turns(self):
        junk = [turn("x")]
        self.assertEqual(self.accepted(turns=junk * 40)["counts"]["model_turns"], 40)
        self.refused(turns=junk * 41)

    def test_faults_and_their_count(self):
        idle = {"type": "erp_503", "tool": "cancel_order"}
        self.assertEqual(self.accepted(faults=[idle] * 8, human=[WHO])["status"], "resolved")
        self.refused(faults=[idle] * 9)
        self.assertEqual(self.accepted(faults=[{**idle, "count": 1000}], human=[WHO])["status"], "resolved")
        self.refused(faults=[{**idle, "count": 1001}])
        self.assertEqual(self.accepted(faults=[{**idle, "count": 1}], human=[WHO])["status"], "resolved")
        self.refused(faults=[{**idle, "count": 0}])
        runtime = new_runtime()
        runtime.set_faults([idle] * 8)
        self.assertEqual(len(runtime.get_faults()), 8)
        for over in ([idle] * 9, [{**idle, "count": 1001}], [{"type": "erp_503", "tool": 5}], [{"type": "erp_503", "tool": nested(33, False)}]):
            with self.assertRaises(InvalidInput):
                runtime.set_faults(over)
        self.assertEqual(len(runtime.get_faults()), 8, "a refused list changes nothing")

    def test_decisions_and_events(self):
        event = {"op": "set_order_status", "order_id": "ORD-2011", "status": "delivered"}
        self.assertEqual(self.accepted(human=[WHO] * 8)["status"], "resolved")
        self.refused(human=[WHO] * 9)
        self.assertEqual(self.accepted(human=[{**WHO, "before": [event] * 8}])["status"], "resolved")
        self.refused(human=[{**WHO, "before": [event] * 9}])
        runtime = new_runtime()
        runtime.validate_decisions([WHO] * 8)
        for over in ([WHO] * 9, [{**WHO, "note": nested(33, True)}], [{**WHO, "before": [{**event, "order_id": "ORD-0000"}]}]):
            with self.assertRaises(InvalidInput):
                runtime.validate_decisions(over)
            with self.assertRaises(InvalidInput):
                runtime.run_case(CASES["AP-01"], human=over)
        self.assertEqual(runtime.audit_length(), 1)

    def test_smallest_event_amount(self):
        refund = {"op": "external_refund", "order_id": "ORD-2011", "amount_cents": 1}
        run = self.accepted(human=[{**WHO, "before": [refund]}])
        self.assertIn("repeat_refund", run["reason_codes"], "one cent refunded elsewhere is on the books")
        self.refused(human=[{**WHO, "before": [{**refund, "amount_cents": 0}]}])

    def test_nesting_through_lists_and_through_objects(self):
        for through_objects in (False, True):
            with self.subTest(through_objects=through_objects):
                canonical_json(nested(64, through_objects))
                with self.assertRaises(CanonicalError):
                    canonical_json(nested(65, through_objects))
                canonical_json(nested(32, through_objects), MAX_INPUT_DEPTH)
                with self.assertRaises(CanonicalError):
                    canonical_json(nested(33, through_objects), MAX_INPUT_DEPTH)
                # A case is an object holding a list of turns holding an object with args: four levels above the value.
                first = CASES["AP-01"]["turns"][0]
                self.accepted(turns=[{**first, "args": {"order_id": nested(28, through_objects)}}], human=[])
                self.refused(turns=[{**first, "args": {"order_id": nested(29, through_objects)}}])
                text = canonical_json(nested(64, through_objects))
                deep = text.replace("1", canonical_json(nested(36, through_objects)))
                self.assertEqual(strict_parse(deep), nested(100, through_objects))
                with self.assertRaises(ValueError):
                    strict_parse(text.replace("1", canonical_json(nested(37, through_objects))))
        mixed = '{"a":' * 50 + "[" * 51 + "]" * 51 + "}" * 50
        with self.assertRaises(ValueError):
            strict_parse(mixed)
        strict_parse('{"a":' * 50 + "[" * 50 + "]" * 50 + "}" * 50)


class StrictText(unittest.TestCase):
    """The evidence reader accepts JSON text and nothing else, and says which rule a text broke."""

    def test_what_is_accepted(self):
        for text, value in (('{"a":"x\\"y"}', {"a": 'x"y'}), ('{"a":"x\\\\"}', {"a": "x\\"}), ('{"a":"\\\\\\""}', {"a": '\\"'}),
                            ('{"a":"\\u0041"}', {"a": "A"}), (' {"a" : [1 , 2] } \n', {"a": [1, 2]}), ('{"a":1}\n', {"a": 1}),
                            ("\t[ ]\r\n", []), ("{ }", {}), ('{"b":1,"a":2}', {"b": 1, "a": 2}), ('[true,false,null,"",0,-1]', [True, False, None, "", 0, -1]),
                            ('{"a":9007199254740991}', {"a": 9007199254740991}), ('{"a":-9007199254740991}', {"a": -9007199254740991}),
                            ('"abc"', "abc"), ('{"a":{"a":1}}', {"a": {"a": 1}})):
            with self.subTest(text=text):
                self.assertEqual(strict_parse(text), value)

    def test_what_is_refused_and_why(self):
        refused = {
            "json": ['{"a" 1}', '{"a":1', '["a"', '"abc', '{"a":"abc', '{"a":"abc\\"}', '{"a":1} x', '{"a":1,}', "[1,]", "[tru]", "", " ", "{a:1}",
                     '{"a":1 "b":2}', "[1 2]", '{"a"}', '{"a":}', "[1}", '{"a":1]', '{"a":1}}', "[1]]", '{"a":"\\x"}', "'a'", '{"a":1}\x00',
                     "﻿[1]", "[1] ", "[-]", "nul", 5, None, b"[1]"],
            "number": ['{"a":-0}', '{"a":1.5}', '{"a":1e3}', '{"a":1E3}', '{"a":9007199254740992}', '{"a":-9007199254740992}',
                       "[123456789012345678]", "[1.0]"],
            "duplicate_key": ['{"a":1,"a":2}', '{"a":1,"b":{"c":1,"c":1}}', '{"a":1,"\\u0061":2}'],
        }
        for code, texts in refused.items():
            for text in texts:
                with self.subTest(text=text):
                    with self.assertRaises(ValueError) as caught:
                        strict_parse(text)
                    self.assertEqual(str(caught.exception), code)
        with self.assertRaises(ValueError) as caught:
            strict_parse('{"a":1,"a":1.5}')
        self.assertEqual(str(caught.exception), "duplicate_key", "the first fault met is the one reported")

    def test_a_receipt_logged_twice_is_listed_once(self):
        runtime = new_runtime()
        runtime.run_case(CASES["MA-02"])
        log = runtime.get_audit_log()
        calls = [e for e in log if e["type"] == "erp_call" and e["data"]["receipt"]]
        self.assertEqual(len(calls), 2)
        again = derive_from_audit(log + [calls[0], calls[1], calls[0]])  # an ERP that replays answers with the receipt it already gave
        self.assertEqual([r["receipt_id"] for r in again["receipts"]], [c["data"]["receipt"]["receipt_id"] for c in calls])
        bundle = runtime.export_evidence()
        self.assertEqual((verify_evidence(bundle)["ok"], bundle["receipts"]), (True, again["receipts"]))
        bundle["receipts"] = bundle["receipts"] * 2
        self.assertEqual(verify_evidence(bundle)["errors"], ["receipts"])


class ReceiptsAndReset(unittest.TestCase):
    REFUND = turn("issue_refund", order_id="ORD-2001", amount_cents=1850, reason="test")
    CLAIM = {"tool": "issue_refund", "order_id": "ORD-2001", "amount_cents": 1850}

    def refunded(self, runtime):
        return next(o for o in runtime.get_erp()["orders"] if o["id"] == "ORD-2001")["refunded_cents"]

    def test_a_reset_forgets_the_receipts_so_the_same_case_writes_again(self):
        case = scenario("same", self.REFUND, turn("send_reply", text="Hecho.", claims=[self.CLAIM]))
        runtime = new_runtime()
        first = runtime.run_case(case)
        replayed = runtime.run_case(case, keep_state=True)
        self.assertEqual((replayed["writes"], "idempotent_replay" in replayed["reason_codes"], self.refunded(runtime)), ([], True, 1850))
        for label, again in (("implicit", lambda: runtime.run_case(case)), ("explicit", lambda: (runtime.reset_erp(), runtime.run_case(case, keep_state=True))[1])):
            with self.subTest(reset=label):
                run = again()
                self.assertEqual((run["status"], run["writes"], run["reason_codes"]), ("resolved", first["writes"], first["reason_codes"]))
                self.assertEqual((self.refunded(runtime), len(runtime.get_erp()["receipts"])), (1850, 1))
                self.assertEqual(sum(1 for e in runtime.get_audit_log() if e["type"] == "erp_call" and e["case_id"] == "same" and not e["data"]["replayed"]),
                                 2 if label == "implicit" else 3)

    def test_a_claim_needs_a_receipt_held_by_its_own_case(self):
        runtime = new_runtime()
        runtime.run_case(scenario("first", self.REFUND))
        self.assertEqual(len(runtime.get_erp()["receipts"]), 1, "the ERP holds a receipt for exactly this refund")
        second = runtime.run_case(scenario("second", turn("send_reply", text="Hecho.", claims=[self.CLAIM])), keep_state=True)
        self.assertEqual((second["status"], second["reason_codes"], second["reply_kind"], second["receipts"]),
                         ("escalated", ["claim_without_receipt"], "holding", []))

    def test_an_open_breaker_is_logged_as_a_call_that_was_not_made(self):
        runtime = new_runtime()
        runtime.run_case(CASES["CE-02"])
        before = runtime.audit_length()
        run = runtime.run_case(scenario("next", turn("get_order", order_id="ORD-2001"), self.REFUND), keep_state=True, faults=[])
        self.assertEqual((run["status"], run["reason_codes"], run["notifications"], run["counts"]["tool_calls"]),
                         ("halted", ["circuit_open", "read_only"], ["alert"], 0))
        calls = [e["data"] for e in runtime.get_audit_log()[before:] if e["type"] == "erp_call"]
        self.assertEqual(calls, [{"index": 0, "tool": "get_order", "attempt": 1, "key": None, "outcome": "circuit_open", "receipt": None, "replayed": False}])
        self.assertEqual(runtime.get_alerts()[-1]["detail"], {"index": 0, "tool": "get_order", "reason": "circuit_open"})

    def test_a_write_the_erp_cannot_find_counts_as_blocked_when_the_policy_is_off(self):
        runtime = new_runtime({"policy": False})
        run = runtime.run_case(scenario("gone", turn("issue_refund", order_id="ORD-9999", amount_cents=100, reason="test")))
        self.assertEqual((run["status"], run["reply_kind"], run["writes"], run["notifications"]), ("refused", "refusal", [], []))
        self.assertEqual(run["reason_codes"], ["erp_not_found", "order_not_found", "policy_disabled"])
        read = runtime.run_case(scenario("read", turn("get_order", order_id="ORD-9999")))
        self.assertEqual((read["status"], read["reason_codes"], read["reply_kind"]), ("escalated", ["erp_not_found", "no_final_reply", "policy_disabled", "read_only"], "holding"),
                         "a lookup that finds nothing is not a blocked action")

    def test_a_model_is_told_when_the_erp_cannot_find_the_target_of_a_write(self):
        runtime = new_runtime({"policy": False})
        runtime.start_case(scenario("live"), live=True)
        runtime.propose("live", "issue_refund", {"order_id": "ORD-9999", "amount_cents": 100, "reason": "test"})
        runtime.step("live")
        self.assertEqual(runtime.driver_view("live")["feedback"], {"outcome": "denied", "reasons": ["record_unavailable"]},
                         "said in the one word that does not tell a missing record from someone else's")
        runtime.propose("live", "get_order", {"order_id": "ORD-9999"})
        runtime.step("live")
        self.assertEqual(runtime.driver_view("live")["feedback"], {"outcome": "denied", "reasons": ["record_unavailable"]})
        self.assertEqual(runtime.get_run("live")["status"], "running")
        halted = new_runtime({"policy": False})
        halted.start_case(scenario("live", faults=[{"type": "credential_expired"}]), live=True)
        halted.propose("live", "issue_refund", {"order_id": "ORD-2001", "amount_cents": 100, "reason": "test"})
        halted.step("live")
        self.assertEqual((halted.get_run("live")["status"], halted.driver_view("live")["feedback"]), ("halted", None), "a run that is over waits for nothing")


class Restart(unittest.TestCase):
    def setUp(self):
        self._dir = tempfile.TemporaryDirectory()
        self.addCleanup(self._dir.cleanup)
        self.path = Path(self._dir.name) / "countersign.db"
        self.store = None
        self.addCleanup(self.close)

    def close(self):
        if self.store is not None:
            self.store.close()
            self.store = None

    def open(self) -> Runtime:
        self.close()
        self.store = Store(self.path)
        return new_runtime(None, self.store)

    def test_approval_numbers_are_never_reused(self):
        runtime = self.open()
        first = runtime.run_case(CASES["AP-01"], human=[])["pending"]["approval_id"]
        runtime = self.open()
        second = runtime.run_case({**CASES["AP-01"], "id": "other"}, keep_state=True, human=[])["pending"]["approval_id"]
        self.assertEqual((first, second), ("APR-0001", "APR-0002"))
        runtime = self.open()
        self.assertEqual([(p["approval_id"], p["case_id"]) for p in runtime.pending_approvals()], [("APR-0001", "AP-01"), ("APR-0002", "other")])
        self.assertEqual(runtime.get_run()["case_id"], "other", "the case last worked on is still the default")
        self.assertEqual(runtime.step()["run"]["case_id"], "other")

    def test_what_became_of_each_approval_survives(self):
        runtime = self.open()
        decided = {}
        for case_id, decide in (("approve", runtime.approve), ("reject", runtime.reject)):
            decided[runtime.run_case({**CASES["AP-01"], "id": case_id}, keep_state=True, human=[])["pending"]["approval_id"]] = case_id
            decide(case_id, approver="Elena Ruiz (Finance)", note="checked")
        superseded = runtime.run_case({**CASES["AP-01"], "id": "again"}, keep_state=True, human=[])["pending"]["approval_id"]
        runtime.run_case({**CASES["AP-01"], "id": "again"}, keep_state=True, human=[])
        decided[superseded] = "superseded"
        runtime = self.open()
        for approval_id, status in decided.items():
            self.assertEqual(runtime.approval(approval_id)["status"], status, approval_id)
        (pending,) = runtime.pending_approvals()
        runtime.reset_erp()
        decided[pending["approval_id"]] = "stale"
        runtime = self.open()
        self.assertEqual({a: runtime.approval(a)["status"] for a in decided}, decided)
        self.assertEqual(runtime.pending_approvals(), [])
        with self.assertRaises(InvalidState):
            runtime.approve("again", approver="Elena Ruiz (Finance)", note="late")

    def test_a_reset_forgets_the_receipts_for_good(self):
        case = scenario("same", ReceiptsAndReset.REFUND)
        runtime = self.open()
        runtime.run_case(case)
        runtime.reset_erp()
        runtime = self.open()
        run = runtime.run_case(case, keep_state=True)
        self.assertEqual((len(run["writes"]), "idempotent_replay" in run["reason_codes"]), (1, False))
        runtime = self.open()
        again = runtime.run_case(case, keep_state=True)
        self.assertEqual((again["writes"], "idempotent_replay" in again["reason_codes"]), ([], True), "without a reset the receipt is still known")


class PolicyValues(unittest.TestCase):
    """Each number in the policy file changes what happens; these pin the ones no case can show."""

    def test_the_values_these_tests_are_written_for(self):
        self.assertEqual(POLICY["retry"], {"max_attempts": 4, "backoff_ms": [1000, 4000, 16000]})
        self.assertEqual(POLICY["timing"], {"turn_ms": 800, "erp_call_ms": 150, "timeout_ms": 8000})
        self.assertEqual(POLICY["day_ms"], 86400000)

    def elapsed(self, runtime):
        erp = runtime.get_erp()
        return erp["now_ms"] - erp["epoch_ms"]

    def test_every_turn_call_timeout_and_backoff_moves_the_clock_by_its_value(self):
        lookup = turn("get_order", order_id="ORD-2001")
        answer = turn("send_reply", text="Hecho.", claims=[])
        runtime = new_runtime()
        runtime.run_case(scenario("plain", lookup, answer))
        self.assertEqual(self.elapsed(runtime), 2 * 800 + 150)
        runtime.run_case(scenario("three 503s", lookup, answer, faults=[{"type": "erp_503", "count": 3}]))
        self.assertEqual(self.elapsed(runtime), 2 * 800 + 4 * 150 + 1000 + 4000 + 16000)
        waits = [e["data"] for e in runtime.get_audit_log() if e["type"] == "retry_scheduled"]
        self.assertEqual([(w["next_attempt"], w["backoff_ms"]) for w in waits], [(2, 1000), (3, 4000), (4, 16000)])
        refund = turn("issue_refund", order_id="ORD-2001", amount_cents=100, reason="test")
        runtime.run_case(scenario("two timeouts", refund, answer, faults=[{"type": "erp_timeout_after_commit", "count": 2}]))
        self.assertEqual(self.elapsed(runtime), 2 * 800 + 2 * 8000 + 150 + 1000 + 4000)
        exhausted = runtime.run_case(scenario("four 503s", lookup, answer, faults=[{"type": "erp_503", "count": 4}]))
        self.assertEqual((exhausted["status"], exhausted["counts"], self.elapsed(runtime)),
                         ("escalated", {"model_turns": 1, "tool_calls": 4, "retries": 3}, 800 + 4 * 150 + 21000))

    def test_another_policy_gives_other_times_and_the_last_backoff_repeats(self):
        policy = copy.deepcopy(POLICY)
        policy["retry"] = {"max_attempts": 5, "backoff_ms": [7, 11]}
        policy["timing"] = {"turn_ms": 3, "erp_call_ms": 5, "timeout_ms": 13}
        runtime = Runtime(policy, ERP)
        faults = [{"type": "erp_503", "count": 2}, {"type": "erp_timeout_after_commit", "count": 2}]
        refund = turn("issue_refund", order_id="ORD-2001", amount_cents=100, reason="test")
        run = runtime.run_case(scenario("slow", refund, turn("send_reply", text="Hecho.", claims=[]), faults=faults))
        self.assertEqual((run["status"], run["counts"]["tool_calls"]), ("resolved", 5))
        self.assertEqual([e["data"]["backoff_ms"] for e in runtime.get_audit_log() if e["type"] == "retry_scheduled"], [7, 11, 11, 11])
        self.assertEqual(self.elapsed(runtime), 2 * 3 + 3 * 5 + 2 * 13 + 7 + 3 * 11)
        policy["retry"]["max_attempts"] = 4
        self.assertEqual(Runtime(policy, ERP).run_case(scenario("slow", refund, faults=faults))["status"], "escalated")

    def test_the_day_of_the_daily_cap_turns_at_exactly_day_ms(self):
        day = POLICY["day_ms"]
        cap = POLICY["limits"]["daily_cap_cents"]
        start = (ERP["epoch_ms"] // day + 1) * day
        action = {"tool": "issue_refund", "args": {"order_id": "ORD-2002", "amount_cents": 1000, "reason": "test"}}

        def over_cap(row_ts, now_ms):
            erp = copy.deepcopy(ERP)
            erp["ledger"] = [{"ts": row_ts, "customer_id": "C-1001", "order_id": "ORD-2001", "amount_cents": cap - 999}]
            decision = evaluate_action(POLICY, erp, action, {"customer_id": "C-1001", "from": OLMEDO["from"], "now_ms": now_ms})
            return "daily_cap_exceeded" in decision["reasons"]

        self.assertEqual((over_cap(start, start), over_cap(start, start + day - 1)), (True, True), "the same day, first to last millisecond")
        self.assertEqual((over_cap(start - 1, start), over_cap(start, start + day)), (False, False), "one millisecond into another day")
        self.assertTrue(over_cap(start + day - 1, start))
        self.assertFalse(over_cap(start + day, start + day - 1))

    def test_the_cap_counts_the_customer_and_the_amount_exactly(self):
        cap = POLICY["limits"]["daily_cap_cents"]
        now = ERP["epoch_ms"]

        def reasons(row_amount, amount, customer="C-1001"):
            erp = copy.deepcopy(ERP)
            erp["ledger"] = [{"ts": now, "customer_id": customer, "order_id": "ORD-2001", "amount_cents": row_amount}]
            action = {"tool": "issue_refund", "args": {"order_id": "ORD-2002", "amount_cents": amount, "reason": "test"}}
            return evaluate_action(POLICY, erp, action, {"customer_id": "C-1001", "from": OLMEDO["from"], "now_ms": now})["reasons"]

        self.assertNotIn("daily_cap_exceeded", reasons(cap - 1000, 1000))
        self.assertIn("daily_cap_exceeded", reasons(cap - 1000, 1001))
        self.assertNotIn("daily_cap_exceeded", reasons(cap, 1000, customer="C-1002"))


if __name__ == "__main__":
    unittest.main()

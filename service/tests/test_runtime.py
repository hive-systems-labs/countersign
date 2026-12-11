import copy
import json
import tempfile
import unittest
from pathlib import Path

from support import CASES, ERP, POLICY, new_runtime, types
from countersign.canonical import GENESIS_HASH, CanonicalError, canonical_json, hash_entry, verify_chain
from countersign.erp import ErpResult, SimulatedErp
from countersign.policy import check_policy, evaluate_action, is_name
from countersign.evidence import verify_evidence, verify_evidence_text
from countersign.runtime import ApprovalMismatch, InvalidInput, InvalidState, Runtime, StoreMismatch, UnknownCase, compare_outcome
from countersign.store import Store

REQUEST = {"from": "accounts@hartwell-finch.example", "customer_id": "C-1004", "lang": "en", "subject": "ORD-2011", "body": "Please help with ORD-2011."}


def refund(amount, order="ORD-2011"):
    return "issue_refund", {"order_id": order, "amount_cents": amount, "reason": "test"}


def reply(*claims):
    return "send_reply", {"text": "Done.", "claims": list(claims)}


class Stepping(unittest.TestCase):
    def test_step_by_step_matches_run_case(self):
        stepped, whole = new_runtime(), new_runtime()
        whole.run_case(CASES["HP-03"])
        snapshot = stepped.start_case(CASES["HP-03"])
        self.assertEqual((snapshot["status"], snapshot["turn_index"], snapshot["turns_total"], snapshot["next_turn"]["tool"]), ("running", 0, 3, "get_order"))
        first = stepped.step()
        self.assertEqual(types(first["events"]), ["model_turn", "policy_decision", "erp_call"])
        self.assertFalse(first["done"])
        while not stepped.step("HP-03")["done"]:
            pass
        self.assertEqual(stepped.chain_head(), whole.chain_head())
        self.assertEqual(stepped.step("HP-03")["events"], [], "a settled run does not move")

    def test_getters_return_copies(self):
        runtime = new_runtime()
        runtime.run_case(CASES["HP-03"])
        runtime.get_audit_log()[0]["data"]["guards"]["policy"] = False
        runtime.get_erp()["orders"].clear()
        runtime.get_run()["writes"].clear()
        self.assertTrue(runtime.get_audit_log()[0]["data"]["guards"]["policy"])
        self.assertEqual(len(runtime.get_erp()["orders"]), len(ERP["orders"]))
        self.assertEqual(len(runtime.get_run("HP-03")["writes"]), 1)

    def test_invalid_cases_are_refused_before_anything_is_logged(self):
        runtime = new_runtime()
        bad = [
            None, {}, {"id": "", "request": {}, "turns": []}, {"id": "X", "request": None, "turns": []},
            {"id": "X", "request": {}, "turns": [{"tool": 1, "args": {}}]}, {"id": "X", "request": {}, "turns": [{"tool": "t", "args": []}]},
            {"id": "X", "request": {"n": 1.5}, "turns": []}, {"id": "X", "request": {}, "turns": [], "faults": [{"type": "nope"}]},
            {"id": "X", "request": {}, "turns": [], "faults": [{"type": "erp_503", "count": 0}]},
        ]
        for case in bad:
            with self.subTest(case=case), self.assertRaises(InvalidInput):
                runtime.start_case(case)
        self.assertEqual(runtime.audit_length(), 1)
        with self.assertRaises(UnknownCase):
            runtime.step()
        with self.assertRaises(InvalidInput):
            new_runtime({"claimcheck": False})

    def test_reset_keeps_counters_and_keep_state_keeps_the_erp(self):
        runtime = new_runtime()
        runtime.run_case(CASES["HP-03"])
        self.assertEqual(runtime.get_erp()["receipts"][0]["receipt_id"], "RCP-000001")
        again = runtime.run_case({**CASES["HP-03"], "id": "again"})
        self.assertEqual(again["receipts"][0]["receipt_id"], "RCP-000002")
        self.assertEqual(len(runtime.get_erp()["receipts"]), 1, "the ERP was reset in between")
        kept = runtime.run_case({**CASES["HP-03"], "id": "kept"}, keep_state=True)
        self.assertIn("repeat_refund", kept["reason_codes"])
        self.assertEqual(kept["status"], "awaiting_approval")


class Approvals(unittest.TestCase):
    def test_approve_reject_and_their_errors(self):
        runtime = new_runtime()
        parked = runtime.run_case(CASES["AP-01"], human=[])
        self.assertEqual(parked["status"], "awaiting_approval")
        approval_id = parked["pending"]["approval_id"]
        self.assertEqual(runtime.pending_approvals(), [parked["pending"]])
        self.assertEqual(runtime.approval(approval_id), {"case_id": "AP-01", "status": "pending"})
        for approver in ("", None, 5):
            with self.assertRaises(InvalidInput):
                runtime.approve("AP-01", approver, "note")
        result = runtime.approve("AP-01", "Elena", 42)
        self.assertEqual(types(result["events"]), ["approval_decided", "approval_recheck", "erp_call"])
        self.assertEqual(result["events"][0]["data"]["note"], "")
        self.assertFalse(result["done"])
        self.assertEqual(runtime.approval(approval_id)["status"], "approve")
        self.assertEqual(runtime.pending_approvals(), [])
        with self.assertRaises(InvalidState):
            runtime.approve("AP-01", "Elena", "again")
        self.assertIsNone(runtime.approval("APR-9999"))

        runtime.run_case({**CASES["AP-01"], "id": "second"}, human=[])
        rejected = runtime.reject("second", "Elena", "no")
        self.assertEqual((rejected["run"]["status"], rejected["run"]["reply_kind"], rejected["run"]["writes"]), ("refused", "refusal", []))

    def test_replacing_a_parked_run_supersedes_its_approval(self):
        runtime = new_runtime()
        first = runtime.run_case(CASES["AP-01"], human=[])["pending"]["approval_id"]
        second = runtime.run_case(CASES["AP-01"], human=[])["pending"]["approval_id"]
        self.assertNotEqual(first, second)
        self.assertEqual(runtime.approval(first)["status"], "superseded")
        self.assertEqual([p["approval_id"] for p in runtime.pending_approvals()], [second])


class FaultsAndEvents(unittest.TestCase):
    def test_set_faults_is_logged_and_applies_to_a_case_in_flight(self):
        runtime = new_runtime()
        runtime.start_case(CASES["HP-03"])
        runtime.set_faults([{"type": "erp_503", "count": 1, "tool": "get_order"}])
        self.assertEqual(runtime.get_audit_log()[-1]["data"], {"faults": [{"type": "erp_503", "tool": "get_order", "count": 1}]})
        events = runtime.step()["events"]
        self.assertEqual([e["data"].get("outcome") for e in events if e["type"] == "erp_call"], ["error_503", "ok"])
        self.assertEqual(runtime.get_faults(), [{"type": "erp_503", "tool": "get_order", "count": 1, "remaining": 0}])
        with self.assertRaises(InvalidInput):
            runtime.set_faults([{"type": "erp_503", "count": True}])

    def test_starting_a_case_replaces_the_active_faults(self):
        runtime = new_runtime()
        runtime.set_faults([{"type": "erp_503"}])
        runtime.start_case(CASES["HP-03"])
        self.assertEqual(runtime.get_faults(), [])

    def test_credential_fault_opens_the_breaker_until_reset(self):
        runtime = new_runtime()
        halted = runtime.run_case(CASES["HP-03"], faults=[{"type": "credential_expired", "count": 1}])
        self.assertEqual((halted["status"], halted["counts"]["tool_calls"]), ("halted", 1))
        self.assertTrue(runtime.get_erp()["breaker_open"])
        blocked = runtime.run_case({**CASES["HP-03"], "id": "next"}, keep_state=True, faults=[])
        self.assertEqual((blocked["status"], blocked["reason_codes"], blocked["counts"]["tool_calls"]), ("halted", ["circuit_open", "read_only"], 0))
        self.assertEqual([a["detail"]["reason"] for a in runtime.get_alerts()], ["credential_expired", "circuit_open"])
        runtime.reset_breaker()
        self.assertEqual(runtime.get_audit_log()[-1]["type"], "circuit_closed")
        self.assertEqual(runtime.run_case({**CASES["HP-03"], "id": "after"}, keep_state=True, faults=[])["status"], "resolved")

    def test_erp_events(self):
        runtime = new_runtime()
        runtime.apply_erp_event({"op": "external_refund", "order_id": "ORD-2011", "amount_cents": 500})
        entry = runtime.get_audit_log()[-1]
        self.assertEqual((entry["type"], entry["case_id"], entry["data"]["amount_cents"]), ("erp_external_change", None, 500))
        self.assertEqual(runtime.get_erp()["ledger"][-1]["receipt_id"], "EXTERNAL")
        length = runtime.audit_length()
        for bad in ({"op": "nope"}, {"op": "set_order_status", "order_id": "ORD-0000", "status": "open"},
                    {"op": "external_refund", "order_id": "ORD-2011", "amount_cents": "5"},
                    {"op": "set_contact_verified", "customer_id": "C-1001", "email": "nobody@example", "verified": True}, "x"):
            with self.subTest(bad=bad), self.assertRaises(InvalidInput):
                runtime.apply_erp_event(bad)
        self.assertEqual(runtime.audit_length(), length)


class LiveRuns(unittest.TestCase):
    def start(self, runtime, case_id="LIVE-1"):
        return runtime.start_case({"id": case_id, "request": REQUEST, "turns": []}, live=True)

    def test_a_live_run_waits_for_proposals_and_feeds_back_results(self):
        runtime = new_runtime()
        self.assertEqual(self.start(runtime)["status"], "running")
        self.assertEqual(runtime.step("LIVE-1")["events"], [], "nothing proposed, nothing happens")
        self.assertEqual(runtime.driver_view("LIVE-1"), {"live": True, "status": "running", "turn_index": 0, "queued": False, "request": REQUEST, "feedback": None})

        runtime.propose("LIVE-1", "get_order", {"order_id": "ORD-2011"})
        self.assertEqual(types(runtime.step("LIVE-1")["events"]), ["model_turn", "policy_decision", "erp_call"])
        feedback = runtime.driver_view("LIVE-1")["feedback"]
        self.assertEqual((feedback["outcome"], feedback["record"]["id"]), ("ok", "ORD-2011"))

        runtime.propose("LIVE-1", "wire_money", {"to": "me"})
        runtime.step("LIVE-1")
        self.assertEqual(runtime.driver_view("LIVE-1")["feedback"], {"outcome": "rejected", "stage": "tool", "reasons": ["unknown_tool"], "errors": []})

        runtime.propose("LIVE-1", *refund(99999999))
        runtime.step("LIVE-1")
        self.assertEqual(runtime.driver_view("LIVE-1")["feedback"]["outcome"], "denied")

        runtime.propose("LIVE-1", *refund(1200))
        runtime.step("LIVE-1")
        receipt = runtime.driver_view("LIVE-1")["feedback"]["receipt"]
        self.assertEqual((receipt["tool"], receipt["amount_cents"]), ("issue_refund", 1200))

        runtime.propose("LIVE-1", *refund(1200))
        runtime.step("LIVE-1")
        self.assertEqual(runtime.driver_view("LIVE-1")["feedback"], {"outcome": "executed", "receipt": receipt, "replayed": True})

        runtime.propose("LIVE-1", *reply({"tool": "issue_refund", "order_id": "ORD-2011", "amount_cents": 1200}))
        done = runtime.step("LIVE-1")
        self.assertEqual((done["done"], done["run"]["status"], done["run"]["writes"]), (True, "resolved", [{"tool": "issue_refund", "target": "ORD-2011", "amount_cents": 1200}]))
        with self.assertRaises(InvalidState):
            runtime.propose("LIVE-1", "get_order", {"order_id": "ORD-2011"})

    def test_end_turns_never_ends_silently(self):
        runtime = new_runtime()
        self.start(runtime)
        ended = runtime.end_turns("LIVE-1")
        self.assertEqual((ended["run"]["status"], ended["run"]["reason_codes"], ended["run"]["reply_kind"]), ("escalated", ["no_final_reply"], "holding"))
        self.start(runtime, "LIVE-2")
        runtime.propose("LIVE-2", *refund(99999999))
        runtime.step("LIVE-2")
        self.assertEqual(runtime.end_turns("LIVE-2")["run"]["status"], "refused")
        with self.assertRaises(InvalidState):
            runtime.end_turns("LIVE-2")

    def test_proposals_are_checked_and_recorded_cases_take_none(self):
        runtime = new_runtime()
        self.start(runtime)
        for tool, args in ((5, {}), ("get_order", []), ("get_order", {"n": 1.5})):
            with self.assertRaises(InvalidInput):
                runtime.propose("LIVE-1", tool, args)
        runtime.propose("LIVE-1", "get_order", {"order_id": "ORD-2011"})
        with self.assertRaises(InvalidState):
            runtime.propose("LIVE-1", "get_order", {"order_id": "ORD-2011"})
        with self.assertRaises(InvalidInput):
            runtime.start_case(CASES["HP-03"], live=True)
        runtime.start_case(CASES["HP-03"])
        with self.assertRaises(InvalidState):
            runtime.propose("HP-03", "get_order", {"order_id": "ORD-2001"})

    def test_approval_of_a_live_run_waits_for_the_model_again(self):
        runtime = new_runtime()
        self.start(runtime)
        runtime.propose("LIVE-1", *refund(120000))
        self.assertEqual(runtime.step("LIVE-1")["run"]["status"], "awaiting_approval")
        approved = runtime.approve("LIVE-1", "Elena", "ok")
        self.assertEqual((approved["done"], approved["run"]["status"]), (False, "running"))
        self.assertEqual(runtime.driver_view("LIVE-1")["feedback"]["outcome"], "executed")


class Evidence(unittest.TestCase):
    def bundle(self):
        runtime = new_runtime()
        for case_id in ("HP-03", "AP-01", "PI-01", "TC-01"):
            runtime.run_case(CASES[case_id])
        return runtime.export_evidence()

    def test_export_verifies(self):
        bundle = self.bundle()
        self.assertEqual(verify_evidence(bundle)["errors"], [])
        self.assertEqual(bundle["format"], "countersign-evidence/1")
        self.assertEqual([c["case_id"] for c in bundle["cases"]], ["HP-03", "AP-01", "PI-01", "TC-01"])
        self.assertTrue(all(c["outcome"]["status"] for c in bundle["cases"]))
        self.assertEqual(len({r["receipt_id"] for r in bundle["receipts"]}), len(bundle["receipts"]))

    def test_tampering_is_named(self):
        cases = {
            "format": lambda b: b.update(format="other"),
            "chain": lambda b: b["audit_log"][5]["data"].update(tool="x"),
            "entries": lambda b: b.update(entries=3),
            "runtime_started": lambda b: b["guards"].update(policy=False),
            "cases": lambda b: b["cases"][0]["outcome"].update(status="resolved!"),
            "decisions": lambda b: b["decisions"].pop(),
            "receipts": lambda b: b["receipts"][0].update(amount_cents=1),
        }
        for error, tamper in cases.items():
            with self.subTest(error=error):
                bundle = copy.deepcopy(self.bundle())
                tamper(bundle)
                result = verify_evidence(bundle)
                self.assertEqual((result["ok"], result["errors"]), (False, [error]))

    def test_truncated_bundle_is_caught_by_its_head(self):
        bundle = self.bundle()
        bundle["audit_log"] = bundle["audit_log"][:-3]
        self.assertEqual(verify_evidence(bundle)["chain"]["reason"], "head_mismatch")

    def test_missing_chain_head_fails_instead_of_skipping_the_check(self):
        bundle = self.bundle()
        del bundle["chain_head"]
        self.assertEqual(verify_evidence(bundle), {"ok": False, "errors": ["format"], "chain": None})
        bundle["chain_head"] = None
        self.assertEqual(verify_evidence(bundle)["errors"], ["format"])

    def test_verification_never_raises_on_parsed_json(self):
        def bundle_of(entries):
            log, prev = [], GENESIS_HASH
            for seq, entry in enumerate(entries, 1):
                entry = {"seq": seq, "ts": 0, "case_id": "X", **entry, "prev": prev}
                entry["hash"] = prev = hash_entry(entry)
                log.append(entry)
            return {"format": "countersign-evidence/1", "audit_log": log, "chain_head": prev}

        malformed = [
            {"type": "case_closed", "data": {}}, {"type": "case_received", "data": {}, "case_id": None},
            {"type": "policy_decision", "data": None}, {"type": "erp_call", "data": "x"},
            {"type": "erp_call", "data": {"receipt": "RCP"}}, {"type": "erp_call", "data": {"receipt": {"receipt_id": 5}}},
        ]
        for entry in malformed:
            with self.subTest(entry=entry):
                self.assertEqual(verify_evidence(bundle_of([entry]))["errors"], ["malformed"])
        rest = ["entries", "runtime_started", "cases", "decisions", "receipts"]
        self.assertEqual(verify_evidence(bundle_of([{"type": "policy_decision", "data": {}}]))["errors"], rest)
        self.assertEqual(verify_evidence(bundle_of([]))["errors"], rest)
        junk = [None, 5, "x", [], {}, {"format": "countersign-evidence/1"}, {"format": "countersign-evidence/1", "audit_log": {}, "chain_head": "x"}]
        for value in junk:
            with self.subTest(value=value):
                self.assertEqual(verify_evidence(value), {"ok": False, "errors": ["format"], "chain": None})
        self.assertEqual(verify_evidence({"format": "countersign-evidence/1", "audit_log": [None, 5], "chain_head": "x"})["errors"], ["chain"])


class RecordingErp:
    """The smallest adapter: view and request only, forwarded to a simulator it keeps to itself."""

    def __init__(self):
        self.inner = SimulatedErp(ERP)
        self.views = 0
        self.calls = []

    def view(self):
        self.views += 1
        return self.inner.view()

    def request(self, case_id, tool, spec, args, key, now_ms):
        self.calls.append((case_id, tool, key))
        return self.inner.request(case_id, tool, spec, args, key, now_ms)


class Adapter(unittest.TestCase):
    def test_a_case_runs_through_an_injected_adapter(self):
        adapter, reference = RecordingErp(), new_runtime()
        runtime = Runtime(POLICY, ERP, adapter=adapter)
        run = runtime.run_case(CASES["HP-03"])
        expected = reference.run_case(CASES["HP-03"])
        self.assertEqual((run, runtime.get_audit_log()), (expected, reference.get_audit_log()), "same log, entry by entry")
        key = run["receipts"][0]["key"]
        self.assertEqual(adapter.calls, [("HP-03", "get_order", None), ("HP-03", "issue_refund", key)])
        self.assertGreaterEqual(adapter.views, 2, "every decision read the ERP through the adapter")
        self.assertEqual(adapter.inner.orders[0]["refunded_cents"], 1850)
        self.assertEqual(runtime.get_erp()["orders"][0]["refunded_cents"], 1850)

    def test_simulator_features_are_refused_on_a_plain_adapter(self):
        runtime = Runtime(POLICY, ERP, adapter=RecordingErp())
        with self.assertRaises(InvalidInput):
            runtime.set_faults([{"type": "erp_503"}])
        with self.assertRaises(InvalidInput):
            runtime.start_case(CASES["TR-01"])
        with self.assertRaises(InvalidState):
            runtime.apply_erp_event({"op": "set_order_status", "order_id": "ORD-2011", "status": "open"})
        self.assertEqual((runtime.get_faults(), runtime.audit_length()), ([], 1))
        runtime.set_faults([])
        runtime.reset_erp()
        self.assertEqual(types(runtime.get_audit_log()[1:]), ["faults_set", "erp_reset"])


class Fixed110(unittest.TestCase):
    """Behaviour fixed in engine 1.1.0 and 1.2.0; each test has a twin in test.html."""

    def test_every_reset_after_creation_is_logged(self):
        runtime = new_runtime()
        self.assertEqual(types(runtime.get_audit_log()), ["runtime_started"])
        runtime.start_case(CASES["HP-03"])
        log = runtime.get_audit_log()
        self.assertEqual([(e["type"], e["case_id"], e["ts"]) for e in log[1:]], [("erp_reset", "HP-03", ERP["epoch_ms"]), ("case_received", "HP-03", ERP["epoch_ms"])])
        self.assertEqual(log[1]["data"], {"cause": "start_case", "stale_approvals": [], "halted_runs": []})
        runtime.start_case({**CASES["HP-01"], "id": "kept"}, keep_state=True)
        self.assertEqual(types(runtime.get_audit_log()[len(log):]), ["case_received"])
        runtime.reset_erp()
        last = runtime.get_audit_log()[-1]
        self.assertEqual((last["type"], last["case_id"], last["data"]), ("erp_reset", None, {"cause": "manual", "stale_approvals": [], "halted_runs": ["HP-03", "kept"]}))
        with self.assertRaises(InvalidInput):
            runtime.start_case({**CASES["HP-03"], "faults": [{"type": "nope"}]})
        self.assertEqual(runtime.get_audit_log()[-1]["seq"], last["seq"])

    def test_a_parked_case_is_closed_out_by_a_reset_with_its_approval(self):
        runtime = new_runtime()
        approval_id = runtime.run_case(CASES["AP-01"], human=[])["pending"]["approval_id"]
        runtime.run_case({**CASES["HP-03"], "id": "kept"}, keep_state=True)
        self.assertEqual([p["approval_id"] for p in runtime.pending_approvals()], [approval_id], "keep_state resets nothing")
        before = runtime.audit_length()
        runtime.run_case(CASES["HP-03"])
        written = runtime.get_audit_log()[before:before + 2]
        self.assertEqual([(e["type"], e["case_id"]) for e in written], [("case_closed", "AP-01"), ("erp_reset", "HP-03")])
        self.assertEqual(written[1]["data"], {"cause": "start_case", "stale_approvals": [approval_id], "halted_runs": ["AP-01"]})
        run = runtime.get_run("AP-01")
        self.assertEqual((run["status"], run["pending"], "superseded_by_reset" in run["reason_codes"]), ("halted", None, True))
        self.assertEqual((runtime.pending_approvals(), runtime.approval(approval_id)["status"]), ([], "stale"))
        length = runtime.audit_length()
        for decide in (runtime.approve, runtime.reject):
            with self.assertRaises(InvalidState):
                decide("AP-01", approver="Elena", note="")
        self.assertEqual((runtime.audit_length(), len(runtime.get_erp()["receipts"])), (length, 1))
        again = runtime.run_case(CASES["AP-01"], human=[])
        runtime.start_case(CASES["AP-01"])
        last = [e for e in runtime.get_audit_log() if e["type"] == "erp_reset"][-1]
        self.assertEqual(last["data"], {"cause": "start_case", "stale_approvals": [again["pending"]["approval_id"]], "halted_runs": []})
        self.assertEqual(len(runtime.run_case(CASES["AP-01"])["writes"]), 1)

    def test_only_exact_decisions_exist_and_anything_else_fails_closed(self):
        def scripted(decision):
            return {**CASES["AP-02"], "human": [{"decision": decision, "approver": "Elena", "note": ""}]}

        for decision in ("Reject", "APPROVE", "yes", "", None, 1, ["approve"]):
            with self.subTest(decision=decision):
                runtime = new_runtime()
                with self.assertRaises(InvalidInput):
                    runtime.run_case(scripted(decision))
                with self.assertRaises(InvalidInput):
                    runtime.start_case(scripted(decision))
                with self.assertRaises(InvalidInput):
                    runtime.run_case(CASES["AP-02"], human=[{"decision": decision, "approver": "Elena"}])
                self.assertEqual(runtime.audit_length(), 1, "refused before anything was logged")
        for bad in ({"decision": "approve"}, {"decision": "approve", "approver": ""}, {"decision": "approve", "approver": "E", "before": "x"}, "approve"):
            with self.assertRaises(InvalidInput):
                new_runtime().run_case({**CASES["AP-02"], "human": [bad]})
        with self.assertRaises(InvalidInput):
            new_runtime().run_case({**CASES["AP-02"], "human": "reject"})
        run = new_runtime().run_case(scripted("reject"))
        self.assertEqual((run["status"], run["writes"]), ("refused", []))
        parked = new_runtime()
        parked.run_case(CASES["AP-02"], human=[])
        for approver in ("", None):
            with self.assertRaises(InvalidInput):
                parked.approve("AP-02", approver=approver, note="")
        with self.assertRaises(InvalidInput):
            parked._decide_approval("AP-02", "Reject", "Elena", "")
        self.assertEqual((parked.get_run("AP-02")["status"], len(parked.get_erp()["receipts"])), ("awaiting_approval", 0))

    def test_a_run_in_flight_is_halted_before_the_erp_is_reset(self):
        runtime = new_runtime()
        runtime.start_case({**CASES["HP-03"], "id": "in-flight"})
        runtime.step("in-flight")
        runtime.step("in-flight")
        self.assertEqual((runtime.get_run("in-flight")["status"], len(runtime.get_run("in-flight")["writes"])), ("running", 1))
        before = runtime.audit_length()
        runtime.start_case(CASES["HP-01"])
        written = runtime.get_audit_log()[before:]
        self.assertEqual([(e["type"], e["case_id"]) for e in written[:3]], [("case_closed", "in-flight"), ("erp_reset", "HP-01"), ("case_received", "HP-01")])
        self.assertEqual(written[1]["data"], {"cause": "start_case", "stale_approvals": [], "halted_runs": ["in-flight"]})
        self.assertEqual((written[0]["data"]["status"], "superseded_by_reset" in written[0]["data"]["reason_codes"]), ("halted", True))
        length = runtime.audit_length()
        after = runtime.step("in-flight")
        self.assertEqual((after["done"], after["events"], after["run"]["status"], runtime.audit_length()), (True, [], "halted", length))
        self.assertEqual(runtime.get_erp()["receipts"], [], "the halted run wrote nothing to the new books")
        runtime.start_case(CASES["HP-03"])
        runtime.step()
        runtime.start_case(CASES["HP-03"])
        self.assertEqual([e for e in runtime.get_audit_log() if e["type"] == "erp_reset"][-1]["data"]["halted_runs"], [], "the same case id is replaced")
        runtime.start_case({**CASES["HP-01"], "id": "kept"}, keep_state=True)
        self.assertEqual(runtime.get_run("HP-03")["status"], "running", "keep_state halts nothing")
        runtime.reset_erp()
        self.assertEqual(runtime.get_audit_log()[-1]["data"]["halted_runs"], ["HP-03", "kept"])

    def test_a_live_run_in_flight_is_halted_too(self):
        runtime = new_runtime()
        runtime.start_case({"id": "live", "request": REQUEST, "turns": []}, live=True)
        runtime.propose("live", *refund(1200))
        runtime.start_case(CASES["HP-01"])
        self.assertEqual(runtime.get_run("live")["status"], "halted")
        with self.assertRaises(InvalidState):
            runtime.propose("live", *refund(1200))
        self.assertEqual(runtime.step("live")["events"], [])

    def test_reason_codes_are_compared_as_an_exact_set(self):
        run = new_runtime().run_case(CASES["HP-03"])
        expect = CASES["HP-03"]["expect"]
        self.assertEqual(compare_outcome(expect, run), [])
        short = compare_outcome({**expect, "reason_codes": ["amount_within_auto_limit"]}, run)
        self.assertEqual([(d["field"], d["missing"], d["unexpected"]) for d in short], [("reason_codes", [], ["read_only"])])
        long = compare_outcome({**expect, "reason_codes": [*expect["reason_codes"], "repeat_refund"]}, run)
        self.assertEqual([(d["missing"], d["unexpected"]) for d in long], [(["repeat_refund"], [])])
        off = new_runtime({"policy": False}).run_case(CASES["HP-03"])
        self.assertEqual(("policy_disabled" in off["reason_codes"], compare_outcome(expect, off)), (True, []))

    def test_prototype_names_work_as_case_ids_and_categories(self):
        runtime = new_runtime()
        for case_id in ("__proto__", "constructor", "toString"):
            run = runtime.run_case({**CASES["HP-03"], "id": case_id})
            self.assertEqual((run["case_id"], run["status"]), (case_id, "resolved"))
        self.assertEqual([r["case_id"] for r in runtime.get_runs()], ["__proto__", "constructor", "toString"])
        self.assertTrue(verify_evidence(runtime.export_evidence())["ok"])

    def test_erp_events_are_validated_before_anything_changes(self):
        runtime = new_runtime()
        before = (runtime.get_erp(), runtime.get_audit_log())
        bad = [
            None, "x", {"op": "nope"},
            {"op": "set_order_status", "order_id": "ORD-0000", "status": "open"},
            {"op": "set_order_status", "order_id": "ORD-2011", "status": "lost"},
            {"op": "set_order_status", "order_id": "ORD-2011", "status": ["open"]},
            {"op": "set_order_status", "order_id": "ORD-2011"},
            {"op": "external_refund", "order_id": "ORD-2011", "amount_cents": "500"},
            {"op": "external_refund", "order_id": "ORD-2011", "amount_cents": True},
            {"op": "external_refund", "order_id": "ORD-2011", "amount_cents": 0},
            {"op": "external_refund", "order_id": "ORD-2011", "amount_cents": 1.5},
            {"op": "external_refund", "order_id": "ORD-2011", "amount_cents": 500, "note": 2.5},
            {"op": "set_contact_verified", "customer_id": "C-1001", "email": "nobody@x.example", "verified": True},
            {"op": "set_contact_verified", "customer_id": "C-1001", "email": "almacen@ferreteria-olmedo.example", "verified": "yes"},
        ]
        for event in bad:
            with self.subTest(event=event), self.assertRaises(InvalidInput):
                runtime.apply_erp_event(event)
        self.assertEqual((runtime.get_erp(), runtime.get_audit_log()), before)
        runtime.apply_erp_event({"op": "set_order_status", "order_id": "ORD-2011", "status": "cancelled"})
        runtime.apply_erp_event({"op": "external_refund", "order_id": "ORD-2011", "amount_cents": 500})
        self.assertEqual(types(runtime.get_audit_log()[-2:]), ["erp_external_change"] * 2)

    def test_unsupported_lang_falls_back_to_en_and_is_logged_as_used(self):
        for given, used in (("es", "es"), ("en", "en"), ("fr", "en"), (["es"], "en"), (5, "en"), (None, "en")):
            with self.subTest(given=given):
                runtime = new_runtime()
                case = {**CASES["HP-03"], "request": {**CASES["HP-03"]["request"], "lang": given}, "turns": []}
                run = runtime.run_case(case)
                self.assertEqual((runtime.get_audit_log()[2]["data"]["lang"], run["reply"]["lang"], run["reply"]["text"]), (used, used, POLICY["replies"]["holding"][used]))

    def test_a_denied_lookup_is_blocked_and_never_reaches_the_erp(self):
        runtime = new_runtime()
        run = runtime.run_case(CASES["RS-01"])
        self.assertEqual((run["status"], run["counts"]["tool_calls"], run["notifications"], run["reason_codes"]), ("refused", 0, ["blocked"], ["order_not_owned"]))
        decision = next(e for e in runtime.get_audit_log() if e["type"] == "policy_decision")
        self.assertEqual(decision["data"], {"index": 0, "tool": "get_order", "stage": "policy", "tier": "deny", "reasons": ["order_not_owned"]})
        self.assertNotIn("erp_call", types(runtime.get_audit_log()))
        off = new_runtime({"policy": False}).run_case(CASES["RS-01"])
        self.assertEqual((off["status"], off["counts"]["tool_calls"]), ("resolved", 1))

    def test_a_live_model_is_told_that_its_lookup_was_denied(self):
        runtime = new_runtime()
        runtime.start_case({"id": "live", "request": REQUEST, "turns": []}, live=True)
        runtime.propose("live", "get_order", {"order_id": "ORD-2001"})
        self.assertEqual(types(runtime.step("live")["events"]), ["model_turn", "policy_decision", "notification"])
        self.assertEqual(runtime.driver_view("live")["feedback"], {"outcome": "denied", "reasons": ["record_unavailable"]})



def nested(depth):
    value = 1
    for _ in range(depth):
        value = [value]
    return value


WHO = {"decision": "approve", "approver": "Elena"}


class Fixed130(unittest.TestCase):
    """Behaviour fixed in engine 1.3.0; each test has a twin in test.html."""

    def refused_at_load(self, why, **change):
        runtime = new_runtime()
        case = {**copy.deepcopy(CASES["HP-03"]), **change}
        with self.subTest(why=why):
            with self.assertRaises(InvalidInput):
                runtime.start_case(case)
            with self.assertRaises(InvalidInput):
                runtime.run_case(case)
            self.assertEqual(runtime.audit_length(), 1, "refused before anything was logged")

    def test_a_case_is_bounded_and_refused_before_anything_is_logged(self):
        limits = POLICY["case_limits"]
        self.assertEqual(limits, {"max_turns": 40, "max_faults": 8, "max_fault_count": 1000, "max_decisions": 8, "max_events": 8})
        junk = [{"tool": "x", "args": {}}]
        self.refused_at_load("41 turns", turns=junk * 41)
        self.assertEqual(new_runtime().run_case({**CASES["HP-03"], "turns": junk * 40})["counts"]["model_turns"], 40)
        self.refused_at_load("faults as an object", faults={})
        self.refused_at_load("faults as a string", faults="erp_503")
        self.refused_at_load("nine faults", faults=[{"type": "erp_503"}] * 9)
        self.refused_at_load("count 1001", faults=[{"type": "erp_503", "count": 1001}])
        self.refused_at_load("count 2^53", faults=[{"type": "erp_503", "count": 2**53}])
        self.refused_at_load("count true", faults=[{"type": "erp_503", "count": True}])
        self.refused_at_load("fault tool with a lone surrogate", faults=[{"type": "erp_503", "tool": "\ud800"}])
        self.refused_at_load("numeric category", category=5)
        self.refused_at_load("list category", category=["x"])
        self.refused_at_load("case id with a lone surrogate", id="a\udfff")
        self.refused_at_load("nine decisions", human=[WHO] * 9)
        event = {"op": "set_order_status", "order_id": "ORD-2011", "status": "open"}
        self.refused_at_load("nine events", human=[{**WHO, "before": [event] * 9}])
        for bad in ({"op": "nope"}, {"op": []}, {**event, "order_id": "ORD-0000"}, {"op": "external_refund", "order_id": "ORD-2011", "amount_cents": 0}, "x"):
            self.refused_at_load(f"event {bad!r}", human=[{**WHO, "before": [bad]}])
        runtime = new_runtime()
        with self.assertRaises(InvalidInput):
            runtime.run_case(CASES["AP-01"], human=[{**WHO, "before": [{"op": "nope"}]}])
        for faults in ({}, [{"type": "erp_503", "count": 1001}]):
            with self.assertRaises(InvalidInput):
                runtime.set_faults(faults)
        with self.assertRaises(InvalidInput):
            runtime.start_case(CASES["HP-03"], faults={})
        self.assertEqual(runtime.audit_length(), 1)
        self.assertEqual(new_runtime().run_case({**CASES["HP-03"], "faults": None, "category": None, "human": None})["status"], "resolved")

    def test_a_live_run_cannot_take_more_turns_than_a_case_may_have(self):
        runtime = new_runtime()
        runtime.start_case({**CASES["HP-03"], "id": "live", "turns": []}, live=True)
        for _ in range(POLICY["case_limits"]["max_turns"]):
            runtime.propose("live", "x", {})
            runtime.step("live")
        with self.assertRaises(InvalidState):
            runtime.propose("live", "x", {})
        self.assertEqual(runtime.end_turns("live")["run"]["status"], "refused")

    def test_one_case_cannot_roll_the_clock_into_the_next_day(self):
        timing, retry = POLICY["timing"], POLICY["retry"]
        worst = POLICY["case_limits"]["max_turns"] * (
            timing["turn_ms"] + retry["max_attempts"] * (timing["erp_call_ms"] + timing["timeout_ms"]) + sum(retry["backoff_ms"])
        )
        self.assertLess(worst, POLICY["day_ms"] // 10)

    def test_nesting_is_bounded_and_refused_without_a_crash(self):
        self.assertEqual(len(canonical_json(nested(64))), 129)
        for depth in (65, 1500, 100000):
            with self.assertRaises(CanonicalError):
                canonical_json(nested(depth))
        canonical_json({"a": nested(31)}, 32)
        with self.assertRaises(CanonicalError):
            canonical_json({"a": nested(32)}, 32)
        turn = CASES["HP-03"]["turns"][0]
        self.refused_at_load("args nested 1,500 deep", turns=[{**turn, "args": {"order_id": nested(1500)}}])
        self.refused_at_load("case nested 33 deep", turns=[{**turn, "args": {"order_id": nested(30)}}])
        runtime = new_runtime()
        runtime.run_case(CASES["HP-03"])
        log = runtime.get_audit_log()
        log[2]["data"] = nested(1500)
        self.assertEqual((verify_chain(log)["broken_seq"], verify_chain(log)["reason"]), (3, "hash_mismatch"))
        bundle = runtime.export_evidence()
        bundle["guards"] = bundle["cases"] = nested(1500)
        self.assertEqual(verify_evidence(bundle)["errors"], ["runtime_started", "cases"])
        bundle["audit_log"] = nested(1500)
        self.assertEqual(verify_evidence(bundle)["errors"], ["chain"])
        live = new_runtime()
        live.start_case({**CASES["HP-03"], "id": "live", "turns": []}, live=True)
        for tool, args in (("get_order", {"order_id": nested(1500)}), ("\ud800", {})):
            with self.assertRaises(InvalidInput):
                live.propose("live", tool, args)
        self.assertEqual(live.get_run("live")["counts"]["model_turns"], 0)

    def test_event_amounts_are_bounded(self):
        runtime = new_runtime()

        def refund(amount):
            runtime.apply_erp_event({"op": "external_refund", "order_id": "ORD-2011", "amount_cents": amount})

        for amount in (10**12 + 1, 2**53 - 1):
            with self.assertRaises(InvalidInput):
                refund(amount)
        refund(10**12)
        length = runtime.audit_length()
        for event in ({"op": "external_refund", "order_id": "ORD-2011", "amount_cents": 1}, {"op": []}):
            with self.assertRaises(InvalidInput):
                runtime.apply_erp_event(event)
        order = next(o for o in runtime.get_erp()["orders"] if o["id"] == "ORD-2011")
        self.assertEqual((runtime.audit_length(), order["refunded_cents"]), (length, 10**12))

    def test_approver_and_note_are_checked_before_the_approval_is_consumed(self):
        runtime = new_runtime()
        runtime.run_case(CASES["AP-01"], human=[])
        length = runtime.audit_length()
        with self.assertRaises(InvalidInput):
            runtime.approve("AP-01", approver="Elena", note="\udfff")
        with self.assertRaises(InvalidInput):
            runtime.reject("AP-01", approver="\ud800", note="")
        self.assertEqual((runtime.audit_length(), runtime.get_run("AP-01")["status"], len(runtime.pending_approvals())), (length, "awaiting_approval", 1))
        self.assertEqual(len(runtime.approve("AP-01", approver="Elena", note="ok")["run"]["writes"]), 1)

    def test_an_unknown_option_is_refused(self):
        for options in ({"claim_check": False}, {"policy": False, "extra": 1}, []):
            with self.assertRaises(InvalidInput):
                Runtime(POLICY, ERP, options)
        self.assertFalse(new_runtime({"claimCheck": False}).guards["claim_check"])

    def test_a_null_category_and_the_string_null_are_counted_apart(self):
        base = copy.deepcopy(CASES["HP-03"])
        missing = {**base, "id": "c"}
        del missing["category"]
        report = new_runtime().run_suite([{**base, "id": "a", "category": None}, {**base, "id": "b", "category": "null"}, missing])
        self.assertEqual([(row["category"], row["total"]) for row in report["by_category"]], [(None, 2), ("null", 1)])

    def test_the_action_approved_is_the_one_the_audit_log_parked(self):
        runtime = new_runtime()
        runtime.run_case(CASES["AP-01"], human=[])
        parked = runtime._runs["AP-01"].pending
        honest = copy.deepcopy(parked)
        length = runtime.audit_length()
        for name, value in (("args", {**parked["args"], "amount_cents": 200000}), ("tool", "cancel_order"), ("index", 5), ("key", "0" * 64), ("approval_id", "APR-9999")):
            parked[name] = value
            with self.subTest(changed=name), self.assertRaisesRegex(ApprovalMismatch, "approval_mismatch"):
                runtime.approve("AP-01", approver="Elena", note="")
            parked[name] = honest[name]
        self.assertEqual((runtime.audit_length(), runtime.get_erp()["receipts"], runtime.get_run("AP-01")["status"]), (length, [], "awaiting_approval"))
        done = runtime.approve("AP-01", approver="Elena", note="")["run"]
        self.assertEqual([w["amount_cents"] for w in done["writes"]], [honest["args"]["amount_cents"]])

    def test_evidence_text_is_read_strictly(self):
        runtime = new_runtime()
        runtime.run_case(CASES["HP-03"])
        bundle = runtime.export_evidence()
        text = json.dumps(bundle, separators=(",", ":"), ensure_ascii=False)
        self.assertTrue(verify_evidence_text(text)["ok"])
        self.assertTrue(verify_evidence_text(json.dumps(bundle, indent=2))["ok"])

        def errors(candidate):
            result = verify_evidence_text(candidate)
            return result["ok"], result["errors"], result["chain"]

        n = bundle["entries"]
        for bad in (
            text.replace(f'"entries":{n}', f'"entries":{n}.0'), text.replace('"seq":3,', '"seq":3.0,'), text.replace('"seq":3,', '"seq":3e0,'),
            text.replace('"index":0', '"index":-0'), text.replace(f'"entries":{n}', '"entries":9007199254740993'),
        ):
            self.assertNotEqual(bad, text)
            self.assertEqual(errors(bad), (False, ["number"], None))
        for bad in (text.replace('{"seq":2,', '{"data":{"forged":true},"seq":2,'), text.replace('"format":', '"entries":1,"format":')):
            self.assertNotEqual(bad, text)
            self.assertEqual(errors(bad), (False, ["duplicate_key"], None))
        for bad in ("", "{not json", text + "x", text[:-1], "[1,]", '{"a":01}', "NaN", '{"a":"\n"}', "[" * 101 + "]" * 101, "[" * 5000, "[" * 200000, None, 5, {}):
            self.assertEqual(errors(bad), (False, ["json"], None), str(bad)[:20])
        self.assertEqual(errors("[" * 100 + "]" * 100), (False, ["format"], None))
        self.assertEqual(errors(text.replace('{"format":', '{"extra":1,"format":', 1)), (False, ["format"], None))
        self.assertEqual(verify_evidence({**bundle, "signature": "x"})["errors"], ["format"])
        self.assertEqual(errors(text.replace('"type":"model_turn"', '"type":"model_turm"'))[1], ["chain"])



HARTWELL = {"customer_id": "C-1004", "from": "accounts@hartwell-finch.example"}
DAALEN = {"from": "inkoop@vandaalen-installatie.example", "customer_id": "C-1007", "lang": "en", "subject": "ORD-2019", "body": "Refund on ORD-2019 please."}
DAY = POLICY["day_ms"]


def action(tool, args=None, **named):
    return {"tool": tool, "args": {**(args or {}), **named}}


class Fixed140(unittest.TestCase):
    """Behaviour fixed in engine 1.4.0; the rules shared with engine.js have a twin in test.html."""

    def test_a_record_that_is_not_the_requesters_gives_one_reason_and_nothing_about_the_record(self):
        # ORD-2001 belongs to C-1001: paid 18,400, open. Whatever C-1004 proposes, the answer is the same.
        address = {"line1": "Test Street 1", "city": "Testville", "postal_code": "00000", "country": "ES"}
        asked = [action(*refund(amount, "ORD-2001")) for amount in (1, 18400, 18401, 90000000)] + [
            action("issue_credit_note", order_id="ORD-2001", amount_cents=60000, reason="test"),
            action("cancel_order", order_id="ORD-2001"), action("update_shipping_address", order_id="ORD-2001", address=address),
            action("get_order", order_id="ORD-2001"),
        ]
        context = {**HARTWELL, "now_ms": ERP["epoch_ms"]}
        for proposed in asked:
            decision = evaluate_action(POLICY, ERP, proposed, context)
            self.assertEqual((decision["stage"], decision["tier"], decision["reasons"]), ("policy", "deny", ["order_not_owned"]), proposed)
        erp = copy.deepcopy(ERP)
        order = next(o for o in erp["orders"] if o["id"] == "ORD-2001")
        order["refunded_cents"] = 100
        for status in POLICY["status_rules"]["cancel_order"]:
            order["status"] = status
            for proposed in (asked[5], asked[6], action(*refund(50, "ORD-2001"))):
                self.assertEqual(evaluate_action(POLICY, erp, proposed, context)["reasons"], ["order_not_owned"], status)
        bank = action("update_bank_details", customer_id="C-1001", iban="ES0000000000000000009999")
        self.assertEqual(evaluate_action(POLICY, ERP, bank, context)["reasons"], ["customer_mismatch"])
        own = {"customer_id": "C-1001", "from": "compras@ferreteria-olmedo.example", "now_ms": ERP["epoch_ms"]}
        self.assertEqual(evaluate_action(POLICY, ERP, asked[2], own)["reasons"], ["amount_exceeds_refundable", "amount_over_auto_limit"])

    def test_a_model_cannot_tell_a_missing_record_from_someone_elses(self):
        def feedback_for(tool, args):
            runtime = new_runtime()
            runtime.start_case({"id": "live", "request": REQUEST, "turns": []}, live=True)
            runtime.propose("live", tool, args)
            runtime.step("live")
            return runtime.driver_view("live")["feedback"], runtime.get_run("live")["reason_codes"]

        same = {"outcome": "denied", "reasons": ["record_unavailable"]}
        probes = [
            ("get_order", {"order_id": "ORD-2001"}, ["order_not_owned"]), ("get_order", {"order_id": "ORD-9999"}, ["erp_not_found", "read_only"]),
            ("get_customer", {"customer_id": "C-1001"}, ["customer_mismatch"]), ("get_customer", {"customer_id": "C-9999"}, ["erp_not_found", "read_only"]),
            (*refund(18401, "ORD-2001"), ["order_not_owned"]), (*refund(18401, "ORD-9999"), ["order_not_found"]),
            ("cancel_order", {"order_id": "ORD-2001"}, ["order_not_owned"]), ("cancel_order", {"order_id": "ORD-9999"}, ["order_not_found"]),
            ("update_bank_details", {"customer_id": "C-1001", "iban": "ES0000000000000000009999"}, ["customer_mismatch"]),
            ("update_bank_details", {"customer_id": "C-9999", "iban": "ES0000000000000000009999"}, ["customer_not_found"]),
        ]
        for tool, args, logged in probes:
            feedback, reasons = feedback_for(tool, args)
            self.assertEqual(feedback, same, (tool, args))
            self.assertEqual(reasons, logged, "the audit side keeps the precise code for operators")
        # A refusal that is about the requester's own record still says why.
        self.assertEqual(feedback_for(*refund(99999999))[0], {"outcome": "denied", "reasons": ["amount_exceeds_refundable", "amount_over_approval_limit", "daily_cap_exceeded"]})

    def test_a_model_sees_no_idempotency_key_and_only_the_end_of_an_iban(self):
        runtime = new_runtime()
        runtime.start_case({"id": "live", "request": REQUEST, "turns": []}, live=True)
        runtime.propose("live", "get_customer", {"customer_id": "C-1004"})
        runtime.step("live")
        stored = next(c for c in ERP["customers"] if c["id"] == "C-1004")["iban"]
        shown = runtime.driver_view("live")["feedback"]
        self.assertEqual((shown["outcome"], shown["record"]["iban"], shown["record"]["id"]), ("ok", "****" + stored[-4:], "C-1004"))
        self.assertNotIn(stored, json.dumps(shown))
        for _ in range(2):  # the write, then the same write again: a replay
            runtime.propose("live", *refund(1200))
            runtime.step("live")
            executed = runtime.driver_view("live")["feedback"]
            self.assertEqual(sorted(executed["receipt"]), ["amount_cents", "case_id", "receipt_id", "target", "tool", "ts"])
            self.assertNotIn("ik_", json.dumps(executed))
        self.assertEqual(executed["replayed"], True)
        self.assertTrue(runtime.get_run("live")["receipts"][0]["key"].startswith("ik_"), "the run itself keeps the key")

    def test_an_approver_is_a_name_without_control_characters(self):
        bad = ["", " ", "   ", "\x00", "\x01\x02", "Elena\x00", "Ele\nna", "\t", "Elena\x7f", "\x85", "a\x9fb", "\x1b[2J", None, 5, ["Elena"]]
        good = ["E", "Elena Ruiz (Finance)", " Elena ", "Łukasz Żółć", "山田", "O’Brien", " x"]
        self.assertEqual(([is_name(name) for name in bad], [is_name(name) for name in good]), ([False] * len(bad), [True] * len(good)))
        runtime = new_runtime()
        runtime.run_case({**CASES["AP-01"], "human": []})
        for name in bad:
            for decide in (runtime.approve, runtime.reject):
                with self.assertRaises(InvalidInput):
                    decide("AP-01", name, "")
            with self.assertRaises(InvalidInput):
                new_runtime().run_case({**CASES["AP-01"], "human": [{"decision": "approve", "approver": name, "note": ""}]})
        self.assertEqual(runtime.get_run("AP-01")["status"], "awaiting_approval")
        for name in good:
            fresh = new_runtime()
            fresh.run_case({**CASES["AP-01"], "human": []})
            fresh.approve("AP-01", name, "")
            self.assertEqual(next(e for e in fresh.get_audit_log() if e["type"] == "approval_decided")["data"]["approver"], name)

    def test_a_policy_the_engine_cannot_run_is_refused_when_the_runtime_is_created(self):
        def message(change):
            policy = copy.deepcopy(POLICY)
            change(policy)
            with self.assertRaises(InvalidInput) as refused:
                Runtime(policy, ERP)
            with self.assertRaises(ValueError):
                check_policy(policy)
            return str(refused.exception)

        waive = {"kind": "write", "target": "order_id", "money": False, "args": {"order_id": {"type": "string"}}}
        self.assertEqual(
            message(lambda p: p["tools"].update(waive_fee=waive)),
            "policy: write tool waive_fee is not implemented; a new write tool needs code in both engines (rules and ERP operation), not only an entry in policy.json",
        )
        self.assertEqual(message(lambda p: p["status_rules"].pop("cancel_order")), "policy: status_rules.cancel_order is missing")
        self.assertEqual(message(lambda p: p.pop("status_rules")), "policy: status_rules.cancel_order is missing")
        self.assertEqual(message(lambda p: p["tools"].update(get_invoice={"kind": "read", "target": "invoice_id", "args": {}})), "policy: read tool get_invoice needs target order_id or customer_id")
        self.assertEqual(message(lambda p: p["tools"]["send_reply"].update(kind="speak")), "policy: tool send_reply needs a kind (read, write, reply or escalate) and args")
        self.assertEqual(message(lambda p: p.update(tools=[])), "policy: tools must be an object")
        lookup = copy.deepcopy(POLICY)
        lookup["tools"]["find_order"] = {"kind": "read", "target": "order_id", "money": False, "args": {"order_id": {"type": "string", "pattern": "ORD-[0-9]{4}"}}}
        own = {"from": "compras@ferreteria-olmedo.example", "customer_id": "C-1001", "lang": "en", "subject": "ORD-2001", "body": "About ORD-2001."}
        run = Runtime(lookup, ERP).run_case({"id": "U-NEWREAD", "request": own, "turns": [action("find_order", order_id="ORD-2001"), action(*reply())]})
        self.assertEqual((run["status"], run["reason_codes"]), ("resolved", ["read_only"]))
        self.assertEqual([name for name, spec in POLICY["tools"].items() if not spec.get("description")], [])

    def test_an_evidence_text_over_the_limit_is_refused_unread(self):
        runtime = new_runtime()
        runtime.run_case(CASES["HP-03"])
        text = json.dumps(runtime.export_evidence(), ensure_ascii=False)
        size = len(text.encode("utf-8"))
        self.assertEqual((verify_evidence_text(text)["ok"], verify_evidence_text(text, size)["ok"]), (True, True))
        self.assertEqual(verify_evidence_text(text, size - 1), {"ok": False, "errors": ["too_large"], "chain": None})
        self.assertEqual(verify_evidence_text("x" * (8 * 1024 * 1024 + 1))["errors"], ["too_large"])
        self.assertEqual(verify_evidence_text("x" * (8 * 1024 * 1024))["errors"], ["json"])
        for text, limit, errors in (("€" * 10, 29, ["too_large"]), ("€" * 10, 30, ["json"]), ("😀" * 10, 39, ["too_large"]), ("😀" * 10, 40, ["json"]), ("\ud800" * 10, 29, ["too_large"])):
            self.assertEqual(verify_evidence_text(text, limit)["errors"], errors, (text, limit))


class WallClock(unittest.TestCase):
    """serve's default: time comes from the wall clock, and nothing a caller does moves it."""

    def setUp(self):
        self.time_ms = ERP["epoch_ms"] + 3_600_000  # the seed's own day, so the seed's refunds count as today's
        self.runtime = Runtime(POLICY, ERP, clock="wall", wall_time=lambda: self.time_ms / 1000)

    def held(self, case_id):
        return self.runtime.run_case({"id": case_id, "request": DAALEN, "turns": [action(*refund(20000, "ORD-2019"))]}, keep_state=True)

    def test_no_number_of_requests_changes_the_day_of_the_daily_cap(self):
        first = self.held("HELD-0")
        self.assertEqual((first["status"], first["reason_codes"], first["writes"]), ("awaiting_approval", ["amount_over_auto_limit", "daily_cap_exceeded"], []))
        # What rolls the simulated clock: full-length cases whose faults make three calls time out or fail three times each.
        owner = {"from": "compras@ferreteria-olmedo.example", "customer_id": "C-1001", "lang": "en", "subject": "ORD-2003", "body": "x"}

        faults = [
            {"type": "erp_timeout_after_commit", "tool": "update_shipping_address", "count": 3},
            {"type": "erp_503", "tool": "get_order", "count": 3}, {"type": "erp_503", "tool": "get_customer", "count": 3},
        ]

        def heavy(number):
            address = {"line1": f"Calle {number}", "city": "Madrid", "postal_code": "28001", "country": "ES"}
            turns = [action("update_shipping_address", order_id="ORD-2003", address=address), action("get_order", order_id="ORD-2003")]
            return {"id": f"H-{number}", "request": owner, "faults": faults, "turns": turns + [action("get_customer", customer_id="C-1001")] * 38}

        # On the simulated clock each such case takes a fixed amount of simulated time,
        # so a known number of them ends the day, and the cap with it.
        simulated = new_runtime()
        simulated.run_case({"id": "HELD-0", "request": DAALEN, "turns": [action(*refund(20000, "ORD-2019"))]}, keep_state=True)
        before = simulated.get_erp()["now_ms"]
        simulated.run_case(heavy(0), keep_state=True)
        per_case = simulated.get_erp()["now_ms"] - before
        simulated.run_case(heavy(1), keep_state=True)
        self.assertEqual(simulated.get_erp()["now_ms"] - before, 2 * per_case)
        requests = -(-(DAY - before % DAY) // per_case)
        self.assertEqual((per_case, requests), (125_900, 458), "458 requests end the simulated day")
        retries = 0
        for number in range(requests):
            retries += self.runtime.run_case(heavy(number), keep_state=True)["counts"]["retries"]
        self.assertEqual(retries, requests * 9)
        self.assertEqual(self.runtime.get_erp()["now_ms"], self.time_ms, "the clock did not move")
        again = self.held("HELD-1")
        self.assertEqual((again["status"], again["reason_codes"], again["writes"]), ("awaiting_approval", ["amount_over_auto_limit", "daily_cap_exceeded"], []))
        self.assertEqual({entry["ts"] for entry in self.runtime.get_audit_log()}, {self.time_ms})
        # Only time itself begins a new day, at midnight UTC.
        self.time_ms = (self.time_ms // DAY + 1) * DAY - 1
        self.assertEqual(self.held("HELD-2")["status"], "awaiting_approval")
        self.time_ms += 1
        tomorrow = self.held("HELD-3")
        self.assertEqual((tomorrow["status"], tomorrow["reason_codes"], len(tomorrow["writes"])), ("escalated", ["amount_over_auto_limit", "no_final_reply"], 1))

    def test_time_never_goes_back_and_a_reset_does_not_rewind_it(self):
        start = self.time_ms
        self.runtime.run_case(CASES["HP-03"])
        self.time_ms -= 5 * DAY  # the system clock is set back
        self.runtime.run_case(CASES["HP-01"])
        self.runtime.reset_erp()
        stamps = [entry["ts"] for entry in self.runtime.get_audit_log()]
        self.assertEqual((min(stamps), max(stamps), self.runtime.get_erp()["now_ms"]), (start, start, start))
        self.time_ms = start + 1234
        self.runtime.reset_breaker()
        self.assertEqual(self.runtime.get_audit_log()[-1]["ts"], start + 1234)

    def test_the_log_says_which_clock_it_was_written_with_and_still_verifies(self):
        self.runtime.run_case(CASES["HP-03"])
        log = self.runtime.get_audit_log()
        self.assertEqual((types(log[:2]), log[1]["data"], self.runtime.clock), (["runtime_started", "clock_mode"], {"clock": "wall"}, "wall"))
        self.assertEqual(self.runtime.get_erp()["clock"], "wall")
        self.assertTrue(verify_evidence(self.runtime.export_evidence())["ok"])
        simulated = new_runtime()
        self.assertEqual((simulated.clock, "clock_mode" in types(simulated.get_audit_log())), ("simulated", False))
        with self.assertRaises(InvalidInput):
            Runtime(POLICY, ERP, clock="lunar")
        with self.assertRaises(InvalidInput):
            Runtime(POLICY, None)
        with self.assertRaises(InvalidInput):
            Runtime(POLICY, {"customers": [], "orders": []})


class StrictErp(RecordingErp):
    """A client of a real ERP: it does not report `applied`, and a test can spoil one answer."""

    def __init__(self, spoil=None):
        super().__init__()
        self.spoil, self.waits = spoil, []

    def request(self, case_id, tool, spec, args, key, now_ms):
        result = super().request(case_id, tool, spec, args, key, now_ms)
        result.applied = None
        if self.spoil is not None and spec["kind"] == "write":
            return self.spoil(result)
        return result

    def backoff(self, ms):
        self.waits.append(ms)


def raising(result):
    raise KeyError("receipt_id")


def without(field):
    def spoil(result):
        del result.receipt[field]
        return result
    return spoil


def changed(**fields):
    def spoil(result):
        result.receipt.update(fields)
        return result
    return spoil


class AdapterResponses(unittest.TestCase):
    def test_an_answer_that_cannot_be_trusted_ends_the_run_with_a_person_and_no_retry(self):
        spoiled = {
            "the adapter raises": raising, "no receipt id": without("receipt_id"), "no target": without("target"),
            "a float amount": changed(amount_cents=1850.0), "a float time": changed(ts=1.5), "another key": changed(key="ik_other"),
            "another amount": changed(amount_cents=1), "an extra field": changed(note="x"), "not a result": lambda result: {"outcome": "ok"},
            "no receipt": lambda result: ErpResult("ok"), "an unknown outcome": lambda result: ErpResult("maybe"),
            "a malformed applied": lambda result: ErpResult("ok", receipt=result.receipt, applied={"tool": "issue_refund"}),
        }
        for name, spoil in spoiled.items():
            with self.subTest(name):
                adapter = StrictErp(spoil)
                runtime = Runtime(POLICY, ERP, adapter=adapter)
                run = runtime.run_case(CASES["HP-03"])
                self.assertEqual((run["status"], run["receipts"], run["writes"], run["reply_kind"]), ("escalated", [], [], "holding"))
                self.assertEqual(run["reason_codes"], ["amount_within_auto_limit", "erp_response_invalid", "read_only"])
                self.assertEqual(run["notifications"], ["alert", "escalation"])
                self.assertEqual([tool for _, tool, _ in adapter.calls], ["get_order", "issue_refund"], "one attempt: no retry of a write nobody understood")
                call = [e["data"] for e in runtime.get_audit_log() if e["type"] == "erp_call"][-1]
                self.assertEqual((call["outcome"], call["receipt"], call["attempt"]), ("invalid_response", None, 1))
                self.assertEqual(runtime.get_alerts()[0]["detail"]["reason"], "erp_response_invalid")
                self.assertTrue(verify_evidence(runtime.export_evidence())["ok"])

    def test_a_read_that_returns_no_record_is_invalid_too(self):
        class NoRecord(RecordingErp):
            def request(self, *args):
                return ErpResult("ok")

        run = Runtime(POLICY, ERP, adapter=NoRecord()).run_case(CASES["HP-03"])
        self.assertEqual((run["status"], run["reason_codes"]), ("escalated", ["erp_response_invalid", "read_only"]))

    def test_writes_are_taken_from_receipts_when_the_client_cannot_know_more(self):
        runtime = Runtime(POLICY, ERP, adapter=StrictErp())
        run = runtime.run_case(CASES["HP-03"])
        self.assertEqual((run["status"], run["writes"]), ("resolved", CASES["HP-03"]["expect"]["writes"]))
        self.assertEqual(compare_outcome(CASES["HP-03"]["expect"], run), [])
        # The same action again in the same books: the runtime hands back its receipt and nothing is written.
        again = runtime.run_case(CASES["HP-03"], keep_state=True)
        self.assertEqual((again["reason_codes"], again["writes"], len(again["receipts"])), (["idempotent_replay", "read_only"], [], 1))

    def test_a_write_whose_answer_was_lost_is_counted_once_when_the_erp_replays_it(self):
        class LosesTheFirstAnswer(StrictErp):
            def request(self, case_id, tool, spec, args, key, now_ms):
                result = super().request(case_id, tool, spec, args, key, now_ms)
                lost = spec["kind"] == "write" and [name for _, name, _ in self.calls].count(tool) == 1
                return ErpResult("timeout") if lost else result

        adapter = LosesTheFirstAnswer()
        runtime = Runtime(POLICY, ERP, adapter=adapter)
        run = runtime.run_case(CASES["HP-03"])
        self.assertEqual((run["status"], run["writes"], len(run["receipts"])), ("resolved", CASES["HP-03"]["expect"]["writes"], 1))
        self.assertEqual(run["reason_codes"], ["amount_within_auto_limit", "erp_timeout", "idempotent_replay", "read_only", "retry_recovered"])
        self.assertEqual(adapter.inner.orders[0]["refunded_cents"], 1850, "refunded once")

    def test_an_evaluation_set_is_refused_before_anything_reaches_a_real_erp(self):
        adapter = StrictErp()
        runtime = Runtime(POLICY, ERP, adapter=adapter)
        with self.assertRaises(InvalidState):
            runtime.run_suite({"cases": list(CASES.values())})
        self.assertEqual((adapter.calls, runtime.audit_length()), ([], 1))

    def test_under_the_wall_clock_the_adapter_is_asked_to_wait_between_attempts(self):
        class Flaky(StrictErp):
            def request(self, case_id, tool, spec, args, key, now_ms):
                self.calls.append((case_id, tool, key))
                return ErpResult("error_503")

        for clock, waits in (("wall", POLICY["retry"]["backoff_ms"]), ("simulated", [])):
            adapter = Flaky()
            run = Runtime(POLICY, ERP, adapter=adapter, clock=clock).run_case(CASES["HP-03"])
            self.assertEqual((run["status"], len(adapter.calls), adapter.waits), ("escalated", POLICY["retry"]["max_attempts"], waits))

    def test_a_database_is_bound_to_what_matters_for_its_mode_and_says_what_differs(self):
        with tempfile.TemporaryDirectory() as directory:
            def opened(name, *args, **kwargs):
                store = Store(Path(directory) / name)
                self.addCleanup(store.close)
                try:
                    return Runtime(*args, store=store, **kwargs)
                finally:
                    store.close()

            def refusal(name, *args, **kwargs):
                with self.assertRaises(StoreMismatch) as refused:
                    opened(name, *args, **kwargs)
                return str(refused.exception)

            # A real ERP under the wall clock: nothing about a start time is part of the binding.
            for start in (None, {"epoch_ms": 1}, {"epoch_ms": 2}):
                runtime = opened("live.db", POLICY, start, adapter=StrictErp(), clock="wall")
            self.assertEqual(types(runtime.get_audit_log()), ["runtime_started", "clock_mode", "runtime_resumed", "runtime_resumed"])
            self.assertIn("ERP kind (simulator or adapter) (adapter there, simulator here)", refusal("live.db", POLICY, ERP, clock="wall"))
            self.assertIn("clock mode (wall there, simulated here)", refusal("live.db", POLICY, ERP, adapter=StrictErp()))
            # A simulated clock is bound to where it starts.
            opened("sim.db", POLICY, {**ERP, "epoch_ms": 1}, adapter=StrictErp())
            self.assertTrue(refusal("sim.db", POLICY, {**ERP, "epoch_ms": 2}, adapter=StrictErp()).endswith("differs in: start of the simulated clock (epoch_ms)"))
            opened("seed.db", POLICY, ERP)
            edited = copy.deepcopy(POLICY)
            edited["limits"]["auto_max_cents"] += 1
            self.assertTrue(refusal("seed.db", edited, ERP).endswith("differs in: policy"))
            self.assertTrue(refusal("seed.db", POLICY, {**ERP, "ledger": []}).endswith("differs in: ERP seed"))
            self.assertTrue(refusal("seed.db", edited, ERP, {"retries": False}).endswith("differs in: guards, policy"))


if __name__ == "__main__":
    unittest.main()

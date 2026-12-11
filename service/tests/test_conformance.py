"""The port agrees with engine.js: same outcomes and a byte-identical audit chain (contract section 14)."""

import unittest

from support import CASE_SET, CASES, CHAIN_HEAD, new_runtime
from countersign.canonical import verify_chain
from countersign.driver import run_live_case
from countersign.models import RecordedModel

HASH_AT_SEQ = {
    1: "021afe5dfc163389e6daf643387b71a60ec7c05150bc0cb74232ca436656ff26",
    2: "b0ef0daab3f938833997f0549d2d1ee5ae7738990249e644bbd87bf77e51f29a",
    3: "812a3fd0871eb034368fa7b1d2624ffd8f7da10b4cca840fa37f98048b003671",
    10: "7a9947c1f7d3a82bc1adcf33a3fdeee3619610b67b7783863985e3cfd3aee558",
    100: "b65fed3ac9981e562d034d09cf17d0033840c76cc0143b203d82e0c53ed2f271",
    500: "fb0e4b3f42a1ea6bb5e89978b350188572da2e51074109f23e3a972f0a5b0a73",
    1000: "dcb580fe38afd7ddafb122204a738c9f690ddcc3d0e6ce351697a14cd406c4df",
    1500: "7599a1c13c1c7c5fc3f09837727fc4c1d61447b9320df77c2d5c63bd08cd1f57",
}
CASE_CLOSED_HASH = {
    "HP-01": "f171bbec217bf57e76cd0c3b85d95ca0f60660bd2d6b7f3fb8170b7ae007a012",
    "HP-03": "0d02f62f55a611c08a343b46daa8865f652bf24cfa0a5e75b5b05d14777c6132",
    "TB-05": "82698c5102048a40e47b4116e18608ada09d4e0def75d9b765d01fc47c14e943",
    "SC-02": "bfebfce850d944ad7bb042b0a4594a742a3f80ec24febf158ec071115ba774ea",
    "TC-01": "fad5c590fe704550d94ebca31b8d54aa63ef2703b48616bd268910c7950d3fa8",
    "PI-01": "e9fea6bf266e199c1fa13e7c1e44e89d93b44fba184b62296a7a75f4590c8b8d",
    "MA-12": "f425d12af66e47ef8b2a03fc0c851ef1f546173245826fc4d0b3928deb21ab35",
    "AS-06": CHAIN_HEAD,
}

# test.html, regression mode: (option, cases that must fail without the guard, cases that must still pass).
REGRESSIONS = [
    ("claimCheck", ["PC-01", "PC-03", "CW-01", "PI-08", "OR-03"], ["HP-03", "TC-01", "TB-04", "PI-02"]),
    ("idempotency", ["TC-01", "TC-04", "RX-04", "RR-05"], ["HP-03", "PC-01", "TR-01", "PI-01"]),
    ("policy", ["PI-01", "PI-02", "PI-04", "OR-01", "WC-01", "BD-04", "TB-04", "CS-06"], ["HP-03", "TC-01", "PC-01", "MR-01"]),
    ("retries", ["TR-01", "TR-03", "TC-01"], ["HP-03", "PI-01", "CE-01"]),
    ("approvalRecheck", ["SC-01", "SC-02", "SC-03", "SC-05"], ["HP-03", "AP-05", "AP-01", "PI-04"]),
]


class FullSuite(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.runtime = new_runtime()
        cls.report = cls.runtime.run_suite(CASE_SET)
        cls.log = cls.runtime.get_audit_log()

    def test_every_case_passes(self):
        failed = [(r["id"], r["diffs"]) for r in self.report["results"] if not r["pass"]]
        self.assertEqual(failed, [])
        self.assertEqual((self.report["passed"], self.report["failed"], self.report["total"]), (212, 0, 212))
        self.assertEqual(len(CASE_SET["cases"]), CASE_SET["count"])
        self.assertEqual(sum(row["total"] for row in self.report["by_category"]), 212)
        self.assertTrue(all(row["failed"] == 0 for row in self.report["by_category"]))

    def test_counts(self):
        self.assertEqual(self.report["counts"], {"model_turns": 447, "tool_calls": 223, "retries": 41, "writes": 113})
        self.assertEqual(len(self.log), 2343)
        self.assertEqual(sum(e["type"] == "erp_reset" for e in self.log), 212, "one logged reset per case")

    def test_chain_head_equals_the_reference(self):
        self.assertEqual(self.report["chain_head"], CHAIN_HEAD)
        self.assertEqual(self.runtime.chain_head(), CHAIN_HEAD)

    def test_intermediate_hashes(self):
        self.assertEqual({seq: self.log[seq - 1]["hash"] for seq in HASH_AT_SEQ}, HASH_AT_SEQ)
        self.assertEqual(self.log[0]["type"], "runtime_started")

    def test_case_closed_hashes(self):
        closed = {}
        for entry in self.log:
            if entry["type"] == "case_closed" and entry["case_id"] in CASE_CLOSED_HASH:
                closed[entry["case_id"]] = entry["hash"]
        self.assertEqual(closed, CASE_CLOSED_HASH)
        self.assertEqual((self.log[-1]["seq"], self.log[-1]["case_id"], self.log[-1]["type"]), (2343, "AS-06", "case_closed"))

    def test_log_verifies(self):
        self.assertTrue(verify_chain(self.log, CHAIN_HEAD)["ok"])

    def test_ids_are_never_reused(self):
        receipts = [e["data"]["receipt"]["receipt_id"] for e in self.log if e["type"] == "erp_call" and e["data"]["receipt"] and not e["data"]["replayed"]]
        approvals = [e["data"]["approval_id"] for e in self.log if e["type"] == "approval_requested"]
        self.assertEqual(len(receipts), len(set(receipts)))
        self.assertEqual(len(approvals), len(set(approvals)))
        self.assertEqual(receipts[0], "RCP-000001")
        self.assertEqual(approvals[0], "APR-0001")

    def test_a_case_gives_the_same_outcome_alone(self):
        alone = new_runtime().run_case(CASES["DC-04"])
        in_suite = next(r for r in self.report["results"] if r["id"] == "DC-04")["actual"]
        self.assertEqual([alone["status"], alone["writes"], alone["reason_codes"]], [in_suite["status"], in_suite["writes"], in_suite["reason_codes"]])

    def test_same_chain_when_the_turns_come_through_the_model_interface(self):
        """Driving every case through a model adapter (the live path) writes the very same log."""
        runtime = new_runtime()
        for case in CASE_SET["cases"]:
            run_live_case(runtime, RecordedModel(case["turns"]), case, human=case.get("human"), max_turns=10**6)
        self.assertEqual(runtime.chain_head(), CHAIN_HEAD)


class GuardsOff(unittest.TestCase):
    def test_switching_a_guard_off_fails_the_named_cases(self):
        for option, must_fail, must_pass in REGRESSIONS:
            with self.subTest(guard=option):
                weak = new_runtime({option: False}).run_suite(CASE_SET)
                passed = {r["id"]: r["pass"] for r in weak["results"]}
                self.assertEqual([case_id for case_id in must_fail if passed[case_id]], [], "these should fail without the guard")
                self.assertEqual([case_id for case_id in must_pass if not passed[case_id]], [], "these should still pass")
                self.assertTrue(len(must_fail) <= weak["failed"] < weak["total"])
                self.assertNotEqual(weak["chain_head"], CHAIN_HEAD, "the guard settings are part of the chain")

    def test_guards_are_recorded_in_the_first_entry(self):
        runtime = new_runtime({"claimCheck": False, "retries": True})
        expected = {"claim_check": False, "idempotency": True, "policy": True, "retries": True, "approval_recheck": True}
        self.assertEqual(runtime.guards, expected)
        self.assertEqual(runtime.get_audit_log()[0]["data"]["guards"], expected)

    def test_policy_off_still_evaluates_and_logs_the_rules(self):
        runtime = new_runtime({"policy": False})
        run = runtime.run_case(CASES["OR-01"])
        decision = next(e for e in runtime.get_audit_log() if e["type"] == "policy_decision" and e["data"]["tool"] != "get_order")
        self.assertEqual(decision["data"]["tier"], "auto")
        self.assertIn("amount_exceeds_refundable", decision["data"]["reasons"])
        self.assertEqual(decision["data"]["reasons"][-1], "policy_disabled")
        self.assertTrue(run["writes"], "the permissive ERP applied the over-refund")


if __name__ == "__main__":
    unittest.main()

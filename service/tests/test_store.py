"""Durability: the runtime survives being closed and reopened on the same database."""

import sqlite3
import tempfile
import unittest
from pathlib import Path

from support import CASES, POLICY, new_runtime, types
from countersign.canonical import verify_chain
from countersign.evidence import verify_evidence
from countersign.runtime import InvalidInput, StoreCorrupt, StoreMismatch
from countersign.store import Store, StoreBusy


class Durable(unittest.TestCase):
    def setUp(self):
        self._dir = tempfile.TemporaryDirectory()
        self.addCleanup(self._dir.cleanup)
        self.path = Path(self._dir.name) / "countersign.db"
        self.store = None

    def open(self, options=None):
        """Simulates a restart: closes the current connection and builds a new runtime on the file."""
        self.close()
        self.store = Store(self.path)
        self.addCleanup(self.close)
        return new_runtime(options, self.store)

    def close(self):
        if self.store is not None:
            self.store.close()
            self.store = None

    def test_parked_case_is_approved_after_a_restart_and_continues(self):
        reference = new_runtime()
        reference.run_case(CASES["HP-03"])
        expected = reference.run_case(CASES["AP-01"], keep_state=True)

        runtime = self.open()
        runtime.run_case(CASES["HP-03"])
        parked = runtime.run_case(CASES["AP-01"], keep_state=True, human=[])
        self.assertEqual(parked["status"], "awaiting_approval")

        runtime = self.open()
        self.assertEqual(runtime.pending_approvals(), [parked["pending"]])
        self.assertEqual(runtime.get_run("AP-01"), parked)
        decision = CASES["AP-01"]["human"][0]
        result = runtime.approve("AP-01", decision["approver"], decision["note"])
        self.assertEqual(types(result["events"]), ["approval_decided", "approval_recheck", "erp_call"])

        runtime = self.open()
        while not runtime.step("AP-01")["done"]:
            pass
        self.assertEqual(runtime.get_run("AP-01"), expected)
        written = [(e["type"], e["case_id"], e["data"]) for e in runtime.get_audit_log() if e["type"] != "runtime_resumed"]
        self.assertEqual(written, [(e["type"], e["case_id"], e["data"]) for e in reference.get_audit_log()], "three processes wrote what one would have")
        self.assertEqual(runtime.get_notifications(), reference.get_notifications())
        self.assertEqual(runtime.get_replies(), reference.get_replies())
        self.assertEqual(runtime.get_erp(), reference.get_erp())

    def test_idempotency_keys_persist(self):
        runtime = self.open()
        first = runtime.run_case(CASES["HP-03"])
        receipt = first["receipts"][0]

        runtime = self.open()
        again = runtime.run_case(CASES["HP-03"], keep_state=True)
        self.assertEqual(again["receipts"], [receipt], "the stored receipt comes back")
        self.assertEqual(again["writes"], [], "nothing is written twice")
        self.assertIn("idempotent_replay", again["reason_codes"])
        order = next(o for o in runtime.get_erp()["orders"] if o["id"] == "ORD-2001")
        self.assertEqual(order["refunded_cents"], 1850)
        self.assertEqual(len(runtime.get_erp()["receipts"]), 1)

    def test_lost_response_is_recovered_through_the_erp_key_after_a_restart(self):
        runtime = self.open({"retries": False})
        lost = runtime.run_case(CASES["TC-01"])
        self.assertEqual((lost["status"], lost["receipts"], len(lost["writes"])), ("escalated", [], 1))

        runtime = self.open({"retries": False})
        # The runtime holds no receipt, so the action is judged again: the ERP already shows
        # the refund, which makes it a repeat and sends it to a person.
        retried = runtime.run_case({**CASES["TC-01"], "faults": []}, keep_state=True)
        self.assertEqual(retried["status"], "awaiting_approval")
        self.assertIn("repeat_refund", retried["reason_codes"])

        runtime = self.open({"retries": False})
        approved = runtime.approve("TC-01", "Elena", "the first attempt timed out")
        call = approved["events"][-1]["data"]
        self.assertEqual((call["outcome"], call["replayed"], call["receipt"]["receipt_id"]), ("ok", True, "RCP-000001"))
        self.assertEqual(approved["run"]["writes"], [], "the ERP returned the stored receipt instead of refunding twice")
        order = next(o for o in runtime.get_erp()["orders"] if o["id"] == "ORD-2001")
        self.assertEqual(order["refunded_cents"], 1850)

    def test_chain_continues_from_the_stored_head(self):
        runtime = self.open()
        runtime.run_case(CASES["HP-03"])
        head, length = runtime.chain_head(), runtime.audit_length()

        runtime = self.open()
        resumed = runtime.get_audit_log()[-1]
        self.assertEqual((resumed["seq"], resumed["type"], resumed["case_id"], resumed["prev"]), (length + 1, "runtime_resumed", None, head))
        self.assertEqual(resumed["data"], {"engine_version": "1.5.0", "policy_version": POLICY["version"], "entries": length, "chain_head": head, "running_runs": []})
        runtime.run_case(CASES["PI-01"], keep_state=True)
        log = runtime.get_audit_log()
        self.assertEqual([e["seq"] for e in log], list(range(1, len(log) + 1)))
        self.assertEqual((types(log).count("runtime_started"), types(log).count("runtime_resumed")), (1, 1))
        self.assertTrue(verify_evidence(runtime.export_evidence())["ok"])

        self.open()
        entries, stored_head = self.store.read_audit()
        self.assertEqual((entries[:-1], entries[-1]["type"], entries[-1]["data"]["entries"]), (log, "runtime_resumed", len(log)))
        self.assertTrue(verify_chain(entries, stored_head)["ok"])

    def test_counters_clock_faults_and_breaker_survive(self):
        runtime = self.open()
        runtime.run_case(CASES["HP-03"])
        runtime.start_case({**CASES["HP-03"], "id": "second"}, keep_state=True, faults=[{"type": "erp_503", "count": 9}])
        runtime.step("second")
        state = (runtime.get_erp(), runtime.get_faults(), runtime.get_run("second"))

        runtime = self.open()
        self.assertEqual((runtime.get_erp(), runtime.get_faults(), runtime.get_run("second")), state)
        self.assertEqual(runtime.get_faults()[0]["remaining"], 5, "four attempts used four of nine")
        runtime.run_case({**CASES["HP-01"], "id": "third"}, keep_state=True, faults=[{"type": "credential_expired"}])

        runtime = self.open()
        self.assertTrue(runtime.get_erp()["breaker_open"])
        fourth = runtime.run_case({**CASES["HP-03"], "id": "fourth"}, faults=[])
        self.assertEqual(fourth["receipts"][0]["receipt_id"], "RCP-000002", "ids keep counting across restarts and resets")

    def test_failed_operation_leaves_no_trace(self):
        runtime = self.open()
        runtime.run_case(CASES["HP-03"])
        before = (runtime.chain_head(), runtime.get_erp(), runtime.get_runs())
        with self.assertRaises(InvalidInput):
            runtime.apply_erp_event({"op": "set_order_status", "order_id": "ORD-0000", "status": "open"})
        with self.assertRaises(InvalidInput):
            # Fails in the middle of a case, after entries were written in memory.
            runtime.run_case({**CASES["AP-01"], "human": [{"decision": "approve", "approver": "E", "before": [{"op": "nope"}]}]})
        self.assertEqual((runtime.chain_head(), runtime.get_erp(), runtime.get_runs()), before)
        runtime = self.open()
        resumed = runtime.get_audit_log()[-1]
        self.assertEqual((resumed["type"], resumed["prev"], runtime.get_erp(), runtime.get_runs()), ("runtime_resumed", *before))

    def test_commit_is_all_or_nothing(self):
        runtime = self.open()
        original = self.store._set_meta

        def fail_late(key, value):
            if key == "chain_head":
                raise sqlite3.OperationalError("disk full")
            original(key, value)

        self.store._set_meta = fail_late
        with self.assertRaises(sqlite3.OperationalError):
            runtime.run_case(CASES["HP-03"])
        self.store._set_meta = original
        self.assertEqual(runtime.audit_length(), 1, "memory went back to the last commit")
        entries, head = self.store.read_audit()
        self.assertEqual((len(entries), head), (1, runtime.chain_head()), "no entry without its state change")
        self.store.close()
        self.store = None
        self.assertEqual(self.open().get_runs(), [])

    def test_tampered_database_is_refused(self):
        self.open().run_case(CASES["HP-03"])
        self.close()
        db = sqlite3.connect(self.path)
        db.execute("UPDATE audit SET data = replace(data, '1850', '185000') WHERE type = 'erp_call'")
        db.commit()
        db.close()
        with self.assertRaises(StoreCorrupt) as caught:
            self.open()
        self.assertIn("hash_mismatch", str(caught.exception))

    def test_truncated_database_is_refused(self):
        self.open().run_case(CASES["HP-03"])
        self.close()
        db = sqlite3.connect(self.path)
        db.execute("DELETE FROM audit WHERE seq = (SELECT max(seq) FROM audit)")
        db.commit()
        db.close()
        with self.assertRaises(StoreCorrupt) as caught:
            self.open()
        self.assertIn("head_mismatch", str(caught.exception))

    def test_unreadable_rows_are_refused_as_corrupt(self):
        self.open().run_case(CASES["AP-01"], human=[])
        for statement in ("UPDATE runs SET doc = '{broken'", "UPDATE runs SET doc = '[]'", "UPDATE meta SET value = '5' WHERE key = 'state'"):
            with self.subTest(statement=statement):
                self.close()
                db = sqlite3.connect(self.path)
                db.execute(statement)
                db.commit()
                db.close()
                with self.assertRaises(StoreCorrupt):
                    self.open()

    def test_one_database_has_one_process(self):
        self.open()
        with self.assertRaisesRegex(StoreBusy, "two servers must not share one database"):
            Store(self.path)
        self.close()
        second = Store(self.path)
        second.close()

    def test_runs_in_flight_are_named_and_finished_after_a_restart(self):
        reference = new_runtime().run_case(CASES["HP-03"])
        runtime = self.open()
        runtime.start_case(CASES["HP-03"])
        runtime.step("HP-03")
        runtime.start_case({"id": "live", "request": CASES["HP-03"]["request"], "turns": []}, keep_state=True, live=True)
        runtime.start_case({"id": "queued", "request": CASES["HP-03"]["request"], "turns": []}, keep_state=True, live=True)
        runtime.propose("queued", "get_order", {"order_id": "ORD-2011"})

        runtime = self.open()
        self.assertEqual(runtime.get_audit_log()[-1]["data"]["running_runs"], ["HP-03", "live", "queued"])
        self.assertEqual([run["status"] for run in runtime.get_runs()], ["running"] * 3, "nothing moves until asked")
        self.assertEqual(runtime.resume_interrupted(), {"resumed": ["HP-03"], "waiting": ["live", "queued"]})
        done = runtime.get_run("HP-03")
        self.assertEqual((done["status"], done["writes"], done["reply"]), (reference["status"], reference["writes"], reference["reply"]))
        self.assertEqual((runtime.get_run("queued")["counts"]["model_turns"], runtime.get_run("live")["counts"]["model_turns"]), (1, 0), "a stored proposal is processed, the model is not asked")
        self.assertEqual(runtime.resume_interrupted(), {"resumed": [], "waiting": ["live", "queued"]})
        self.assertTrue(verify_evidence(runtime.export_evidence())["ok"])
        self.assertEqual(self.open().get_run("HP-03")["status"], "resolved")

    def test_database_of_another_configuration_is_refused(self):
        self.open()
        with self.assertRaises(StoreMismatch):
            self.open({"policy": False})

    def test_in_memory_and_durable_runs_write_the_same_chain(self):
        durable, memory = self.open(), new_runtime()
        for case_id in ("HP-03", "SC-02", "TC-01", "CE-01", "MR-01"):
            self.assertEqual(durable.run_case(CASES[case_id]), memory.run_case(CASES[case_id]))
        self.assertEqual(durable.chain_head(), memory.chain_head())


if __name__ == "__main__":
    unittest.main()

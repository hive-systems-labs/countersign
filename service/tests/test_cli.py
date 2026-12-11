import contextlib
import importlib.util
import io
import json
import os
import shutil
import socket
import sqlite3
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from support import CASES, CHAIN_HEAD, DATA_DIR, ERP, POLICY, SERVICE_DIR
from countersign.__main__ import main
from countersign.runtime import Runtime
from countersign.store import Store


def run(*argv):
    """(exit code, stdout, stderr) of one CLI invocation in this process."""
    out, err = io.StringIO(), io.StringIO()
    with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
        code = main(list(argv))
    return code, out.getvalue(), err.getvalue()


class Cli(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.tmp = Path(directory.name)

    def test_eval_passes_and_prints_the_chain_head(self):
        code, out, _ = run("eval")
        self.assertEqual(code, 0)
        self.assertIn("212 of 212 passed", out)
        self.assertIn(f"chain head {CHAIN_HEAD}", out)
        self.assertIn("happy_path", out)
        self.assertNotIn("FAIL", out)

    def test_eval_exits_non_zero_when_a_case_fails(self):
        code, out, _ = run("eval", "--off", "claimCheck")
        self.assertEqual(code, 1)
        self.assertIn("FAIL PC-01", out)
        self.assertIn("guards off: claimCheck", out)
        code, out, _ = run("eval", "--off", "policy", "--json")
        self.assertEqual(code, 1)
        self.assertGreater(json.loads(out)["failed"], 0)

    def test_documented_command_line(self):
        done = subprocess.run([sys.executable, "-m", "countersign", "eval"], cwd=SERVICE_DIR, capture_output=True, text=True, encoding="utf-8", timeout=120)
        self.assertEqual(done.returncode, 0, done.stderr)
        self.assertIn(CHAIN_HEAD, done.stdout)

    def test_run_case(self):
        code, out, _ = run("run-case", "SC-02")
        self.assertEqual(code, 0)
        self.assertIn("approval_recheck", out)
        self.assertIn("status escalated", out)
        self.assertIn("matches the expected outcome", out)
        code, _, err = run("run-case", "NOPE-1")
        self.assertEqual(code, 2)
        self.assertIn("no case with id NOPE-1", err)

    def test_live_model_is_refused_without_a_key(self):
        with mock.patch.dict(os.environ):
            os.environ.pop("ANTHROPIC_API_KEY", None)
            code, out, err = run("run-case", "HP-03", "--model", "claude")
        self.assertEqual(code, 2)
        self.assertIn("ANTHROPIC_API_KEY is not set", err)
        self.assertEqual(out, "")

    def test_verify(self):
        bundle = self.tmp / "evidence.json"
        self.assertEqual(run("run-case", "AP-01", "--evidence", str(bundle))[0], 0)
        code, out, _ = run("verify", str(bundle))
        head = json.loads(bundle.read_text(encoding="utf-8"))["chain_head"]
        self.assertEqual((code, out.strip()), (0, f"OK: 17 entries, chain head {head}"))
        self.assertEqual(run("verify", str(bundle), "--expect-head", head)[0], 0)
        code, out, _ = run("verify", str(bundle), "--expect-head", "0" * 64)
        self.assertEqual((code, out.strip()), (1, "FAILED: expected_head"))

        tampered = json.loads(bundle.read_text(encoding="utf-8"))
        tampered["audit_log"][7]["data"]["tier"] = "auto"
        bundle.write_text(json.dumps(tampered), encoding="utf-8")
        code, out, _ = run("verify", str(bundle))
        self.assertEqual((code, out.strip()), (1, "FAILED: chain (chain broken at seq 8: hash_mismatch)"))

        bundle.write_text("{not json", encoding="utf-8")
        self.assertEqual(run("verify", str(bundle))[:2], (1, "FAILED: json\n"))
        code, out, err = run("verify", str(self.tmp / "missing.json"))
        self.assertEqual((code, out, "Traceback" in err, err.startswith("cannot read")), (2, "", False, True))

    def test_verify_reads_the_file_strictly(self):
        bundle = self.tmp / "evidence.json"
        self.assertEqual(run("run-case", "HP-03", "--evidence", str(bundle))[0], 0)
        text = bundle.read_text(encoding="utf-8")
        entries = json.loads(text)["entries"]
        forged = {
            "number": text.replace(f'"entries": {entries}', f'"entries": {entries}.0'),
            "duplicate_key": text.replace('"seq": 2,', '"data": {"forged": true}, "seq": 2,'),
            "format": text.replace('"format":', '"signature": "x", "format":', 1),
            "json": "[" * 200000,
        }
        for error, content in forged.items():
            with self.subTest(error=error):
                self.assertNotEqual(content, text)
                bundle.write_text(content, encoding="utf-8")
                code, out, err = run("verify", str(bundle))
                self.assertEqual((code, out.strip(), err), (1, f"FAILED: {error}", ""))
        bundle.write_bytes(b"\xff\xfe{}")
        self.assertEqual(run("verify", str(bundle))[:2], (1, "FAILED: json\n"))

    def test_an_expected_head_must_be_a_hash(self):
        bundle = self.tmp / "evidence.json"
        self.assertEqual(run("run-case", "HP-03", "--evidence", str(bundle))[0], 0)
        for head in ("", "abc", "0" * 63, "G" * 64):
            with self.subTest(head=head), self.assertRaises(SystemExit) as stopped:
                run("verify", str(bundle), "--expect-head", head)
            self.assertEqual(stopped.exception.code, 2)

    def test_startup_problems_are_one_line_and_never_a_traceback(self):
        def refused(*argv, env=None):
            with mock.patch.dict(os.environ, env or {}):
                try:
                    code, out, err = run(*argv)
                except SystemExit as stopped:  # argparse refused an argument
                    self.assertEqual(stopped.code, 2)
                    return ""
            self.assertEqual((code, "Traceback" in err, len(err.strip().splitlines())), (2, False, 1), err)
            return err

        refused("serve", "--port", "99999")
        refused("serve", "--port", "-1")
        refused("serve", "--max-body", "-1")
        refused("serve", "--max-turns", "0")
        self.assertIn("without brackets", refused("serve", "--port", "0", "--host", "[::1]"))
        self.assertIn("not an address of this machine", refused("serve", "--port", "0", "--host", "no-such-host.invalid"))
        refused("serve", "--port", "0", "--db", str(self.tmp / "missing" / "x.db"))
        refused("serve", "--port", "0", "--data", str(self.tmp / "nowhere"))
        refused("eval", "--data", str(self.tmp / "nowhere"))
        refused("eval", "--evidence", str(self.tmp / "missing" / "e.json"))
        not_a_database = self.tmp / "notes.db"
        not_a_database.write_text("these are notes, not a database", encoding="utf-8")
        refused("serve", "--port", "0", "--db", str(not_a_database))
        for token in (" " + "t" * 30, "t" * 30 + "\n", "t" * 15 + " " + "t" * 15):
            self.assertIn("no whitespace", refused("serve", "--port", "0", env={"COUNTERSIGN_TOKEN": token}))
        with socket.socket() as taken:
            taken.bind(("127.0.0.1", 0))
            taken.listen(1)
            refused("serve", "--port", str(taken.getsockname()[1]))

    def serve_once(self, db, env=None):
        """Start the server on a free port and stop it at once; returns (code, stdout, stderr)."""
        with mock.patch.dict(os.environ, {"COUNTERSIGN_TOKEN": "t" * 30, **(env or {})}):
            os.environ.pop("ANTHROPIC_API_KEY", None)
            with mock.patch("http.server.ThreadingHTTPServer.serve_forever", side_effect=KeyboardInterrupt):
                return run("serve", "--port", "0", "--db", str(db))

    def test_runs_left_in_flight_are_finished_or_named_at_startup(self):
        db = self.tmp / "state.db"
        store = Store(db)
        runtime = Runtime(POLICY, ERP, store=store, clock="wall")
        runtime.start_case({**CASES["HP-03"], "id": "recorded"}, keep_state=True)
        runtime.step("recorded")
        runtime.start_case({"id": "live", "request": CASES["HP-03"]["request"], "turns": []}, keep_state=True, live=True)
        store.close()  # the process dies here, with both runs still running

        code, out, err = self.serve_once(db)
        self.assertEqual((code, err), (0, ""))
        self.assertIn("finished after an interrupted run: recorded", out)
        self.assertIn("live runs waiting for POST /v1/runs/<id>/advance: live", out)
        self.assertIn("needed for every request except GET /v1/health", out)
        store = Store(db)
        self.addCleanup(store.close)
        entries, _ = store.read_audit()
        resumed = next(e for e in entries if e["type"] == "runtime_resumed")
        self.assertEqual(resumed["data"]["running_runs"], ["recorded", "live"])
        closed = [e for e in entries if e["type"] == "case_closed"]
        self.assertEqual([(e["case_id"], e["data"]["status"], e["seq"] > resumed["seq"]) for e in closed], [("recorded", "resolved", True)])

    def test_a_database_in_use_or_damaged_is_refused_in_one_line(self):
        db = self.tmp / "state.db"
        store = Store(db)
        Runtime(POLICY, ERP, store=store, clock="wall").run_case(CASES["HP-03"])
        code, _, err = self.serve_once(db)
        self.assertEqual((code, "Traceback" in err), (2, False))
        self.assertIn("in use by another Countersign process", err)
        store.close()
        for statement in ("UPDATE runs SET doc = '{broken'", "UPDATE runs SET doc = '{}'", "UPDATE meta SET value = 'x' WHERE key = 'state'"):
            with self.subTest(statement=statement):
                connection = sqlite3.connect(db)
                connection.execute(statement)
                connection.commit()
                connection.close()
                code, out, err = self.serve_once(db)
                self.assertEqual((code, "Traceback" in err, len(err.strip().splitlines())), (2, False, 1), err)

    def test_serve_refuses_a_short_token(self):
        with mock.patch.dict(os.environ, {"COUNTERSIGN_TOKEN": "short"}):
            code, _, err = run("serve", "--port", "0")
        self.assertEqual(code, 2)
        self.assertIn("at least 16 characters", err)

    def test_verify_reports_a_malformed_bundle_instead_of_failing(self):
        bundle = self.tmp / "odd.json"
        for content in ("[]", "5", '{"format": "countersign-evidence/1", "audit_log": []}'):
            bundle.write_text(content, encoding="utf-8")
            code, out, _ = run("verify", str(bundle))
            self.assertEqual((code, out.strip()), (1, "FAILED: format"))



class Round3(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.tmp = Path(directory.name)

    def data(self, **replaced):
        """A copy of the data directory with some files replaced by the given text."""
        target = self.tmp / f"data{len(list(self.tmp.iterdir()))}"
        shutil.copytree(DATA_DIR, target)
        for name, text in replaced.items():
            (target / f"{name}.json").write_text(text, encoding="utf-8")
        return target

    def test_a_data_directory_of_the_wrong_shape_is_one_line_and_exit_2(self):
        wrong = [
            ("policy", "{}", "policy.json: 'version' is missing"), ("policy", "[]", "policy.json: must be a JSON object"),
            ("erp", "{}", "erp.json: 'epoch_ms' is missing"), ("erp", "[]", "erp.json: must be a JSON object"),
            ("cases", "{}", "cases.json: 'cases' is missing"), ("cases", "[]", "cases.json: must be a JSON object"),
            ("cases", "{broken", "cases.json: not valid UTF-8 JSON"), ("erp", '{"epoch_ms": 1.5, "customers": [], "orders": []}', "erp.json: 'epoch_ms' is missing or is not of type int"),
        ]
        for name, text, expected in wrong:
            directory = self.data(**{name: text})
            for command in (("eval",), ("serve", "--port", "0"), ("run-case", "HP-03")):
                with self.subTest(file=name, text=text, command=command[0]):
                    code, out, err = run(*command, "--data", str(directory))
                    self.assertEqual((code, "Traceback" in err, len(err.strip().splitlines())), (2, False, 1), err)
                    self.assertIn(expected, err)

    def test_a_policy_with_an_unimplemented_write_tool_is_refused_by_name(self):
        policy = json.loads(json.dumps(POLICY))
        policy["tools"]["waive_fee"] = {"kind": "write", "target": "order_id", "money": False, "args": {"order_id": {"type": "string"}}}
        directory = self.data(policy=json.dumps(policy))
        for command in (("eval",), ("serve", "--port", "0"), ("run-case", "HP-03")):
            code, out, err = run(*command, "--data", str(directory))
            lines = err.strip().splitlines()
            # eval first notes that the policy was edited; the refusal is the last line either way.
            self.assertEqual((code, "Traceback" in err, len(lines)), (2, False, 2 if command[0] == "eval" else 1), err)
            self.assertIn("policy: write tool waive_fee is not implemented", lines[-1])

    def test_eval_says_when_the_policy_is_not_the_one_the_cases_were_written_for(self):
        self.assertEqual(run("eval")[2], "")
        policy = json.loads(json.dumps(POLICY))
        policy["limits"]["auto_max_cents"] = 4000
        code, out, err = run("eval", "--data", str(self.data(policy=json.dumps(policy))))
        self.assertEqual((code, len(err.strip().splitlines())), (1, 1))
        self.assertIn(f"the case set was written for policy {POLICY['version']}", err)
        self.assertIn("FAIL", out)

    def test_verify_does_not_read_a_file_over_the_limit(self):
        evidence = self.tmp / "evidence.json"
        self.assertEqual(run("eval", "--evidence", str(evidence))[0], 0)
        size = evidence.stat().st_size
        self.assertEqual(run("verify", str(evidence))[0], 0)
        self.assertEqual(run("verify", str(evidence), "--max-bytes", str(size))[0], 0)
        with mock.patch.object(Path, "read_bytes", side_effect=AssertionError("the file was read")):
            code, out, _ = run("verify", str(evidence), "--max-bytes", str(size - 1))
        self.assertEqual((code, out.startswith("FAILED: too_large")), (1, True))
        huge = self.tmp / "huge.json"
        with huge.open("wb") as handle:
            handle.truncate(8 * 1024 * 1024 + 1)  # sparse: nothing is written
        self.assertEqual((run("verify", str(huge))[0], run("verify", str(huge))[1].startswith("FAILED: too_large")), (1, True))

    def test_a_token_that_no_header_can_carry_is_refused_at_startup(self):
        for token in ("contraseña-larga-0123456789", "tökén-" + "t" * 30, "☃" * 20):
            with mock.patch.dict(os.environ, {"COUNTERSIGN_TOKEN": token}):
                code, out, err = run("serve", "--port", "0")
            self.assertEqual((code, len(err.strip().splitlines()), token in err + out), (2, 1, False), err)
            self.assertIn("printable ASCII", err)

    def serve_once(self, *argv):
        with mock.patch.dict(os.environ, {"COUNTERSIGN_TOKEN": "t" * 30}):
            os.environ.pop("ANTHROPIC_API_KEY", None)
            with mock.patch("http.server.ThreadingHTTPServer.serve_forever", side_effect=KeyboardInterrupt):
                return run("serve", "--port", "0", *argv)

    def test_serve_uses_the_wall_clock_unless_told_otherwise(self):
        db = self.tmp / "state.db"
        code, out, err = self.serve_once("--db", str(db))
        self.assertEqual(code, 0, err)
        self.assertIn("clock: wall clock, UTC", out)
        self.assertEqual(self.serve_once("--db", str(db))[0], 0, "a second start on the same database")
        code, out, err = self.serve_once("--db", str(db), "--clock", "simulated")
        self.assertEqual((code, len(err.strip().splitlines())), (2, 1), err)
        self.assertIn("clock mode (wall there, simulated here)", err)
        store = Store(db)
        self.addCleanup(store.close)
        entries, _ = store.read_audit()
        self.assertEqual([e["type"] for e in entries], ["runtime_started", "clock_mode", "runtime_resumed"])
        self.assertGreater(entries[0]["ts"], ERP["epoch_ms"], "a real time, not the seed's")
        self.assertIn("clock: simulated", self.serve_once("--clock", "simulated")[1])
        code, out, err = self.serve_once("--open-reads")
        self.assertIn("bank details included", err)

    @unittest.skipUnless(socket.has_ipv6, "no IPv6 on this system")
    def test_serve_listens_on_ipv6_loopback(self):
        code, out, err = self.serve_once("--host", "::1")
        if code != 0:
            self.skipTest("::1 cannot be bound here")
        self.assertRegex(out, r"Countersign API on http://\[::1\]:[0-9]+/v1/health")
        self.assertNotIn("beyond loopback", err)


class BuildData(unittest.TestCase):
    """scripts/build_data.py, run against a copy of the data directory."""

    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.data = Path(directory.name) / "data"
        shutil.copytree(DATA_DIR, self.data)
        spec = importlib.util.spec_from_file_location("build_data", SERVICE_DIR.parent / "scripts" / "build_data.py")
        self.script = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(self.script)
        self.script.DATA = self.data

    def build(self, *argv):
        out, err = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            try:
                code = self.script.main(list(argv))
            except SystemExit as stopped:
                code = stopped.code
        return code, out.getvalue(), err.getvalue()

    def snapshot(self):
        return {path.name: (path.read_bytes(), path.stat().st_mtime_ns) for path in self.data.iterdir()}

    def test_only_a_run_without_arguments_writes(self):
        self.assertEqual(self.build("--check")[:2], (0, "data files are in sync (212 cases)\n"))
        before = self.snapshot()
        for argv, code in ((["--help"], 0), (["-h"], 0), (["--bogus"], 2), (["check"], 2), (["--check", "extra"], 2), (["--check"], 0)):
            self.assertEqual(self.build(*argv)[0], code, argv)
            self.assertEqual(self.snapshot(), before, f"{argv} wrote a file")
        (self.data / "cases.js").write_bytes(b"stale")
        self.assertEqual(self.build("--check")[:2], (1, "out of date: cases.js\n"))
        self.assertEqual(self.build()[:2], (0, "wrote 4 files, 212 cases\n"))
        self.assertEqual({name: content for name, (content, _) in self.snapshot().items()}, {name: content for name, (content, _) in before.items()})

    def test_a_checkout_with_crlf_is_not_reported_as_out_of_date(self):
        for name in ("cases.json", "policy.js"):
            path = self.data / name
            path.write_bytes(path.read_bytes().replace(b"\n", b"\r\n"))
        code, out, _ = self.build("--check")
        self.assertEqual(code, 0)
        self.assertIn("content is in sync, but line endings differ (CRLF checkout): cases.json, policy.js", out)
        (self.data / "erp.js").write_bytes(b"stale\r\n")
        self.assertEqual(self.build("--check")[:2], (1, "out of date: erp.js\n"))

    def test_the_case_set_names_the_policy_it_was_written_for(self):
        from countersign.__main__ import policy_fingerprint

        written = json.loads((self.data / "cases.json").read_text(encoding="utf-8"))["written_for_policy"]
        self.assertEqual(written, {"version": POLICY["version"], "sha256": policy_fingerprint(POLICY)})
        self.assertEqual(self.build("--check")[2], "")
        policy = json.loads(json.dumps(POLICY))
        policy["limits"]["auto_max_cents"] = 4000
        (self.data / "policy.json").write_text(json.dumps(policy), encoding="utf-8")
        self.assertIn("not the policy the expected outcomes were written for", self.build("--check")[2])


if __name__ == "__main__":
    unittest.main()

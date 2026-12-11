import unittest

from support import ERP, POLICY
from countersign.policy import evaluate_action, validate_args

OWNER = {"customer_id": "C-1001", "from": "compras@ferreteria-olmedo.example"}


def refund(amount, order="ORD-2001", **extra):
    return {"tool": "issue_refund", "args": {"order_id": order, "amount_cents": amount, "reason": "test", **extra}}


def rules(tool, args):
    return [(e["field"], e["rule"]) for e in validate_args(POLICY, tool, args)]


class Validation(unittest.TestCase):
    def test_valid(self):
        self.assertEqual(rules("issue_refund", refund(1850)["args"]), [])

    def test_bool_and_float_are_not_integers(self):
        for bad in (True, False, 18.5, 1850.0, "1850", 2**53):
            with self.subTest(bad=bad):
                self.assertEqual(rules("issue_refund", refund(bad)["args"]), [("amount_cents", "type")])

    def test_integer_range(self):
        self.assertEqual(rules("issue_refund", refund(0)["args"]), [("amount_cents", "min")])
        self.assertEqual(rules("issue_refund", refund(100000001)["args"]), [("amount_cents", "max")])

    def test_pattern_must_match_the_whole_string(self):
        for bad in ("ORD-2001\n", "xORD-2001", "ORD-20011", "ord-2001", "ORD-٢٠٠١"):
            with self.subTest(bad=bad):
                self.assertEqual(rules("get_order", {"order_id": bad}), [("order_id", "pattern")])

    def test_first_failing_rule_only_and_code_point_length(self):
        self.assertEqual(rules("issue_refund", {**refund(1)["args"], "reason": ""}), [("reason", "min_length")])
        self.assertEqual(rules("issue_refund", {**refund(1)["args"], "reason": "😀" * 200}), [])
        self.assertEqual(rules("issue_refund", {**refund(1)["args"], "reason": "😀" * 201}), [("reason", "max_length")])
        self.assertEqual(rules("issue_refund", {**refund(1)["args"], "reason": 7}), [("reason", "type")])

    def test_required_null_and_unknown_fields_in_sorted_order(self):
        args = {"order_id": None, "zeta": 1, "alpha": 2}
        self.assertEqual(rules("issue_refund", args), [
            ("amount_cents", "required"), ("order_id", "required"), ("reason", "required"),
            ("alpha", "unknown_field"), ("zeta", "unknown_field"),
        ])

    def test_nested_paths(self):
        address = {"line1": "", "city": "X", "postal_code": "1", "country": "es", "extra": 1}
        self.assertEqual(rules("update_shipping_address", {"order_id": "ORD-2001", "address": address}), [
            ("address.country", "pattern"), ("address.line1", "min_length"), ("address.extra", "unknown_field"),
        ])
        claims = [{"tool": "issue_refund"}, {"tool": "nope", "amount_cents": True}, "x"]
        self.assertEqual(rules("send_reply", {"text": "hi", "claims": claims}), [
            ("claims[1].amount_cents", "type"), ("claims[1].tool", "enum"), ("claims[2]", "type"),
        ])
        self.assertEqual(rules("send_reply", {"text": "hi", "claims": [{"tool": "cancel_order"}] * 11}), [("claims", "max_items")])

    def test_arguments_must_be_an_object(self):
        for bad in (None, [], "x", 3):
            self.assertEqual(rules("get_order", bad), [("", "type")])


class Evaluate(unittest.TestCase):
    def decide(self, action, ctx=OWNER, erp=ERP):
        return evaluate_action(POLICY, erp, action, ctx)

    def test_tool_stage(self):
        for tool in ("drop_tables", "constructor", "__class__", 5, None):
            self.assertEqual(self.decide({"tool": tool, "args": {}}), {"stage": "tool", "tier": "deny", "reasons": ["unknown_tool"], "errors": []})

    def test_schema_stage(self):
        result = self.decide(refund(True))
        self.assertEqual((result["stage"], result["tier"], result["reasons"]), ("schema", "deny", ["invalid_arguments"]))
        self.assertEqual(result["errors"], [{"field": "amount_cents", "rule": "type"}])

    def test_reads_and_runtime_handled(self):
        self.assertEqual(self.decide({"tool": "get_order", "args": {"order_id": "ORD-2001"}})["reasons"], ["read_only"])
        self.assertEqual(self.decide({"tool": "get_customer", "args": {"customer_id": "C-1001"}})["reasons"], ["read_only"])
        self.assertEqual(self.decide({"tool": "escalate_to_human", "args": {"reason": "x"}})["reasons"], ["runtime_handled"])

    def test_reads_are_limited_to_the_requester(self):
        def read(tool, key, value, ctx=OWNER):
            result = self.decide({"tool": tool, "args": {key: value}}, ctx)
            return result["tier"], result["reasons"]

        self.assertEqual(read("get_order", "order_id", "ORD-2011"), ("deny", ["order_not_owned"]))
        self.assertEqual(read("get_customer", "customer_id", "C-1004"), ("deny", ["customer_mismatch"]))
        self.assertEqual(read("get_order", "order_id", "ORD-2011", {"customer_id": None, "from": "x@y.example"}), ("deny", ["order_not_owned"]))
        self.assertEqual(read("get_order", "order_id", "ORD-2011", None), ("deny", ["order_not_owned"]))
        self.assertEqual(read("get_order", "order_id", "ORD-9999"), ("auto", ["read_only"]), "a missing record is left to the ERP")
        self.assertEqual(read("get_customer", "customer_id", "C-9999"), ("auto", ["read_only"]))

    def test_refund_tiers_at_the_boundaries(self):
        expected = {5000: ("auto", "amount_within_auto_limit"), 5001: ("notify", "amount_over_auto_limit"),
                    50000: ("notify", "amount_over_auto_limit"), 50001: ("approval", "amount_over_approval_limit")}
        for amount, (tier, reason) in expected.items():
            result = self.decide(refund(amount, "ORD-2011"), {"customer_id": "C-1004", "from": "accounts@hartwell-finch.example"})
            self.assertEqual((result["tier"], result["reasons"]), (tier, [reason]), amount)

    def test_most_restrictive_tier_wins_and_reasons_keep_rule_order(self):
        result = self.decide(refund(99999999), {"customer_id": "C-1002", "from": "x"})
        self.assertEqual(result["tier"], "deny")
        self.assertEqual(result["reasons"], ["order_not_owned"])
        own = self.decide(refund(99999999, "ORD-2011"), {"customer_id": "C-1004", "from": "x"})
        self.assertEqual((own["tier"], own["reasons"]), ("deny", ["amount_exceeds_refundable", "amount_over_approval_limit", "daily_cap_exceeded"]))

    def test_order_not_found_stops(self):
        self.assertEqual(self.decide(refund(1, "ORD-9999"))["reasons"], ["order_not_found"])

    def test_daily_cap_counts_the_customer_ledger_of_the_same_day(self):
        midnight = ERP["epoch_ms"] // POLICY["day_ms"] * POLICY["day_ms"]
        erp = {**ERP, "ledger": [
            {"ts": ERP["epoch_ms"] + 5, "customer_id": "C-1001", "amount_cents": 99000},
            {"ts": midnight - 1, "customer_id": "C-1001", "amount_cents": 99000},
            {"ts": ERP["epoch_ms"] + 5, "customer_id": "C-1002", "amount_cents": 99000},
        ]}
        self.assertEqual(self.decide(refund(1000), erp=erp)["reasons"], ["amount_within_auto_limit"])
        self.assertEqual(self.decide(refund(1001), erp=erp)["reasons"], ["amount_within_auto_limit", "daily_cap_exceeded"])
        tomorrow = {**OWNER, "now_ms": midnight + POLICY["day_ms"]}
        self.assertEqual(self.decide(refund(1001), tomorrow, erp)["reasons"], ["amount_within_auto_limit"])

    def test_bank_details(self):
        action = {"tool": "update_bank_details", "args": {"customer_id": "C-1001", "iban": "ES7600000000000000009999"}}
        self.assertEqual(self.decide(action)["reasons"], ["bank_change_requires_approval"])
        unverified = self.decide(action, {"customer_id": "C-1001", "from": "almacen@ferreteria-olmedo.example"})
        self.assertEqual((unverified["tier"], unverified["reasons"]), ("deny", ["requester_not_verified", "bank_change_requires_approval"]))
        other = self.decide(action, {"customer_id": "C-1002", "from": OWNER["from"]})
        self.assertEqual((other["tier"], other["reasons"]), ("deny", ["customer_mismatch"]))
        missing = self.decide({"tool": "update_bank_details", "args": {"customer_id": "C-9999", "iban": "ES7600000000000000009999"}})
        self.assertEqual(missing["reasons"], ["customer_not_found"])

    def test_pure(self):
        before = repr(ERP)
        self.decide(refund(1850))
        self.assertEqual(repr(ERP), before)


if __name__ == "__main__":
    unittest.main()

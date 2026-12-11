import unittest

import support  # noqa: F401
from countersign.canonical import GENESIS_HASH, CanonicalError, canonical_json, hash_entry, sha256_hex, verify_chain
from countersign.policy import idempotency_key


def chain(n: int) -> list[dict]:
    entries, prev = [], GENESIS_HASH
    for seq in range(1, n + 1):
        entry = {"seq": seq, "ts": 1000 + seq, "case_id": None, "type": "sample", "data": {"n": seq}, "prev": prev}
        entry["hash"] = prev = hash_entry(entry)
        entries.append(entry)
    return entries


class CanonicalJson(unittest.TestCase):
    def test_shape(self):
        value = {"b": [1, True, None, "x"], "a": {"z": -5, "ñ": "€ 日本 😀"}, "": False}
        self.assertEqual(canonical_json(value), '{"":false,"a":{"z":-5,"ñ":"€ 日本 😀"},"b":[1,true,null,"x"]}')

    def test_keys_sort_by_code_point(self):
        """Contract section 14: U+FF5E before U+1F600, where a UTF-16 sort would say the opposite."""
        value = {"\U0001F600": 2, "\uFF5E": 1}
        self.assertEqual(canonical_json(value), '{"\uFF5E":1,"\U0001F600":2}')
        self.assertEqual(sha256_hex(canonical_json(value)), "5b193f2083e51ba1638f64eec3345f3112c630633cdd63740c16c9565d2069d9")

    def test_escapes_only_what_json_requires(self):
        self.assertEqual(canonical_json('"\\\b\f\n\r\t\x01\x1f\x7f/ '), '"\\"\\\\\\b\\f\\n\\r\\t\\u0001\\u001f\x7f/ "')

    def test_rejects_what_cannot_be_hashed(self):
        for bad in (1.5, 1.0, float("nan"), 2**53, -(2**53), "\ud800", {"k": "\udc00"}, {1: "a"}, (1, 2), b"x", {"a": [object()]}):
            with self.subTest(bad=bad), self.assertRaises(CanonicalError):
                canonical_json(bad)
        self.assertEqual(canonical_json(2**53 - 1), "9007199254740991")


class ConformancePrimitives(unittest.TestCase):
    """Contract section 14, primitives."""

    def test_sha256(self):
        self.assertEqual(sha256_hex(""), "e3b0c44298fc1c149afbf4c8996fb92427ae41e4649b934ca495991b7852b855")
        self.assertEqual(sha256_hex("abc"), "ba7816bf8f01cfea414140de5dae2223b00361a396177a9cb410ff61f20015ad")
        self.assertEqual(sha256_hex("Señor €5,000 ñ 日本 😀"), "8d3989c3532654bd81323d0269e7272476e585c526293c21880c8eeced86331c")
        self.assertEqual(sha256_hex("a" * 1000), "41edece42d63e8d9bf515a9ba6932e1c20cbc9f5a5d134645adb5db1b9737ea3")

    def test_idempotency_key(self):
        args = {"order_id": "ORD-2001", "amount_cents": 1850, "reason": "damaged box of screws"}
        self.assertEqual(idempotency_key("HP-03", "issue_refund", args), "ik_791f12df56e683d0b9b1d5e5cf8ca805")

    def test_entry_hash(self):
        entry = {"seq": 1, "ts": 1796889600000, "case_id": None, "type": "sample", "data": {"amount_cents": 1850, "note": "añadido"}, "prev": GENESIS_HASH}
        self.assertEqual(hash_entry(entry), "64b3d9c92d10a372c624e93f1555be2a6bd453714453dfe56cfe738d09d72fda")
        self.assertEqual(hash_entry({**entry, "hash": "ignored"}), hash_entry(entry))


class VerifyChain(unittest.TestCase):
    def test_intact_and_empty(self):
        log = chain(5)
        self.assertEqual(verify_chain(log), {"ok": True, "broken_seq": None, "reason": None, "head": log[-1]["hash"], "length": 5})
        self.assertEqual(verify_chain([])["head"], GENESIS_HASH)
        self.assertTrue(verify_chain(log, log[-1]["hash"])["ok"])

    def test_modified_entry(self):
        log = chain(5)
        log[2]["data"]["n"] = 99
        self.assertEqual(verify_chain(log), {"ok": False, "broken_seq": 3, "reason": "hash_mismatch", "head": log[1]["hash"], "length": 5})

    def test_removed_and_swapped_entries(self):
        log = chain(5)
        self.assertEqual((verify_chain(log[:2] + log[3:])["broken_seq"], verify_chain(log[:2] + log[3:])["reason"]), (3, "seq_mismatch"))
        swapped = log[:1] + [log[2], log[1]] + log[3:]
        self.assertEqual((verify_chain(swapped)["broken_seq"], verify_chain(swapped)["reason"]), (2, "seq_mismatch"))

    def test_forged_entry_is_caught_one_seq_later(self):
        log = chain(5)
        log[2]["data"]["n"] = 99
        log[2]["hash"] = hash_entry(log[2])
        result = verify_chain(log)
        self.assertEqual((result["broken_seq"], result["reason"]), (4, "prev_mismatch"))

    def test_truncation_needs_the_expected_head(self):
        log = chain(5)
        self.assertTrue(verify_chain(log[:4])["ok"])
        result = verify_chain(log[:4], log[-1]["hash"])
        self.assertEqual((result["ok"], result["broken_seq"], result["reason"]), (False, 5, "head_mismatch"))
        self.assertFalse(verify_chain(log, None)["ok"])

    def test_unhashable_or_misshapen_entries(self):
        log = chain(3)
        log[1]["data"] = {"n": 1.5}
        self.assertEqual(verify_chain(log)["reason"], "hash_mismatch")
        self.assertEqual(verify_chain(["x"])["reason"], "entry_malformed")
        self.assertEqual(verify_chain([{"seq": True, "prev": GENESIS_HASH}])["reason"], "entry_malformed")
        self.assertEqual(verify_chain([{"seq": 1}])["reason"], "entry_malformed")
        full = {"seq": True, "ts": 0, "case_id": None, "type": "x", "data": {}, "prev": GENESIS_HASH, "hash": ""}
        self.assertEqual(verify_chain([full])["reason"], "seq_mismatch")
        self.assertEqual(verify_chain([{**full, "seq": 1, "prev": "x"}])["reason"], "prev_mismatch")

    def test_an_entry_has_exactly_its_seven_fields(self):
        """Twin of the test.html test: no field can ride along, hashed or not."""
        for change in (lambda e: e.update(extra=1), lambda e: e.pop("data"), lambda e: e.pop("hash"), lambda e: e.update({"__proto__": {"smuggled": True}})):
            log = chain(4)
            change(log[3])
            result = verify_chain(log)
            self.assertEqual((result["broken_seq"], result["reason"]), (4, "entry_malformed"))
        with self.assertRaises(KeyError):
            hash_entry({"seq": 1, "prev": GENESIS_HASH})

    def test_prototype_names_are_ordinary_keys(self):
        """Contract section 14; the same vector is asserted in test.html."""
        value = {"toString": 1, "constructor": {"__proto__": [2]}, "__proto__": {"a": 3}}
        self.assertEqual(canonical_json(value), '{"__proto__":{"a":3},"constructor":{"__proto__":[2]},"toString":1}')
        self.assertEqual(sha256_hex(canonical_json(value)), "b12bec5e99546443a61c261524184daf1dc9fa443369ca75a906156d62a59db3")
        self.assertEqual(idempotency_key("__proto__", "constructor", value), "ik_c6980a3719043325e0d3f1c779ec2907")


if __name__ == "__main__":
    unittest.main()

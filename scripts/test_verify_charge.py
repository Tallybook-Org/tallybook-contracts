#!/usr/bin/env python3
"""Tests for scripts/verify-charge.py.

The offline half is checked against the committed cross-repo vectors in
fixtures/merkle/, which the Rust contract tests also read, so the tool
and the contract can't drift apart without one of them failing. The
on-chain half runs against a fake RPC server that answers the way
stellar-rpc does; those tests are skipped when stellar-sdk is missing.

Run: python3 scripts/test_verify_charge.py
"""
import contextlib
import copy
import importlib.util
import io
import json
import os
import pathlib
import tempfile
import unittest

ROOT = pathlib.Path(__file__).resolve().parent.parent
FIXTURES = ROOT / "fixtures" / "merkle"

_spec = importlib.util.spec_from_file_location("verify_charge", ROOT / "scripts" / "verify-charge.py")
vc = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(vc)

try:
    import stellar_sdk  # noqa: F401

    HAVE_SDK = True
except ImportError:
    HAVE_SDK = False

# The documented testnet statement from docs/src/guides/verifying-a-charge.md:
# one record, so its leaf is the anchored usage_root and the proof is empty.
TESTNET_LINE = {
    "operator": "GDOLCHAOYP63BEHGAUJJS5IVQNUXLPBWCHO2HZRBTZRU52XBMW2TRJLM",
    "seq": 1,
    "record": {
        "amount": "100000",
        "consumer": "GAJ46LDZSSYAB4YY6VMPM763P652ZROT7TBG3YYE3BZBAUZDXYDDK6OY",
        "endpoint_method": "GET",
        "endpoint_path": "/v1/search",
        "ledger": 5510357,
        "price_v": 1,
        "reqid": "ab" * 32,
        "units": 1,
    },
    "proof": [],
}
TESTNET_ROOT = "4156f949f4e7601dcbaaef2fe0536362c13bb40fd8e0bc57e1f2126ee75df860"


def load(name):
    with open(FIXTURES / name, encoding="utf-8") as handle:
        return json.load(handle)


def run_cli(args, line=None):
    """Runs main() and returns (exit code, stdout)."""
    with tempfile.TemporaryDirectory() as tmp:
        if line is not None:
            path = os.path.join(tmp, "line.json")
            with open(path, "w", encoding="utf-8") as handle:
                json.dump(line, handle)
            args = [path] + args
        out, err = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            code = vc.main(args)
        return code, out.getvalue() + err.getvalue()


class RecordEncodingTest(unittest.TestCase):
    def test_every_committed_vector_encodes_byte_for_byte(self):
        for record in load("records.json")["records"]:
            with self.subTest(record["label"]):
                encoded = vc.record_xdr(record)
                self.assertEqual(encoded.hex(), record["record_bytes"])
                self.assertEqual(vc.leaf_hash(encoded).hex(), record["leaf"])

    def test_endpoint_from_method_and_path_matches_the_vector(self):
        for record in load("records.json")["records"]:
            with self.subTest(record["label"]):
                derived = vc.endpoint_hash(record["endpoint_method"], record["endpoint_path"])
                self.assertEqual(derived.hex(), record["endpoint"])
                without_hex = {k: v for k, v in record.items() if k != "endpoint"}
                self.assertEqual(vc.record_xdr(without_hex).hex(), record["record_bytes"])

    def test_endpoint_that_disagrees_with_method_and_path_is_refused(self):
        record = dict(load("records.json")["records"][0], endpoint_path="/v1/other")
        with self.assertRaises(vc.LineError):
            vc.record_xdr(record)

    def test_the_documented_testnet_record_folds_to_its_anchored_root(self):
        leaf, root = vc.offline_root(TESTNET_LINE)
        self.assertEqual(leaf.hex(), TESTNET_ROOT)
        self.assertEqual(root.hex(), TESTNET_ROOT)

    def test_bad_fields_are_refused(self):
        base = load("records.json")["records"][0]
        cases = {
            "amount too big": {"amount": str(2**127)},
            "amount not a number": {"amount": "1.5"},
            "amount a bool": {"amount": True},
            "negative units": {"units": -1},
            "ledger over u32": {"ledger": 2**32},
            "short reqid": {"reqid": "ab"},
            "bad checksum": {"consumer": base["consumer"][:-1] + "A"},
            "secret key as consumer": {
                "consumer": "SAIRCEIRCEIRCEIRCEIRCEIRCEIRCEIRCEIRCEIRCEIRCEIRCEIRCAAA"
            },
        }
        for name, change in cases.items():
            with self.subTest(name), self.assertRaises(vc.LineError):
                vc.record_xdr(dict(base, **change))


class FoldTest(unittest.TestCase):
    def test_every_committed_tree_folds_to_its_root(self):
        for name in ("single-leaf.json", "four-leaves.json", "seven-leaves.json"):
            tree = load(name)
            for proof in tree["proofs"]:
                with self.subTest(name, leaf=proof["leaf"][:8]):
                    leaf = bytes.fromhex(proof["leaf"])
                    nodes = [bytes.fromhex(node) for node in proof["proof"]]
                    self.assertEqual(vc.fold(leaf, nodes).hex(), tree["root"])

    def test_a_proof_longer_than_the_contract_accepts_is_refused(self):
        line = dict(TESTNET_LINE, proof=["00" * 32] * (vc.MAX_PROOF_NODES + 1))
        with self.assertRaises(vc.LineError):
            vc.offline_root(line)


class OfflineCliTest(unittest.TestCase):
    def test_yes_against_the_right_root(self):
        code, out = run_cli(["--root", TESTNET_ROOT], TESTNET_LINE)
        self.assertEqual(code, 0, out)
        self.assertIn("verdict:       yes (offline fold)", out)

    def test_no_when_the_amount_was_changed(self):
        line = copy.deepcopy(TESTNET_LINE)
        line["record"]["amount"] = "100001"
        code, out = run_cli(["--root", TESTNET_ROOT], line)
        self.assertEqual(code, 1, out)
        self.assertIn("verdict:       no", out)

    def test_unchecked_without_a_root_or_network(self):
        code, out = run_cli([], TESTNET_LINE)
        self.assertEqual(code, 0, out)
        self.assertIn("unchecked", out)
        self.assertIn(TESTNET_ROOT, out)

    def test_json_output(self):
        code, out = run_cli(["--root", TESTNET_ROOT, "--json"], TESTNET_LINE)
        self.assertEqual(code, 0, out)
        self.assertEqual(json.loads(out)["verdict"], "yes")

    def test_malformed_line_exits_2(self):
        line = copy.deepcopy(TESTNET_LINE)
        del line["record"]["reqid"]
        code, out = run_cli(["--root", TESTNET_ROOT], line)
        self.assertEqual(code, 2, out)
        self.assertIn("can't check this line", out)


class _Response:
    def __init__(self, value=None, error=None):
        self.error = error
        self.results = None
        if value is not None:

            class _Result:
                xdr = value.to_xdr()

            self.results = [_Result()]


class FakeServer:
    """Answers simulate_transaction like stellar-rpc, from a scripted statement."""

    def __init__(self, statement_root, verify_answer):
        self.statement_root = statement_root
        self.verify_answer = verify_answer  # True, False or an error string
        self.calls = []

    def simulate_transaction(self, tx):
        from stellar_sdk import scval

        op = tx.transaction.operations[0]
        invoke = op.host_function.invoke_contract
        function = invoke.function_name.sc_symbol.decode()
        self.calls.append((function, invoke.args))
        if function == "get_statement":
            if self.statement_root is None:
                return _Response(error="HostError: Error(Contract, #2)")
            return _Response(
                scval.to_map({scval.to_symbol("usage_root"): scval.to_bytes(self.statement_root)})
            )
        if isinstance(self.verify_answer, str):
            return _Response(error=self.verify_answer)
        return _Response(scval.to_bool(self.verify_answer))


@unittest.skipUnless(HAVE_SDK, "stellar-sdk is not installed")
class OnChainTest(unittest.TestCase):
    PASSPHRASE = vc.NETWORKS["testnet"][1]

    def check(self, server, line=TESTNET_LINE):
        return vc.check_on_chain(line, vc.TESTNET_STATEMENT_REGISTRY, "unused", self.PASSPHRASE, server)

    def test_sends_the_same_record_bytes_and_proof_the_contract_expects(self):
        server = FakeServer(bytes.fromhex(TESTNET_ROOT), True)
        result = self.check(server)
        self.assertTrue(result.verdict)
        self.assertEqual(result.statement_root.hex(), TESTNET_ROOT)
        function, args = server.calls[1]
        self.assertEqual(function, "verify_charge")
        self.assertEqual(args[1].u64.uint64, 1)
        self.assertEqual(args[2].to_xdr_bytes(), vc.record_xdr(TESTNET_LINE["record"]))
        self.assertEqual(args[3].vec.sc_vec, [])

    def test_contract_false_is_a_no(self):
        result = self.check(FakeServer(bytes.fromhex(TESTNET_ROOT), False))
        self.assertFalse(result.verdict)

    def test_contract_errors_are_named(self):
        result = self.check(FakeServer(bytes.fromhex(TESTNET_ROOT), "HostError: Error(Contract, #15)"))
        self.assertIsNone(result.verdict)
        self.assertIn("RecordConsumerMismatch", result.error)

    def test_missing_statement_is_named(self):
        result = self.check(FakeServer(None, True))
        self.assertIsNone(result.verdict)
        self.assertIn("NotFound", result.error)

    def test_contract_operator_uses_a_placeholder_source(self):
        line = dict(TESTNET_LINE, operator=load("records.json")["records"][3]["consumer"])
        server = FakeServer(bytes.fromhex(TESTNET_ROOT), True)
        self.assertTrue(self.check(server, line).verdict)


if __name__ == "__main__":
    unittest.main()

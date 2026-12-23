#!/usr/bin/env python3
"""Checks one invoice line against an anchored Tallybook statement.

A buyer who has one line of an operator's invoice wants a yes or a no:
was this request, at this amount, really part of the statement the
operator anchored on chain? This tool answers that from the line alone,
with no stellar-cli install and no account of the buyer's own.

It does the check twice, in two independent ways:

  1. Offline. It rebuilds the usage record's XDR bytes, derives the
     leaf (sha256(sha256(record_bytes))) and folds the proof with the
     same sorted-pair rule as contracts/statement-registry/src/merkle.rs.
     That needs only the Python standard library, so it runs anywhere,
     and it shows the root that the line claims to belong to.
  2. On chain (with --network). It reads the statement with
     get_statement and asks the deployed statement_registry itself, by
     simulating verify_charge over RPC. A simulation submits nothing,
     signs nothing and costs nothing, so the buyer needs no key.

The verdict is "yes" only when the contract says true. The offline
root is printed beside the anchored root, so a "no" shows where the
line and the statement disagree.

Usage:
    python3 scripts/verify-charge.py LINE.json                 # offline
    python3 scripts/verify-charge.py LINE.json --network testnet
    python3 scripts/verify-charge.py LINE.json --root <64-hex> # offline, against a known root

LINE.json holds one invoice line:

    {
      "contract_id": "C...",         # statement_registry; optional, see below
      "operator": "G...",
      "seq": 1,
      "record": {
        "amount": "100000",          # i128, as a string
        "consumer": "G..." or "C...",
        "endpoint": "<64-hex>",      # or "endpoint_method" + "endpoint_path"
        "ledger": 5510357,
        "price_v": 1,
        "reqid": "<64-hex>",
        "units": 1
      },
      "proof": ["<64-hex>", ...]
    }

The contract ID comes from --contract, then the line's contract_id,
then TB_STATEMENT_REGISTRY_ID (the same variable the collector in the
tallybook repo reads), then the documented testnet deployment.

The on-chain check needs the stellar-sdk package
(`pip install stellar-sdk`). The offline check does not.

Exit status: 0 for yes, 1 for no, 2 when the line can't be checked.
"""
import argparse
import base64
import hashlib
import json
import os
import sys

TESTNET_STATEMENT_REGISTRY = "CCT5AAVONSVWQGMINQN7TOJGSUZE6KUIFSSMEN2USNNEZFWR5ZX6UKU3"
NETWORKS = {
    "testnet": (
        "https://soroban-testnet.stellar.org",
        "Test SDF Network ; September 2015",
    ),
    "mainnet": (
        "https://mainnet.sorobanrpc.com",
        "Public Global Stellar Network ; September 2015",
    ),
}

# Mirrors storage::MAX_PROOF_NODES. verify_charge refuses longer proofs.
MAX_PROOF_NODES = 32

# Mirrors contracts/statement-registry/src/error.rs. The numbers are
# frozen there ("never renumbered once committed"), so they are safe to
# copy.
CONTRACT_ERRORS = {
    2: "NotFound: no statement with this operator and seq",
    3: "BadPeriod",
    4: "BadAmounts",
    5: "EmptyStatement",
    6: "PriceVersionUnknown",
    7: "PriceVersionStale",
    8: "ChannelMismatch",
    9: "IndexFull",
    10: "NotAnchored",
    11: "NotDisputed",
    12: "CreditTooLarge",
    13: "ProofTooLong: the proof has more than 32 nodes",
    14: "PeriodSpansPriceChange",
    15: "RecordConsumerMismatch: the line's consumer is not the statement's consumer",
    16: "RecordPriceMismatch: the line's price_v is not the statement's price book version",
    17: "RecordOutsidePeriod: the line's ledger is outside the statement's period",
}

# The field order of UsageRecord's XDR map. Soroban encodes a
# #[contracttype] struct as an ScVal::Map with its symbol keys sorted,
# which for these names is also alphabetical.
RECORD_FIELDS = ("amount", "consumer", "endpoint", "ledger", "price_v", "reqid", "units")


class LineError(ValueError):
    """The line is malformed, so it can't be checked at all."""


class RpcError(RuntimeError):
    """The RPC server could not be reached or answered with junk."""


# ---------------------------------------------------------------- XDR ---

SCV_U32 = 3
SCV_U64 = 5
SCV_I128 = 10
SCV_BYTES = 13
SCV_SYMBOL = 15
SCV_MAP = 17
SCV_ADDRESS = 18
SC_ADDRESS_ACCOUNT = 0
SC_ADDRESS_CONTRACT = 1

STRKEY_ACCOUNT = 6 << 3  # "G..."
STRKEY_CONTRACT = 2 << 3  # "C..."


def _u32(n):
    return n.to_bytes(4, "big")


def _crc16_xmodem(data):
    crc = 0
    for byte in data:
        crc ^= byte << 8
        for _ in range(8):
            crc = ((crc << 1) ^ 0x1021) if crc & 0x8000 else crc << 1
            crc &= 0xFFFF
    return crc


def decode_strkey(text):
    """Returns (version_byte, 32-byte payload) for a G... or C... key."""
    if not isinstance(text, str) or len(text) != 56:
        raise LineError(f"not a Stellar account or contract address: {text!r}")
    try:
        raw = base64.b32decode(text)
    except ValueError as exc:
        raise LineError(f"not a Stellar address: {text!r}") from exc
    version, payload, checksum = raw[0], raw[1:33], raw[33:]
    if _crc16_xmodem(raw[:33]).to_bytes(2, "little") != checksum:
        raise LineError(f"bad checksum in address {text!r}")
    if version not in (STRKEY_ACCOUNT, STRKEY_CONTRACT):
        raise LineError(f"consumer must be a G... account or C... contract: {text!r}")
    return version, payload


def _hex32(value, name):
    try:
        raw = bytes.fromhex(value)
    except (TypeError, ValueError) as exc:
        raise LineError(f"{name} must be 64 hex characters") from exc
    if len(raw) != 32:
        raise LineError(f"{name} must be 64 hex characters")
    return raw


def _int_field(record, name, low, high):
    value = record.get(name)
    if isinstance(value, bool) or not isinstance(value, (int, str)):
        raise LineError(f"record.{name} is missing or not a number")
    try:
        number = int(value)
    except ValueError as exc:
        raise LineError(f"record.{name} is not a whole number: {value!r}") from exc
    if not low <= number <= high:
        raise LineError(f"record.{name} is out of range: {value!r}")
    return number


def endpoint_hash(method, path_template):
    """sha256(method || " " || path_template), as leaf.rs documents."""
    return hashlib.sha256(f"{method} {path_template}".encode()).digest()


def record_xdr(record):
    """The XDR bytes of `record` as a UsageRecord ScVal::Map."""
    if not isinstance(record, dict):
        raise LineError("record must be an object")

    if "endpoint" in record:
        endpoint = _hex32(record["endpoint"], "record.endpoint")
        if "endpoint_method" in record or "endpoint_path" in record:
            given = endpoint_hash(record.get("endpoint_method"), record.get("endpoint_path"))
            if given != endpoint:
                raise LineError(
                    "record.endpoint does not match sha256(endpoint_method + ' ' + endpoint_path)"
                )
    elif "endpoint_method" in record and "endpoint_path" in record:
        endpoint = endpoint_hash(record["endpoint_method"], record["endpoint_path"])
    else:
        raise LineError("record needs endpoint, or endpoint_method and endpoint_path")

    amount = _int_field(record, "amount", -(2**127), 2**127 - 1)
    ledger = _int_field(record, "ledger", 0, 2**32 - 1)
    price_v = _int_field(record, "price_v", 0, 2**32 - 1)
    units = _int_field(record, "units", 0, 2**64 - 1)
    reqid = _hex32(record.get("reqid"), "record.reqid")
    version, key = decode_strkey(record.get("consumer"))

    def symbol(name):
        raw = name.encode()
        return _u32(SCV_SYMBOL) + _u32(len(raw)) + raw + b"\0" * (-len(raw) % 4)

    def bytes32(raw):
        return _u32(SCV_BYTES) + _u32(32) + raw

    amount_bits = amount & ((1 << 128) - 1)
    if version == STRKEY_ACCOUNT:
        # ScAddress::Account(PublicKey::Ed25519(key))
        consumer = _u32(SCV_ADDRESS) + _u32(SC_ADDRESS_ACCOUNT) + _u32(0) + key
    else:
        consumer = _u32(SCV_ADDRESS) + _u32(SC_ADDRESS_CONTRACT) + key

    values = {
        "amount": _u32(SCV_I128) + amount_bits.to_bytes(16, "big"),
        "consumer": consumer,
        "endpoint": bytes32(endpoint),
        "ledger": _u32(SCV_U32) + _u32(ledger),
        "price_v": _u32(SCV_U32) + _u32(price_v),
        "reqid": bytes32(reqid),
        "units": _u32(SCV_U64) + units.to_bytes(8, "big"),
    }
    out = _u32(SCV_MAP) + _u32(1) + _u32(len(RECORD_FIELDS))
    for name in RECORD_FIELDS:
        out += symbol(name) + values[name]
    return out


# ------------------------------------------------------------- merkle ---


def leaf_hash(record_bytes):
    """Mirrors leaf.rs: sha256(sha256(record_bytes))."""
    return hashlib.sha256(hashlib.sha256(record_bytes).digest()).digest()


def fold(leaf, proof):
    """Mirrors merkle.rs: sorted-pair folding, smaller node first."""
    node = leaf
    for sibling in proof:
        lo, hi = (node, sibling) if node <= sibling else (sibling, node)
        node = hashlib.sha256(lo + hi).digest()
    return node


def parse_proof(proof):
    if not isinstance(proof, list):
        raise LineError("proof must be a list of 64-hex nodes")
    if len(proof) > MAX_PROOF_NODES:
        raise LineError(f"proof has {len(proof)} nodes; verify_charge accepts at most {MAX_PROOF_NODES}")
    return [_hex32(node, f"proof[{i}]") for i, node in enumerate(proof)]


def offline_root(line):
    """Returns (leaf, root) that the line's record and proof fold to."""
    leaf = leaf_hash(record_xdr(line.get("record")))
    return leaf, fold(leaf, parse_proof(line.get("proof", [])))


# ------------------------------------------------------------ on chain ---


class ChainResult:
    def __init__(self, verdict, statement_root=None, error=None):
        self.verdict = verdict  # True, False or None when the call failed
        self.statement_root = statement_root
        self.error = error


def contract_error_text(message):
    """Turns a simulation error like 'Error(Contract, #15)' into its name."""
    marker = "Error(Contract, #"
    start = message.find(marker)
    if start < 0:
        return None
    digits = message[start + len(marker):].split(")", 1)[0]
    if not digits.isdigit():
        return None
    code = int(digits)
    return f"contract error #{code} {CONTRACT_ERRORS.get(code, '(unknown)')}"


def check_on_chain(line, contract_id, rpc_url, passphrase, server=None):
    """Reads the statement and simulates verify_charge. Needs stellar-sdk."""
    try:
        from stellar_sdk import (
            Account,
            Address,
            SorobanServer,
            TransactionBuilder,
            scval,
            xdr,
        )
        from stellar_sdk.exceptions import ConnectionError as SdkConnectionError
    except ImportError as exc:
        raise SystemExit("--network needs the stellar-sdk package: pip install stellar-sdk") from exc

    operator = line.get("operator")
    decode_strkey(operator)
    seq = _int_field(line, "seq", 0, 2**64 - 1)
    record = xdr.SCVal.from_xdr_bytes(record_xdr(line.get("record")))
    proof = [scval.to_bytes(node) for node in parse_proof(line.get("proof", []))]

    server = server or SorobanServer(rpc_url)
    # A simulation needs a source account but never checks its sequence
    # or signature, so the operator's own address serves; the buyer
    # needs no account. A C... operator can't be a source, so fall back
    # to the all-zero account key, which simulation accepts the same way.
    source = operator if operator.startswith("G") else (
        "GAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAWHF"
    )

    def simulate(function, args):
        tx = (
            TransactionBuilder(Account(source, 0), passphrase, base_fee=100)
            .append_invoke_contract_function_op(contract_id, function, args)
            .set_timeout(30)
            .build()
        )
        try:
            response = server.simulate_transaction(tx)
        except SdkConnectionError as exc:
            raise RpcError(f"could not reach the RPC server: {exc}") from exc
        if response.error:
            return None, response.error
        return xdr.SCVal.from_xdr(response.results[0].xdr), None

    operator_arg = Address(operator).to_xdr_sc_val()
    seq_arg = scval.to_uint64(seq)

    statement, error = simulate("get_statement", [operator_arg, seq_arg])
    if error:
        return ChainResult(None, error=contract_error_text(error) or error)
    statement_root = None
    for entry in statement.map.sc_map:
        if entry.key.sym.sc_symbol.decode() == "usage_root":
            statement_root = entry.val.bytes.sc_bytes

    verdict, error = simulate(
        "verify_charge", [operator_arg, seq_arg, record, scval.to_vec(proof)]
    )
    if error:
        return ChainResult(None, statement_root, contract_error_text(error) or error)
    return ChainResult(verdict.b, statement_root)


# ---------------------------------------------------------------- main ---


def main(argv=None):
    parser = argparse.ArgumentParser(description="Check one invoice line against its anchored statement.")
    parser.add_argument("line", help="path to the invoice line JSON, or - for stdin")
    parser.add_argument("--network", choices=sorted(NETWORKS), help="also ask the deployed contract")
    parser.add_argument("--rpc", help="RPC URL; overrides the network's default")
    parser.add_argument("--contract", help="statement_registry contract ID")
    parser.add_argument("--root", help="offline only: the anchored usage_root to compare with")
    parser.add_argument("--json", action="store_true", help="print the result as JSON")
    args = parser.parse_args(argv)

    try:
        if args.line == "-":
            line = json.load(sys.stdin)
        else:
            with open(args.line, encoding="utf-8") as handle:
                line = json.load(handle)
        if not isinstance(line, dict):
            raise LineError("the invoice line must be a JSON object")
        leaf, root = offline_root(line)
        expected = _hex32(args.root, "--root") if args.root else None
    except (OSError, json.JSONDecodeError, LineError) as exc:
        print(f"can't check this line: {exc}", file=sys.stderr)
        return 2

    result = {"leaf": leaf.hex(), "offline_root": root.hex()}
    verdict = None
    if expected is not None:
        result["expected_root"] = expected.hex()
        verdict = root == expected

    if args.network:
        contract = (
            args.contract
            or line.get("contract_id")
            or os.environ.get("TB_STATEMENT_REGISTRY_ID")
            or TESTNET_STATEMENT_REGISTRY
        )
        rpc_url, passphrase = NETWORKS[args.network]
        try:
            chain = check_on_chain(line, contract, args.rpc or rpc_url, passphrase)
        except (LineError, RpcError) as exc:
            print(f"can't check this line: {exc}", file=sys.stderr)
            return 2
        result.update({"network": args.network, "contract": contract})
        if chain.statement_root is not None:
            result["anchored_root"] = chain.statement_root.hex()
        if chain.error:
            result["contract_error"] = chain.error
        verdict = chain.verdict if chain.verdict is not None else False

    if verdict is None:
        result["verdict"] = "unchecked"
    else:
        result["verdict"] = "yes" if verdict else "no"

    if args.json:
        print(json.dumps(result, indent=2))
    else:
        print(f"leaf:          {result['leaf']}")
        print(f"offline root:  {result['offline_root']}")
        for key, label in (("expected_root", "expected root"), ("anchored_root", "anchored root")):
            if key in result:
                print(f"{label}: {' ' * (13 - len(label))}{result[key]}")
        if "contract_error" in result:
            print(f"contract says: {result['contract_error']}")
        if result["verdict"] == "unchecked":
            print("verdict:       unchecked (pass --network or --root to compare)")
        else:
            where = f"verify_charge on {args.network}" if args.network else "offline fold"
            print(f"verdict:       {result['verdict']} ({where})")

    if result["verdict"] == "unchecked":
        return 0
    return 0 if result["verdict"] == "yes" else 1


if __name__ == "__main__":
    sys.exit(main())

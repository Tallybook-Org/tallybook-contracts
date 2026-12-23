#!/usr/bin/env python3
"""Runs the whole statement lifecycle on testnet, from nothing, and
prints a link to every transaction.

It is the repeatable version of the hand-run walkthrough in
docs/src/developers/invoking.md. Each run:

  1. makes two fresh throwaway accounts, an operator and a consumer,
     and funds them from testnet's friendbot,
  2. uploads both wasm files from target/ and deploys a fresh
     price_book and statement_registry (never the documented
     deployment, whose IDs other code depends on),
  3. publishes a price schedule, waits for a billing period to close,
     and anchors a statement over a real four-record usage tree,
  4. checks one record with verify_charge (true), and the same record
     with its amount changed (false),
  5. opens a dispute as the consumer,
  6. resolves it with a credit, signed by both parties in one
     transaction, which `stellar contract invoke` alone can't do,
  7. reads the statement and the dispute back to show the end state.

Every step must succeed or the script exits non-zero. The keys exist
only in this process; nothing is written to disk and no secret is
printed.

Usage (after `make build`):
    python3 scripts/testnet-dispute-flow.py

Requires the stellar-sdk package: `pip install stellar-sdk`.
"""
import hashlib
import json
import os
import pathlib
import sys
import time
import urllib.error
import urllib.request

from stellar_sdk import (
    Address,
    Asset,
    Keypair,
    Network,
    SorobanServer,
    TransactionBuilder,
    scval,
    xdr,
)
from stellar_sdk.auth import authorize_entry
from stellar_sdk.soroban_rpc import GetTransactionStatus

ROOT = pathlib.Path(__file__).resolve().parent.parent
WASM_DIR = ROOT / "target" / "wasm32v1-none" / "release"
RPC = os.environ.get("STELLAR_RPC_URL", "https://soroban-testnet.stellar.org")
FRIENDBOT = "https://friendbot.stellar.org"
PASSPHRASE = Network.TESTNET_NETWORK_PASSPHRASE
EXPLORER = "https://stellar.expert/explorer/testnet/tx/"

server = SorobanServer(RPC)
steps = []


def say(text):
    print(text, flush=True)


def fund(keypair):
    # friendbot turns away urllib's default User-Agent with a 403, so the
    # request names itself. A few retries cover friendbot's own hiccups.
    request = urllib.request.Request(
        f"{FRIENDBOT}/?addr={keypair.public_key}",
        headers={"User-Agent": "tallybook-contracts-testnet-scenario"},
    )
    for attempt in range(4):
        try:
            with urllib.request.urlopen(request, timeout=60):
                return
        except urllib.error.HTTPError as exc:
            if attempt == 3:
                raise SystemExit(f"friendbot refused {keypair.public_key}: HTTP {exc.code}") from exc
            time.sleep(5 * (attempt + 1))


def submit(label, signer, build, co_signer=None):
    """Simulates, signs and submits one Soroban operation.

    Returns the simulated return value, which is what the transaction
    returns, because simulation and execution run the same code on the
    same state.
    """
    account = server.load_account(signer.public_key)
    builder = TransactionBuilder(account, PASSPHRASE, base_fee=100).set_timeout(300)
    tx = build(builder).build()
    simulated = server.simulate_transaction(tx)
    if simulated.error:
        raise SystemExit(f"{label}: simulation failed: {simulated.error}")
    returned = xdr.SCVal.from_xdr(simulated.results[0].xdr)

    tx = server.prepare_transaction(tx, simulated)
    if co_signer is not None:
        valid_until = server.get_latest_ledger().sequence + 200
        op = tx.transaction.operations[0]
        for i, entry in enumerate(op.auth):
            if entry.credentials.type != xdr.SorobanCredentialsType.SOROBAN_CREDENTIALS_SOURCE_ACCOUNT:
                op.auth[i] = authorize_entry(entry, co_signer, valid_until, PASSPHRASE)
    tx.sign(signer)

    sent = server.send_transaction(tx)
    if sent.error_result_xdr:
        raise SystemExit(f"{label}: rejected on submit: {sent.error_result_xdr}")
    result = server.poll_transaction(sent.hash, max_attempts=60)
    if result.status != GetTransactionStatus.SUCCESS:
        raise SystemExit(f"{label}: transaction {sent.hash} ended {result.status}")
    steps.append({"step": label, "tx": sent.hash, "ledger": result.ledger})
    say(f"  {label}: {EXPLORER}{sent.hash}")
    return returned


def call(signer, contract, function, args, label, co_signer=None):
    return submit(
        label,
        signer,
        lambda b: b.append_invoke_contract_function_op(contract, function, args),
        co_signer,
    )


def read(contract, function, args, source):
    """A read-only call, by simulation. Submits nothing."""
    account = server.load_account(source)
    tx = (
        TransactionBuilder(account, PASSPHRASE, base_fee=100)
        .append_invoke_contract_function_op(contract, function, args)
        .set_timeout(300)
        .build()
    )
    simulated = server.simulate_transaction(tx)
    if simulated.error:
        raise SystemExit(f"{function}: simulation failed: {simulated.error}")
    return xdr.SCVal.from_xdr(simulated.results[0].xdr)


def wait_for_ledger(target):
    while server.get_latest_ledger().sequence < target:
        time.sleep(2)


def field(struct, name):
    for entry in struct.map.sc_map:
        if entry.key.sym.sc_symbol.decode() == name:
            return entry.val
    raise SystemExit(f"no field {name}")


def status_of(struct):
    # A unit enum variant comes back as a one-element vec of its symbol.
    return field(struct, "status").vec.sc_vec[0].sym.sc_symbol.decode()


def usage_record(amount, consumer, ledger, price_v, n):
    """A UsageRecord ScVal: a map with its symbol keys in sorted order."""
    endpoint = hashlib.sha256(b"GET /v1/search").digest()
    return scval.to_map(
        {
            scval.to_symbol("amount"): scval.to_int128(amount),
            scval.to_symbol("consumer"): scval.to_address(consumer),
            scval.to_symbol("endpoint"): scval.to_bytes(endpoint),
            scval.to_symbol("ledger"): scval.to_uint32(ledger),
            scval.to_symbol("price_v"): scval.to_uint32(price_v),
            scval.to_symbol("reqid"): scval.to_bytes(bytes([n]) * 32),
            scval.to_symbol("units"): scval.to_uint64(1),
        }
    )


def leaf_of(record):
    return hashlib.sha256(hashlib.sha256(record.to_xdr_bytes()).digest()).digest()


def pair(a, b):
    lo, hi = (a, b) if a <= b else (b, a)
    return hashlib.sha256(lo + hi).digest()


def main():
    for name in ("price_book.wasm", "statement_registry.wasm"):
        if not (WASM_DIR / name).exists():
            raise SystemExit(f"{WASM_DIR / name} is missing; run `make build` first")

    operator, consumer = Keypair.random(), Keypair.random()
    say("Throwaway testnet accounts, made for this run only:")
    say(f"  operator  {operator.public_key}")
    say(f"  consumer  {consumer.public_key}")
    fund(operator)
    fund(consumer)

    say("Deploy fresh contracts:")
    wasm_ids = {}
    for name in ("price_book", "statement_registry"):
        code = (WASM_DIR / f"{name}.wasm").read_bytes()
        returned = submit(
            f"upload {name}.wasm",
            operator,
            lambda b, code=code: b.append_upload_contract_wasm_op(code),
        )
        wasm_ids[name] = returned.bytes.sc_bytes
    operator_address = scval.to_address(operator.public_key)
    price_book = Address.from_xdr_sc_val(
        submit(
            "deploy price_book",
            operator,
            lambda b: b.append_create_contract_op(
                wasm_ids["price_book"], operator.public_key, [operator_address]
            ),
        )
    ).address
    registry = Address.from_xdr_sc_val(
        submit(
            "deploy statement_registry",
            operator,
            lambda b: b.append_create_contract_op(
                wasm_ids["statement_registry"],
                operator.public_key,
                [operator_address, scval.to_address(price_book)],
            ),
        )
    ).address
    say(f"  price_book          {price_book}")
    say(f"  statement_registry  {registry}")

    say("Publish a price, then anchor a statement once its period has closed:")
    # A few ledgers of margin: publish refuses an effective ledger that has
    # already passed by the time the transaction lands.
    effective = server.get_latest_ledger().sequence + 4
    schedule = json.dumps(
        {"endpoints": [{"method": "GET", "path_template": "/v1/search", "price_per_unit": "100000",
                        "unit": "request"}], "version": 1},
        separators=(",", ":"),
    ).encode()
    version = call(
        operator,
        price_book,
        "publish",
        [
            operator_address,
            scval.to_bytes(hashlib.sha256(schedule).digest()),
            scval.to_string("https://example.com/tallybook-scenario-schedule-v1.json"),
            scval.to_uint32(effective),
        ],
        "publish price version",
    ).u32.uint32

    period_start, period_end = effective + 1, effective + 4
    wait_for_ledger(period_end + 1)

    records = [usage_record(100_000, consumer.public_key, period_start + i % 4, version, i) for i in range(4)]
    leaves = [leaf_of(r) for r in records]
    left, right = pair(leaves[0], leaves[1]), pair(leaves[2], leaves[3])
    root = pair(left, right)
    proof_for_2 = [leaves[3], left]
    amount_billed = 400_000

    seq = call(
        operator,
        registry,
        "anchor",
        [
            operator_address,
            scval.to_address(consumer.public_key),
            scval.to_uint32(period_start),
            scval.to_uint32(period_end),
            scval.to_bytes(root),
            scval.to_uint64(len(records)),
            scval.to_address(Asset.native().contract_id(PASSPHRASE)),  # which token; never moved
            scval.to_int128(amount_billed),
            scval.to_int128(amount_billed),
            scval.to_uint32(version),
            scval.to_enum("X402", None),
            scval.to_void(),
        ],
        "anchor statement (4 records)",
    ).u64.uint64

    say("Check one record of the bill:")
    seq_arg = scval.to_uint64(seq)
    proof = scval.to_vec([scval.to_bytes(node) for node in proof_for_2])
    honest = read(registry, "verify_charge", [operator_address, seq_arg, records[2], proof], operator.public_key)
    altered_record = usage_record(100_001, consumer.public_key, period_start + 2, version, 2)
    altered = read(
        registry, "verify_charge", [operator_address, seq_arg, altered_record, proof], operator.public_key
    )
    say(f"  verify_charge, record 3 as billed:       {honest.b}")
    say(f"  verify_charge, same record, amount + 1:  {altered.b}")
    if honest.b is not True or altered.b is not False:
        raise SystemExit("verify_charge did not answer true then false")

    say("Dispute it and resolve it:")
    reason = hashlib.sha256(b"record 3 was billed twice").digest()
    call(
        consumer,
        registry,
        "open_dispute",
        [operator_address, seq_arg, scval.to_address(consumer.public_key), scval.to_bytes(reason)],
        "open_dispute (consumer signs)",
    )
    disputed = status_of(read(registry, "get_statement", [operator_address, seq_arg], operator.public_key))

    credit = 100_000
    resolution = hashlib.sha256(b"credited one request").digest()
    call(
        operator,
        registry,
        "resolve_dispute",
        [operator_address, seq_arg, scval.to_bytes(resolution), scval.to_int128(credit)],
        "resolve_dispute (operator and consumer both sign)",
        co_signer=consumer,
    )

    statement = read(registry, "get_statement", [operator_address, seq_arg], operator.public_key)
    dispute = read(registry, "get_dispute", [operator_address, seq_arg], operator.public_key)
    credited = scval.to_native(field(dispute, "amount_credited"))
    say("End state:")
    say(f"  status after open_dispute:     {disputed}")
    say(f"  status after resolve_dispute:  {status_of(statement)}")
    say(f"  amount_credited:               {credited}")
    if disputed != "Disputed" or status_of(statement) != "Resolved" or credited != credit:
        raise SystemExit("the statement did not end Resolved with the agreed credit")

    summary = os.environ.get("GITHUB_STEP_SUMMARY")
    if summary:
        with open(summary, "a", encoding="utf-8") as handle:
            handle.write("## Testnet dispute flow\n\n")
            handle.write(f"price_book `{price_book}`, statement_registry `{registry}`, statement seq {seq}\n\n")
            handle.write("| Step | Transaction |\n|---|---|\n")
            handle.writelines(f"| {step['step']} | [{step['tx'][:12]}…]({EXPLORER}{step['tx']}) |\n" for step in steps)
    say("Done: published, anchored, verified, disputed and resolved on testnet.")
    return 0


if __name__ == "__main__":
    sys.exit(main())

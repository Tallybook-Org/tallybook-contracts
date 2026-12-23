# Costs

Every public function of both contracts has a measured cost, committed in
[`fixtures/costs.json`](https://github.com/Tallybook-Org/tallybook-contracts/blob/main/fixtures/costs.json)
and checked on every pull request. If a change makes any call more than 10% more
expensive in CPU instructions, memory or estimated fee, `make test` fails, so a cost rise
has to be noticed and the baseline refreshed on purpose:

```sh
make build
TALLYBOOK_WRITE_FIXTURES=1 cargo test -p statement-registry cost
```

## How it's measured

The test, `cost_of_every_call_stays_within_the_committed_baseline` in
`contracts/statement-registry/src/test.rs`, registers the real compiled wasm of both
contracts, not native test contracts. A native contract would skip VM instantiation and
wasm execution, which is most of what a call costs on chain. It then reads the host's
own resource meter after each call.

Worst cases are measured at the documented caps: `publish` as an operator's 256th
version, `version_at` over a full 256-version timeline, `anchor` as a pair's 500th
statement, and `verify_charge` with a 32-node proof. A 20-node proof, which covers about
a million requests in one statement, is measured too, as a typical case.

Three things to keep in mind when reading the numbers:

- **Auth is mocked.** The numbers leave out signature verification, which a real
  transaction adds for each signer: one for `publish`, `anchor` and `open_dispute`, two
  for `resolve_dispute`. The read-only calls need no signature at all.
- **Fees are estimates, in stroops.** They come from the mainnet fee snapshot built into
  soroban-sdk 30.1.0. 10,000,000 stroops is 1 XLM. The SDK deliberately overestimates the
  rent rate, and most of a write call's estimate is rent for keeping its new entries for
  a year, because both contracts extend what they write to 365 days. Read-only calls cost
  a few hundred stroops and are free to simulate.
- **Instructions and memory are the network's own model.** They are what the network
  limits a transaction by, so they matter even where the fee is small. Every call here
  is well inside the mainnet per-transaction limits, which the test environment
  enforces.

## The baseline

```json
{{#include ../../../fixtures/costs.json}}
```

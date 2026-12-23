# Threat model

This page lists each security promise `price_book` and `statement_registry` make, who it
protects, what attack it stops, and the test that proves it. A promise with no test
here is not a promise.

Every test named below is checked in CI: `scripts/check-threat-model.py` reads this page
and fails the build if a named test no longer exists in `cargo test -- --list`. So a
renamed or deleted test can't quietly leave a promise here unproven.

Neither contract has been audited. See [SECURITY.md](https://github.com/Tallybook-Org/tallybook-contracts/blob/main/SECURITY.md)
before using them for real money.

## Who is involved

- **Operator:** sells API access, publishes prices to `price_book` and anchors billing
  statements to `statement_registry`.
- **Consumer (buyer):** pays for requests and wants to check the bill.
- **Anyone else:** an auditor, an indexer, or an attacker with no part in a statement.
- **Admin:** the address set at deploy time. It holds no power over anyone's data.

## What the contracts promise

### 1. Nobody can change the rules after deployment

**Threat:** the deployer, or whoever holds the admin key, rewrites prices or statements,
or swaps in new contract code.

**Promise:** there is no upgrade function, no admin-gated function and no function that
edits or deletes a published version or an anchored statement. A new build means a new
contract address. The admin is stored once by the constructor and has no setter.

**Proof:** CI's interface check reads the function list back out of each compiled wasm
and fails if it differs from the documented list, so a hidden function can't be added
without CI going red (`scripts/check-interface-docs.py`). The constructor tests show the admin is
stored and nothing more:

- `price-book::test::constructor::happy_path_sets_admin`
- `statement-registry::test::constructor::happy_path_sets_admin_and_price_book`

### 2. Only the operator can publish its prices, and only forward in time

**Threat:** someone publishes a price in the operator's name, or the operator raises a
price retroactively and bills past requests at the new rate.

**Promise:** `publish` needs the operator's own signature. A version can't take effect
before the ledger it was published at, and each version must take effect strictly after
the one before it. Versions are append-only and numbered in order.

**Proof:**

- `price-book::test::publish::unauthorized_caller_is_rejected`
- `price-book::test::publish::effective_in_past_is_rejected`
- `price-book::test::publish::effective_not_after_previous_is_rejected`
- `price-book::test::publish::happy_path_returns_incrementing_versions`
- `price-book::test::publish::happy_path_emits_publish_event`

### 3. The price lookup always answers with the version that was really in force

**Threat:** a lookup returns the wrong version at a boundary ledger, so a statement can
claim a price that wasn't in force.

**Promise:** `version_at(ledger)` returns the latest version whose effective ledger is at
or before `ledger`, and nothing before the first version.

**Proof:** unit tests on each boundary, and property tests that compare it with a plain
linear scan over arbitrary timelines:

- `price-book::test::version_at::exactly_equal_ledger_returns_that_version`
- `price-book::test::version_at::before_first_version_is_not_found`
- `price-book::test::version_at::after_last_version_returns_the_latest_version`
- `price-book::test::version_at_properties::agrees_with_a_linear_scan_over_arbitrary_timelines`
- `price-book::test::version_at_properties::is_monotonic_and_exact_on_every_boundary`

### 4. A statement can only be anchored against the price that was in force

**Threat:** the operator anchors a bill under a cheaper or more expensive schedule than
the one that applied, or across a price change so two prices blur into one.

**Promise:** `anchor` asks `price_book` for the version in force at both ends of the
period. They must be the same version, and it must be the one the statement claims.
The real `price_book` wasm is used for this check, not a mock.

**Proof:**

- `statement-registry::test::anchor::price_version_stale_is_rejected`
- `statement-registry::test::anchor::claimed_version_newer_than_in_force_is_rejected`
- `statement-registry::test::anchor::period_straddling_price_change_is_rejected`
- `statement-registry::test::anchor::price_version_unknown_is_rejected`
- `statement-registry::test::anchor::honest_period_fully_inside_one_version_window_succeeds`
- `statement-registry::test::price_book_import::real_wasm_registers_and_answers_queries`

### 5. Only the operator can anchor its statements, and a statement must make sense

**Threat:** someone anchors a statement in the operator's name, or the operator anchors
nonsense: a future period, an empty bill, a negative amount, or more settled than billed.

**Promise:** `anchor` needs the operator's signature. The period must end at or before
the current ledger and start before it ends. A statement must cover at least one
request. Billed and settled amounts can't be negative, and settled can't exceed billed.
The channel field must match the settlement protocol. Sequence numbers only go up.

**Proof:**

- `statement-registry::test::anchor::unauthorized_caller_is_rejected`
- `statement-registry::test::anchor::bad_period_start_not_before_end_is_rejected`
- `statement-registry::test::anchor::bad_period_end_after_current_ledger_is_rejected`
- `statement-registry::test::anchor::empty_statement_is_rejected`
- `statement-registry::test::anchor::bad_amounts_negative_billed_is_rejected`
- `statement-registry::test::anchor::bad_amounts_negative_settled_is_rejected`
- `statement-registry::test::anchor::bad_amounts_settled_exceeds_billed_is_rejected`
- `statement-registry::test::anchor::channel_missing_for_mpp_session_is_rejected`
- `statement-registry::test::anchor::channel_present_for_non_session_protocol_is_rejected`
- `statement-registry::test::anchor::happy_path_returns_incrementing_seq`

### 6. A buyer can check one line of the bill without trusting anyone

**Threat:** the operator shows the buyer an invoice line that isn't in the anchored
statement, or changes the amount on a line that is.

**Promise:** `verify_charge` takes the record's own fields, derives the leaf inside the
contract and folds the proof to the anchored root. Change any field, including the
amount, and the answer is `false`. A record for another consumer, another price version
or a ledger outside the period is rejected outright. No signature is needed, so anyone
can check.

**Proof:**

- `statement-registry::test::verify_charge::happy_path_verifies_every_record_in_the_tree`
- `statement-registry::test::verify_charge::a_record_the_contract_derives_differently_returns_false`
- `statement-registry::test::verify_charge::a_record_from_another_leaf_position_returns_false`
- `statement-registry::test::verify_charge::record_consumer_mismatch_is_rejected`
- `statement-registry::test::verify_charge::record_price_mismatch_is_rejected`
- `statement-registry::test::verify_charge::record_before_period_start_is_rejected`
- `statement-registry::test::verify_charge::record_after_period_end_is_rejected`
- `statement-registry::test::verify_charge::a_record_on_the_period_boundaries_is_accepted`
- `statement-registry::test::verify_charge::requires_no_auth`

### 7. A tree node can't be passed off as a usage record

**Threat:** an attacker takes an internal node of the merkle tree, presents it as a leaf
and proves it with a shortened path.

**Promise:** `verify_charge` derives the leaf from the record itself, as
`sha256(sha256(record_bytes))`. An internal node is a single hash of two 32-byte nodes,
so passing one off as a leaf would need a record whose double hash equals it, which is a
sha256 preimage. The leaf format matches the off-chain collector byte for byte, through
committed cross-repo vectors.

**Proof:**

- `statement-registry::test::leaf::leaf_is_the_double_hash_of_the_record_bytes`
- `statement-registry::test::leaf::record_vectors_match_the_committed_fixture`

### 8. The merkle fold is exact and bounded

**Threat:** a corrupted or overlong proof is accepted, or a long proof makes a call
expensive enough to fail.

**Promise:** folding uses sorted pairs and reproduces the committed roots for balanced
and unbalanced trees. Any corrupted node misses the root. Proofs over 32 nodes are
rejected, which still covers more than 4 billion leaves. A wrong proof answers `false`,
not an error.

**Proof:**

- `statement-registry::test::merkle::single_leaf_with_empty_proof_returns_the_leaf_unchanged`
- `statement-registry::test::merkle::two_leaf_tree_matches_a_hand_computed_root`
- `statement-registry::test::merkle::four_leaf_balanced_tree_matches_a_hand_computed_root`
- `statement-registry::test::fixtures::seven_leaves_fixture_folds_to_its_root`
- `statement-registry::test::fixtures::corrupted_proof_node_does_not_reach_the_root`
- `statement-registry::test::merkle_properties::fold_reaches_the_reference_root_from_every_leaf`
- `statement-registry::test::merkle_properties::fold_rejects_a_corrupted_proof_node`
- `statement-registry::test::merkle_properties::reference_builder_reproduces_the_committed_fixtures`
- `statement-registry::test::verify_usage::corrupted_proof_returns_false_not_error`
- `statement-registry::test::verify_usage::proof_too_long_is_rejected`
- `statement-registry::test::verify_charge::proof_too_long_is_rejected`

### 9. Only the buyer can dispute, and nobody else learns a statement exists

**Threat:** a third party disputes someone else's bill to harm the operator, or probes
`open_dispute` to find out which statements exist between an operator and a consumer.

**Promise:** `open_dispute` needs the signature of the consumer the statement names. A
wrong consumer gets `NotFound`, the same answer as a missing statement. A statement can
only be disputed once while it is open.

**Proof:**

- `statement-registry::test::open_dispute::unauthorized_caller_is_rejected`
- `statement-registry::test::open_dispute::not_found_for_wrong_consumer_does_not_leak_existence`
- `statement-registry::test::open_dispute::not_anchored_when_already_disputed`
- `statement-registry::test::open_dispute::happy_path_sets_status_disputed_and_writes_dispute`
- `statement-registry::test::open_dispute::happy_path_emits_dispute_event`

### 10. A dispute ends only when both sides agree

**Threat:** the operator closes a dispute alone, or the buyer forces a credit alone, or
either side settles for a credit larger than the bill.

**Promise:** `resolve_dispute` needs both the operator's and the consumer's signatures in
one call. There is no arbiter, no admin override and no timeout. The credit can't be
negative or exceed the amount billed. If the two never agree, the statement stays
publicly disputed.

**Proof:**

- `statement-registry::test::resolve_dispute::single_signer_operator_only_is_rejected`
- `statement-registry::test::resolve_dispute::single_signer_consumer_only_is_rejected`
- `statement-registry::test::resolve_dispute::credit_too_large_negative_is_rejected`
- `statement-registry::test::resolve_dispute::credit_too_large_exceeds_billed_is_rejected`
- `statement-registry::test::resolve_dispute::not_disputed_when_still_anchored`
- `statement-registry::test::resolve_dispute::happy_path_sets_status_resolved_and_writes_dispute`
- `statement-registry::test::integration::publish_anchor_verify_dispute_resolve`

### 11. Anyone can keep the evidence alive

**Threat:** the operator lets a statement or the price it depends on archive, so the
buyer can no longer prove anything.

**Promise:** `extend_statement_ttl` and `extend_version_ttl` need no signature, so the
buyer or anyone else can pay the rent. Extending a statement also extends its dispute.
The extension is clamped to a sane maximum.

**Proof:**

- `statement-registry::test::extend_statement_ttl::no_auth_required_and_extends_statement_ttl`
- `statement-registry::test::extend_statement_ttl::also_extends_dispute_ttl_when_one_exists`
- `statement-registry::test::extend_statement_ttl::clamped_to_a_sane_maximum`
- `price-book::test::extend_version_ttl::no_auth_required_and_extends_version_and_timeline`
- `price-book::test::extend_version_ttl::clamped_to_a_sane_maximum`

### 12. Storage can't grow without limit

**Threat:** an operator, or a bug, grows a timeline or an index until reads cost more
than a transaction can pay, which locks everyone out of the data.

**Promise:** an operator's price timeline holds at most 256 versions, a price URI at most
200 bytes, and an (operator, consumer) statement index at most 500 entries. Past these,
the call fails with a named error rather than growing.

**Proof:**

- `price-book::test::publish::timeline_full_is_rejected_once_cap_is_reached`
- `price-book::test::publish::uri_too_long_is_rejected`
- `statement-registry::test::anchor::index_full_is_rejected_once_cap_is_reached`

## What the contracts don't protect against

These are limits of the design, stated so nobody relies on a promise that isn't made.

- **What the operator leaves out of the tree.** `verify_charge` proves a line is in the
  statement. It can't prove that a request the buyer made is missing from it, or that
  the tree has no extra lines. A buyer who wants to check the whole bill needs every
  line and the full tree.
- **`amount_settled`.** It is the operator's claim about what landed on chain. The
  contract can't check it. An independent indexer has to sum the real transfers and
  channel events for the period and compare.
- **Who a statement names.** `anchor` needs only the operator's signature, not the
  consumer's. A statement is the operator's public claim, not a debt the consumer agreed
  to. The consumer's answer is `open_dispute`.
- **A buyer who disputes in bad faith.** A consumer can dispute any of its own
  statements, and it stays disputed unless the operator agrees to resolve it. That is
  the design: the public mark is the only enforcement, for either side.
- **Rent nobody pays.** Anyone can extend the TTLs, but if nobody does, entries archive.
  An archived entry can be restored, but until then it can't be read.
- **Keys.** A stolen operator or consumer key can do whatever that party can do.
- **The payment channel.** MPP session mode depends on
  `stellar-experimental/one-way-channel`, which is also unaudited. This repo doesn't
  vendor or check it.

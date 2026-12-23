# returns-guard

Guardrailed core for a marketplace returns/refund assistant for sellers.

> **Scope:** Current implementation and evaluation cover Malaysia (MY) only; market-specific
> rules live in `packs/` so additional markets can be added later without editing `core/`.

**Status:**
- Phase 1 (core invariants), Phase 3 (read-only reconciliation, synthetic data) and Phase 4
  (draft -> approve -> execute workflow, fault injection; in-memory) are done.
- Phase 2 has an eval harness and 50 synthetic MY fixtures, but no agent or LLM judge is wired,
  so no eval results exist yet.
- Phase 5 is a stub.

See [docs/phases.md](docs/phases.md).

## Problem

An assistant that helps sellers handle returns must never move money wrongly, leak buyer PII,
or act outside the seller's shop, whatever the model outputs. Sellers also need to know when a
marketplace payout does not match what the fee rules say. These rules are enforced in
deterministic code, not in prompts.

## What is enforced

- Money is integer minor units (sen) + currency; floats are rejected.
- Tenant/shop/role come from the server session; caller-supplied scope fields are rejected.
- Refund status is derived from an append-only ledger; a gateway timeout becomes UNKNOWN,
  keeps holding balance, and can never be resubmitted.
- Approvals bind actor, shop, payload hash, and expiry, and transition once.
- Every denial carries a stable error code and is written to an audit log.
- MY PII redaction: NFKC + invisible-character strip, +60 phones, valid-date MyKad,
  non-PII numbers preserved.
- The assistant can only draft refunds/coupons; a separate approver approves the exact payload
  hash, and execution happens once. Any gateway non-answer is UNKNOWN and keeps the balance held.
- The agent loop terminates fail-closed on step cap, repeated guard denials, missing evidence,
  or model errors, and always hands off to a human.
- Reconciliation is read-only and fails closed on undeclared columns, malformed cells, and
  unverified rule books. Discrepancies report order, rule version, expected vs actual sen, and source line.

## Layout

```
core/        domain-neutral invariants and reconciliation engine (no brand/country strings)
guardrails/  normalization, redaction, retrieved-document injection screen
runtime/     assistant tool gateway (no execution tools), bounded agent loop, fault scenarios
packs/my/    Malaysia: PII detectors, export schema, rule book (unverified, empty)
evals/       eval harness: schema, fixtures (dev + holdout), assertions, runner
app/         Phase 5 stub
docs/        roadmap, architecture, ADRs, reference mapping
tests/       T, R, P, M, S (reconciliation), W (workflow), F (faults), E (eval harness)
```

## Run tests

```
python -m pip install pytest
python -m pytest
```

## Run fault injection

```
python scripts/fault_injection.py
```

## Run evals

```
python -m evals.runner --mode debug --agent your.module:factory   # exits 2 without an agent
```

## Known gaps

See the "Known gaps" sections of [docs/phases.md](docs/phases.md). In particular, all fee and SST
rates used anywhere in this repo are synthetic and unverified.

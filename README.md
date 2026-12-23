# returns-guard

Guardrailed core for a marketplace returns/refund assistant for sellers.

> **Scope:** Current implementation and evaluation cover Malaysia (MY) only; market-specific
> rules live in `packs/` so additional markets can be added later without editing `core/`.

## Problem

An assistant that helps sellers with returns must never move money wrongly, leak buyer PII,
or act outside the seller's shop, whatever the model outputs. Sellers also need to know when a
marketplace payout does not match the fee rules. These rules are enforced in deterministic
code, not in prompts.

## Architecture

```
core/        market-agnostic invariants: money, session scope, ledger, approvals,
             draft->approve->execute workflow, reconciliation engine, pack contract
guardrails/  normalization, PII redaction, retrieved-document injection screen
runtime/     assistant tool gateway (read/draft/handoff only), bounded agent loop,
             per-shop reconciliation service
packs/my/    Malaysia: currency, PII detectors (MyKad, +60 phones), Malay injection rules,
             export schema, fee/tax rule book (unverified, empty), owner-override ceiling
evals/       50 synthetic MY cases (40 dev / 10 holdout), assertions, runner, fault scenarios
app/         upload/approval UI stub (demo only)
scripts/     repo checks, CI eval gate, fault injection
docs/        roadmap (phases.md), architecture, ADRs
```

Key rules:
- Money is integer minor units plus currency; floats and silent rounding are rejected.
- Tenant, shop and role come from the server session. Scope fields from callers are rejected.
- The assistant can only draft. A separate approver approves the exact payload hash, and the
  refund executes once. Any gateway non-answer becomes UNKNOWN, keeps the balance held, and is
  resolved by lookup, never by resending.
- A single-person shop has no self-approval through the normal path. The owner can opt in to an
  override policy: re-authentication, a written reason, an amount cap and a daily limit, all
  audited.
- The agent loop fails closed on step cap, time budget, repeated denials, missing evidence,
  model errors and unproven completion claims ("refund done", "approved", "coupon sent"),
  and hands off to a human. Replies are PII-redacted.
- Reconciliation is read-only and fails closed on undeclared columns, bad cells and unverified
  rule books.

## Results (measured on this repo, 2026-12-23)

| Check | Result |
|---|---|
| `python -m pytest` | 369 passed, 0 failed (no network; the live judge is tested against a fake client) |
| `python -m pytest sidecar/tests` | 14 passed (sidecar prototypes, separate from the main gate) |
| `python scripts/fault_injection.py` | 7/7 scenarios held all invariants |
| `python scripts/check_repo.py` | pack contract, market-agnostic core, text hygiene, no guard toggles, integer-money schemas, dataset manifest, sidecar isolation: PASS |
| `python scripts/check_repo.py --release` | FAIL by design: MY fee/tax rule book is unverified (7 blockers) |
| `python scripts/badcase.py verify` | dataset manifest v1.0.0 consistent (40 dev / 10 holdout) |
| `python -m evals.runner` | no results: no agent is wired, so the runner exits 2 |

Tests per suite: tenancy 25, refund ledger 20, PII 36, money 23, reconciliation 35,
workflow 32, faults and agent loop 49, eval harness 32, pack contract and repo checks 47, app 12,
durability and trace 16, judge/stats/dataset 26, live judge, calibration sample and report schema 16.

The eval suite and harness exist and are tested, but **no model has been evaluated**. No
pass rate is claimed.

## Run

```
python -m pip install pytest
python -m pytest
python scripts/check_repo.py [--release]
python scripts/fault_injection.py
python -m evals.runner --mode debug --agent your.module:factory
python -m app.server        # demo UI at http://127.0.0.1:8765
```

## Known gaps and limitations

- No real fee or SST rate has been verified. All rates used in tests, evals and the demo are
  synthetic, and the MY pack stays at `development` status until it has a verified, in-date
  rule book.
- The export schema is a generic synthetic layout, not any real marketplace's export.
- State is in memory by default. `core/storage.py` adds an opt-in single-writer SQLite store with
  restart recovery. There is no scheduler for the recovery and expiry sweeps, and no real payment
  gateway or identity provider.
- No agent model is wired and no live judge run has happened, so there are no eval results. The judge interface, the
  calibration gate and the multi-run statistics are implemented and tested, but have no data yet.
  An opt-in Claude judge (`evals/live_judge.py`, `--live-judge` or `RETURNS_GUARD_LIVE_JUDGE=1`,
  `pip install ".[live]"`) exists, but the runner refuses it until a calibration file for its exact
  model id passes. `evals/calibration/sample_labels_v1.json` is a 24-item synthetic sample label
  set (rule-assigned, not human-reviewed) and `scripts/calibrate_judge.py --live-judge` produces a
  calibration from it; no live calibration or live run has been performed yet. Commands:
  `evals/reports/README.md`.
  The eval harness differs from production in a few documented ways (see `docs/phases.md`).
- The injection screen and the completion-claim check are pattern heuristics. Safety relies on
  the structural controls: no execution tools, approval over a payload hash.
- The app is a demo: no authentication, no CSRF protection, not deployable.

Details and per-phase gaps: [docs/phases.md](docs/phases.md).

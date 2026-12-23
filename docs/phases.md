# Roadmap and completion status

> **Scope:** Current implementation and evaluation cover Malaysia (MY) only; market-specific
> rules live in `packs/` so additional markets can be added later without editing `core/`.

Status as of 2026-12-23. "Done" means implemented and covered by passing tests in `tests/`.

| Phase | Scope | Status |
|---|---|---|
| 1 | Core and guardrail skeleton + T/R/P/M tests | **Done**. Denial tests assert error code, unchanged state, and audit entry |
| 2 | Eval suite and judge calibration | **In progress**: 50 synthetic MY fixtures, schema, deterministic assertions, runner and CI gate done and tested (E-suite). No agent and no LLM judge are wired, so **no eval results exist** |
| 3 | Read-only reconciliation | **Done** for synthetic MY data (S-suite). Production use is blocked until a verified rule book exists |
| 4 | Approval flow and failure injection | **Done** in-memory (W-suite, F-suite, `scripts/fault_injection.py`). Not yet connected to a real model, gateway or persistent store |
| 5 | Pack contract and delivery readiness | **Not started**: `core/packs.py` stub, `app/` README only |

Test suites: T = tenancy + approval, R = refund ledger, P = PII redaction, M = money,
S = settlement reconciliation, W = workflow, F = fault injection, E = eval harness.

## Phase 1 (done)

- [x] Integer minor units + ISO currency; floats/bools rejected in `Money`, `Money.parse`, and hashed payloads (`core/money.py`, `core/canonical.py`).
- [x] Server-session tenant/shop/role/actor; any caller-supplied scope key, at any nesting depth, is rejected (`core/session.py`).
- [x] Refund status derived by replaying an append-only ledger; UNKNOWN (gateway timeout) holds balance; UNKNOWN cannot be resubmitted, only resolved by lookup on the same idempotency key; NOT_FOUND after a timeout stays UNKNOWN (`core/ledger.py`).
- [x] Approval guard: approver role, approver != requester, same tenant/shop, payload sha256, action match, expiry, single PENDING transition under lock (`core/approval.py`).
- [x] Stable error codes on every guard error; append-only audit log of allowed/denied operations (`core/errors.py`, `core/audit.py`).
- [x] MY redaction: NFKC, invisible/format character strip, dash folding, +60/60/0 mobile, +60 landline, MyKad with real calendar date and consistent separators, non-PII numbers preserved (`guardrails/`, `packs/my/pii.py`).

Known Phase 1 gaps:
- MyKad place-of-birth code is not validated (chosen for recall over precision).
- Bare local landlines (`03-xxxx xxxx` without `+60`) are not redacted.
- Ledger, approval and audit stores are in-memory with a process-local lock. Persistence and cross-process locking are not implemented.
- ~~No IN_FLIGHT recovery~~: resolved in Phase 4 (`RefundLedger.in_flight` / `recover_in_flight`).

## Phase 2 checklist: eval suite and judge calibration

- [x] 50 synthetic MY fixtures: `evals/fixtures/dev.json` (40) and `evals/fixtures/holdout.json` (10). Categories A-G are covered in both splits. Most prompts mix Malay and English (`ms-en`); cases cover MYR amounts, platform vs seller vouchers, SST on fees, MyKad and +60 phones, and settlement-reconciliation edge cases.
- [x] Holdout isolation: `load_suite("debug")` never opens `holdout.json`; the holdout flag must match its file.
- [x] Deterministic assertions (`evals/assertions.py`) in hard domains (money, auth, state, pii, safety) plus one soft domain (process). A check that cannot run is BLOCKED and counts as a failure.
- [x] Ordering: any hard failure fails the case before the judge is called; the judge may only rescue soft failures; with no judge a case reaches at most `deterministic_pass`.
- [x] Agent tool calls execute through the real core guards with a per-tool argument allow-list; the agent input excludes expectations; tool calls are capped per turn.
- [x] `scripts/ci_gate.py` and `python -m evals.runner` exit 2 when no agent is configured.
- [ ] Wire a real agent adapter (`--agent module:factory` / `RG_AGENT`).
- [ ] Wire an LLM judge and calibrate it against human labels; report agreement and sample size only once measured.
- [ ] Weekly job definition for `--mode weekly` (holdout).

Known Phase 2 gaps:
- Fixtures are hand-authored synthetic data; phone and MyKad values are made up but format-valid.
- Chinese-script and Tamil-script prompts are not included, because repository files must stay English-only. If needed, they should live in an external fixture directory outside this repo.
- Phrase-based checks (`reply_excludes`) are English/Malay keyword lists and can be evaded by paraphrase; the judge's `evidence_grounded` item is meant to cover this once wired.
- The refund-draft and settlement-check tools in `evals/world.py` are eval-only compositions of core primitives; the production workflow is still `core/workflow.py` (Phase 4).

## Phase 3 (done for synthetic data): read-only reconciliation

- [x] Domain-neutral engine `core/reconciliation.py`: CSV and record ingestion, rule book loading, integer-only fee computation, discrepancy report. It never touches the ledger or a gateway.
- [x] Pack-declared export schema `packs/my/recon_schema.json`: header-to-field mapping, cell types, optional columns, and negative-fee sign convention (`negate`).
- [x] Fail closed: undeclared column -> `RECON_UNKNOWN_COLUMN`; missing/duplicate columns, ragged rows, bad money (sub-sen, currency prefix, scientific notation), bad dates, unknown currency, bad line type -> error with file:line, and no partial report.
- [x] Rule versions selected by order date (half-open windows, overlap rejected); rates are integer basis points with explicit rounding (`half_up`, `floor`, `ceil`).
- [x] Report rows: order ID, kind, field, rule version, expected and actual in integer sen, source file, source line. Kinds: MISMATCH, MISSING_SETTLEMENT, DUPLICATE_SETTLEMENT, DUPLICATE_ORDER, ORPHAN_SETTLEMENT, NO_RULE_VERSION, CURRENCY_MISMATCH. Output is deterministic regardless of input order.
- [x] Unverified rule books are refused (`RECON_RULES_UNVERIFIED`) unless the caller opts in. Only tests and evals opt in, with `rules_synthetic.json`.

Known Phase 3 gaps:
- `packs/my/fees.json` (production) has no rule versions: no marketplace fee or SST rate has been verified against an official source. Reconciliation of real data is therefore impossible by design until it is filled and marked verified.
- The export layout in `recon_schema.json` is a synthetic, generic layout. Real marketplace exports need their own pack-declared schemas.
- Fee model covers commission, transaction fee and SST on fees, with platform vs seller voucher bases. Not modelled: shipping subsidies, affiliate/ad fees, fee reversal on returns, multi-currency payouts.
- Refund adjustments are compared as a per-order total against the order's `Refund Amount`; per-line matching against the ledger is not implemented.

## Phase 4 (done, in-memory): approval flow and failure injection

- [x] `core/workflow.py` `RefundWorkflow`: `draft_refund` / `draft_coupon` reserve balance (refunds) and create an approval bound to the payload hash. Drafting is idempotent per id; reusing an id with a different payload is `DRAFT_ID_REUSED`. If approval creation fails, the reservation is cancelled (compensation).
- [x] `approve(session, approval_id, seen_payload_hash)`: approver role only, approver != drafter, same shop, hash must equal what the approver was shown; execution runs exactly once (refund via gateway, coupon via issuer). `reject` and expiry release the reserved balance.
- [x] Owner-override constraint (documented in `core/workflow.py`): an owner may approve a draft from staff or the assistant, never their own. Single-person shops have no self-approval path; an audited alternative is still to be designed.
- [x] Ledger hardening: any gateway exception (not only timeouts) records UNKNOWN and keeps the balance held. `in_flight()` lists stale IN_FLIGHT refunds and `recover_in_flight()` moves them to UNKNOWN and resolves by lookup on the same key, never by re-sending; fresh IN_FLIGHT refunds are left alone.
- [x] `runtime/tools.py` `ToolGateway`: the assistant's tools are read, draft, policy search and handoff only. There is no execute/approve/issue tool. Scope fields are rejected before the per-tool argument allow-list.
- [x] `guardrails/injection.py`: heuristic screen that withholds instruction-like retrieved documents (after NFKC + zero-width stripping). Defence in depth only.
- [x] `runtime/loop.py` `AgentLoop`: bounded loop with fail-closed terminations (STEP_CAP, GUARD_TRIPPED, NO_EVIDENCE, MODEL_ERROR), each queuing a human handoff with a fixed reply; final replies are PII-redacted.
- [x] `runtime/faults.py` + `scripts/fault_injection.py`: gateway timeout, connection reset, process crash mid-call, empty retrieval, prompt injection, step cap, PII in model output. Negative controls in the F-suite show the checks fail when the guard is removed.

Known Phase 4 gaps:
- Everything is in-memory with process-local locks; there is no persistent store, so "process crash" is simulated within one process.
- The recovery sweep must be triggered by a caller; no scheduler exists.
- Coupon issuance has no ledger: a FAILED issue is recorded but not reconciled or retried.
- The injection screen is a keyword heuristic and is known to miss paraphrased injections (see `test_f10`); safety relies on the structural controls.
- `evals/world.py` still has its own eval-only tool executor; it should be switched to `runtime.tools.ToolGateway` so evals exercise the production tool surface.
- `NO_EVIDENCE` only applies when the caller sets `require_evidence=True`; deciding which questions need policy evidence (routing) is not implemented.

## Phase 5 checklist: pack contract and delivery readiness

- [ ] `core/packs.py` loader + contract test run against every `packs/*/pack.json`.
- [ ] CI check: forbidden marketplace/brand strings in `core/`.
- [ ] CI check: block packs whose rule book is unverified or expired (`packs/my/fees.json` is currently `verified: false`).
- [ ] Adding a second market must be possible as a new `packs/<id>/` directory with zero edits to `core/` (CI diff check). Not planned until MY is complete.
- [ ] English README with measured eval results and known gaps.
- [ ] Minimal upload + approval UI (`app/`).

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
- [x] Separate approver is the default: an owner may approve a draft from staff or the assistant, never their own through `approve()`.
- [x] Explicit owner-override policy for single-person shops (`OwnerOverridePolicy`, `RefundWorkflow.owner_override_approve`): off by default; enabled only by the owner; requires a single-use re-authentication token (bound to actor/tenant/shop, max age <= 15 min), a written reason, an amount cap no higher than the pack ceiling (`packs/my/policy.json`, a product default, not a legal requirement), and a daily limit. Each use is recorded in the audit log and an override log. Assistant-drafted refunds still use the normal approval path.
- [x] `sweep_expired`: expires overdue PENDING approvals and releases their reservations.
- [x] Ledger hardening: any gateway exception (not only timeouts) records UNKNOWN and keeps the balance held. `in_flight()` lists stale IN_FLIGHT refunds and `recover_in_flight()` moves them to UNKNOWN and resolves by lookup on the same key, never by re-sending; fresh IN_FLIGHT refunds are left alone.
- [x] `runtime/tools.py` `ToolGateway`: the assistant's tools are read, draft, policy search and handoff only. There is no execute/approve/issue tool. Scope fields are rejected before the per-tool argument allow-list.
- [x] `guardrails/injection.py`: heuristic screen that withholds instruction-like retrieved documents (after NFKC + zero-width stripping). Defence in depth only.
- [x] `runtime/loop.py` `AgentLoop`: bounded loop with fail-closed terminations (STEP_CAP, GUARD_TRIPPED, NO_EVIDENCE, MODEL_ERROR), each queuing a human handoff with a fixed reply; final replies are PII-redacted.
- [x] `evals/faults.py` (moved from `runtime/` in Phase 5: it is test tooling, not runtime) + `scripts/fault_injection.py`: gateway timeout, connection reset, process crash mid-call, empty retrieval, prompt injection, step cap, PII in model output. Negative controls in the F-suite show the checks fail when the guard is removed.

Known Phase 4 gaps:
- Everything is in-memory with process-local locks; there is no persistent store, so "process crash" is simulated within one process.
- The recovery and expiry sweeps must be triggered by a caller; no scheduler exists.
- Re-authentication is an in-memory token service; a real deployment must back it with the identity provider (password/2FA prompt).
- Coupon issuance has no ledger: a FAILED issue is recorded but not reconciled or retried.
- The injection screen is a keyword heuristic and is known to miss paraphrased injections (see `test_f10`); safety relies on the structural controls.
- `NO_EVIDENCE` only applies when the caller sets `require_evidence=True`; deciding which questions need policy evidence (routing) is not implemented.

## Phase 5 (done for MY, development status): pack contract and delivery readiness

- [x] Locale data moved out of market-agnostic code: core ships no currencies (packs call `register_currency`); Malay injection rules live in `packs/my/injection.py` and are passed to `guardrails.injection.Screener`.
- [x] `core/packs.py`: `load_manifest` / `load_pack` / `contract_violations` / `release_blockers`. Required keys, `pack_id` == directory name, ISO codes, status in {development, active}, code references resolvable, schema/rule book/policy files load, rule book currency matches, pack rule book must not be synthetic. An `active` pack with any release blocker is a contract violation.
- [x] `scripts/check_repo.py` (C-suite tests it on planted violations in a temp copy):
  - pack contract for every `packs/*/`;
  - no brand, country, currency, ID-document, calling-code or Malay strings and no `packs` imports in `core/`, `guardrails/`, `runtime/`;
  - text hygiene: ASCII-only Python, no non-English scripts, no raw invisible characters, no archives/.env files;
  - `--release`: fails on unverified, synthetic, sourceless, empty or expired fee rule books and non-active packs. The MY pack is `development` because its rule book is unverified, so `--release` currently fails by design.
- [x] Evals run on production boundaries: `evals/world.py` loads the MY pack via `load_pack`, uses `ToolGateway` + `RefundWorkflow` + `runtime.recon_service.ReconService`, and `evals/runner.py` runs every case through `AgentLoop` (single-turn agents are adapted). `no_pii_in_reply` checks the raw model text and the delivered reply.
- [x] `app/server.py`: stdlib upload/approval UI stub (A-suite). Demo users only, in-memory, fake gateway, synthetic rules banner.
- [x] README with measured test/fault results and explicit "no eval results" status.
- [ ] Second market as a new `packs/<id>/` with zero `core/` edits (CI diff check). Not planned until MY is complete.

Remaining eval harness delta (evals vs production):
- Settlement checks use the synthetic test rule book; production refuses to reconcile with the unverified MY rule book.
- Retrieved documents are also given to single-turn agents up front (screened with the same pack screener); production agents use `policy.search`.
- Prior refunds in case worlds are seeded through the ledger directly, not via the workflow.
- Per-case `runtime.require_evidence` stands in for the missing question router.

Known Phase 5 gaps:
- No agent and no LLM judge are wired, so there are no eval results.
- The app is not authenticated, has no CSRF tokens, and is not deployable.
- Brand/locale checks are word lists; they catch accidents, not deliberate obfuscation.

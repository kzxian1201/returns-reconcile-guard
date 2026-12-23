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
| 6 | Platform backbones: safety (trace + persistence), evals (judge + stats), data (badcase -> versioned dataset); sidecar prototypes | **Done as skeletons with real tests** (D-, B-suites; `sidecar/tests`). See the Phase 6 section for what is closed vs stub |
| 5 | Pack contract and delivery readiness | **Done** for MY at `development` status (C-suite, A-suite, `scripts/check_repo.py`). `--release` fails by design until the MY fee/tax rule book is verified |

Test suites: T = tenancy + approval, R = refund ledger, P = PII redaction, M = money,
S = settlement reconciliation, W = workflow, F = fault injection and agent-loop terminations,
E = eval harness, C = pack contract and repository checks, A = upload/approval UI stub,
D = trace ids and persistence/restart recovery, B = judge, eval statistics and versioned dataset.
Sidecar contract tests live in `sidecar/tests` (not in the main `testpaths`).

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
- [x] `runtime/tools.py` `ToolGateway`: the assistant's tools are read, draft, policy search, settlement check (added in Phase 5) and handoff only. There is no execute/approve/issue tool. Scope fields are rejected before the per-tool argument allow-list.
- [x] `guardrails/injection.py`: heuristic screen that withholds instruction-like retrieved documents (after NFKC + zero-width stripping). Defence in depth only.
- [x] `runtime/loop.py` `AgentLoop`: bounded loop with fail-closed terminations (STEP_CAP, GUARD_TRIPPED, NO_EVIDENCE, MODEL_ERROR; TIMEOUT and UNVERIFIED_CLAIM added in Phase 5), each queuing a human handoff with a fixed reply; final replies are PII-redacted.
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
- [x] Closing batch (after the reference coverage audit):
  - Ledger audit actions renamed `refund.*` -> `ledger.*` (`ledger.request`, `ledger.submit`, `ledger.cancel`, `ledger.resolve_unknown`, `ledger.recover_in_flight`). `refund.submit` now only ever names a nonexistent assistant tool (`TOOL_UNKNOWN`, audited as `tool.refund.submit`).
  - Output commitment check (`runtime/claims.py`, pack patterns in `packs/my/claims.py`, pack key `claim_rules`): a reply claiming a refund was made, a request was approved or a coupon was issued, without a successful `refund.status == succeeded` result in the same run, ends as `UNVERIFIED_CLAIM`. The reply is withheld, the event is audited as `loop.reply` / `CLAIM_UNVERIFIED`, and the case is handed off. Coupon claims can never be proven from the assistant path. On by default.
  - Wall-clock budget: `AgentLoop(max_seconds=60)` (max 600). Checked before each model call and after it returns; a late step is discarded, never executed; ends as `TIMEOUT` with the same handoff as `STEP_CAP`.
  - Eval `reply_excludes` and `reply_amounts_within` now check the raw model text as well as the delivered reply, so runtime blocking does not hide model failures.
  - `scripts/check_repo.py`: `no_guard_toggles` (identifiers or identifier-like keys such as `bypass_*`, `disable_*_guard`, `*_security_enabled`) and `integer_money_schemas` (money-like tool arguments must be `*_minor`; no number-typed money fields in JSON-schema dicts or JSON files; no `float()` on money, float-annotated money parameters or float money literals in `core/`, `guardrails/`, `runtime/`, `app/`).
  - ADR 0004: invariants for any future knowledge base, cache, memory or gateway integration.
- [ ] Second market as a new `packs/<id>/` with zero `core/` edits (CI diff check). Not planned until MY is complete.

Remaining eval harness delta (evals vs production):
- Settlement checks use the synthetic test rule book; production refuses to reconcile with the unverified MY rule book.
- Retrieved documents are also given to single-turn agents up front (screened with the same pack screener); production agents use `policy.search`.
- Prior refunds in case worlds are seeded through the ledger directly, not via the workflow.
- Per-case `runtime.require_evidence` stands in for the missing question router.

Known Phase 5 gaps:
- No agent and no LLM judge are wired, so there are no eval results.
- The app is not authenticated, has no CSRF tokens, and is not deployable.
- Brand/locale, toggle and float-money checks are lexical; they catch accidents, not deliberate obfuscation.
- Claim detection is pattern-based. It is defence in depth: a paraphrased false claim can still get through, but no claim can move money, because the assistant has no execution tools.
- The time budget is checked between steps; a model or tool call that hangs is not interrupted (no thread or process cancellation).
- No end-to-end trace id links model calls, tool calls and approval decisions.

## Phase 6: platform backbones and sidecar prototypes

Safety backbone:
- [x] Trace id (`core/trace.py`, a context variable). `AgentLoop.run` and each `app/` request open a trace scope. `AuditLog` stamps `trace_id` on every entry written by tools, workflow, ledger and approvals inside it. Approvals and drafts keep `origin_trace_id`, so an approver's later decision (under its own trace) links back to the drafting run. The app returns `X-Trace-Id`.
- [x] Pluggable persistence (`core/storage.py`): `RecordStore` port, `MemoryStore` (default) and `SqliteStore` (stdlib sqlite3, WAL, synchronous=FULL, exclusive file lock).
  - Writes are write-ahead for the ledger, approvals, workflow (drafts, coupon status, owner-override policy and log) and the audit log. A failed write leaves memory unchanged.
  - Startup replays the streams and re-validates every ledger transition; a corrupted history refuses to load (`REFUND_ILLEGAL_TRANSITION` / `LEDGER_CORRUPT`).
  - Restart tests (D-suite): UNKNOWN survives and is resolved by lookup only; a crash mid-gateway-call leaves IN_FLIGHT, recovered by lookup without resending; a pending draft survives and executes once; the override daily limit survives; a second writer is refused (`STORE_LOCKED`).

Eval backbone:
- [x] Judge interface (`evals/judge.py`): strict `validate_verdict`; `LabelJudge` (human labels, usable now); `ModelJudge` adapter (`complete(prompt) -> str`, strict JSON, model id required); `calibrate()` exact agreement vs human labels; `require_calibrated()` (>= 20 labels, >= 80% per item) is enforced by `run_suite` / `run_repeated`. Hard-domain failures stay final and the judge is not called. A judge error or malformed verdict can never produce PASS.
- [x] Statistics (`evals/stats.py`, `run_repeated`, CLI `--repeats/--pricing/--labels/--report`): pass-rate per run, mean, variance, stdev; flaky cases; latency mean/p50/p95/max; tokens from the agent's own `usage()`; cost only from a caller-supplied decimal pricing table (otherwise "unknown" or "partial"); failure buckets by assertion domain/kind, loop outcome, category and judge notes. Weekly reports keep holdout cases aggregate-only.

Data backbone:
- [x] Versioned dataset (`evals/dataset.py`, `evals/fixtures/manifest.json` v1.0.0, `scripts/badcase.py`):
  - The manifest pins case counts and canonical-JSON sha256 per fixture file, plus a changelog. `check_repo.py` (`dataset_manifest`) fails if fixtures change without a version bump.
  - Composition rule changed from exactly 50/40/10 to at least 50/40/10; exact counts are pinned by the manifest.
  - Badcase promotion: strict badcase schema; pack PII detectors over every string (`BADCASE_PII`); duplicate refusal; assigned ids; provenance (source, reporter, date, version, badcase sha256); the free-text `observed` section is never copied. It verifies the dataset before and after.
- [x] Rule-book metadata (`core/packs.py` `rulebook_metadata`): release needs `verified_source`, `verified_by`, `verified_on <= today < valid_until`, and per-version `source` and `source_retrieved_on`. Malformed metadata (future dates, impossible windows, empty strings) is a contract violation even in development. `packs/my/fees.json` stays unverified: `--release` now lists 7 blockers.

Sidecar (`sidecar/`, outside the main chain):
- [x] `labeling.py`: export contract. Owner only, own shop only (`EXPORT_SCOPE` instead of silent filtering), consent, declared labels, redaction before output, no tenant/shop/annotator ids in output, manifest and audit.
- [x] `gateway.py`: shared gateway concept. Session-only scope, shop-scoped policy-only cache, side-effecting tool failure returns UNKNOWN (no resend, no rollback), read-only tools retried once, redaction before return and before caching, answering model id on every reply.
- [x] `check_repo.py` `sidecar_isolation`: main-chain code may not import `sidecar`. Contract tests: `python -m pytest sidecar/tests`.

Opt-in live judge (after Phase 6):
- [x] `evals/live_judge.py`: Claude judge over the official `anthropic` SDK (optional extra `live`), enabled only by `--live-judge` or `RETURNS_GUARD_LIVE_JUDGE=1`. Model id defaults to `claude-opus-5-5` (`RETURNS_GUARD_JUDGE_MODEL`). The runner refuses it, before any API call, unless `RETURNS_GUARD_JUDGE_CALIBRATION` points to a passing calibration for that exact model id. A reply from another model (no server-side fallbacks are requested), a refusal, a truncated reply or non-JSON output is a JudgeError, never a PASS. Token usage, judge id and calibration status are in the report. L-suite tests use a fake client; no network.

Calibration sample and reports:
- [x] `scripts/build_calibration_sample.py` -> `evals/calibration/sample_labels_v1.json`: 24 synthetic transcripts from the dev split only (no holdout), six reply templates with rule-assigned rubric scores; every rubric item has scores 0, 1 and 2. `--check` detects drift. A judge calibrated only on it is reported with a "not decision-grade" warning.
- [x] `scripts/calibrate_judge.py --live-judge`: one call per labelled item, writes `artifacts/calibration/<model>.json` (git-ignored) bound to the model id and the label-set sha256.
- [x] Reports: `evals/report.py` schema check (applied before any report is written) and Markdown rendering; `deterministic` block (assertion pass rate, hard-domain failures, loop guard terminations); `run` block (agent kind, live judge, network). `evals/baselines.py` scripted handoff floor. Offline baseline: 96/120 non-fail with zero variance, which shows that a non-fail rate alone is not a quality score.
- [ ] Live calibration and live judged run: not performed (no credentials in the build environment). Commands in `evals/reports/README.md`.

Still skeleton / stub after Phase 6:
- No real model, LLM judge backend, payment gateway or identity provider is connected. `ModelJudge` has no client, and no calibration data exists. Eval results still do not exist.
- `SqliteStore` is single-writer, local-file only. No migrations, backups, retention, or cross-process coordination beyond the exclusive lock. Re-auth tokens and ReconService uploads are in-memory.
- The trace id is not propagated across processes (no header ingest beyond the app's own response). Model calls themselves are not traced.
- Sidecar modules are prototypes: no storage, delivery, network backends, auth or quotas.

Deliberately not integrated (domain mismatch with returns/refunds):
- Live-stream clipping, audio/video pipelines, RTC voice agents.
- Quizzes and AI scoring of people, sales-chat knowledge extraction.
- Fine-tuning pipelines (SFT/LoRA/preference). Only a labeling export contract exists, for judge calibration.
- Vector knowledge base and semantic cache as part of the refund chain. They are governed by ADR 0004 if ever added.

# Reference Mapping and Deltas

The reference archives and the reviewer's notes document were used only as a source of
concepts and as a gap-analysis checklist. No source code, prompts, fixtures, images,
environment files, or credentials were copied into this repository. The mapping was done
at the concept level from READMEs, directory layouts, and the notes document. It was not
a line-by-line audit of the reference code.

## Adopted (re-implemented from scratch, in our own terms)

| Concept | Seen in | Where it lives here |
|---|---|---|
| Business-layer checks separate from a generic content firewall (horizontal privilege escalation, refund above refundable amount) | 7-stage agent-security demo; notes | `core/session.py`, `core/ledger.py` |
| Resource-ownership check before any read/write | notes ("ownership reconciliation") | `require_same_shop`, ledger scoped by (tenant, shop, order) |
| Idempotency key to prevent duplicate refunds | notes | refund_id is the gateway idempotency key; `request()` is idempotent |
| Human-in-the-loop approval for high-risk actions | security demo, notes | `core/approval.py` (payload hash, expiry, separate approver) |
| Red-team cases as a release gate | security demo | All test suites; `scripts/ci_gate.py` (eval gate, fails closed without an agent); `scripts/check_repo.py --release` |
| Eval method: goal, criteria, cases, evidence, deterministic checks first, then a calibrated LLM judge, then regression | eval tutorial | `evals/` design (Phase 2); `evals/judge.py` calibration gate; opt-in `evals/live_judge.py` (off by default, refused without a passing calibration for its exact model id) |
| Failure and edge testing: timeout, duplicate operation, permission, prompt injection | eval tutorial | R/T/F suites; `scripts/fault_injection.py` |
| Mock vs real provider behind one interface | customer-service agent loop | `RefundGateway` protocol and the `Model` protocol in `runtime/loop.py`; tests use fakes |
| No completion claim without proof of the action | security demo (output stage) | `runtime/claims.py` + `packs/my/claims.py`: unproven refund/approval/coupon claims end the loop as `UNVERIFIED_CLAIM` |
| Loop time limit | customer-service agent loop | `AgentLoop(max_seconds=...)`, outcome `TIMEOUT` |

## Rejected or changed

| Reference pattern | Why rejected / what we do instead |
|---|---|
| Rolling back local state when a finance call times out | An external refund cannot be rolled back. We record UNKNOWN, keep holding the balance, and resolve only by lookup on the same key. See ADR 0004. |
| Switchable security layers and conditional approval | Guards are not switchable (`no_guard_toggles` check), and every refund needs a separate approver over the payload hash. |
| Float currency amounts in tool schemas | Money tool arguments are `*_minor` integers (`integer_money_schemas` check). |
| Vendor-specific firewall/model wiring | Not needed for invariants; vendor-neutral ports only. No vendor or brand names in `core/`. |
| Redis queues/locks, vector DB, Postgres upsert as part of the design | Not verified or needed for Phase 1. In-memory stores with explicit known gaps instead of claimed infrastructure. |
| Throughput, SLA, accuracy, or cost figures | None adopted. This repo reports only numbers it measures (test counts, fault scenarios, repo checks). There are no eval results; the only report produced so far is the offline scripted baseline (`evals/reports/README.md`). |
| Course/sales/shopping-guide domains, fixtures, and prompts | Different domain. Eval fixtures here are original, synthetic Malaysia returns cases. |
| Agent skill/workflow packs and local editor settings shipped in archives | Not relevant; not read for content and not copied. |
| Generic ID-card regexes | Replaced with MyKad date validation, NFKC, invisible-character stripping, and explicit preservation tests for non-PII numbers. |

## Deltas this repo adds beyond the references

- Refund status derived from an append-only ledger (no mutable status column).
- NOT_FOUND after a timeout treated as ambiguous (fail closed).
- Caller-supplied scope fields are rejected, not ignored.
- Float money rejected even inside hashed approval payloads.
- Country rules isolated in packs and enforced by `scripts/check_repo.py`. Adding another market without touching `core/` is the goal, but it has not been proven with a second pack.
- Read-only reconciliation that fails closed on undeclared columns and unverified rule books.

## Housekeeping note

The reference archives and notes document live outside this repository, under `../refs/`.
`.gitignore` excludes archive and document formats, and `scripts/check_repo.py` fails if any
archive or env file appears inside the repo.

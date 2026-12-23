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
| Red-team cases as a release gate | security demo | T/R/P/M suites now; `scripts/ci_gate.py` (Phase 2/5) |
| Eval method: goal, criteria, cases, evidence, deterministic checks first, then a calibrated LLM judge, then regression | eval tutorial | `evals/` design (Phase 2) |
| Failure and edge testing: timeout, duplicate operation, permission, prompt injection | eval tutorial | R/T suites; `scripts/fault_injection.py` (Phase 4) |
| Mock vs real provider behind one interface | customer-service agent loop | `RefundGateway` protocol; tests use a fake gateway |

## Rejected or changed

| Reference pattern | Why rejected / what we do instead |
|---|---|
| Rolling back local state when a finance call times out | An external refund cannot be rolled back. We record UNKNOWN, keep holding the balance, and resolve only by lookup on the same key. |
| Vendor-specific firewall/model wiring | Not needed for invariants; vendor-neutral ports only. No vendor or brand names in `core/`. |
| Redis queues/locks, vector DB, Postgres upsert as part of the design | Not verified or needed for Phase 1. In-memory stores with explicit known gaps instead of claimed infrastructure. |
| Throughput, SLA, accuracy, or cost figures | None adopted. This repo reports only numbers it measures (currently: pytest counts). |
| Course/sales/shopping-guide domains, fixtures, and prompts | Different domain. Eval fixtures here are original, synthetic Malaysia returns cases. |
| Agent skill/workflow packs and local editor settings shipped in archives | Not relevant; not read for content and not copied. |
| Generic ID-card regexes | Replaced with MyKad date validation, NFKC, invisible-character stripping, and explicit preservation tests for non-PII numbers. |

## Deltas this repo adds beyond the references

- Refund status derived from an append-only ledger (no mutable status column).
- NOT_FOUND after a timeout treated as ambiguous (fail closed).
- Caller-supplied scope fields are rejected, not ignored.
- Float money rejected even inside hashed approval payloads.
- Country rules isolated in packs, so another market could be added without touching `core/` (Phase 5 check).
- Read-only reconciliation that fails closed on undeclared columns and unverified rule books.

## Housekeeping note

At the time of writing, the reference archives and notes document sit in this repository's
root folder rather than under `../refs/`. They are excluded by `.gitignore` and should be
moved out.

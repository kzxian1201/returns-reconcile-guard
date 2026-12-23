# ADR 0004: Invariants for future knowledge base, cache, memory and gateway integrations

Status: accepted (Phase 5 closing batch)

Context: reference designs include a self-updating knowledge base, semantic response caches,
shared agent memory, LLM/tool gateways and checkpoint rollback. Dropped into the refund chain
as they are, several of them would break fail-closed properties this repo depends on.

Decision: any such component must keep all of the following. If a design can't, it is not
integrated.

1. **Scope.** Every read and write is keyed by the `ServerSession` scope (tenant, shop, and
   where relevant role and actor). Gateway, project or API-key identity is never a substitute.
   Cache keys and memory keys include tenant and shop. A miss across shops returns the same
   not-found as a missing item.
2. **Money state is never cached or remembered.** Balances, refund status and approval state
   are always read from the ledger or approval store at the time of use. Caches and memory may
   hold policy text only.
3. **UNKNOWN is final until lookup.** No component may roll back, retry or resend an external
   refund after a non-answer. Checkpoint or rollback mechanisms must not touch ledger events.
   They are append-only, and recovery is `resolve_unknown` / `recover_in_flight` by the same key.
4. **Approval is over a payload hash.** Nothing executes a refund or coupon except
   `RefundWorkflow.approve` (or the audited owner override) with the hash the approver saw.
   There are no conditional approval rules and no bypass flags. Approvals expire and release
   their reservations.
5. **Retrieved and remembered text is untrusted.** Knowledge base entries, cached answers and
   memories go through the pack injection screen at read time. Flagged content is withheld and
   never counts as evidence. New knowledge base entries need a human approval with an audit
   entry before they become retrievable, so handoff answers are never auto-ingested.
6. **Redact before deliver.** Streaming output, if added, must buffer until PII redaction and
   the commitment-claim check have run on the full reply. Partial text never reaches the user
   first.
7. **No switchable guards.** Integrations must not add configuration that disables scope,
   approval, redaction, screening or audit. `scripts/check_repo.py` (`no_guard_toggles`)
   enforces the naming side of this.
8. **Model identity is recorded.** A gateway that routes between models must report the model
   id per call, and eval results are only comparable within one model id.

Consequences: each new integration needs tests showing it meets items 1-8, in the style of the
existing denial tests: error code, unchanged state, audit entry. Integrations stay out of
`core/` unless they are market-agnostic and vendor-neutral.

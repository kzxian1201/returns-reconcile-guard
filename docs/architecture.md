# Architecture (Phases 1-4)

```
caller (staff UI / assistant tool call)
   |  token
   v
SessionStore.resolve -> ServerSession(tenant, shop, role, actor)   [server only]
   |
ScopedRequest.from_untrusted(session, body)  -- rejects scope keys in body
   |
   +--> RefundLedger (append-only events, derived status, balance holds)
   |        submit() requires approver role; gateway port is idempotent by refund_id
   +--> ApprovalStore (payload hash, expiry, separate approver, single transition)
   +--> guardrails.redact(text, pack detectors)   -- packs/my/pii.py
   +--> core.reconciliation (read-only)
            ingest_csv(path, pack schema) -> reconcile(orders, settlements, rule book) -> report
            pack schema: packs/my/recon_schema.json; rule book must be verified
```

Assistant path vs approver path (Phase 4):

```
assistant model --> AgentLoop (step cap, denial cap, evidence rule, PII redaction)
                       |
                       v
                  ToolGateway: order.balance, refund.status, refund.draft,
                               coupon.draft, policy.search (injection screen), handoff.human
                       |
                       v  draft only: reserve balance + approval(payload hash)
                  RefundWorkflow
                       ^
approver UI ------------+  approve(approval_id, seen_payload_hash)  -> execute once
                                                   gateway non-answer -> UNKNOWN (held)
```

Scope: Malaysia (MY) only. Everything market-specific (detectors, export headers,
sign conventions, fee/tax rule versions) is pack data; `core/` stays market-agnostic.

Layering rules:
- `core/` and `guardrails/` never import `packs/`. Packs plug detectors and config in.
- Money is `Money(minor: int, currency: str)` end to end. Rates (fees, tax) will be
  integer basis points with an explicit rounding rule, never floats.
- Every guard fails closed by raising a typed `GuardError` subclass.

Decisions: see `docs/adr/`.

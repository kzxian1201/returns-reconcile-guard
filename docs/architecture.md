# Architecture (Phases 1-6)

```
caller (staff UI / assistant tool call)
   |  token
   v
SessionStore.resolve -> ServerSession(tenant, shop, role, actor)   [server only]
   |
ScopedRequest.from_untrusted(session, body)  -- rejects scope keys in body
   |
   +--> RefundLedger (append-only events, derived status, balance holds; audit actions ledger.*)
   |        submit() requires approver role; gateway port is idempotent by refund_id
   +--> ApprovalStore (payload hash, expiry, separate approver, single transition)
   +--> guardrails.redact(text, pack detectors)
   +--> core.reconciliation (read-only)
            ingest_csv / ingest_text(pack schema) -> reconcile(orders, settlements, rule book) -> report
            rule book must be verified (integer bps, explicit rounding)
```

Assistant path vs approver path:

```
assistant model --> AgentLoop: step cap, wall-clock budget, denial cap, evidence rule,
                       |       commitment-claim check, PII redaction
                       |       (every termination -> fixed reply + human handoff)
                       v
                  ToolGateway: order.balance, refund.status, refund.draft, coupon.draft,
                               policy.search (injection screen), settlement.check, handoff.human
                       |                                   |
                       v  draft only                       v  read only
                  RefundWorkflow                       ReconService (per-shop uploads,
                  (reserve balance +                    failed upload remembered and re-raised)
                   approval over payload hash)
                       ^
approver UI ------------+  approve(approval_id, seen_payload_hash)  -> execute once
(app/server.py demo)       gateway non-answer -> UNKNOWN (held, resolved by lookup only)
                           owner override: opt-in policy, re-auth + reason + cap + daily limit
```

Packs:

```
packs/<id>/pack.json --core.packs.load_pack--> LoadedPack
   currency (register_currency), pii_detectors, injection_rules, claim_rules,
   recon_schema, fee_config (rule book), policy (owner-override ceiling)
```

Scope: Malaysia (MY) only. Everything market-specific (currency, detectors, local-language
injection and claim patterns, export headers, sign conventions, fee/tax rule versions,
override ceiling) is pack data. `core/`, `guardrails/` and `runtime/` stay market-agnostic.

Layering rules, enforced by `scripts/check_repo.py`:
- `core/`, `guardrails/` and `runtime/` never import `packs/` and contain no brand, country,
  currency, ID-document or local-language strings. Packs plug detectors, patterns and config in.
- No guard can be switched off: no `bypass_*`, `disable_*_guard` or `*_security_enabled` style
  switches in code.
- Money is `Money(minor: int, currency: str)` end to end. Tool arguments carrying money are
  `*_minor` integers; rates are integer basis points with an explicit rounding rule.
- Every guard fails closed by raising a typed `GuardError` subclass with a stable code.

Cross-cutting (Phase 6):

```
trace_scope (core/trace.py) -- AgentLoop.run / app request
   every AuditEntry carries trace_id; approvals and drafts keep origin_trace_id

RecordStore (core/storage.py): MemoryStore (default) | SqliteStore (single writer)
   write-ahead from RefundLedger, ApprovalStore, RefundWorkflow, AuditLog; replay on start

evals: AgentLoop run -> deterministic assertions -> (calibrated judge, soft domains only)
       -> stats over repeats; fixtures pinned by evals/fixtures/manifest.json
       opt-in live judge (evals/live_judge.py): off by default, no call without a passing
       calibration for its model id; reports checked by evals/report.py
sidecar/: labeling export + shared gateway prototypes; may import core, never imported by it
```

Decisions: see `docs/adr/` (0004 covers future knowledge base, cache, memory and gateway integrations).

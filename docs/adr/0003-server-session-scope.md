# ADR 0003: Server-session scope; reject caller scope fields

Status: accepted (Phase 1)

Decision: tenant, shop, role, and actor come only from the server-resolved session. A request
body containing any scope key (shop_id, tenant_id, role, actor_id, and spelling variants, at
any depth) is rejected, even if the value matches the session. Rejecting rather than ignoring
makes tampering and prompt-injected tool arguments visible in audit logs.
Cross-shop lookups return the same "not found in session scope" error as missing records.

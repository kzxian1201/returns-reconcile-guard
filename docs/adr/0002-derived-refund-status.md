# ADR 0002: Ledger-derived refund status with UNKNOWN hold

Status: accepted (Phase 1)

Decision: refund status is never stored. It is derived by replaying an append-only event
list through an explicit transition table. A gateway timeout produces UNKNOWN, which keeps
holding the amount against the refundable balance. UNKNOWN can only be resolved by a gateway
lookup on the same idempotency key; it can never be resubmitted. A NOT_FOUND lookup right
after a timeout is treated as ambiguous and stays UNKNOWN.

Rejected alternative: "roll back on timeout". An external refund cannot be rolled back
locally, and releasing the balance on timeout makes a double refund possible.

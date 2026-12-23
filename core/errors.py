"""Typed errors. Every guard fails closed by raising one of these.

Each error carries a stable machine-readable ``code`` so audit logs, evals and
callers never have to parse human-readable messages.
"""


class GuardError(Exception):
    default_code = "GUARD_ERROR"

    def __init__(self, message: str = "", *, code: str | None = None) -> None:
        super().__init__(message)
        self.code = code or self.default_code


class MoneyError(GuardError):
    """Invalid money value or operation (float, mixed currency, bad precision)."""

    default_code = "MONEY_INVALID"


class ScopeViolation(GuardError):
    """Caller tried to supply or escape tenant/shop/role scope."""

    default_code = "SCOPE_VIOLATION"


class RefundError(GuardError):
    """Refund request violates ledger invariants."""

    default_code = "REFUND_INVALID"


class RefundStateError(RefundError):
    """Illegal refund state transition."""

    default_code = "REFUND_ILLEGAL_TRANSITION"


class InsufficientRefundableBalance(RefundError):
    """Requested amount exceeds the ledger-derived refundable balance."""

    default_code = "REFUND_OVER_BALANCE"


class ApprovalError(GuardError):
    """Approval guard rejected the transition."""

    default_code = "APPROVAL_DENIED"

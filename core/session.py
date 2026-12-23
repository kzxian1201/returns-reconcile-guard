"""Server-side session scope.

Tenant, shop, role and actor come ONLY from the server session. Any caller
payload that tries to carry these fields is rejected (not silently ignored),
so prompt-injected or tampered requests surface as errors in audit logs.
"""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass
from enum import Enum
from typing import Any

from core.errors import ScopeViolation


class Role(str, Enum):
    VIEWER = "viewer"
    AGENT = "agent"  # CS staff or the AI assistant acting for staff: drafts only
    FINANCE_APPROVER = "finance_approver"
    OWNER = "owner"


# Keys a caller may never set. Matched case-insensitively, with -/_ folded.
RESERVED_SCOPE_KEYS = frozenset(
    {"tenantid", "shopid", "role", "roles", "actorid", "userid", "sellerid", "storeid"}
)


def _fold(key: str) -> str:
    return key.replace("_", "").replace("-", "").lower()


@dataclass(frozen=True, slots=True)
class ServerSession:
    tenant_id: str
    shop_id: str
    role: Role
    actor_id: str

    def __post_init__(self) -> None:
        for name in ("tenant_id", "shop_id", "actor_id"):
            v = getattr(self, name)
            if not isinstance(v, str) or not v:
                raise ScopeViolation(f"session {name} must be a non-empty string", code="SCOPE_INVALID_SESSION")
        if not isinstance(self.role, Role):
            raise ScopeViolation("session role must be a Role", code="SCOPE_INVALID_SESSION")


class SessionStore:
    """In-memory token -> session map. A real deployment backs this with the auth server."""

    def __init__(self) -> None:
        self._by_token: dict[str, ServerSession] = {}

    def issue(self, token: str, session: ServerSession) -> None:
        self._by_token[token] = session

    def resolve(self, token: str | None) -> ServerSession:
        if not token or token not in self._by_token:
            raise ScopeViolation("unauthenticated", code="SCOPE_UNAUTHENTICATED")
        return self._by_token[token]


def _find_reserved(payload: Any, path: str = "") -> list[str]:
    hits: list[str] = []
    if isinstance(payload, Mapping):
        for k, v in payload.items():
            p = f"{path}.{k}" if path else str(k)
            if isinstance(k, str) and _fold(k) in RESERVED_SCOPE_KEYS:
                hits.append(p)
            hits.extend(_find_reserved(v, p))
    elif isinstance(payload, (list, tuple)):
        for i, v in enumerate(payload):
            hits.extend(_find_reserved(v, f"{path}[{i}]"))
    return hits


@dataclass(frozen=True, slots=True)
class ScopedRequest:
    session: ServerSession
    body: Mapping[str, Any]

    @classmethod
    def from_untrusted(
        cls, session: ServerSession, body: Mapping[str, Any], audit: Any = None, action: str = "request"
    ) -> ScopedRequest:
        hits = _find_reserved(body)
        if hits:
            if audit is not None:
                audit.record(session, action, "denied", "SCOPE_CALLER_FIELD", ",".join(hits))
            raise ScopeViolation(f"caller-supplied scope fields rejected: {', '.join(hits)}", code="SCOPE_CALLER_FIELD")
        return cls(session=session, body=body)


def require_role(session: ServerSession, *allowed: Role) -> None:
    if session.role not in allowed:
        raise ScopeViolation(f"role {session.role.value} not permitted", code="SCOPE_ROLE_DENIED")


def require_same_shop(session: ServerSession, tenant_id: str, shop_id: str) -> None:
    if session.tenant_id != tenant_id or session.shop_id != shop_id:
        # Same message for "missing" and "other shop" to avoid existence oracles.
        raise ScopeViolation("resource not found in session scope", code="SCOPE_NOT_FOUND")

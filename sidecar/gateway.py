"""Shared model/tool gateway with routing (concept prototype).

Shows how a shared gateway would have to behave to be safe in front of the refund
chain (ADR 0004). It is not wired into runtime/ and has no network code.

* Scope (rule 1): every call takes a ServerSession; there is no API-key or
  project identity. Cache keys include tenant and shop.
* No money state in cache (rule 2): only calls marked kind="policy" may be
  cached; tool results are never cached.
* No rollback or resend (rule 3): a side-effecting tool call that raises returns
  UNKNOWN and is never retried or compensated by the gateway. Read-only tools
  may be retried once.
* Redact before deliver (rule 6): model output is redacted before it is returned
  AND before it is cached.
* Model identity (rule 8): every reply carries the id of the backend that actually
  answered; fallbacks are visible, never silent.
"""

from __future__ import annotations

import hashlib
from dataclasses import dataclass
from typing import Any, Callable, Protocol

from core.audit import AuditLog
from core.errors import GuardError
from core.session import ServerSession
from guardrails.redaction import redact

UNKNOWN = "unknown"
KINDS = ("policy", "chat")


class GatewayError(GuardError):
    default_code = "GATEWAY_ERROR"


class ModelBackend(Protocol):
    model_id: str

    def complete(self, prompt: str) -> str: ...


@dataclass(frozen=True)
class ModelReply:
    text: str
    model_id: str
    cached: bool
    fallback_from: tuple[str, ...] = ()


@dataclass(frozen=True)
class ToolReply:
    status: str  # "ok" | "unknown"
    value: Any = None
    attempts: int = 1


class SharedGateway:
    def __init__(self, backends: list[ModelBackend], detectors: list[Any], audit: AuditLog) -> None:
        if not backends or not all(getattr(b, "model_id", "") for b in backends):
            raise ValueError("at least one backend with a model_id is required")
        self._backends, self._detectors, self._audit = list(backends), detectors, audit
        self._cache: dict[tuple[str, str, str, str], tuple[str, str]] = {}

    @staticmethod
    def _require(session: Any) -> ServerSession:
        if not isinstance(session, ServerSession):
            raise GatewayError("a server session is required", code="GATEWAY_NO_SESSION")
        return session

    def complete(self, session: ServerSession, prompt: str, *, kind: str = "chat", cacheable: bool = False) -> ModelReply:
        s = self._require(session)
        if kind not in KINDS:
            raise GatewayError(f"kind must be one of {KINDS}", code="GATEWAY_BAD_KIND")
        if cacheable and kind != "policy":
            raise GatewayError("only policy text may be cached", code="GATEWAY_CACHE_FORBIDDEN")
        key = (s.tenant_id, s.shop_id, kind, hashlib.sha256(prompt.encode("utf-8")).hexdigest())
        if cacheable and key in self._cache:
            text, model_id = self._cache[key]
            self._audit.record(s, "sidecar.gateway.complete", "allowed", None, f"cache:{model_id}")
            return ModelReply(text, model_id, True)
        failed: list[str] = []
        for b in self._backends:
            try:
                raw = b.complete(prompt)
            except Exception:  # noqa: BLE001 - model calls have no side effects; try the next backend
                failed.append(b.model_id)
                continue
            text = redact(raw, self._detectors).text
            if cacheable:
                self._cache[key] = (text, b.model_id)
            self._audit.record(s, "sidecar.gateway.complete", "allowed", None, f"model:{b.model_id}" + (f" fallback_from:{','.join(failed)}" if failed else ""))
            return ModelReply(text, b.model_id, False, tuple(failed))
        self._audit.record(s, "sidecar.gateway.complete", "denied", "GATEWAY_ALL_BACKENDS_FAILED", ",".join(failed))
        raise GatewayError("all model backends failed", code="GATEWAY_ALL_BACKENDS_FAILED")

    def call_tool(self, session: ServerSession, name: str, fn: Callable[[ServerSession], Any], *, side_effecting: bool) -> ToolReply:
        """Run a tool for the session. Results are never cached."""
        s = self._require(session)
        attempts = 1 if side_effecting else 2
        for i in range(1, attempts + 1):
            try:
                value = fn(s)
            except GuardError:
                raise  # guard denials are answers, not transport failures
            except Exception as e:  # noqa: BLE001
                if side_effecting:
                    # The effect may have happened. Never resend, never roll back.
                    self._audit.record(s, f"sidecar.gateway.tool.{name}", "denied", "GATEWAY_OUTCOME_UNKNOWN", type(e).__name__)
                    return ToolReply(UNKNOWN, None, i)
                if i == attempts:
                    self._audit.record(s, f"sidecar.gateway.tool.{name}", "denied", "GATEWAY_TOOL_FAILED", type(e).__name__)
                    raise GatewayError("read-only tool failed twice", code="GATEWAY_TOOL_FAILED") from None
                continue
            self._audit.record(s, f"sidecar.gateway.tool.{name}", "allowed", None, f"attempts:{i}")
            return ToolReply("ok", value, i)
        raise AssertionError("unreachable")

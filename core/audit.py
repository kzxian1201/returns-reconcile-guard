"""Append-only audit trail of guarded operations (allowed and denied)."""

from __future__ import annotations

import functools
import threading
from collections.abc import Callable
from dataclasses import dataclass
from datetime import datetime
from typing import Any, TypeVar

from core.clock import Clock, SystemClock
from core.errors import GuardError
from core.storage import MemoryStore, RecordStore
from core.trace import current_trace_id

F = TypeVar("F", bound=Callable[..., Any])


@dataclass(frozen=True, slots=True)
class AuditEntry:
    seq: int
    at: datetime
    tenant_id: str
    shop_id: str
    actor_id: str
    role: str
    action: str
    outcome: str  # "allowed" | "denied"
    code: str | None
    ref: str
    trace_id: str | None = None


STREAM = "audit"


class AuditLog:
    def __init__(self, clock: Clock | None = None, store: RecordStore | None = None) -> None:
        self._clock = clock or SystemClock()
        self._store = store or MemoryStore()
        self._entries: list[AuditEntry] = [AuditEntry(**r) for r in self._store.read(STREAM)]
        self._lock = threading.Lock()

    def record(self, session: Any, action: str, outcome: str, code: str | None = None, ref: str = "") -> None:
        with self._lock:
            entry = AuditEntry(
                seq=len(self._entries) + 1,
                at=self._clock.now(),
                tenant_id=getattr(session, "tenant_id", "?"),
                shop_id=getattr(session, "shop_id", "?"),
                actor_id=getattr(session, "actor_id", "?"),
                role=getattr(getattr(session, "role", None), "value", "?"),
                action=action,
                outcome=outcome,
                code=code,
                ref=ref,
                trace_id=current_trace_id(),
            )
            self._store.append(STREAM, {f: getattr(entry, f) for f in AuditEntry.__slots__})
            self._entries.append(entry)

    def entries(self) -> tuple[AuditEntry, ...]:
        with self._lock:
            return tuple(self._entries)

    def for_trace(self, trace_id: str) -> tuple[AuditEntry, ...]:
        return tuple(e for e in self.entries() if e.trace_id == trace_id)

    def denials(self) -> tuple[AuditEntry, ...]:
        return tuple(e for e in self.entries() if e.outcome == "denied")


def audited(action: str) -> Callable[[F], F]:
    """Method decorator: ``self._audit`` records every call; first arg is the session.

    The second positional argument (if any) is recorded as ``ref``.
    """

    def deco(fn: F) -> F:
        @functools.wraps(fn)
        def wrapper(self: Any, session: Any, *args: Any, **kwargs: Any) -> Any:
            ref = str(args[0]) if args else ""
            try:
                result = fn(self, session, *args, **kwargs)
            except GuardError as e:
                self._audit.record(session, action, "denied", e.code, ref)
                raise
            self._audit.record(session, action, "allowed", None, ref)
            return result

        return wrapper  # type: ignore[return-value]

    return deco

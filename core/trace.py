"""Per-request trace id, carried through session -> loop -> tool -> workflow -> ledger -> audit.

A context variable is used so the id flows through every guarded call without
widening each signature. AuditLog stamps the current id on every entry.
"""

from __future__ import annotations

import contextlib
import contextvars
import re
import uuid
from collections.abc import Iterator

_TRACE: contextvars.ContextVar[str | None] = contextvars.ContextVar("returns_guard_trace", default=None)
_TRACE_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,63}$")


def new_trace_id() -> str:
    return "tr-" + uuid.uuid4().hex


def current_trace_id() -> str | None:
    return _TRACE.get()


@contextlib.contextmanager
def trace_scope(trace_id: str | None = None) -> Iterator[str]:
    """Run a block under ``trace_id`` (or a new one). Nested scopes keep the outer id."""
    outer = _TRACE.get()
    if outer is not None:
        yield outer
        return
    tid = trace_id or new_trace_id()
    if not _TRACE_RE.match(tid):
        raise ValueError("trace id must be 1-64 chars of [A-Za-z0-9._-]")
    token = _TRACE.set(tid)
    try:
        yield tid
    finally:
        _TRACE.reset(token)

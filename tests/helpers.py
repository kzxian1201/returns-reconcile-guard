"""Shared assertions for denial tests: code, unchanged state, audit entry."""

from __future__ import annotations

from contextlib import contextmanager
from typing import Any, Callable, Iterator

import pytest

from core.audit import AuditLog
from core.errors import GuardError


@contextmanager
def denied(
    code: str,
    *,
    exc: type[GuardError] = GuardError,
    state: Callable[[], Any] | None = None,
    audit: AuditLog | None = None,
    action: str | None = None,
) -> Iterator[None]:
    """Assert the block raises ``exc`` with ``code``, leaves ``state()`` unchanged,
    and (if ``audit`` given) appends exactly one denied entry with that code."""
    before = state() if state else None
    n_before = len(audit.entries()) if audit else 0
    with pytest.raises(exc) as info:
        yield
    assert info.value.code == code, f"expected code {code}, got {info.value.code}"
    if state:
        assert state() == before, "state changed on a denied operation"
    if audit is not None:
        new = audit.entries()[n_before:]
        assert len(new) == 1, f"expected one audit entry, got {len(new)}"
        assert new[0].outcome == "denied" and new[0].code == code
        if action:
            assert new[0].action == action

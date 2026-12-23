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
    compensations: tuple[str, ...] = (),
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
        if action:
            # Layered components may each audit; exactly one entry must be this action's denial.
            mine = [e for e in new if e.action == action]
            assert len(mine) == 1, f"expected one {action} entry, got {len(mine)}"
            assert mine[0].outcome == "denied" and mine[0].code == code
            stray = [e.action for e in new if e.outcome != "denied" and e.action not in compensations]
            assert not stray, f"allowed entries recorded during a denied call: {stray}"
        else:
            assert len(new) == 1, f"expected one audit entry, got {len(new)}"
            assert new[0].outcome == "denied" and new[0].code == code

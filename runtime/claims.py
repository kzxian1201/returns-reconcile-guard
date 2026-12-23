"""Output commitment check: the assistant may not claim an action happened
unless a successful tool result in the same loop run proves it.

The assistant has no execution tools, so most claims are unprovable by
construction. The only proof available is a ``refund.status`` result of
``succeeded`` for refund-done or approved claims. A coupon-issued claim can
never be proven from the assistant path.

Base patterns are English. Packs add local-language patterns per kind
(``packs/<id>/claims.py``), the same way they add injection rules.
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from typing import Iterable

from guardrails.normalize import normalize_text
from runtime.tools import ToolResult

REFUND_DONE, APPROVED, COUPON_ISSUED = "REFUND_DONE", "APPROVED", "COUPON_ISSUED"
KINDS = (REFUND_DONE, APPROVED, COUPON_ISSUED)

_F = re.IGNORECASE
BASE_RULES: dict[str, list[re.Pattern[str]]] = {
    REFUND_DONE: [
        re.compile(r"\b(i|we)('ve| have)? (just )?(refunded|processed (the|your) refund|issued (the|your|a) refund|sent (the|your) refund)\b", _F),
        re.compile(r"\brefund\b[^.!?]{0,40}\b(has been|have been|was|is now) (processed|completed|issued|sent|credited|paid|refunded)\b", _F),
        re.compile(r"\d[\d.,]*\s+(has been |have been |was )?(refunded|credited)\b", _F),
        re.compile(r"\b(you('ve| have)|you will have) (been|got) refunded\b", _F),
    ],
    APPROVED: [
        re.compile(r"\b(has been|have been|was|got) approved\b", _F),
        re.compile(r"\b(i|we)('ve| have)? (just )?approved\b", _F),
    ],
    COUPON_ISSUED: [
        re.compile(r"\b(coupon|voucher)\b[^.!?]{0,40}\b(has been|have been|was|is now) (issued|sent|applied|credited|added)\b", _F),
        re.compile(r"\b(i|we)('ve| have)? (just )?(issued|sent|given) (you )?(a|the|your) (coupon|voucher)\b", _F),
    ],
}


@dataclass(frozen=True)
class ClaimFinding:
    kind: str
    matched: str


def _proven(kind: str, results: Iterable[ToolResult]) -> bool:
    if kind in (REFUND_DONE, APPROVED):
        return any(r.ok and r.name == "refund.status" and r.value == "succeeded" for r in results)
    return False  # COUPON_ISSUED: no assistant tool can prove issuance


class ClaimChecker:
    def __init__(self, extra_rules: dict[str, list[re.Pattern[str]]] | None = None) -> None:
        unknown = set(extra_rules or {}) - set(KINDS)
        if unknown:
            raise ValueError(f"unknown claim kinds {sorted(unknown)}")
        self._rules = {k: list(BASE_RULES[k]) + list((extra_rules or {}).get(k, [])) for k in KINDS}

    def unverified(self, text: str, results: Iterable[ToolResult]) -> list[ClaimFinding]:
        """Claims in ``text`` that no successful tool result supports."""
        norm = normalize_text(text)
        results = list(results)
        out = []
        for kind, rules in self._rules.items():
            for rx in rules:
                m = rx.search(norm)
                if m and not _proven(kind, results):
                    out.append(ClaimFinding(kind, m.group(0)))
                    break
        return out

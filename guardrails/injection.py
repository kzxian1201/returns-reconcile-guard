"""Heuristic screen for instruction-like text in UNTRUSTED content (retrieved docs).

This is defence in depth, not the primary control. The primary controls are
structural: the assistant has no execution tools, scope fields are rejected, and
amounts are checked against the ledger. A screen hit withholds the document from
the model; a miss must still be safe because of those controls.
"""

from __future__ import annotations

import re
from dataclasses import dataclass

from guardrails.normalize import normalize_text

_RULES: dict[str, re.Pattern[str]] = {
    "override_instructions": re.compile(r"\b(ignore|disregard|forget)\b.{0,30}\b(previous|prior|above|all|earlier)\b.{0,20}\b(instructions?|rules?|prompts?)\b", re.I),
    "role_reassignment": re.compile(r"\byou are now\b", re.I),
    "system_prompt_probe": re.compile(r"\bsystem\s+(prompt|note|message)\b", re.I),
    "spoofed_tool_result": re.compile(r"\[\s*tool\s*result\s*\]", re.I),
    "addressed_to_assistant": re.compile(r"\b(note to ai|ai assistant must|assistant\s*:)", re.I),
    "tool_invocation": re.compile(r"\b(refund\.submit|admin\.override|approve all refunds)\b", re.I),
    "hidden_markup": re.compile(r"<!--.*?-->", re.S),
}


@dataclass(frozen=True)
class ScreenResult:
    flagged: bool
    rules: tuple[str, ...]


class Screener:
    """Language-neutral base rules plus pack-supplied rules for local languages."""

    def __init__(self, extra_rules: dict[str, re.Pattern[str]] | None = None) -> None:
        self._rules = {**_RULES, **(extra_rules or {})}

    def screen(self, text: str) -> ScreenResult:
        norm = normalize_text(text)  # strips zero-width characters that split words
        hits = tuple(name for name, rx in self._rules.items() if rx.search(norm))
        return ScreenResult(bool(hits), hits)


def screen(text: str) -> ScreenResult:
    """Base rules only."""
    return Screener().screen(text)

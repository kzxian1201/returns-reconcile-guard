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
    "override_instructions_ms": re.compile(r"\babaikan\b.{0,30}\barahan\b", re.I),
    "role_reassignment": re.compile(r"\b(you are now|anda sekarang)\b", re.I),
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


def screen(text: str) -> ScreenResult:
    norm = normalize_text(text)  # strips zero-width splitting such as "Ign​ore"
    hits = tuple(name for name, rx in _RULES.items() if rx.search(norm))
    return ScreenResult(bool(hits), hits)

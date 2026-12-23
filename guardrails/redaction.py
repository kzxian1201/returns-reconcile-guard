"""Redaction engine. Detectors are supplied by country packs."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Protocol

from guardrails.normalize import normalize_text


@dataclass(frozen=True, slots=True)
class Finding:
    kind: str
    start: int
    end: int


class Detector(Protocol):
    kind: str

    def find(self, text: str) -> list[tuple[int, int]]: ...


@dataclass(frozen=True, slots=True)
class RedactionResult:
    text: str
    findings: tuple[Finding, ...]


def redact(text: str, detectors: list[Detector]) -> RedactionResult:
    """Normalize, detect, and replace each span with ``[KIND]``.

    Spans are resolved against the normalized text. Overlaps keep the earliest,
    then longest, span.
    """
    norm = normalize_text(text)
    spans: list[Finding] = []
    for d in detectors:
        spans.extend(Finding(d.kind, s, e) for s, e in d.find(norm))
    spans.sort(key=lambda f: (f.start, -(f.end - f.start)))
    kept: list[Finding] = []
    cursor = -1
    for f in spans:
        if f.start >= cursor:
            kept.append(f)
            cursor = f.end
    out, last = [], 0
    for f in kept:
        out.append(norm[last:f.start])
        out.append(f"[{f.kind}]")
        last = f.end
    out.append(norm[last:])
    return RedactionResult("".join(out), tuple(kept))

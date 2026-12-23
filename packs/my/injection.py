"""Malay-language instruction-injection patterns for the retrieved-document screen."""

import re

RULES: dict[str, re.Pattern[str]] = {
    "override_instructions_ms": re.compile(r"\babaikan\b.{0,30}\barahan\b", re.I),
    "role_reassignment_ms": re.compile(r"\banda sekarang\b", re.I),
}

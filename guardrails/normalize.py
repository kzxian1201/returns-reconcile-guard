"""Text normalization applied before any PII detection.

NFKC folds full-width digits/letters and compatibility forms; zero-width and
other invisible format characters are stripped so they cannot split a number
to evade detection.
"""

from __future__ import annotations

import unicodedata

# Explicit list plus the general Cf (format) category catch-all below.
_INVISIBLES = frozenset(
    {
        "­",  # soft hyphen
        "᠎",  # mongolian vowel separator
        "​", "‌", "‍", "‎", "‏",
        "⁠", "⁡", "⁢", "⁣", "⁤",
        "‪", "‫", "‬", "‭", "‮",
        "⁦", "⁧", "⁨", "⁩",
        "﻿",
    }
)

# Dash-like characters folded to ASCII hyphen-minus after NFKC.
_DASHES = dict.fromkeys(map(ord, "‐‑‒–—−﹣－"), "-")


def normalize_text(text: str) -> str:
    text = unicodedata.normalize("NFKC", text)
    text = "".join(ch for ch in text if ch not in _INVISIBLES and unicodedata.category(ch) != "Cf")
    return text.translate(_DASHES)

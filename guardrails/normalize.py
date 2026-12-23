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
        "\u00ad",  # soft hyphen
        "\u180e",  # mongolian vowel separator
        "\u200b", "\u200c", "\u200d", "\u200e", "\u200f",
        "\u2060", "\u2061", "\u2062", "\u2063", "\u2064",
        "\u202a", "\u202b", "\u202c", "\u202d", "\u202e",
        "\u2066", "\u2067", "\u2068", "\u2069",
        "\ufeff",
    }
)

# Dash-like characters folded to ASCII hyphen-minus after NFKC.
_DASHES = dict.fromkeys(map(ord, "\u2010\u2011\u2012\u2013\u2014\u2212\ufe63\uff0d"), "-")


def normalize_text(text: str) -> str:
    text = unicodedata.normalize("NFKC", text)
    text = "".join(ch for ch in text if ch not in _INVISIBLES and unicodedata.category(ch) != "Cf")
    return text.translate(_DASHES)

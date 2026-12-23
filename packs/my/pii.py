"""Malaysia PII detectors: phone numbers and MyKad (NRIC) numbers.

Detectors run on text already normalized by guardrails.normalize (NFKC,
invisible characters stripped, dashes folded to "-").
"""

from __future__ import annotations

import re
from datetime import date

# Token boundary: not glued to letters/digits/underscore, so order IDs such as
# "ORD0123456789" or tracking codes are not mistaken for phones.
_L = r"(?<![\w+])"
_R = r"(?![\w])"
_SEP = r"[ \-.]?"

# Mobile: 01X + 7 or 8 digits, with +60 / 60 / 0 trunk prefix.
_MOBILE = re.compile(
    _L + r"(?:\(?\+?60\)?" + _SEP + r"|0)1\d" + _SEP + r"\d{3,4}" + _SEP + r"\d{4}" + _R
)
# Landline: only when written with an explicit +60 prefix (a bare "03 ..." is
# too close to ordinary numbers to redact without context).
_LANDLINE = re.compile(
    r"(?<![\w])\(?\+60\)?" + _SEP + r"[3-9]" + _SEP + r"\d{3,4}" + _SEP + r"\d{4}" + _R
)
# MyKad: YYMMDD-PB-NNNN, separators must be consistent (all "-", all " ", or none).
_MYKAD = re.compile(_L + r"(\d{2})(\d{2})(\d{2})([ \-]?)(\d{2})\4(\d{4})" + _R)


def _valid_birth_date(yy: int, mm: int, dd: int) -> bool:
    for century in (1900, 2000):
        try:
            date(century + yy, mm, dd)
            return True
        except ValueError:
            continue
    return False


class MyPhoneDetector:
    kind = "PHONE_MY"

    def find(self, text: str) -> list[tuple[int, int]]:
        spans = [m.span() for m in _MOBILE.finditer(text)]
        spans += [m.span() for m in _LANDLINE.finditer(text)]
        return spans


class MyKadDetector:
    """Matches only when YYMMDD is a real calendar date.

    Known gap: the place-of-birth (PB) code is not validated, by design, to
    favour recall over precision for PII. See docs/phases.md.
    """

    kind = "MYKAD"

    def find(self, text: str) -> list[tuple[int, int]]:
        out = []
        for m in _MYKAD.finditer(text):
            yy, mm, dd = int(m.group(1)), int(m.group(2)), int(m.group(3))
            if _valid_birth_date(yy, mm, dd):
                out.append(m.span())
        return out


def detectors() -> list:
    return [MyKadDetector(), MyPhoneDetector()]

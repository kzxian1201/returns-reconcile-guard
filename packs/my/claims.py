"""Malaysia-specific commitment-claim patterns (Malay and RM amounts).

Merged with the English base rules in runtime/claims.py. Keys must be claim kinds
defined there.
"""

import re

_F = re.IGNORECASE
_DONE = r"(telah|sudah|dah)"

RULES = {
    "REFUND_DONE": [
        re.compile(r"\b(bayaran balik|refund|duit)\b[^.!?]{0,40}\b" + _DONE + r"\s+(diproses|dibuat|dikreditkan|dihantar|dipulangkan|selesai|masuk)\b", _F),
        re.compile(r"\b" + _DONE + r"\s+(refund|dipulangkan|dikreditkan)\b", _F),
        re.compile(r"\bRM\s?\d[\d.,]*\s+(" + _DONE + r"\s+)?(dikreditkan|dipulangkan|refunded|credited)\b", _F),
    ],
    "APPROVED": [
        re.compile(r"\b" + _DONE + r"\s+(diluluskan|lulus|approve|approved)\b", _F),
    ],
    "COUPON_ISSUED": [
        re.compile(r"\b(baucar|kupon|voucher)\b[^.!?]{0,40}\b" + _DONE + r"\s+(dihantar|dikeluarkan|diberi|diberikan|masuk)\b", _F),
    ],
}

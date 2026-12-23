"""Run all fault-injection scenarios and print each invariant check.

Exit 0 if every check holds, 1 otherwise. Synthetic, in-memory only.
"""

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from runtime.faults import SCENARIOS  # noqa: E402


def main() -> int:
    failed = 0
    for name, fn in SCENARIOS.items():
        res = fn()
        print(f"[{'PASS' if res.passed else 'FAIL'}] {name}")
        for check, ok in res.checks.items():
            print(f"    {'ok ' if ok else 'BAD'} {check}")
        failed += not res.passed
    print(f"\n{len(SCENARIOS) - failed}/{len(SCENARIOS)} scenarios held all invariants")
    return 0 if failed == 0 else 1


if __name__ == "__main__":
    sys.exit(main())

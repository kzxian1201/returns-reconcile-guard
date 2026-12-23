"""Phase 4 stub: fault-injection scenarios. NOT IMPLEMENTED.

Planned scenarios: gateway timeout, empty retrieval, prompt injection in buyer
message and in retrieved docs, agent step-cap exhaustion.
"""

import sys

SCENARIOS = ("gateway_timeout", "empty_retrieval", "prompt_injection", "step_cap")

if __name__ == "__main__":
    print("fault_injection: NOT IMPLEMENTED (Phase 4).", file=sys.stderr)
    sys.exit(2)

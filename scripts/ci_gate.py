"""CI gate. Fails closed.

Exit codes: 0 = all debug cases reached at least deterministic_pass,
1 = at least one case failed, 2 = not runnable (no agent configured).
Holdout cases are never run here; they run in the weekly job.
"""

import os
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from evals.runner import main  # noqa: E402

if __name__ == "__main__":
    agent = os.environ.get("RG_AGENT")
    sys.exit(main(["--mode", "debug"] + (["--agent", agent] if agent else [])))

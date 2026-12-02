"""Run the paper's four-model, five-condition pricing experiments.

Examples:
    python scripts/run_experiment.py --offline-check
    python scripts/run_experiment.py --model gpt --condition control --resume
    python scripts/run_experiment.py --model claude --condition dynamic_veto --resume
"""

from __future__ import annotations

import sys
from pathlib import Path

SRC = Path(__file__).resolve().parents[1] / "src"
if str(SRC) not in sys.path:
    sys.path.insert(0, str(SRC))

from pricing_experiment.run_paper_experiment import main

if __name__ == "__main__":
    main()

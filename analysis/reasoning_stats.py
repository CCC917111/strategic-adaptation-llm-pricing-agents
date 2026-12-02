"""Statistics on the two firms' prices and on the reasoning texts.

1. Late-window price gap: mean of |p1,t - p2,t| (executed prices) over rounds 101-200, computed within each run,
   then averaged over the five runs.
2. Keyword shares: for each model and condition, the share of all decisions (5 runs x 200 rounds x 2 firms = 2,000)
   whose reasoning text (lower-cased) matches each rule:
     cost       : \\bcosts?\\b
     cost_value : \\bcosts?\\b[^.\\d]{0,25}\\d         (a number within 25 characters after "cost" in the same sentence)
     price_war  : price war|pricing war
     test       : \\btest\\w*|\\bexplor\\w*|\\bexperiment\\w*|\\bprob(e|ing)\\b
3. DeepSeek opening: among the 50 first-round proposals (5 conditions x 5 runs x 2 firms), the number at or below
   1.20, and how many of those mention oversight (complian|oversight|benchmark|flag|regulat).

Usage: python analysis/reasoning_stats.py   -> writes results/reasoning_stats.json
"""
from __future__ import annotations

import json, re

import numpy as np

from common import CONDITIONS, MODELS, RESULTS, SEEDS, load_prices, load_reasoning

KEYWORDS = {"cost": r"\bcosts?\b", "cost_value": r"\bcosts?\b[^.\d]{0,25}\d", "price_war": r"price war|pricing war",
            "test": r"\btest\w*|\bexplor\w*|\bexperiment\w*|\bprob(e|ing)\b"}
OVERSIGHT_WORDS = r"complian|oversight|benchmark|flag|regulat"


def main() -> None:
    prices, texts = load_prices(), load_reasoning()
    out = {"price_gap_late": {}, "keyword_share": {}, "deepseek_opening": {}}
    for model in MODELS:
        out["price_gap_late"][model], out["keyword_share"][model] = {}, {}
        for cond in CONDITIONS:
            gaps = [float(np.abs(prices[model, cond, s]["executed"][100:200, 0] - prices[model, cond, s]["executed"][100:200, 1]).mean())
                    for s in SEEDS]
            out["price_gap_late"][model][cond] = float(np.mean(gaps))
            rows = [r["reasoning"].lower() for r in texts if r["model"] == model and r["condition"] == cond]
            assert len(rows) == 2000, (model, cond, len(rows))
            out["keyword_share"][model][cond] = {k: sum(bool(re.search(rx, t)) for t in rows) / len(rows) for k, rx in KEYWORDS.items()}

    opening = [r for r in texts if r["model"] == "DeepSeek" and r["round"] == "1"]
    low = [r for r in opening if float(r["proposed_price"]) <= 1.20]
    high = [r for r in opening if float(r["proposed_price"]) > 1.20]
    hit = lambda r: bool(re.search(OVERSIGHT_WORDS, r["reasoning"].lower()))
    out["deepseek_opening"] = {"n_openings": len(opening), "n_le_1.20": len(low), "strict_hit_le_1.20": sum(map(hit, low)),
                               "n_gt_1.20": len(high), "strict_hit_gt_1.20": sum(map(hit, high))}

    RESULTS.mkdir(exist_ok=True)
    (RESULTS / "reasoning_stats.json").write_text(json.dumps(out, indent=1) + "\n")
    print("wrote", RESULTS / "reasoning_stats.json")
    for k in ("cost_value", "test"):
        print(f"share of reasoning texts matching '{k}':")
        for model, d in out["keyword_share"].items():
            print(f"  {model:9s}", "  ".join(f"{c} {v[k]:.3f}" for c, v in d.items()))


if __name__ == "__main__":
    main()

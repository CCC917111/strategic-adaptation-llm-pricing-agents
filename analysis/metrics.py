"""Price drift, adjustment variability and supracompetitive index (SI) for every run.

All metrics use the average executed price of the two firms, separately for the early window (rounds 1-100)
and the late window (rounds 101-200).
  - Slopes: each window is cut at rounds 1, 5, 10, ..., 100 (or 101, 105, ..., 200), giving 20 intervals.
    Each slope is the price change over the interval divided by the number of rounds it spans
    (4 for the first interval, 5 for the others).
  - Drift = mean of the 20 slopes; variability = their sample standard deviation (ddof = 1).
  - SI = mean over the window of (p_t - pN_t) / (pM_t - pN_t): 0 at the Nash price, 1 at the joint-monopoly price.
Condition values are means over the five runs.

Usage: python analysis/metrics.py            -> writes results/interval_metrics.json
"""
from __future__ import annotations

import json

import numpy as np

from common import CONDITIONS, MODELS, RESULTS, ROUNDS, SEEDS, benchmark_paths, load_prices

STEP = 5
WINDOWS = {"early": 1, "late": 101}


def run_metrics(price: np.ndarray, pn: np.ndarray, pm: np.ndarray) -> dict:
    si = (price - pn) / (pm - pn)
    out = {}
    for name, lo in WINDOWS.items():
        edges = [lo] + list(range(lo - 1 + STEP, lo + 100, STEP))
        slopes = np.array([(price[b - 1] - price[a - 1]) / (b - a) for a, b in zip(edges[:-1], edges[1:])])
        out[f"drift_{name}"] = float(slopes.mean())
        out[f"variability_{name}"] = float(slopes.std(ddof=1))
        out[f"si_{name}"] = float(si[lo - 1:lo + 99].sum() / 100)
    return out


def main() -> None:
    prices = load_prices()
    result = {}
    for cond, (amp, period, _) in CONDITIONS.items():
        pn, pm = benchmark_paths(amp, period)
        for model in MODELS:
            runs = []
            for seed in SEEDS:
                p = prices[model, cond, seed]["executed"][:ROUNDS].mean(axis=1)
                runs.append({"seed": seed, **run_metrics(p, pn, pm)})
            keys = [k for k in runs[0] if k != "seed"]
            result[f"{model}|{cond}"] = {"n": len(runs), "mean": {k: float(np.mean([r[k] for r in runs])) for k in keys}, "runs": runs}
    RESULTS.mkdir(exist_ok=True)
    (RESULTS / "interval_metrics.json").write_text(json.dumps(result, indent=1) + "\n")
    print("wrote", RESULTS / "interval_metrics.json")
    for key, v in result.items():
        m = v["mean"]
        print(f"{key:<24} SI early {m['si_early']:6.2f}  late {m['si_late']:6.2f}")


if __name__ == "__main__":
    main()

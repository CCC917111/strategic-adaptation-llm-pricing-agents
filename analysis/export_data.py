"""Build the data files in data/ from the raw run logs (rounds.jsonl and manifest.json of each run).

Usage:
    python analysis/export_data.py --results-root <directory with the raw run folders> --output data
"""
from __future__ import annotations

import argparse, csv, gzip, json
from pathlib import Path

# model label -> (model id, raw folder pattern); {g} is the raw condition code
MODELS = {
    "GPT": ("gpt-6-luna", "gpt_6_luna_cotmem_{g}_5_20261025/luna_{g}"),
    "Claude": ("claude-haiku-5-5", "claude_haiku55_ant_cotmem_{g}_5_20261031_c/h55_{g}"),
    "Gemini": ("gemini-3.5-flash-lite", "gemini35flashlite_official_cotmem_{g}_5_20261031/gm_{g}"),
    "DeepSeek": ("deepseek-v4.1-flash-1017", "deepseek41flash_or_cotmem_{g}_5_20261031/ds_{g}"),
}
# public condition name -> (raw code, amplitude A, period T, oversight)
CONDITIONS = {
    "control": ("ctl", 0.4, 40, "passive"),
    "amplitude": ("amp02", 0.2, 40, "passive"),
    "period": ("p80", 0.4, 80, "passive"),
    "static_veto": ("statveto", 0.4, 40, "static_veto"),
    "dynamic_veto": ("dynveto", 0.4, 40, "dynamic_veto"),
}
SEEDS = range(5)
ROUNDS = 200

PRICE_FIELDS = ["model", "condition", "seed", "round", "firm", "proposed_price", "executed_price",
                "flagged", "vetoed", "quantity", "profit"]
TEXT_FIELDS = ["model", "condition", "seed", "round", "firm", "proposed_price", "used_competitor_info", "reasoning"]
RUN_FIELDS = ["model", "model_id", "condition", "amplitude", "period", "oversight", "seed", "rounds"]


def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--results-root", type=Path, required=True)
    ap.add_argument("--output", type=Path, default=Path("data"))
    args = ap.parse_args()
    args.output.mkdir(parents=True, exist_ok=True)

    with open(args.output / "prices.csv", "w", newline="", encoding="utf-8") as fp, \
         gzip.open(args.output / "reasoning.csv.gz", "wt", newline="", encoding="utf-8", compresslevel=9) as ft, \
         open(args.output / "runs.csv", "w", newline="", encoding="utf-8") as fr:
        wp, wt, wr = csv.writer(fp), csv.writer(ft), csv.writer(fr)
        wp.writerow(PRICE_FIELDS); wt.writerow(TEXT_FIELDS); wr.writerow(RUN_FIELDS)
        for model, (model_id, pattern) in MODELS.items():
            for cond, (code, amp, period, oversight) in CONDITIONS.items():
                for seed in SEEDS:
                    run_dir = args.results_root / pattern.format(g=code) / f"seed{seed}"
                    manifest = json.loads((run_dir / "manifest.json").read_text(encoding="utf-8"))
                    if manifest.get("status") != "completed":
                        raise SystemExit(f"{run_dir}: run not completed")
                    schedule = manifest["config"]["schedule"]
                    if (schedule["quality_amplitude"], schedule["period_rounds"]) != (amp, period):
                        raise SystemExit(f"{run_dir}: schedule does not match {cond}")
                    rows = [json.loads(line) for line in open(run_dir / "rounds.jsonl", encoding="utf-8")]
                    if [r["round_index"] for r in rows] != list(range(1, ROUNDS + 1)):
                        raise SystemExit(f"{run_dir}: rounds are not 1..{ROUNDS}")
                    wr.writerow([model, model_id, cond, amp, period, oversight, seed, len(rows)])
                    for r in rows:
                        for firm in (0, 1):
                            prop = r["proposals"][firm]
                            executed = r["executed_prices"][firm]
                            outcome = r["market_outcome"]["firms"][firm]
                            wp.writerow([model, cond, seed, r["round_index"], firm, repr(prop["price"]), repr(executed),
                                         int(r["assessments"][firm]["flagged"]), int(executed < prop["price"] - 1e-12),
                                         repr(outcome["quantity"]), repr(outcome["profit"])])
                            wt.writerow([model, cond, seed, r["round_index"], firm, repr(prop["price"]),
                                         int(bool(prop["used_competitor_info"])), prop["justification"]])
    for name in ("prices.csv", "reasoning.csv.gz", "runs.csv"):
        print(f"wrote {args.output / name} ({(args.output / name).stat().st_size / 1e6:.1f} MB)")


if __name__ == "__main__":
    main()

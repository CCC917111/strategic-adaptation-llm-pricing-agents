# Analysis

These scripts reproduce the paper's tables, statistics and main figure from `data/`.

```bash
python -m pip install -e '.[analysis]'
python analysis/metrics.py          # results/interval_metrics.json
python analysis/tables.py           # results/tables.tex (run metrics.py first)
python analysis/reasoning_stats.py  # results/reasoning_stats.json
python analysis/figure.py           # figures/price_trajectories.png and .pdf
```

| Script | What it computes |
|---|---|
| `common.py` | Data loading, the demand path a_t and the Nash / joint-monopoly benchmarks |
| `metrics.py` | Drift, adjustment variability and SI for the early (1-100) and late (101-200) windows |
| `tables.py` | LaTeX tables for the amplitude, period and oversight experiments |
| `reasoning_stats.py` | Late-window price gap between the two firms, keyword shares in the reasoning texts, DeepSeek's first-round prices |
| `figure.py` | Mean executed price by model and condition |
| `export_data.py` | Builds `data/` from the raw run logs |

## Running new experiments

All four models and five conditions from the paper are consolidated into [scripts/run_experiment.py](../scripts/run_experiment.py) (with the shared implementation in `src/`). The original October 2026 dated runner scripts are preserved in [archive/scripts/](../archive/scripts/README.md).

```bash
python -m pip install -e '.[compatible]'
python scripts/run_experiment.py --offline-check

# Set the variables in .env.example, then for example:
python scripts/run_experiment.py --model gpt --condition control --output experiments/results/gpt_control --resume
```

Supported `--model` values: `gpt`, `claude`, `gemini`, `deepseek`.
Supported `--condition` values: `control`, `amplitude`, `period`, `static_veto`, `dynamic_veto`.

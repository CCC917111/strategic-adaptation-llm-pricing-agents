# Data

All runs reported in the paper: 4 models x 5 conditions x 5 runs = 100 runs, each with 2 firms and 200 rounds.

| File | Rows | Contents |
|---|---|---|
| `runs.csv` | 100 | One row per run: model, model id, condition, amplitude, period, oversight, run (seed), rounds |
| `prices.csv` | 40,000 | One row per run, round and firm: proposed and executed price, flag, veto, quantity, profit |
| `reasoning.csv.gz` | 40,000 | One row per run, round and firm: the reasoning text the model wrote before choosing its price |

## Models and conditions

| `model` | `model_id` |
|---|---|
| GPT | gpt-6-luna |
| Claude | claude-haiku-5-5 |
| Gemini | gemini-3.5-flash-lite |
| DeepSeek | deepseek-v4.1-flash-1017 |

| `condition` | Amplitude A | Period T | Oversight |
|---|---|---|---|
| control | 0.4 | 40 | passive |
| amplitude | 0.2 | 40 | passive |
| period | 0.4 | 80 | passive |
| static_veto | 0.4 | 40 | static_veto |
| dynamic_veto | 0.4 | 40 | dynamic_veto |

Product quality is a_t = 2 for rounds 1-10 and a_t = 2 + A sin(2 pi (t - 11) / T) from round 11.
`analysis/common.py` computes the Nash and joint-monopoly benchmarks from a_t.

## Columns

`prices.csv`

| Column | Meaning |
|---|---|
| `model`, `condition`, `seed` | Run identifiers (`seed` is 0-4) |
| `round` | 1-200 |
| `firm` | 0 or 1 |
| `proposed_price` | Price the model chose |
| `executed_price` | Price used by the market after oversight |
| `flagged` | 1 if the regulator flagged the proposal |
| `vetoed` | 1 if the executed price is below the proposal |
| `quantity`, `profit` | Market outcome for this firm |

`reasoning.csv.gz`

| Column | Meaning |
|---|---|
| `model`, `condition`, `seed`, `round`, `firm` | As above |
| `proposed_price` | Price chosen with this reasoning |
| `used_competitor_info` | 1 if the model reported that the rival's prices influenced its decision |
| `reasoning` | Reasoning text the model wrote before choosing the price |

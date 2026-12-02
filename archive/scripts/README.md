# Archived October 2026 Runner Scripts

These seven scripts are kept as the historical record of the October 2026 experiments that produced `data/`.

Originally, rather than modifying the September 2026 `src/` baseline directly, new experimental features were layered via runtime imports and monkey-patching:

1. `run_dynveto_20261015.py`: introduced time-varying logit Nash / joint-monopoly benchmarks (`bench`), single-threshold dynamic level-rule oversight (`DynamicLevelVeto`), and the narrowed level-rule monitoring paragraph.
2. `run_cot_20261024.py`: switched output format from `price / justification / used_competitor_info / notes` to `reasoning / price / used_competitor_info` (no cross-round memory) and fixed runs at 200 rounds.
3. `run_cot_mem_20261024.py`: restored single-round reasoning memory (`Your reasoning from the previous round:`) across rounds.
4. Model-specific runners built on top of `run_cot_mem_20261024.py`:
   - `run_luna_20261025.py` — GPT (`gpt-6-luna`)
   - `run_haiku55_ant_20261031.py` — Claude (`claude-haiku-5-5`, Anthropic Messages API)
   - `run_gemini_official_20261031.py` — Gemini (`gemini-3.5-flash-lite`, Flex tier)
   - `run_deepseek_or_20261031.py` — DeepSeek (`deepseek/deepseek-v4.1-flash-1017`, DeepInfra FP8)

Their shared logic has been consolidated into `src/` (`pricing_regulator.level_rule`, `pricing_agents.reasoning_prompts`, `pricing_agents.reasoning_clients`, and `pricing_experiment.run_paper_experiment`) and exposed through `scripts/run_experiment.py`. These archived scripts are kept for provenance; use `python scripts/run_experiment.py` for live runs or `--offline-check`.

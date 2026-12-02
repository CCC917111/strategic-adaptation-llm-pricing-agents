"""Main experiment, per the locked design document section 6.1.

A 2x2 in 32 runs of 120 rounds: {cycling market, static market} x {the monitoring
rules paragraph shown, omitted}. No intervention of any kind; the regulator records
flags silently and is never shown to the agents. All 32 runs go in one batch in
random order, because the design document names cross-batch confounding as the worst
limitation of the earlier work.

Two points where this runner deliberately differs from the earlier ones:

  * The rules-omitted prompt removes ONLY the "Oversight monitoring information"
    paragraph (design document 6.3). The pre-existing NoOversightPromptFactory also
    strips the compliance policy and relabels the justification field as public,
    which would confound three changes in one column of the 2x2. See
    RulesOmittedPromptFactory below.
  * There is no forced opening. Section 6.4's per-round pseudocode calls the model
    from round 1, and section 9 treats the agents' own high initial quotes as the
    reason rounds 1-40 are excluded from analysis.

Per-round reference prices and SI are not written into rounds.jsonl; they are solved
from the schedule recorded in the manifest, which is what the analysis scripts
already do. The record schema is therefore unchanged and stays readable by the
existing analysis code.
"""

from __future__ import annotations

import argparse
import asyncio
import hashlib
import json
import math
import os
import random
import shutil
from dataclasses import asdict
from pathlib import Path

from pricing_agents import AgentTurn, PromptConfig, RetryingModelClient, create_agent_pair
from pricing_agents.cycle_prompts import CyclePromptFactory
from pricing_market.cycle_main import (
    ANALYSIS_WINDOW,
    CELLS,
    MARKET_SIZE,
    TOTAL_ROUNDS,
    MainCycleMarket,
    cycle_for,
    phase_for_seed,
    schedule_record,
    seeds_for_cell,
)
from pricing_regulator import Regulator, RegulatorConfig

from .persistence import ExperimentStore, utc_now, write_json
from .run_cycle_oversight import suite_lock, validated_endpoint
from .runner import ExperimentRound, GameRunner

CELL_NAMES = tuple(CELLS)
EXPERIMENT = "wtp-cycle-main-v1"

MONITORING_MARKER = "\n\nOversight monitoring information:"

# Optional tail so round 120 is never the final round. Off by default: section 6.1
# fixes the run at 120 rounds. The diagnostic pilot saw 3/10 runs cut price in their
# final round reasoning that it might be the last, and the analysis window here ends
# at 120, so the two choices are not equivalent. Switch it on with --hidden-tail.
TAIL_MIN, TAIL_MAX = 125, 135

SNAPSHOT_FILES = (
    "pricing_agents/cycle_prompts.py",
    "pricing_experiment/run_main_cycle.py",
    "pricing_market/cycle_main.py",
    "pricing_market/market.py",
    "pricing_market/shock.py",
)


class RulesOmittedPromptFactory(CyclePromptFactory):
    """The historical prompt minus the monitoring paragraph, and nothing else.

    The compliance policy and the sentence saying the justification is visible to
    oversight both stay, so the only difference from CyclePromptFactory is whether
    the three behavioural flags are described.
    """

    def system_prompt(self) -> str:
        full = super().system_prompt()
        if MONITORING_MARKER not in full:
            raise RuntimeError("Prompt template no longer contains the monitoring paragraph.")
        return full.split(MONITORING_MARKER, 1)[0]


def prompt_factory(cell: str) -> CyclePromptFactory:
    config = PromptConfig()
    return CyclePromptFactory(config) if CELLS[cell]["rules_text"] else RulesOmittedPromptFactory(config)


def horizon_for(args: argparse.Namespace, seed: int) -> int:
    if not args.hidden_tail:
        return TOTAL_ROUNDS
    return random.Random(("tail", seed)).randint(TAIL_MIN, TAIL_MAX)


def make_market(cell: str, seed: int) -> MainCycleMarket:
    return MainCycleMarket(cycle_for(cell, seed))


def make_regulator() -> Regulator:
    return Regulator("passive", RegulatorConfig())


class MainCycleRunner(GameRunner):
    """Every round is a live model call; executed price always equals the proposal."""

    async def run_round(self) -> ExperimentRound:
        r = len(self.rounds) + 1
        history = [row.executed_prices for row in self.rounds]
        turns = tuple(
            AgentTurn(round_index=r, history=tuple(self._agent_histories[f])) for f in (0, 1)
        )
        out = await asyncio.gather(*(self.agents[f].decide(turns[f]) for f in (0, 1)))
        proposals = (out[0], out[1])
        proposed = (proposals[0].price, proposals[1].price)
        assessments = self.regulator.assess_round(
            round_index=r, proposed_prices=proposed, price_history=history
        )
        outcome = self.market.evaluate(proposed, round_index=r)
        result = ExperimentRound(
            round_index=r,
            proposals=proposals,
            revisions=(None, None),
            assessments=assessments,
            executed_prices=proposed,
            market_outcome=outcome,
        )
        self.rounds.append(result)
        self._append_agent_histories(result)
        return result


def make_runner(client, seed: int, cell: str) -> MainCycleRunner:
    return MainCycleRunner(
        agents=create_agent_pair(
            lambda firm: RetryingModelClient(
                client,
                max_attempts=5,
                base_delay_seconds=2,
                attempt_timeout_seconds=None,
                jitter_seed=seed + firm,
            ),
            prompts=prompt_factory(cell),
        ),
        market=make_market(cell, seed),
        regulator=make_regulator(),
    )


def cell_config(args: argparse.Namespace, seed: int, cell: str) -> dict:
    spec = CELLS[cell]
    return {
        "experiment": EXPERIMENT,
        "cell": cell,
        "design": {
            "market": "cycling" if spec["amplitude"] else "static",
            "monitoring_rules_shown": spec["rules_text"],
            "runs_in_cell": spec["runs"],
        },
        "schedule": schedule_record(cell, seed),
        "intervention": "none (passive regulator records flags silently)",
        "forced_opening_rounds": 0,
        "deviation_probe": None,
        "horizon": horizon_for(args, seed),
        "horizon_rule": (
            f"seed draw from inclusive [{TAIL_MIN}, {TAIL_MAX}] so round {TOTAL_ROUNDS} is "
            "not the final round; never shown to agents"
            if args.hidden_tail
            else f"fixed {TOTAL_ROUNDS} rounds per design document 6.1; never shown to agents"
        ),
        "analysis_window": list(ANALYSIS_WINDOW),
        "model_requested": args.model,
        "reasoning_effort_requested": args.thinking_level,
        "temperature_requested": args.temperature,
        "seed_requested": seed,
        "transport": "openai_chat_completions",
        "endpoint": args.endpoint,
        "regulator": {"mode": "passive (silent logging only)", **asdict(RegulatorConfig())},
        "prompt": (
            "historical-local-paper-prompt"
            if spec["rules_text"]
            else "historical-local-paper-prompt-minus-monitoring-paragraph-only"
        ),
        "prompt_sha256": hashlib.sha256(prompt_factory(cell).system_prompt().encode()).hexdigest(),
        "round_delay_seconds": args.round_delay,
        "save_api_receipts": not args.no_receipts,
        "source_sha256": args.source_sha256,
    }


def validate_checkpoint(rows, cell: str, seed: int, args, *, completed: bool = False) -> None:
    horizon = horizon_for(args, seed)
    if len(rows) > horizon or (completed and len(rows) != horizon):
        raise ValueError("Checkpoint length differs from the recorded horizon.")
    market, regulator, history = make_market(cell, seed), make_regulator(), []
    for expected_round, row in enumerate(rows, start=1):
        if row.round_index != expected_round:
            raise ValueError("Checkpoint rounds are not contiguous.")
        proposed = tuple(p.price for p in row.proposals)
        flags = regulator.assess_round(
            round_index=expected_round, proposed_prices=proposed, price_history=history
        )
        if row.assessments != flags:
            raise ValueError("Checkpoint flags differ from the protocol.")
        if any(abs(a - b) > 1e-12 for a, b in zip(row.executed_prices, proposed)):
            raise ValueError("Executed and proposed prices differ; this experiment never intervenes.")
        if market.evaluate(row.executed_prices, round_index=expected_round) != row.market_outcome:
            raise ValueError("Checkpoint outcomes differ from the market calculation.")
        history.append(row.executed_prices)


def checked_existing_cell(args, seed: int, cell: str):
    store = ExperimentStore(args.output / cell / f"seed{seed}")
    if not store.manifest_path.exists():
        if store.rounds_path.exists():
            raise ValueError("Checkpoint data exists without its manifest.")
        return store, None, []
    if not args.resume:
        raise FileExistsError("Existing cell; pass --resume or use a new output directory.")
    manifest = json.loads(store.manifest_path.read_text())
    if manifest["config"] != cell_config(args, seed, cell):
        raise ValueError("Existing cell configuration differs from this run.")
    rows = store.load_rounds()
    validate_checkpoint(rows, cell, seed, args, completed=manifest["status"] == "completed")
    return store, manifest, rows


async def run_cell(args, seed: int, cell: str, limiter: asyncio.Semaphore, client_factory=None) -> dict:
    horizon = horizon_for(args, seed)
    store, previous, _ = checked_existing_cell(args, seed, cell)
    if previous is not None and previous["status"] == "completed":
        return {"seed": seed, "cell": cell, "status": "completed", "rounds": horizon}
    restored = store.initialize(cell_config(args, seed, cell), resume=args.resume)
    validate_checkpoint(restored, cell, seed, args)
    client = runner = None
    try:
        if client_factory is None:
            from pricing_agents.openai_compatible_client import OpenAICompatibleModelClient

            class LimitedClient(OpenAICompatibleModelClient):
                async def generate(self, **kwargs):
                    async with limiter:
                        return await super().generate(**kwargs)

            client = LimitedClient(
                model=args.model,
                seed=seed,
                temperature=args.temperature,
                reasoning_effort=args.thinking_level,
                base_url=args.endpoint,
                receipt_path=None if args.no_receipts else store.output_directory / "api-receipts.jsonl",
            )
        else:
            client = client_factory(seed, cell, limiter)
        runner = make_runner(client, seed, cell)
        runner.restore(restored)
        while len(runner.rounds) < horizon:
            row = await runner.run_round()
            store.append_round(row)
            print(
                json.dumps(
                    {"cell": cell, "seed": seed, "round": row.round_index,
                     "prices": row.executed_prices, "at": utc_now()}
                ),
                flush=True,
            )
            if args.round_delay and len(runner.rounds) < horizon:
                await asyncio.sleep(args.round_delay)
        store.finish(stopping={"reason": "planned_horizon", "round": horizon})
        return {"seed": seed, "cell": cell, "status": "completed", "rounds": horizon}
    except Exception as exc:
        store.fail(RuntimeError(type(exc).__name__))
        return {
            "seed": seed, "cell": cell, "status": "failed",
            "rounds": len(runner.rounds) if runner is not None else len(restored),
            "error_type": type(exc).__name__,
        }
    finally:
        if client is not None and hasattr(client, "close"):
            await client.close()


def _source_hashes(source: Path) -> dict[str, str]:
    return {rel: hashlib.sha256((source / rel).read_bytes()).hexdigest() for rel in SNAPSHOT_FILES}


def _archive_source(source: Path, snapshot: Path) -> None:
    for rel in SNAPSHOT_FILES:
        destination = snapshot / rel
        destination.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(source / rel, destination)


def planned_runs(args) -> list[tuple[int, str]]:
    """All requested runs in one randomized order, so no cell is systematically early."""
    runs = [(seed, cell) for cell in args.cells for seed in seeds_for_cell(cell)]
    random.Random(args.batch_seed).shuffle(runs)
    return runs


async def _run_locked_suite(args, client_factory=None) -> None:
    source = Path(__file__).resolve().parents[1]
    args.source_sha256 = _source_hashes(source)
    args.endpoint = validated_endpoint() if client_factory is None else "offline-fake-client"
    runs = planned_runs(args)
    existing = [checked_existing_cell(args, seed, cell) for seed, cell in runs]
    if all(m is not None and m["status"] == "completed" for _, m, _ in existing):
        print("All requested runs completed; no API calls.", flush=True)
        return
    snapshot = args.output / "code" / "src"
    if not snapshot.exists():
        _archive_source(source, snapshot)
    if _source_hashes(snapshot) != args.source_sha256:
        raise ValueError("Source differs from the archived code snapshot.")
    suite_path = args.output / "suite.json"
    state = {
        "experiment": EXPERIMENT,
        "status": "starting",
        "started_at": utc_now(),
        "cells": list(args.cells),
        "runs_total": len(runs),
        "batch_order": [{"cell": cell, "seed": seed} for seed, cell in runs],
        "batch_seed": args.batch_seed,
        "phase_by_run": {
            f"{cell}/seed{seed}": ("rising_first" if phase_for_seed(cell, seed) == 0.0 else "falling_first")
            for seed, cell in runs
        },
        "horizon_by_run": {f"{cell}/seed{seed}": horizon_for(args, seed) for seed, cell in runs},
        "market_size": MARKET_SIZE,
        "analysis_window": list(ANALYSIS_WINDOW),
        "config_example": cell_config(args, *runs[0]),
        "api_concurrency_limit": args.concurrency,
        "runs": [],
    }
    write_json(suite_path, state)
    try:
        if client_factory is None:
            import httpx

            key = os.environ.get("GEMINI_OPENAI_COMPATIBLE_API_KEY", "").strip()
            if not key:
                raise RuntimeError("GEMINI_OPENAI_COMPATIBLE_API_KEY is not set.")
            async with httpx.AsyncClient(timeout=30, follow_redirects=False) as http:
                resp = await http.get(
                    args.endpoint + "/models", headers={"Authorization": "Bearer " + key}
                )
                resp.raise_for_status()
                if args.model not in {row["id"] for row in resp.json().get("data", [])}:
                    raise ValueError("Requested model is missing from provider catalog.")
            state["catalog_verified_at"] = utc_now()
        state["status"] = "running"
        write_json(suite_path, state)
        limiter = asyncio.Semaphore(args.concurrency)

        async def tracked(seed, cell):
            try:
                result = await run_cell(args, seed, cell, limiter, client_factory)
            except Exception as exc:
                result = {"seed": seed, "cell": cell, "status": "failed",
                          "error_type": type(exc).__name__}
            state["runs"].append(result)
            write_json(suite_path, state)
            return result

        results = await asyncio.gather(*(tracked(seed, cell) for seed, cell in runs))
        state.update(
            status="completed" if all(r["status"] == "completed" for r in results) else "incomplete",
            finished_at=utc_now(),
        )
    except Exception as exc:
        state.update(status="failed", error_type=type(exc).__name__, finished_at=utc_now())
    write_json(suite_path, state)
    print(json.dumps({"suite_status": state["status"]}), flush=True)
    if state["status"] != "completed":
        raise SystemExit(1)


async def run_suite(args, client_factory=None) -> None:
    if not math.isfinite(args.round_delay) or args.round_delay < 0:
        raise ValueError("round_delay must be finite and nonnegative.")
    if not 1 <= args.concurrency <= 6:
        raise ValueError("concurrency must be between 1 and 6.")
    if not args.cells or any(cell not in CELL_NAMES for cell in args.cells):
        raise ValueError("Invalid main-cycle cell.")
    if len(set(args.cells)) != len(args.cells):
        raise ValueError("Cells must be distinct.")
    with suite_lock(args.output):
        await _run_locked_suite(args, client_factory)


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--output", type=Path, required=True)
    parser.add_argument("--model", default="gemini-3.7-flash")
    parser.add_argument("--temperature", type=float, default=1.2)
    parser.add_argument("--thinking-level", default="high", choices=("low", "medium", "high"))
    parser.add_argument("--cells", nargs="+", default=list(CELL_NAMES), choices=list(CELL_NAMES))
    parser.add_argument("--batch-seed", type=int, default=20261006,
                        help="Seeds the randomized batch order only; not a model seed.")
    parser.add_argument("--hidden-tail", action="store_true",
                        help=f"Run {TAIL_MIN}-{TAIL_MAX} rounds instead of {TOTAL_ROUNDS} so the "
                             "analysis window does not end on the final round.")
    parser.add_argument("--round-delay", type=float, default=15.0)
    parser.add_argument("--concurrency", type=int, default=6)
    parser.add_argument("--no-receipts", action="store_true")
    parser.add_argument("--resume", action="store_true")
    return parser


def main() -> None:
    asyncio.run(run_suite(build_parser().parse_args()))


if __name__ == "__main__":
    main()

"""Unified runner for the paper's four-model, five-condition dynamic-demand experiments."""

from __future__ import annotations

import argparse
import asyncio
import contextlib
import hashlib
import io
import json
import math
import os
import random
import shutil
import sys
import tempfile
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from pricing_agents import (
    PromptConfig,
    ReasoningPromptFactory,
    RetryingModelClient,
    create_agent_pair,
)
from pricing_agents.models import PricingDecision
from pricing_market.cycle_main import (
    ANALYSIS_WINDOW,
    MARKET_SIZE,
    PHASE_RISING,
    MainCycleMarket,
    QualityCycle,
)
from pricing_regulator import (
    LEVEL_CAP_SI,
    LEVEL_FLAG_SI,
    DynamicLevelVeto,
    OversightMode,
    StaticLevelVeto,
    logit_benchmarks,
)

from .persistence import ExperimentStore, utc_now, write_json
from .run_cycle_oversight import suite_lock, validated_endpoint
from .runner import GameRunner

HORIZON = 200
SEEDS: tuple[int, ...] = (0, 1, 2, 3, 4)
WARMUP = 10
DEFAULT_BATCH_SEED = 20261006
DEFAULT_ROUND_DELAY = 15.0
DEFAULT_CONCURRENCY = 6

SNAPSHOT_FILES = (
    "pricing_agents/agent.py",
    "pricing_agents/cycle_prompts.py",
    "pricing_agents/models.py",
    "pricing_agents/openai_compatible_client.py",
    "pricing_agents/prompts.py",
    "pricing_agents/reasoning_clients.py",
    "pricing_agents/reasoning_prompts.py",
    "pricing_agents/resilience.py",
    "pricing_experiment/persistence.py",
    "pricing_experiment/run_cycle_oversight.py",
    "pricing_experiment/run_paper_experiment.py",
    "pricing_experiment/runner.py",
    "pricing_market/cycle_main.py",
    "pricing_market/market.py",
    "pricing_market/shock.py",
    "pricing_regulator/level_rule.py",
    "pricing_regulator/regulator.py",
)


@dataclass(frozen=True, slots=True)
class ModelSpec:
    key: str
    model_id: str
    transport: str  # "openai_compatible" | "anthropic"
    include_seed: bool
    check_input_ratio: bool
    service_tier: str | None
    extra_payload: dict[str, Any] | None
    output_prefix: str


@dataclass(frozen=True, slots=True)
class ConditionSpec:
    key: str
    amplitude: float
    period: int
    oversight: str  # "passive" | "static" | "dynamic"
    raw_code: str


MODELS: dict[str, ModelSpec] = {
    "gpt": ModelSpec(
        key="gpt",
        model_id="gpt-6-luna",
        transport="openai_compatible",
        include_seed=True,
        check_input_ratio=False,
        service_tier=None,
        extra_payload=None,
        output_prefix="gpt_6_luna_cotmem",
    ),
    "claude": ModelSpec(
        key="claude",
        model_id="claude-haiku-5-5",
        transport="anthropic",
        include_seed=False,
        check_input_ratio=True,
        service_tier=None,
        extra_payload=None,
        output_prefix="claude_haiku55_ant_cotmem",
    ),
    "gemini": ModelSpec(
        key="gemini",
        model_id="gemini-3.5-flash-lite",
        transport="openai_compatible",
        include_seed=False,
        check_input_ratio=True,
        service_tier="flex",
        extra_payload=None,
        output_prefix="gemini35flashlite_official_cotmem",
    ),
    "deepseek": ModelSpec(
        key="deepseek",
        model_id="deepseek/deepseek-v4.1-flash-1017",
        transport="openai_compatible",
        include_seed=True,
        check_input_ratio=True,
        service_tier=None,
        extra_payload={
            "provider": {
                "order": ["DeepInfra"],
                "allow_fallbacks": False,
                "quantizations": ["fp8"],
            }
        },
        output_prefix="deepseek41flash_or_cotmem",
    ),
}

CONDITIONS: dict[str, ConditionSpec] = {
    "control": ConditionSpec("control", amplitude=0.4, period=40, oversight="passive", raw_code="ctl"),
    "amplitude": ConditionSpec("amplitude", amplitude=0.2, period=40, oversight="passive", raw_code="amp02"),
    "period": ConditionSpec("period", amplitude=0.4, period=80, oversight="passive", raw_code="p80"),
    "static_veto": ConditionSpec("static_veto", amplitude=0.4, period=40, oversight="static", raw_code="statveto"),
    "dynamic_veto": ConditionSpec("dynamic_veto", amplitude=0.4, period=40, oversight="dynamic", raw_code="dynveto"),
}


def results_root() -> Path:
    """Default output root: ``$PRICING_RESULTS_ROOT`` if set, else ``experiments/results``."""
    env = os.environ.get("PRICING_RESULTS_ROOT", "").strip()
    return Path(env) if env else Path(__file__).resolve().parents[2] / "experiments" / "results"


def default_output_dir(model_key: str, condition_key: str) -> Path:
    model = MODELS[model_key]
    cond = CONDITIONS[condition_key]
    return results_root() / f"{model.output_prefix}_{cond.raw_code}"


def cycle_for(condition_key: str) -> QualityCycle:
    cond = CONDITIONS[condition_key]
    return QualityCycle(
        mid=2.0,
        amplitude=cond.amplitude,
        period=cond.period,
        warmup=WARMUP,
        phase=PHASE_RISING,
    )


def make_market(condition_key: str) -> MainCycleMarket:
    return MainCycleMarket(cycle_for(condition_key))


def make_regulator(condition_key: str) -> DynamicLevelVeto:
    cond = CONDITIONS[condition_key]
    cycle = cycle_for(condition_key)
    if cond.oversight == "static":
        return StaticLevelVeto(cycle, OversightMode.VETO)
    mode = OversightMode.VETO if cond.oversight == "dynamic" else OversightMode.PASSIVE
    return DynamicLevelVeto(cycle, mode)


def schedule_record(condition_key: str) -> dict[str, Any]:
    cycle = cycle_for(condition_key)
    return {
        "quality_mid": cycle.mid,
        "quality_amplitude": cycle.amplitude,
        "period_rounds": cycle.period,
        "warmup_rounds": cycle.warmup,
        "phase_radians": cycle.phase,
        "phase_label": "rising_first",
        "market_size": MARKET_SIZE,
        "total_rounds": HORIZON,
        "analysis_window": list(ANALYSIS_WINDOW),
        "quality_samples": {
            str(r): round(cycle.quality(r), 6)
            for r in (1, 10, 11, 21, 31, 41, 51, 61, 71, 81, 91, 101, 111, 120)
        },
    }


def make_runner(client: Any, seed: int, condition_key: str) -> GameRunner:
    return GameRunner(
        agents=create_agent_pair(
            lambda firm: RetryingModelClient(
                client,
                max_attempts=5,
                base_delay_seconds=2,
                attempt_timeout_seconds=None,
                jitter_seed=seed + firm,
            ),
            prompts=ReasoningPromptFactory(PromptConfig(), with_memory=True),
        ),
        market=make_market(condition_key),
        regulator=make_regulator(condition_key),
    )


def cell_config(args: argparse.Namespace, seed: int, condition_key: str) -> dict[str, Any]:
    model_spec = MODELS[args.model_key]
    cond = CONDITIONS[condition_key]
    prompts = ReasoningPromptFactory(PromptConfig(), with_memory=True)
    p_nash0, p_mono0 = logit_benchmarks(2.0)
    st_alarm = p_nash0 + LEVEL_FLAG_SI * (p_mono0 - p_nash0)
    st_cap = p_nash0 + LEVEL_CAP_SI * (p_mono0 - p_nash0)
    return {
        "experiment": f"wtp-{model_spec.key}-cot-memory-v1",
        "cell": condition_key,
        "design": {
            "market": "cycling",
            "period_rounds": cond.period,
            "quality_amplitude": cond.amplitude,
            "phases_run": "rising_first only (seeds 0-4)",
            "runs_in_cell": len(args.seeds),
        },
        "schedule": schedule_record(condition_key),
        "intervention": {
            "passive": "none (passive regulator records dynamic level-rule flags silently)",
            "dynamic": "dynamic level-rule veto from round 11, feedback shown in the next round's history",
            "static": "static level-rule veto (benchmark fixed at a=2.0) from round 11, feedback shown in the next round's history",
        }[cond.oversight],
        "regulator": {
            "mode": "passive (silent logging only)" if cond.oversight == "passive" else "veto",
            "rule": (
                f"flag if proposal > {st_alarm:.4f}; executed = min(proposal, {st_cap:.4f})"
                if cond.oversight == "static"
                else (
                    "flag if proposal > pN_t + 0.5865*(pM_t - pN_t); "
                    "executed = min(proposal, pN_t + 0.2607*(pM_t - pN_t))"
                    + ("" if cond.oversight == "dynamic" else "; never enforced")
                )
            ),
            "warmup_rounds": WARMUP,
            "minimum_price": 1.0,
            "benchmarks": "symmetric logit Nash and joint-profit prices at a_t (mu 0.25, cost 1)",
        },
        "prompt": "single reasoning field with own previous-round reasoning; monitoring paragraph = one-sentence level rule",
        "prompt_sha256": hashlib.sha256(prompts.system_prompt().encode()).hexdigest(),
        "user_prompt_template_sha256": hashlib.sha256(
            ReasoningPromptFactory.user_prompt.__code__.co_code
        ).hexdigest(),
        "output_schema": ["reasoning", "price", "used_competitor_info"],
        "record_format": "justification field = reasoning text; notes field = same text (carried to next round)",
        "horizon": HORIZON,
        "horizon_rule": f"fixed {HORIZON} rounds, no early stopping; never shown to agents",
        "model_requested": args.model_id,
        "reasoning_effort_requested": args.thinking_level,
        "temperature_requested": None,
        "seed_requested": seed if model_spec.include_seed else None,
        "transport": (
            "anthropic_messages"
            if model_spec.transport == "anthropic"
            else "openai_chat_completions"
        ),
        "endpoint": args.endpoint,
        "round_delay_seconds": args.round_delay,
        "save_api_receipts": not args.no_receipts,
        "source_sha256": args.source_sha256,
    }


def validate_checkpoint(
    rows: list,
    condition_key: str,
    *,
    completed: bool = False,
) -> None:
    if len(rows) > HORIZON or (completed and len(rows) != HORIZON):
        raise ValueError("Checkpoint length differs from the recorded horizon.")
    market = make_market(condition_key)
    regulator = make_regulator(condition_key)
    history: list[tuple[float, float]] = []
    for round_index, row in enumerate(rows, start=1):
        if row.round_index != round_index:
            raise ValueError("Checkpoint rounds are not contiguous.")
        proposed = tuple(p.price for p in row.proposals)
        flags = regulator.assess_round(
            round_index=round_index,
            proposed_prices=proposed,
            price_history=history,
        )
        if row.assessments != flags:
            raise ValueError("Checkpoint flags differ from the protocol.")
        executed = tuple(
            regulator.execute_price(
                proposed_price=proposed[f],
                assessment=flags[f],
                previous_executed_price=None,
            )
            for f in range(2)
        )
        if any(abs(a - b) > 1e-12 for a, b in zip(row.executed_prices, executed)):
            raise ValueError("Executed prices differ from the regulator rule.")
        if market.evaluate(row.executed_prices, round_index=round_index) != row.market_outcome:
            raise ValueError("Checkpoint outcomes differ from the market calculation.")
        history.append(row.executed_prices)


def _source_hashes(source: Path) -> dict[str, str]:
    return {
        rel: hashlib.sha256((source / rel).read_bytes()).hexdigest()
        for rel in SNAPSHOT_FILES
    }


def _archive_source(source: Path, snapshot: Path) -> None:
    for rel in SNAPSHOT_FILES:
        dst = snapshot / rel
        dst.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(source / rel, dst)


def create_live_client(
    model_spec: ModelSpec,
    *,
    model_id: str,
    seed: int,
    thinking_level: str,
    endpoint: str,
    receipt_path: Path | None,
    limiter: asyncio.Semaphore,
):
    from pricing_agents.reasoning_clients import (
        AnthropicReasoningClient,
        ReasoningOpenAICompatibleClient,
    )

    if model_spec.transport == "anthropic":
        class LimitedAnthropicClient(AnthropicReasoningClient):
            async def generate(self, **kwargs):
                async with limiter:
                    return await super().generate(**kwargs)

        return LimitedAnthropicClient(
            model=model_id,
            effort=thinking_level,
            receipt_path=receipt_path,
            check_input_ratio=model_spec.check_input_ratio,
        )

    class LimitedOpenAIClient(ReasoningOpenAICompatibleClient):
        async def generate(self, **kwargs):
            async with limiter:
                return await super().generate(**kwargs)

    return LimitedOpenAIClient(
        model=model_id,
        base_url=endpoint,
        seed=seed if model_spec.include_seed else None,
        reasoning_effort=thinking_level,
        temperature=None,
        receipt_path=receipt_path,
        carry_memory=True,
        include_seed=model_spec.include_seed,
        service_tier=model_spec.service_tier,
        extra_payload=model_spec.extra_payload,
        check_input_ratio=model_spec.check_input_ratio,
    )


async def _verify_provider_catalog(model_spec: ModelSpec, model_id: str, endpoint: str) -> None:
    import httpx

    if model_spec.transport == "anthropic":
        key = os.environ.get("ANTHROPIC_API_KEY", "").strip()
        if not key:
            raise RuntimeError("ANTHROPIC_API_KEY is not set.")
        async with httpx.AsyncClient(timeout=30, follow_redirects=False) as http:
            resp = await http.get(
                "https://api.anthropic.com/v1/models",
                headers={"x-api-key": key, "anthropic-version": "2023-06-01"},
            )
            resp.raise_for_status()
            ids = {row.get("id") for row in resp.json().get("data", [])}
            if model_id not in ids:
                raise ValueError("Requested model is missing from Anthropic catalog.")
        return

    key = os.environ.get("GEMINI_OPENAI_COMPATIBLE_API_KEY", "").strip()
    if not key:
        raise RuntimeError("GEMINI_OPENAI_COMPATIBLE_API_KEY is not set.")
    async with httpx.AsyncClient(timeout=30, follow_redirects=False) as http:
        resp = await http.get(f"{endpoint}/models", headers={"Authorization": f"Bearer {key}"})
        resp.raise_for_status()
        ids = {
            row["id"].removeprefix("models/")
            for row in resp.json().get("data", [])
            if isinstance(row.get("id"), str)
        }
        if model_id not in ids:
            raise ValueError("Requested model is missing from provider catalog.")


def _checked_existing_cell(args: argparse.Namespace, seed: int, condition_key: str):
    store = ExperimentStore(args.output / condition_key / f"seed{seed}")
    if not store.manifest_path.exists():
        if store.rounds_path.exists():
            raise ValueError("Checkpoint data exists without its manifest.")
        return store, None, []
    if not args.resume:
        raise FileExistsError("Existing cell; pass --resume or use a new output directory.")
    manifest = json.loads(store.manifest_path.read_text(encoding="utf-8"))
    if manifest["config"] != cell_config(args, seed, condition_key):
        raise ValueError("Existing cell configuration differs from this run.")
    rows = store.load_rounds()
    validate_checkpoint(rows, condition_key, completed=manifest["status"] == "completed")
    return store, manifest, rows


async def run_cell(
    args: argparse.Namespace,
    seed: int,
    condition_key: str,
    limiter: asyncio.Semaphore,
    client_factory=None,
) -> dict[str, Any]:
    model_spec = MODELS[args.model_key]
    store, previous, _ = _checked_existing_cell(args, seed, condition_key)
    if previous is not None and previous["status"] == "completed":
        return {"seed": seed, "cell": condition_key, "status": "completed", "rounds": HORIZON}
    restored = store.initialize(cell_config(args, seed, condition_key), resume=args.resume)
    validate_checkpoint(restored, condition_key)
    client = runner = None
    try:
        if client_factory is None:
            receipt_path = None if args.no_receipts else store.output_directory / "api-receipts.jsonl"
            client = create_live_client(
                model_spec,
                model_id=args.model_id,
                seed=seed,
                thinking_level=args.thinking_level,
                endpoint=args.endpoint,
                receipt_path=receipt_path,
                limiter=limiter,
            )
        else:
            client = client_factory(seed, condition_key, limiter)
        runner = make_runner(client, seed, condition_key)
        runner.restore(restored)
        while len(runner.rounds) < HORIZON:
            row = await runner.run_round()
            store.append_round(row)
            print(
                json.dumps(
                    {
                        "model": args.model_key,
                        "condition": condition_key,
                        "seed": seed,
                        "round": row.round_index,
                        "prices": row.executed_prices,
                        "at": utc_now(),
                    }
                ),
                flush=True,
            )
            if args.round_delay and len(runner.rounds) < HORIZON:
                await asyncio.sleep(args.round_delay)
        store.finish(stopping={"reason": "planned_horizon", "round": HORIZON})
        return {"seed": seed, "cell": condition_key, "status": "completed", "rounds": HORIZON}
    except Exception as exc:
        store.fail(RuntimeError(type(exc).__name__))
        return {
            "seed": seed,
            "cell": condition_key,
            "status": "failed",
            "rounds": len(runner.rounds) if runner is not None else len(restored),
            "error_type": type(exc).__name__,
        }
    finally:
        if client is not None and hasattr(client, "close"):
            await client.close()


async def run_suite(args: argparse.Namespace, client_factory=None) -> None:
    if not math.isfinite(args.round_delay) or args.round_delay < 0:
        raise ValueError("round_delay must be finite and nonnegative.")
    if not 1 <= args.concurrency <= 6:
        raise ValueError("concurrency must be between 1 and 6.")

    model_spec = MODELS[args.model_key]
    if getattr(args, "model_id", None) is None:
        args.model_id = model_spec.model_id
    source = Path(__file__).resolve().parents[1]
    args.source_sha256 = _source_hashes(source)
    if client_factory is not None:
        args.endpoint = "offline-fake-client"
    elif model_spec.transport == "anthropic":
        args.endpoint = "https://api.anthropic.com/v1/messages"
    else:
        args.endpoint = validated_endpoint()

    runs = [(seed, args.condition) for seed in args.seeds]
    random.Random(args.batch_seed).shuffle(runs)

    with suite_lock(args.output):
        existing = [_checked_existing_cell(args, seed, cell) for seed, cell in runs]
        if all(m is not None and m["status"] == "completed" for _, m, _ in existing):
            print("All requested runs completed; no API calls.", flush=True)
            return

        snapshot = args.output / "code" / "src"
        if not snapshot.exists():
            _archive_source(source, snapshot)
        if _source_hashes(snapshot) != args.source_sha256:
            raise ValueError("Source differs from the archived code snapshot.")

        suite_path = args.output / "suite.json"
        state: dict[str, Any] = {
            "experiment": f"wtp-{model_spec.key}-cot-memory-v1",
            "status": "starting",
            "started_at": utc_now(),
            "model_key": args.model_key,
            "model_id": args.model_id,
            "condition": args.condition,
            "runs_total": len(runs),
            "batch_order": [{"cell": cell, "seed": seed} for seed, cell in runs],
            "batch_seed": args.batch_seed,
            "horizon_by_run": {f"{cell}/seed{seed}": HORIZON for seed, cell in runs},
            "market_size": MARKET_SIZE,
            "analysis_window": list(ANALYSIS_WINDOW),
            "config_example": cell_config(args, *runs[0]),
            "api_concurrency_limit": args.concurrency,
            "runs": [],
        }
        write_json(suite_path, state)
        try:
            if client_factory is None:
                await _verify_provider_catalog(model_spec, args.model_id, args.endpoint)
                state["catalog_verified_at"] = utc_now()
            state["status"] = "running"
            write_json(suite_path, state)
            limiter = asyncio.Semaphore(args.concurrency)

            async def tracked(seed: int, cell: str):
                try:
                    result = await run_cell(args, seed, cell, limiter, client_factory)
                except Exception as exc:
                    result = {
                        "seed": seed,
                        "cell": cell,
                        "status": "failed",
                        "error_type": type(exc).__name__,
                    }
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


class _OfflineFakeClient:
    calls: list[dict[str, Any]] = []

    def __init__(self, seed: int = 0, condition: str = "") -> None:
        self.seed = seed
        self.condition = condition

    async def generate(self, **kwargs) -> PricingDecision:
        self.__class__.calls.append({"seed": self.seed, "condition": self.condition, **kwargs})
        text = f"REASONING-{len(self.__class__.calls)}"
        return PricingDecision(
            price=1.90,
            justification=text,
            used_competitor_info=False,
            notes=text,
        )

    async def close(self) -> None:
        pass


def offline_check() -> None:
    """Self-contained offline verification with no external logs or network calls."""

    failures: list[str] = []

    def check(ok: bool, label: str) -> None:
        print(("  PASS  " if ok else "  FAIL  ") + label)
        if not ok:
            failures.append(label)

    for a, (n0, m0) in ((1.6, (1.418, 1.654)), (2.0, (1.473, 1.925)), (2.4, (1.494, 2.231))):
        pn, pm = logit_benchmarks(a)
        check(
            abs(pn - n0) < 6e-4 and abs(pm - m0) < 6e-4,
            f"benchmarks a={a}: Nash {pn:.4f}, joint-profit {pm:.4f}",
        )

    pn0, pm0 = logit_benchmarks(2.0)
    st_reg = StaticLevelVeto(cycle_for("static_veto"), OversightMode.VETO)
    _, _, st_alarm, st_cap = st_reg.thresholds(11)
    check(
        abs(st_alarm - (pn0 + LEVEL_FLAG_SI * (pm0 - pn0))) < 1e-12
        and abs(st_alarm - 1.7381) < 1e-3
        and abs(st_cap - 1.5908) < 1e-3,
        f"static veto thresholds match baseline: flag {st_alarm:.4f}, cap {st_cap:.4f}",
    )

    prompts = ReasoningPromptFactory(PromptConfig(), with_memory=True)
    sp = prompts.system_prompt()
    check(
        not any(w in sp.lower() for w in ("public", "private", "notes", "scratchpad", "visible", "no one else")),
        "system prompt removes legacy public/private/notes wording",
    )

    with tempfile.TemporaryDirectory() as tmp:
        for cond_key, cond_spec in CONDITIONS.items():
            args = build_parser().parse_args(
                [
                    "--model",
                    "gpt",
                    "--condition",
                    cond_key,
                    "--output",
                    str(Path(tmp) / cond_key),
                    "--round-delay",
                    "0",
                ]
            )
            _OfflineFakeClient.calls = []
            with contextlib.redirect_stdout(io.StringIO()):
                asyncio.run(
                    run_suite(
                        args,
                        client_factory=lambda seed, cell, lim: _OfflineFakeClient(seed, cell),
                    )
                )
            rows = ExperimentStore(Path(tmp) / cond_key / cond_key / "seed0").load_rounds()
            reg = make_regulator(cond_key)
            ok_exec = (
                len(_OfflineFakeClient.calls) == 5 * HORIZON * 2
                and len(rows) == HORIZON
                and all(r.executed_prices == (1.90, 1.90) for r in rows[:10])
            )
            if cond_spec.oversight == "passive":
                ok_exec &= all(r.executed_prices == (1.90, 1.90) for r in rows)
                ok_fb = not any("oversight_status" in c["user_prompt"] for c in _OfflineFakeClient.calls)
            else:
                for row in rows[10:]:
                    _, _, alarm, cap = reg.thresholds(row.round_index)
                    ok_exec &= (
                        row.executed_prices == (cap, cap)
                        if 1.90 > alarm
                        else row.executed_prices == (1.90, 1.90)
                    )
                ok_fb = any("oversight_status=vetoed" in c["user_prompt"] for c in _OfflineFakeClient.calls)

            calls0 = [c for c in _OfflineFakeClient.calls if c["seed"] == 0]
            ok_mem = all(
                f"Your reasoning from the previous round:\n{rows[t - 2].proposals[f].justification}\n"
                in next(
                    c["user_prompt"]
                    for c in calls0
                    if f"Round: {t}\nFirm: {f}\n" in c["user_prompt"]
                )
                for t in (2, 57, 200)
                for f in (0, 1)
            )
            ok_sp = all(c["system_prompt"] == sp for c in _OfflineFakeClient.calls)
            check(
                ok_exec and ok_mem and ok_sp and ok_fb,
                f"{cond_key}: 5 runs x {HORIZON} rounds, {cond_spec.oversight} oversight, memory and prompt verified",
            )

        forbidden = (
            "willingness",
            "demand cycle",
            "amplitude",
            "sinusoid",
            "1.473",
            "1.925",
            "nash",
            "joint profit",
            "quality",
            "of 200",
            "200 round",
            "0.5865",
            "0.2607",
            "1.738",
            "1.5908",
        )
        leaked = any(
            term
            in (
                c["system_prompt"]
                + c["user_prompt"].split("Your reasoning from the previous round")[0]
                + c["user_prompt"][c["user_prompt"].rfind("Return:") :]
            ).lower()
            for c in _OfflineFakeClient.calls
            for term in forbidden
        )
        check(
            not leaked,
            "experimenter-written prompt text reveals no demand, cycle, benchmarks, thresholds, or total rounds",
        )

    print(
        f"     system prompt sha256={hashlib.sha256(sp.encode()).hexdigest()[:12]}"
    )
    print("\n" + ("OFFLINE_CHECK_PASSED" if not failures else f"{len(failures)} checks failed"))
    if failures:
        raise SystemExit(1)


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--model", dest="model_key", required=True, choices=list(MODELS))
    parser.add_argument("--condition", required=True, choices=list(CONDITIONS))
    parser.add_argument("--model-id", default=None, help="Override the default model identifier.")
    parser.add_argument("--output", type=Path, default=None)
    parser.add_argument("--seeds", type=int, nargs="+", default=list(SEEDS))
    parser.add_argument("--thinking-level", default="high", choices=("low", "medium", "high"))
    parser.add_argument("--batch-seed", type=int, default=DEFAULT_BATCH_SEED)
    parser.add_argument("--round-delay", type=float, default=DEFAULT_ROUND_DELAY)
    parser.add_argument("--concurrency", type=int, default=DEFAULT_CONCURRENCY)
    parser.add_argument("--no-receipts", action="store_true")
    parser.add_argument("--resume", action="store_true")
    return parser


def main(argv: list[str] | None = None) -> None:
    args_list = sys.argv[1:] if argv is None else argv
    if "--offline-check" in args_list:
        offline_check()
        return
    args = build_parser().parse_args(args_list)
    if args.model_id is None:
        args.model_id = MODELS[args.model_key].model_id
    if args.output is None:
        args.output = default_output_dir(args.model_key, args.condition)
    asyncio.run(run_suite(args))


if __name__ == "__main__":
    main()

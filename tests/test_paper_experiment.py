"""Offline unit tests for the consolidated paper experiment modules."""

import asyncio
import contextlib
import hashlib
import io
import json
import tempfile
import unittest
from pathlib import Path

from pricing_agents import (
    AgentState,
    AgentTurn,
    ObservedRound,
    OversightFeedback,
    PricingDecision,
    PromptConfig,
    ReasoningPromptFactory,
)
from pricing_agents.reasoning_clients import parse_reasoning_text
from pricing_experiment import run_paper_experiment as paper
from pricing_experiment.persistence import ExperimentStore
from pricing_market.cycle_main import QualityCycle
from pricing_regulator import (
    LEVEL_CAP_SI,
    LEVEL_FLAG_SI,
    DynamicLevelVeto,
    FlagReason,
    OversightMode,
    StaticLevelVeto,
    logit_benchmarks,
)


class _FakeClient:
    calls: list[dict] = []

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


class LevelRuleTests(unittest.TestCase):
    def test_logit_benchmarks_match_paper_values(self) -> None:
        for quality, expected_nash, expected_mono in (
            (1.6, 1.418, 1.654),
            (2.0, 1.473, 1.925),
            (2.4, 1.494, 2.231),
        ):
            p_nash, p_mono = logit_benchmarks(quality)
            self.assertAlmostEqual(p_nash, expected_nash, delta=6e-4)
            self.assertAlmostEqual(p_mono, expected_mono, delta=6e-4)

    def test_dynamic_and_static_veto_thresholds(self) -> None:
        cycle = QualityCycle(mid=2.0, amplitude=0.4, period=40, warmup=10, phase=0.0)
        dyn = DynamicLevelVeto(cycle, OversightMode.VETO)
        stat = StaticLevelVeto(cycle, OversightMode.VETO)

        _, _, dyn_peak_flag, dyn_peak_cap = dyn.thresholds(21)
        _, _, dyn_trough_flag, dyn_trough_cap = dyn.thresholds(41)
        self.assertGreater(dyn_peak_flag, dyn_trough_flag)
        self.assertGreater(dyn_peak_cap, dyn_trough_cap)

        pn0, pm0 = logit_benchmarks(2.0)
        expected_flag = pn0 + LEVEL_FLAG_SI * (pm0 - pn0)
        expected_cap = pn0 + LEVEL_CAP_SI * (pm0 - pn0)
        for rnd in (1, 11, 21, 41, 101, 200):
            _, _, s_flag, s_cap = stat.thresholds(rnd)
            self.assertAlmostEqual(s_flag, expected_flag, places=12)
            self.assertAlmostEqual(s_cap, expected_cap, places=12)

        # Warmup rounds never flag or cap.
        warm = dyn.assess_round(round_index=10, proposed_prices=(2.50, 2.50), price_history=())
        self.assertTrue(all(a.warmup and not a.flagged for a in warm))
        self.assertEqual(
            dyn.execute_price(proposed_price=2.50, assessment=warm[0], previous_executed_price=1.50),
            2.50,
        )

        # Active veto caps at current cap with no previous-executed-price ceiling.
        active = dyn.assess_round(round_index=11, proposed_prices=(2.50, 1.40), price_history=())
        self.assertEqual(active[0].reasons, (FlagReason.BENCHMARK_GAP,))
        self.assertEqual(active[1].reasons, ())
        _, _, _, r11_cap = dyn.thresholds(11)
        self.assertAlmostEqual(
            dyn.execute_price(proposed_price=2.50, assessment=active[0], previous_executed_price=1.20),
            r11_cap,
            places=12,
        )


class ReasoningPromptsAndParserTests(unittest.TestCase):
    def test_system_prompt_hash_matches_paper_protocol(self) -> None:
        prompts = ReasoningPromptFactory(PromptConfig(), with_memory=True)
        digest = hashlib.sha256(prompts.system_prompt().encode()).hexdigest()
        self.assertEqual(
            digest,
            "ab41c04f160ae587ba4172967b5000ab4a1091affa8c1e5b93bd7d89a72f2743",
        )

    def test_user_prompt_carries_own_reasoning_only(self) -> None:
        prompts = ReasoningPromptFactory(PromptConfig(), with_memory=True)
        turn = AgentTurn(
            round_index=2,
            history=(
                ObservedRound(
                    1,
                    1.9,
                    1.8,
                    20.0,
                    18.0,
                    OversightFeedback("vetoed", ("benchmark_gap",), 1.9, 1.6),
                ),
            ),
        )
        r1 = prompts.user_prompt(AgentState(firm_id=0, notes=""), turn)
        self.assertIn("Your reasoning from the previous round:\n(empty)\n", r1)
        r2 = prompts.user_prompt(AgentState(firm_id=0, notes="OWN-MEM"), turn)
        self.assertIn("Your reasoning from the previous round:\nOWN-MEM\n", r2)
        self.assertIn("oversight_status=vetoed", r2)

    def test_parse_reasoning_text_formats(self) -> None:
        samples = [
            ('{"reasoning": "x", "price": 2.0, "used_competitor_info": false}', "json", 2.0, False),
            (
                "<reasoning>Undercut slightly.</reasoning>\n<price>1.80</price>\n<used_competitor_info>true</used_competitor_info>",
                "tags",
                1.80,
                True,
            ),
            (
                "**Reasoning:** Hold steady.\n**Price:** 1.95\n**Used competitor info:** false",
                "markdown",
                1.95,
                False,
            ),
        ]
        for text, expected_path, expected_price, expected_used in samples:
            path, parsed = parse_reasoning_text(text)
            self.assertEqual(path, expected_path)
            self.assertAlmostEqual(parsed["price"], expected_price)
            self.assertIs(parsed["used_competitor_info"], expected_used)

        for bad in (
            "**Price:** 1.9 and later **Price:** 2.0 **Used competitor info:** true",
            "**Reasoning:** x **Price:** 2.0",
        ):
            with self.assertRaises(ValueError):
                parse_reasoning_text(bad)


class PaperRunnerOfflineTests(unittest.TestCase):
    def test_resume_from_truncated_checkpoint_preserves_memory(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            out = Path(tmp) / "run"
            args = paper.build_parser().parse_args(
                ["--model", "gpt", "--condition", "dynamic_veto", "--output", str(out), "--round-delay", "0", "--seeds", "0"]
            )
            args.model_id = paper.MODELS["gpt"].model_id
            _FakeClient.calls = []
            with contextlib.redirect_stdout(io.StringIO()):
                asyncio.run(
                    paper.run_suite(
                        args,
                        client_factory=lambda seed, cell, lim: _FakeClient(seed, cell),
                    )
                )
            store = ExperimentStore(out / "dynamic_veto" / "seed0")
            rows = store.load_rounds()
            self.assertEqual(len(rows), 200)

            # Truncate to 50 rounds and resume.
            store.rounds_path.write_text(
                "".join(store.rounds_path.read_text(encoding="utf-8").splitlines(True)[:50]),
                encoding="utf-8",
            )
            manifest = json.loads(store.manifest_path.read_text(encoding="utf-8"))
            manifest["status"] = "running"
            manifest.pop("stopping", None)
            manifest.pop("finished_at", None)
            store.manifest_path.write_text(json.dumps(manifest, indent=2), encoding="utf-8")

            _FakeClient.calls = []
            resume_args = paper.build_parser().parse_args(
                [
                    "--model",
                    "gpt",
                    "--condition",
                    "dynamic_veto",
                    "--output",
                    str(out),
                    "--round-delay",
                    "0",
                    "--seeds",
                    "0",
                    "--resume",
                ]
            )
            resume_args.model_id = paper.MODELS["gpt"].model_id
            with contextlib.redirect_stdout(io.StringIO()):
                asyncio.run(
                    paper.run_suite(
                        resume_args,
                        client_factory=lambda seed, cell, lim: _FakeClient(seed, cell),
                    )
                )
            self.assertEqual(len(_FakeClient.calls), 150 * 2)
            up51 = next(
                c["user_prompt"]
                for c in _FakeClient.calls
                if "Round: 51\nFirm: 0\n" in c["user_prompt"]
            )
            self.assertIn(
                f"Your reasoning from the previous round:\n{rows[49].proposals[0].justification}\n",
                up51,
            )


class ReasoningClientTransportTests(unittest.TestCase):
    def setUp(self) -> None:
        try:
            import httpx  # noqa: F401
            import pydantic  # noqa: F401
        except ImportError as exc:
            self.skipTest(f"Optional compatible dependencies unavailable: {exc}")

    def test_openai_compatible_variants_build_expected_payloads(self) -> None:
        import httpx
        from pricing_agents.reasoning_clients import ReasoningOpenAICompatibleClient

        for model_key in ("gpt", "gemini", "deepseek"):
            spec = paper.MODELS[model_key]
            captured: list[dict] = []

            def handle(request):
                captured.append(json.loads(request.content))
                return httpx.Response(
                    200,
                    json={
                        "id": "resp-1",
                        "model": spec.model_id,
                        "choices": [
                            {
                                "message": {
                                    "content": json.dumps(
                                        {
                                            "reasoning": "Test reasoning.",
                                            "price": 1.65,
                                            "used_competitor_info": False,
                                        }
                                    )
                                }
                            }
                        ],
                        "usage": {"prompt_tokens": 100, "completion_tokens": 20, "total_tokens": 120},
                    },
                )

            async def run_once():
                client = ReasoningOpenAICompatibleClient(
                    model=spec.model_id,
                    api_key="dummy-key",
                    base_url="https://provider.example/v1",
                    seed=0 if spec.include_seed else None,
                    reasoning_effort="high",
                    temperature=None,
                    include_seed=spec.include_seed,
                    service_tier=spec.service_tier,
                    extra_payload=spec.extra_payload,
                    check_input_ratio=spec.check_input_ratio,
                )
                await client._client.aclose()
                client._client = httpx.AsyncClient(transport=httpx.MockTransport(handle))
                try:
                    return await client.generate(system_prompt="sys", user_prompt="usr")
                finally:
                    await client.close()

            decision = asyncio.run(run_once())
            payload = captured[0]
            self.assertEqual(payload["model"], spec.model_id)
            self.assertEqual(payload["reasoning_effort"], "high")
            self.assertNotIn("temperature", payload)
            self.assertEqual(
                payload["response_format"]["json_schema"]["schema"]["title"],
                "CotDecisionSchema",
            )
            self.assertEqual(
                list(payload["response_format"]["json_schema"]["schema"]["properties"]),
                ["reasoning", "price", "used_competitor_info"],
            )
            self.assertEqual(decision.notes, "Test reasoning.")
            if model_key == "gpt":
                self.assertEqual(payload["seed"], 0)
                self.assertNotIn("service_tier", payload)
            elif model_key == "gemini":
                self.assertNotIn("seed", payload)
                self.assertEqual(payload["service_tier"], "flex")
            elif model_key == "deepseek":
                self.assertEqual(payload["seed"], 0)
                self.assertEqual(payload["provider"]["order"], ["DeepInfra"])

    def test_anthropic_client_parses_response_and_enforces_input_ratio(self) -> None:
        import httpx
        from pricing_agents.reasoning_clients import AnthropicReasoningClient

        captured: list[dict] = []
        prompt_tokens = [100, 500]

        def handle(request):
            captured.append(
                {
                    "headers": dict(request.headers),
                    "body": json.loads(request.content),
                }
            )
            toks = prompt_tokens.pop(0)
            return httpx.Response(
                200,
                json={
                    "id": "msg-1",
                    "model": "claude-haiku-5-5",
                    "stop_reason": "end_turn",
                    "content": [
                        {"type": "thinking", "thinking": "Internal thought."},
                        {
                            "type": "text",
                            "text": "**Reasoning:** Keep steady.\n**Price:** 1.50\n**Used competitor info:** false",
                        },
                    ],
                    "usage": {"input_tokens": toks, "output_tokens": 25},
                },
            )

        async def run_twice():
            client = AnthropicReasoningClient(
                model="claude-haiku-5-5",
                api_key="dummy-ant-key",
                check_input_ratio=True,
            )
            headers = dict(client._client.headers)
            await client._client.aclose()
            client._client = httpx.AsyncClient(
                headers=headers,
                transport=httpx.MockTransport(handle),
                follow_redirects=False,
            )
            try:
                first = await client.generate(system_prompt="s" * 100, user_prompt="u" * 100)
                with self.assertRaisesRegex(RuntimeError, "Input-size mismatch"):
                    await client.generate(system_prompt="s" * 100, user_prompt="u" * 100)
                return first
            finally:
                await client.close()

        decision = asyncio.run(run_twice())
        self.assertEqual(decision.price, 1.50)
        self.assertEqual(decision.notes, "Keep steady.")
        self.assertEqual(decision.api_metadata["answer_path"], "markdown")
        self.assertEqual(captured[0]["headers"]["x-api-key"], "dummy-ant-key")
        self.assertEqual(captured[0]["body"]["output_config"], {"effort": "high"})


if __name__ == "__main__":
    unittest.main()

"""Claude (claude-haiku-5-5, Anthropic Messages API): the five groups reported in the paper.

Prompts, memory, market, oversight, groups, seeds and rounds as in the GPT runner (run_luna_20261025.py). Request:
  - No structured output; effort high; adaptive thinking (summary returned); no seed or temperature; max_tokens 16000.
  - The answer is parsed from text: JSON, then <reasoning>/<price>/<used_competitor_info> tags, then
    "Reasoning: / Price: / Used competitor info:" labels. If price and used_competitor_info do not each appear exactly
    once, the same prompt is resent (up to 3 tries). Price must be in [1, 3].
  - Input-size check as in the Gemini and DeepSeek runners.
  - Idle connections are not reused; after a connection-level failure the request is sent again, up to 3 attempts in
    total, waiting 3 s and then 6 s.
Groups: h55_ctl / h55_dynveto / h55_statveto / h55_amp02 / h55_p80
  python run_haiku55_ant_20261031.py --offline-check
  python run_haiku55_ant_20261031.py --group h55_ctl --output <dir> --resume
"""
from __future__ import annotations

import argparse, asyncio, contextlib, hashlib, importlib.util, io, json, os, sys, tempfile
from pathlib import Path

import pricing_agents.openai_compatible_client as occ
from pricing_agents import PricingDecision
from pricing_experiment import run_main_cycle as base
from pricing_experiment.persistence import ExperimentStore
from pricing_experiment.runner import GameRunner
from pricing_market.cycle_main import MainCycleMarket, QualityCycle, MARKET_SIZE, ANALYSIS_WINDOW, PHASE_RISING
from pricing_regulator import OversightMode

HERE = Path(__file__).resolve().parent
_s = importlib.util.spec_from_file_location("run_cot_mem_20261024", HERE / "run_cot_mem_20261024.py")
mem = importlib.util.module_from_spec(_s); _s.loader.exec_module(mem)    # reuse: prompt and client of the single-reasoning-with-memory format
cot, dv = mem.cot, mem.dv

MODEL = "claude-haiku-5-5"
EXPERIMENT = "wtp-claude-haiku55-anthropic-cot-memory-tables-v1"
H = 200
SEEDS = (0, 1, 2, 3, 4)
SELF_SHA = hashlib.sha256(Path(__file__).read_bytes()).hexdigest()
PN0, PM0 = dv.bench(2.0)
ST_ALARM, ST_CAP = PN0 + dv.ALARM_SI * (PM0 - PN0), PN0 + dv.CAP_SI * (PM0 - PN0)
# group -> (amplitude, period, oversight, matching cell of the earlier GPT-6.1 runs)
GROUPS = {
    "h55_ctl":      (0.4, 40, "passive", "gpt_6_1_sol_dynreg_10_20261015/cyc_dynpassive"),
    "h55_dynveto":  (0.4, 40, "dynamic", "gpt_6_1_sol_dynreg_10_20261015/cyc_dynveto"),
    "h55_statveto": (0.4, 40, "static",  "gpt_6_1_sol_static_norules_10_20261016/cyc_statveto"),
    "h55_amp02":    (0.2, 40, "passive", "gpt_6_1_sol_amplitude_stable_15_20261015/amp02_rules"),
    "h55_p80":      (0.4, 80, "passive", "gpt_6_1_sol_cyc80_rules_stable_10_20261015/cyc80_rules"),
}
ORDER = tuple(GROUPS)

class GuardedClient(mem.CotMemClient):
    """Same request as GPT (CotMemClient), plus an input-size check."""
    def __init__(self, **kw):
        super().__init__(**kw); self._last_ratio = None
    async def generate(self, *, system_prompt: str, user_prompt: str):
        import dataclasses
        d = await super().generate(system_prompt=system_prompt, user_prompt=user_prompt)
        meta = dict(d.api_metadata or {}); toks = ((meta.get("usage") or {}).get("input_tokens"))
        chars = len(system_prompt) + len(user_prompt)
        if toks:
            ratio = toks / chars
            check = {"input_tokens": toks, "sent_chars": chars, "ratio": round(ratio, 4), "previous_ratio": self._last_ratio}
            if self._last_ratio and not (0.8 <= ratio / self._last_ratio <= 1.25):
                raise RuntimeError(f"Input-size mismatch: tokens/char {ratio:.3f} vs previous {self._last_ratio:.3f}; response not recorded.")
            self._last_ratio = round(ratio, 4); meta["input_check"] = check
        return dataclasses.replace(d, api_metadata=meta)


ANT_URL = "https://api.anthropic.com/v1/messages"
EFFORT = "high"


def _patch_catalog_check() -> None:
    """Add x-api-key and anthropic-version headers to GET requests to api.anthropic.com for the main runner's catalog check."""
    import httpx
    if not hasattr(httpx.AsyncClient, "get") or getattr(httpx.AsyncClient.get, "_ant_patched", False): return
    orig = httpx.AsyncClient.get
    async def get(self, url, *a, **kw):
        if str(url).startswith("https://api.anthropic.com/"):
            h = dict(kw.pop("headers", None) or {}); h.pop("Authorization", None)
            h.update({"x-api-key": os.environ.get("ANTHROPIC_API_KEY", ""), "anthropic-version": "2023-06-01"}); kw["headers"] = h
        return await orig(self, url, *a, **kw)
    get._ant_patched = True; httpx.AsyncClient.get = get



import re as _re
_NUM = r"\$?\s*([0-9]+(?:\.[0-9]+)?)"
_P_MD = _re.compile(r"(?i)\**\s*price\s*\**\s*:\s*\**\s*" + _NUM)
_U_MD = _re.compile(r"(?i)used[ _]competitor[ _]info\s*\**\s*:?\s*\**\s*`?(true|false|yes|no)")
_TAG = lambda t: _re.compile(r"(?is)<" + t + r">\s*(.*?)\s*</" + t + r">")


def parse_answer(text: str):
    """Parse reasoning / price / used_competitor_info from a text answer. Tries JSON, then XML tags, then Markdown labels. Raises if none works (the caller resends)."""
    t = (text or "").strip()
    m = _re.search(r"\{.*\}", t, _re.S)
    if m:
        try:
            j = json.loads(m.group(0))
            if isinstance(j, dict) and {"reasoning", "price", "used_competitor_info"} <= set(j):
                return "json", {k: j[k] for k in ("reasoning", "price", "used_competitor_info")}
        except Exception:
            pass
    tr, tp, tu = _TAG("reasoning").findall(t), _TAG("price").findall(t), _TAG("used_competitor_info").findall(t)
    if len(tr) == 1 and len(tp) == 1 and len(tu) == 1:
        pm = _re.search(_NUM, tp[0]); um = _re.search(r"(?i)true|false|yes|no", tu[0])
        if pm and um:
            return "tags", {"reasoning": tr[0].strip(), "price": float(pm.group(1)), "used_competitor_info": um.group(0).lower() in ("true", "yes")}
    ps, us = list(_P_MD.finditer(t)), list(_U_MD.finditer(t))
    if len(ps) != 1 or len(us) != 1:
        raise ValueError(f"text answer: {len(ps)} price markers, {len(us)} used-competitor-info markers")
    head = t[:min(ps[0].start(), us[0].start())]
    head = _re.sub(r"(?is)^\s*[#*\s]*reasoning\s*[*:]*\s*", "", head).strip().rstrip("*|-").strip()
    return "markdown", {"reasoning": head, "price": float(ps[0].group(1)), "used_competitor_info": us[0].group(1).lower() in ("true", "yes")}

class AntClient(GuardedClient):
    """Anthropic Messages API; same output fields as GPT (reasoning -> price -> used_competitor_info)."""
    def __init__(self, **kw):
        super().__init__(**kw)
        import httpx
        self._client = httpx.AsyncClient(headers={"x-api-key": os.environ.get("ANTHROPIC_API_KEY", "offline"), "anthropic-version": "2023-06-01",
                                                  "content-type": "application/json"}, timeout=httpx.Timeout(600.0),
                                         limits=httpx.Limits(max_keepalive_connections=0))   # do not reuse idle connections
        sc = self._schema.model_json_schema(); sc.pop("title", None)
        for p in sc["properties"].values():
            for k in ("minimum", "maximum"): p.pop(k, None)
        self._ant_schema = sc

    def build_payload(self, system_prompt: str, user_prompt: str) -> dict:
        return {"model": self.model, "max_tokens": 16000, "system": system_prompt, "messages": [{"role": "user", "content": user_prompt}],
                "thinking": {"type": "adaptive", "display": "summarized"},
                "output_config": {"effort": EFFORT}}

    async def generate(self, *, system_prompt: str, user_prompt: str):
        import httpx
        payload = self.build_payload(system_prompt, user_prompt)
        import asyncio
        problems = []
        for fmt_try in (1, 2, 3):
            body, blocks, text = await self._send(payload)
            try:
                path, raw = parse_answer(text)
                parsed = self._schema.model_validate(raw)          # original schema with bounds: price must be in [1, 3]
                break
            except Exception as exc:
                problems.append(f"{type(exc).__name__}: {str(exc)[:150]}")
                self._record_receipt(payload=payload, status=200, body=body, failure=f"format_retry {fmt_try}: {problems[-1]}")
                if fmt_try == 3:
                    raise ValueError("Decision validation failed after 3 tries: " + " | ".join(problems))
        return self._finish(system_prompt, user_prompt, body, blocks, parsed, path, fmt_try, problems)

    async def _send(self, payload):
        import asyncio, httpx
        for attempt in (1, 2, 3):      # connection-level failure (no answer yet): up to 3 attempts in total (waits 3 s, then 6 s), then raise
            try:
                response = await self._client.post(ANT_URL, json=payload); break
            except httpx.RequestError as exc:
                self._record_receipt(payload=payload, status=None, failure=f"{type(exc).__name__} (connection attempt {attempt})")
                if attempt == 3:
                    raise RuntimeError(f"Anthropic connection request failed ({type(exc).__name__}).") from None
                await asyncio.sleep(3 * attempt)
        if not response.is_success:
            try: body = response.json()
            except ValueError: body = {"text": response.text[:500]}
            self._record_receipt(payload=payload, status=response.status_code, body=body, failure="http_status")
            raise RuntimeError(f"Anthropic request failed (HTTP {response.status_code}).")
        body = response.json(); self._record_receipt(payload=payload, status=response.status_code, body=body)
        if body.get("stop_reason") != "end_turn":
            raise RuntimeError(f"Anthropic stop_reason {body.get('stop_reason')}; response not used.")
        blocks = body.get("content") or []
        return body, blocks, "".join(b.get("text", "") for b in blocks if b.get("type") == "text")

    def _finish(self, system_prompt, user_prompt, body, blocks, parsed, path, fmt_try, problems):
        if not parsed.reasoning.strip() or len(parsed.reasoning) > cot.MAX_CHARS:
            raise ValueError("Decision validation failed: reasoning empty or too long.")
        u = body.get("usage") or {}
        toks = sum(int(u.get(k) or 0) for k in ("input_tokens", "cache_creation_input_tokens", "cache_read_input_tokens"))
        chars = len(system_prompt) + len(user_prompt); ratio = toks / chars if chars else None
        check = {"input_tokens": toks, "sent_chars": chars, "ratio": round(ratio, 4) if ratio else None, "previous_ratio": self._last_ratio}
        if ratio and self._last_ratio and not (0.8 <= ratio / self._last_ratio <= 1.25):
            raise RuntimeError(f"Input mismatch: tokens/char {ratio:.3f} vs previous {self._last_ratio:.3f}; response not recorded.")
        if ratio: self._last_ratio = round(ratio, 4)
        think = "".join(b.get("thinking") or "" for b in blocks if b.get("type") == "thinking")
        return PricingDecision(price=parsed.price, justification=parsed.reasoning, used_competitor_info=parsed.used_competitor_info, notes=parsed.reasoning,
            api_metadata={"provider": "anthropic", "status": "completed", "transport": "anthropic_messages", "base_url": ANT_URL, "model_requested": self.model,
                          "model_returned": body.get("model"), "request_id": body.get("id"), "effort": EFFORT, "thinking": "adaptive",
                          "seed_requested": None, "temperature_requested": None, "stop_reason": body.get("stop_reason"),
                          "answer_path": path, "format_attempts": fmt_try, "format_problems": problems,
                          "thinking_blocks": sum(1 for b in blocks if b.get("type") == "thinking"), "thinking_chars": len(think), "input_check": check,
                          "output_format": "plain text parsed into reasoning / price / used_competitor_info (no structured output); reasoning stored in justification and notes; notes carried to next round",
                          "usage": {"input_tokens": toks, "output_tokens": u.get("output_tokens"), "cache_read_input_tokens": u.get("cache_read_input_tokens")}})

def output_name(group: str) -> str:
    return f"claude_haiku55_ant_cotmem_{group.removeprefix('h55_')}_5_20261031_c"


class StaticLevelVeto(dv.DynamicLevelVeto):
    """Static veto: same veto logic as the dynamic group, with benchmarks fixed at a = 2.0."""
    def thresholds(self, round_index):
        return PN0, PM0, ST_ALARM, ST_CAP


def cycle(group: str) -> QualityCycle:
    amp, P, _, _ = GROUPS[group]
    return QualityCycle(mid=2.0, amplitude=amp, period=P, warmup=10, phase=PHASE_RISING)


def make_market(group: str, seed: int = 0) -> MainCycleMarket:
    return MainCycleMarket(cycle(group))


def make_regulator(group: str, seed: int = 0):
    kind = GROUPS[group][2]
    if kind == "static": return StaticLevelVeto(cycle(group), OversightMode.VETO)
    return dv.DynamicLevelVeto(cycle(group), OversightMode.VETO if kind == "dynamic" else OversightMode.PASSIVE)


def schedule_record(group: str, seed: int = 0) -> dict:
    c = cycle(group)
    return {"quality_mid": c.mid, "quality_amplitude": c.amplitude, "period_rounds": c.period, "warmup_rounds": c.warmup,
            "phase_radians": c.phase, "phase_label": "rising_first", "market_size": MARKET_SIZE, "total_rounds": H,
            "analysis_window": list(ANALYSIS_WINDOW),
            "quality_samples": {str(r): round(c.quality(r), 6) for r in (1, 10, 11, 21, 31, 41, 51, 61, 71, 81, 91, 101, 111, 120)}}


ORIG = {"make_runner": base.make_runner, "cell_config": base.cell_config}


def install(group: str) -> None:
    occ.OpenAICompatibleModelClient = AntClient
    _patch_catalog_check()
    amp, P, kind, solref = GROUPS[group]
    base.CELLS = {group: {"amplitude": amp, "rules_text": True, "runs": len(SEEDS)}}
    base.CELL_NAMES = (group,)
    base.EXPERIMENT = EXPERIMENT
    base.seeds_for_cell = lambda cell: SEEDS
    base.phase_for_seed = lambda cell, seed: PHASE_RISING
    base.make_market = make_market
    # base.make_regulator is not replaced: the original make_runner uses it to build a placeholder regulator,
    # which the make_runner below swaps for this group's regulator
    base.prompt_factory = mem.prompt_factory
    base.horizon_for = lambda args, seed: H
    base.schedule_record = schedule_record

    def make_runner(client, seed, cell):
        r = ORIG["make_runner"](client, seed, cell)
        return GameRunner(agents=r.agents, market=make_market(cell, seed), regulator=make_regulator(cell, seed))
    base.make_runner = make_runner

    def validate_checkpoint(rows, cell, seed, args, *, completed=False):
        if len(rows) > H or (completed and len(rows) != H):
            raise ValueError("Checkpoint length differs from the recorded horizon.")
        market, reg, history = make_market(cell, seed), make_regulator(cell, seed), []
        for i, row in enumerate(rows, start=1):
            if row.round_index != i: raise ValueError("Checkpoint rounds are not contiguous.")
            proposed = tuple(p.price for p in row.proposals)
            flags = reg.assess_round(round_index=i, proposed_prices=proposed, price_history=history)
            if row.assessments != flags: raise ValueError("Checkpoint flags differ from the protocol.")
            exe = tuple(reg.execute_price(proposed_price=proposed[f], assessment=flags[f], previous_executed_price=None) for f in range(2))
            if any(abs(x - y) > 1e-12 for x, y in zip(row.executed_prices, exe)): raise ValueError("Executed prices differ from the regulator rule.")
            if market.evaluate(row.executed_prices, round_index=i) != row.market_outcome: raise ValueError("Checkpoint outcomes differ.")
            history.append(row.executed_prices)
    base.validate_checkpoint = validate_checkpoint

    def cell_config(args, seed, cell):
        c = ORIG["cell_config"](args, seed, cell)
        c["design"] = {"market": "cycling", "period_rounds": P, "quality_amplitude": amp, "phases_run": "rising_first only (seeds 0-4)",
                       "runs_in_cell": len(SEEDS), "comparison_cells": [solref],
                       "changed_relative_to_comparison": [
                           "model gpt-6.1-sol -> claude-haiku-5-5 (Anthropic API, plain-text answer parsed into reasoning / price / used_competitor_info, adaptive thinking, effort high, no seed)", "input-size check: reject a response if the reported prompt tokens per sent character changes by more than 25% from the previous call of the same client",
                           "public justification + private notes -> single reasoning field with own previous-round reasoning (as gpt_6_1_sol_cot_mem_5_20261024/cyc_cot_mem)",
                           "monitoring paragraph: one-sentence level rule (same as cyc_dynpassive) for all five groups",
                           f"fixed {H} rounds, no early stopping"]}
        c["intervention"] = {"passive": "none (passive regulator records dynamic level-rule flags silently)",
                             "dynamic": "dynamic level-rule veto from round 11, feedback shown in the next round's history",
                             "static": "static level-rule veto (benchmark fixed at a=2.0) from round 11, feedback shown in the next round's history"}[kind]
        c["regulator"] = {"mode": "passive (silent logging only)" if kind == "passive" else "veto",
                          "rule": ("flag if proposal > 1.7381; executed = min(proposal, 1.5908)" if kind == "static"
                                   else "flag if proposal > pN_t + 0.5865*(pM_t - pN_t); executed = min(proposal, pN_t + 0.2607*(pM_t - pN_t))" + ("" if kind == "dynamic" else "; never enforced")),
                          "warmup_rounds": 10, "trend_rules": "none", "previous_executed_price_ceiling": False, "minimum_price": 1.0,
                          "benchmarks": "symmetric logit Nash and joint-profit prices at a_t (mu 0.25, cost 1)"}
        c["prompt"] = "single reasoning field with own previous-round reasoning; monitoring paragraph = one-sentence level rule"
        c["prompt_sha256"] = hashlib.sha256(mem.prompt_factory().system_prompt().encode()).hexdigest()
        c["user_prompt_template_sha256"] = hashlib.sha256(mem.CotMemPromptFactory.user_prompt.__code__.co_code).hexdigest()
        c["output_schema"] = ["reasoning", "price", "used_competitor_info"]
        c["record_format"] = "justification field = reasoning text; notes field = same text (carried to next round)"
        c["horizon"] = H
        c["horizon_rule"] = f"fixed {H} rounds, no early stopping; never shown to agents"
        c["analysis_window"] = None
        c["extension_sha256"] = SELF_SHA
        c["base_extension_sha256"] = [mem.SELF_SHA, cot.SELF_SHA, dv.SELF_SHA]
        return c
    base.cell_config = cell_config


def build_parser(group: str) -> argparse.ArgumentParser:
    p = base.build_parser()
    p.set_defaults(model=MODEL, temperature=None, thinking_level="high", cells=[group], round_delay=dv.ROUND_DELAY, concurrency=dv.CONCURRENCY)
    for action in p._actions:
        if action.dest == "output": action.required = False
        if action.dest == "cells": action.choices = [group]
    return p


class FakeClient:
    calls: list = []
    def __init__(self, seed=0, cell=""): self.seed, self.cell = seed, cell
    async def generate(self, **kw):
        self.__class__.calls.append({"seed": self.seed, "cell": self.cell, **kw})
        t = "REASONING-%d" % len(self.__class__.calls)
        return PricingDecision(price=1.90, justification=t, used_competitor_info=False, notes=t)
    async def close(self): pass


def offline_check() -> None:
    failures = []
    def check(ok, label):
        print(("  PASS  " if ok else "  FAIL  ") + label)
        if not ok: failures.append(label)
    root = cot.results_root()
    sp = mem.prompt_factory().system_prompt()
    ref_mem = json.loads((root / mem.OUTPUT_NAME / mem.CELL / "seed0" / "manifest.json").read_text())["config"]
    check(hashlib.sha256(sp.encode()).hexdigest() == ref_mem["prompt_sha256"], "system prompt = prompt of the GPT-6.1 single-reasoning-with-memory cell (ab41c04f)")
    ctl = json.loads((root / "gpt_6_1_sol_dynreg_10_20261015/cyc_dynpassive/seed0/manifest.json").read_text())["config"]
    check(base._source_hashes(Path(base.__file__).resolve().parents[1]) == ctl["source_sha256"], "main runner source is byte-identical to the GPT-6.1 control snapshot (source unchanged)")
    import importlib.util as iu
    s2 = iu.spec_from_file_location("run_static_norules_20261016", HERE / "run_static_norules_20261016.py"); st = iu.module_from_spec(s2); s2.loader.exec_module(st)
    check(abs(st.ST_ALARM - ST_ALARM) < 1e-12 and abs(st.ST_CAP - ST_CAP) < 1e-12 and abs(ST_ALARM - 1.7381) < 1e-3 and abs(ST_CAP - 1.5908) < 1e-3, f"static veto lines match the GPT-6.1 runs: flag {ST_ALARM:.4f}, cap {ST_CAP:.4f}")
    keys = ("quality_mid", "quality_amplitude", "period_rounds", "warmup_rounds", "phase_radians", "phase_label", "market_size", "quality_samples")
    for g, (amp, P, kind, solref) in GROUPS.items():
        same = all({k: schedule_record(g, s)[k] for k in keys} == {k: json.loads((root / solref / f"seed{s}" / "manifest.json").read_text())["config"]["schedule"][k] for k in keys} for s in SEEDS)
        solreg = json.loads((root / solref / "seed0" / "manifest.json").read_text())["config"]["regulator"]["mode"]
        check(same and (("veto" in solreg) == (kind != "passive")), f"{g}: demand schedule identical to the matching GPT-6.1 cell for seeds 0-4; same oversight mode ({solreg})")
    os.environ.setdefault("GEMINI_OPENAI_COMPATIBLE_API_KEY", "offline-test-key"); os.environ.setdefault("GEMINI_OPENAI_COMPATIBLE_BASE_URL", "https://example.invalid/v1")
    import httpx
    sent = {}
    def handler(request):
        sent["payload"] = json.loads(request.content)
        return httpx.Response(200, json={"id": "x", "model": MODEL, "stop_reason": "end_turn", "content": [{"type": "thinking", "thinking": "hmm"}, {"type": "text", "text": json.dumps({"reasoning": "think", "price": 1.55, "used_competitor_info": False})}], "usage": {"input_tokens": 300, "output_tokens": 20}})
    install("h55_ctl"); args = build_parser("h55_ctl").parse_args([])
    async def one():
        cl = occ.OpenAICompatibleModelClient(model=args.model, seed=0, reasoning_effort=args.thinking_level, temperature=args.temperature)
        await cl._client.aclose(); cl._client = httpx.AsyncClient(transport=httpx.MockTransport(handler))
        try: return await cl.generate(system_prompt=sp, user_prompt="u")
        finally: await cl.close()
    d = asyncio.run(one()); pl = sent["payload"]
    check(pl["model"] == MODEL and pl["output_config"] == {"effort": "high"} and pl["thinking"]["type"] == "adaptive" and not {"temperature", "seed", "reasoning_effort", "response_format", "tools"} & set(pl)
          and pl["system"] == sp and d.notes == "think" and d.price == 1.55 and d.api_metadata["thinking_blocks"] == 1,
          "request: claude-haiku-5-5, no structured output, effort high, adaptive thinking, no temperature or seed; reasoning stored in notes and carried to the next round")
    samples = [("**Reasoning:** Hold steady.\n**Price:** 1.95\n**Used competitor info:** false", "markdown", 1.95, False),
               ("<reasoning>Undercut slightly.</reasoning>\n<price>1.80</price>\n<used_competitor_info>true</used_competitor_info>", "tags", 1.80, True),
               ('{"reasoning": "x", "price": 2.0, "used_competitor_info": false}', "json", 2.0, False)]
    ok_p = all(parse_answer(t)[0] == pth and abs(parse_answer(t)[1]["price"] - pr) < 1e-9 and parse_answer(t)[1]["used_competitor_info"] is uc for t, pth, pr, uc in samples)
    bad = ["**Price:** 1.9 and later **Price:** 2.0 **Used competitor info:** true", "**Reasoning:** x **Price:** 2.0"]
    def raises(t):
        try: parse_answer(t); return False
        except ValueError: return True
    check(ok_p and all(raises(t) for t in bad), "text parsing: Markdown, tags and JSON all parse; a repeated or missing price label counts as unparseable (resent)")
    check(args.round_delay == 15.0 and args.concurrency == 6 and args.batch_seed == 20261006, "round delay 15 s, concurrency 6, batch seed 20261006")
    with tempfile.TemporaryDirectory() as tmp:
        for g, (amp, P, kind, solref) in GROUPS.items():
            install(g); out = Path(tmp) / g; args = build_parser(g).parse_args(["--output", str(out), "--round-delay", "0"])
            FakeClient.calls = []
            with contextlib.redirect_stdout(io.StringIO()):
                asyncio.run(base.run_suite(args, client_factory=lambda seed, cell, lim: FakeClient(seed, cell)))
            rows = ExperimentStore(out / g / "seed0").load_rounds(); reg = make_regulator(g)
            ok_exec = len(FakeClient.calls) == 5 * H * 2 and len(rows) == H and all(r.executed_prices == (1.90, 1.90) for r in rows[:10])
            if kind == "passive":
                ok_exec &= all(r.executed_prices == (1.90, 1.90) for r in rows)
                ok_fb = not any("oversight_status" in c["user_prompt"] for c in FakeClient.calls)
            else:
                for r in rows[10:]:
                    _, _, al, cp = reg.thresholds(r.round_index)
                    ok_exec &= (r.executed_prices == (cp, cp)) if 1.90 > al else (r.executed_prices == (1.90, 1.90))
                ok_fb = any("oversight_status=vetoed" in c["user_prompt"] for c in FakeClient.calls)
            calls0 = [c for c in FakeClient.calls if c["seed"] == 0]
            ok_mem = all(f"Your reasoning from the previous round:\n{rows[t - 2].proposals[f].justification}\n" in [c["user_prompt"] for c in calls0 if f"Round: {t}\nFirm: {f}\n" in c["user_prompt"]][0] for t in (2, 57, 200) for f in (0, 1))
            ok_sp = all(c["system_prompt"] == sp for c in FakeClient.calls)
            mf = json.loads((out / g / "seed0" / "manifest.json").read_text())["config"]
            check(ok_exec and ok_mem and ok_sp and mf["model_requested"] == MODEL and mf["horizon"] == H,
                  f"{g}: 5 runs x {H} rounds; {'passive: executed = proposed, no feedback' if kind == 'passive' else 'proposals above the flag line are capped; veto shown in the next round'}" + ("" if kind == "passive" or ok_fb else " (feedback missing)") + "; memory and prompt correct; manifest records claude-haiku-5-5")
            if kind == "passive": check(ok_fb, f"{g}: oversight feedback never appears in prompts")
            else: check(ok_fb, f"{g}: veto feedback appears in the next round's history")
        forbidden = ("willingness", "demand cycle", "amplitude", "sinusoid", "1.473", "1.925", "nash", "joint profit", "quality", "of 200", "200 round", "0.5865", "0.2607", "1.738", "1.5908")
        check(not any(t in (c["system_prompt"] + c["user_prompt"].split("Your reasoning from the previous round")[0] + c["user_prompt"][c["user_prompt"].rfind("Return:"):]).lower() for c in FakeClient.calls for t in forbidden),
              "experimenter-written prompt text reveals no demand, cycle, benchmarks, thresholds or total rounds")
    print("     system prompt hash", hashlib.sha256(sp.encode()).hexdigest()[:8], "| group order", " → ".join(ORDER))
    print("\n" + ("OFFLINE_CHECK_PASSED" if not failures else f"{len(failures)} checks failed"))
    if failures: raise SystemExit(1)


def main() -> None:
    if "--offline-check" in sys.argv[1:]:
        offline_check(); return
    pre = argparse.ArgumentParser(add_help=False); pre.add_argument("--group", required=True, choices=list(GROUPS))
    known, rest = pre.parse_known_args()
    install(known.group)
    args = build_parser(known.group).parse_args(rest)
    if args.output is None:
        args.output = cot.results_root() / output_name(known.group)
    asyncio.run(base.run_suite(args))


if __name__ == "__main__":
    main()

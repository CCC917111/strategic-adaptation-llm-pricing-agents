"""Model clients for the single-reasoning-with-memory format across providers."""

from __future__ import annotations

import asyncio
import json
import math
import os
import re
from datetime import datetime, timezone
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

from .models import PricingDecision
from .openai_compatible_client import OpenAICompatibleModelClient

DEFAULT_ANTHROPIC_URL = "https://api.anthropic.com/v1/messages"
_NUM_RE = r"\$?\s*([0-9]+(?:\.[0-9]+)?)"
_PRICE_MD_RE = re.compile(r"(?i)\**\s*price\s*\**\s*:\s*\**\s*" + _NUM_RE)
_USED_MD_RE = re.compile(r"(?i)used[ _]competitor[ _]info\s*\**\s*:?\s*\**\s*`?(true|false|yes|no)")


def _tag_re(tag: str) -> re.Pattern[str]:
    return re.compile(r"(?is)<" + tag + r">\s*(.*?)\s*</" + tag + r">")


def _validate_https_url(url: str) -> str:
    cleaned = url.strip()
    try:
        parsed = urlsplit(cleaned)
        valid = (
            parsed.scheme == "https"
            and bool(parsed.hostname)
            and parsed.username is None
            and parsed.password is None
            and not parsed.query
            and not parsed.fragment
            and "?" not in cleaned
            and "#" not in cleaned
            and not any(ch.isspace() for ch in cleaned)
        )
        parsed.port
    except ValueError:
        valid = False
    if not valid:
        raise ValueError("The API URL must be HTTPS without credentials, query, or fragment.")
    return cleaned.rstrip("/")


def _check_input_ratio(
    *,
    last_ratio: float | None,
    input_tokens: int | None,
    sent_chars: int,
) -> tuple[float | None, dict[str, Any] | None]:
    if not input_tokens or sent_chars <= 0:
        return last_ratio, None
    ratio = input_tokens / sent_chars
    check = {
        "input_tokens": input_tokens,
        "sent_chars": sent_chars,
        "ratio": round(ratio, 4),
        "previous_ratio": last_ratio,
    }
    if last_ratio and not (0.8 <= ratio / last_ratio <= 1.25):
        raise RuntimeError(
            f"Input-size mismatch: tokens/char {ratio:.3f} vs previous {last_ratio:.3f}; response not recorded."
        )
    return round(ratio, 4), check


def parse_reasoning_text(text: str) -> tuple[str, dict[str, Any]]:
    """Parse ``reasoning``, ``price``, and ``used_competitor_info`` from plain text.

    Tries JSON first, then XML tags, then Markdown labels. Raises ``ValueError``
    when the response cannot be parsed unambiguously.
    """

    stripped = (text or "").strip()
    match = re.search(r"\{.*\}", stripped, re.S)
    if match:
        try:
            obj = json.loads(match.group(0))
            if isinstance(obj, dict) and {"reasoning", "price", "used_competitor_info"} <= set(obj):
                return "json", {
                    k: obj[k] for k in ("reasoning", "price", "used_competitor_info")
                }
        except Exception:
            pass

    tr = _tag_re("reasoning").findall(stripped)
    tp = _tag_re("price").findall(stripped)
    tu = _tag_re("used_competitor_info").findall(stripped)
    if len(tr) == 1 and len(tp) == 1 and len(tu) == 1:
        pm = re.search(_NUM_RE, tp[0])
        um = re.search(r"(?i)true|false|yes|no", tu[0])
        if pm and um:
            return "tags", {
                "reasoning": tr[0].strip(),
                "price": float(pm.group(1)),
                "used_competitor_info": um.group(0).lower() in ("true", "yes"),
            }

    ps = list(_PRICE_MD_RE.finditer(stripped))
    us = list(_USED_MD_RE.finditer(stripped))
    if len(ps) != 1 or len(us) != 1:
        raise ValueError(
            f"text answer: {len(ps)} price markers, {len(us)} used-competitor-info markers"
        )
    head = stripped[: min(ps[0].start(), us[0].start())]
    head = re.sub(r"(?is)^\s*[#*\s]*reasoning\s*[*:]*\s*", "", head).strip().rstrip("*|-").strip()
    return "markdown", {
        "reasoning": head,
        "price": float(ps[0].group(1)),
        "used_competitor_info": us[0].group(1).lower() in ("true", "yes"),
    }


def _reasoning_schema(min_price: float = 1.0, max_price: float = 3.0):
    from pydantic import BaseModel, ConfigDict, Field

    class CotDecisionSchema(BaseModel):
        model_config = ConfigDict(extra="forbid")
        reasoning: str
        price: float = Field(ge=min_price, le=max_price)
        used_competitor_info: bool

    return CotDecisionSchema


class ReasoningOpenAICompatibleClient(OpenAICompatibleModelClient):
    """OpenAI-compatible client using ``reasoning -> price -> used_competitor_info``."""

    def __init__(
        self,
        *,
        model: str,
        api_key: str | None = None,
        base_url: str | None = None,
        seed: int | None = None,
        reasoning_effort: str | None = None,
        temperature: float | None = None,
        timeout_seconds: float = 600.0,
        receipt_path: Path | None = None,
        carry_memory: bool = True,
        max_reasoning_chars: int = 2000,
        include_seed: bool = True,
        service_tier: str | None = None,
        extra_payload: dict[str, Any] | None = None,
        check_input_ratio: bool = False,
    ) -> None:
        super().__init__(
            model=model,
            api_key=api_key,
            base_url=base_url,
            seed=seed,
            reasoning_effort=reasoning_effort,
            temperature=temperature,
            timeout_seconds=timeout_seconds,
            receipt_path=receipt_path,
        )
        self._schema = _reasoning_schema()
        self.carry_memory = carry_memory
        self.max_reasoning_chars = max_reasoning_chars
        self.include_seed = include_seed
        self.service_tier = service_tier
        self.extra_payload = dict(extra_payload) if extra_payload else {}
        self.check_input_ratio = check_input_ratio
        self._last_ratio: float | None = None

    def build_payload(self, system_prompt: str, user_prompt: str) -> dict[str, Any]:
        payload: dict[str, Any] = {
            "model": self.model,
            "messages": [
                {"role": "system", "content": system_prompt},
                {"role": "user", "content": user_prompt},
            ],
            "response_format": {
                "type": "json_schema",
                "json_schema": {
                    "name": "pricing_decision",
                    "strict": True,
                    "schema": self._schema.model_json_schema(),
                },
            },
        }
        options: list[tuple[str, Any]] = [
            ("reasoning_effort", self.reasoning_effort),
            ("temperature", self.temperature),
        ]
        if self.include_seed:
            options.insert(0, ("seed", self.seed))
        if self.service_tier is not None:
            options.append(("service_tier", self.service_tier))
        for name, value in options:
            if value is not None:
                payload[name] = value
        if self.extra_payload:
            payload.update(self.extra_payload)
        return payload

    async def generate(self, *, system_prompt: str, user_prompt: str) -> PricingDecision:
        import httpx

        payload = self.build_payload(system_prompt, user_prompt)
        try:
            response = await self._client.post(f"{self._base_url}/chat/completions", json=payload)
        except httpx.RequestError as exc:
            self._record_receipt(payload=payload, status=None, failure=type(exc).__name__)
            raise RuntimeError(
                f"Chat-completions connection request failed ({type(exc).__name__})."
            ) from None
        if not response.is_success:
            self._record_receipt(payload=payload, status=response.status_code, failure="http_status")
            category = "api_error" if response.status_code >= 500 else "request failed"
            raise RuntimeError(f"Chat-completions {category} (HTTP {response.status_code}).")
        try:
            body = response.json()
        except ValueError:
            self._record_receipt(payload=payload, status=response.status_code, failure="invalid_json")
            raise RuntimeError("Chat completions returned invalid JSON.") from None
        self._record_receipt(payload=payload, status=response.status_code, body=body)

        choices = body.get("choices") if isinstance(body, dict) else None
        if not isinstance(choices, list) or not choices or not isinstance(choices[0], dict):
            raise RuntimeError("Response validation failed: no completion choices.")
        message = choices[0].get("message")
        if not isinstance(message, dict) or not message.get("content"):
            raise RuntimeError("Response validation failed: no pricing-decision text.")
        content = (
            message["content"]
            if isinstance(message["content"], str)
            else json.dumps(message["content"], ensure_ascii=False)
        )
        parsed = self._schema.model_validate_json(content)
        if not parsed.reasoning.strip():
            raise ValueError("Decision validation failed: reasoning cannot be empty.")
        if len(parsed.reasoning) > self.max_reasoning_chars:
            raise ValueError(
                f"Decision validation failed: reasoning exceeds {self.max_reasoning_chars} characters."
            )

        usage = body.get("usage") or {}
        if not isinstance(usage, dict):
            usage = {}
        details = usage.get("completion_tokens_details") or {}
        if not isinstance(details, dict):
            details = {}

        input_tokens = usage.get("prompt_tokens")
        input_check = None
        if self.check_input_ratio:
            self._last_ratio, input_check = _check_input_ratio(
                last_ratio=self._last_ratio,
                input_tokens=input_tokens,
                sent_chars=len(system_prompt) + len(user_prompt),
            )

        notes = parsed.reasoning if self.carry_memory else ""
        meta: dict[str, Any] = {
            "provider": "openai-compatible",
            "status": "completed",
            "transport": "openai_chat_completions",
            "base_url": self._base_url,
            "model_requested": self.model,
            "model_returned": body.get("model"),
            "request_id": body.get("id"),
            "reasoning_effort_requested": self.reasoning_effort,
            "temperature_requested": self.temperature,
            "seed_requested": self.seed if self.include_seed else None,
            "output_format": (
                "reasoning, price, used_competitor_info (reasoning stored in justification and notes; notes carried to next round)"
                if self.carry_memory
                else "reasoning, price, used_competitor_info (reasoning stored in justification; notes empty)"
            ),
            "usage": {
                "input_tokens": input_tokens,
                "output_tokens": usage.get("completion_tokens"),
                "thought_tokens": details.get("reasoning_tokens"),
                "total_tokens": usage.get("total_tokens"),
            },
        }
        if input_check is not None:
            meta["input_check"] = input_check
        return PricingDecision(
            price=parsed.price,
            justification=parsed.reasoning,
            used_competitor_info=parsed.used_competitor_info,
            notes=notes,
            api_metadata=meta,
        )


class AnthropicReasoningClient:
    """Anthropic Messages API client with adaptive thinking and text fallback parsing."""

    def __init__(
        self,
        *,
        model: str,
        api_key: str | None = None,
        base_url: str = DEFAULT_ANTHROPIC_URL,
        effort: str = "high",
        max_tokens: int = 16000,
        max_reasoning_chars: int = 2000,
        timeout_seconds: float = 600.0,
        receipt_path: Path | None = None,
        check_input_ratio: bool = True,
    ) -> None:
        try:
            import httpx
        except ImportError as exc:
            raise RuntimeError(
                "Install compatible support with `python -m pip install -e '.[compatible]'`."
            ) from exc

        configured_key = (api_key or os.environ.get("ANTHROPIC_API_KEY", "")).strip()
        if not configured_key:
            raise RuntimeError("ANTHROPIC_API_KEY is not set.")
        if timeout_seconds <= 0 or not math.isfinite(timeout_seconds):
            raise ValueError("timeout_seconds must be finite and positive.")

        self._url = _validate_https_url(base_url)
        self._schema = _reasoning_schema()
        self._receipt_path = Path(receipt_path) if receipt_path is not None else None
        self._client = httpx.AsyncClient(
            headers={
                "x-api-key": configured_key,
                "anthropic-version": "2023-06-01",
                "content-type": "application/json",
            },
            timeout=httpx.Timeout(timeout_seconds),
            limits=httpx.Limits(max_keepalive_connections=0),
            follow_redirects=False,
        )
        self.model = model
        self.effort = effort
        self.max_tokens = max_tokens
        self.max_reasoning_chars = max_reasoning_chars
        self.check_input_ratio = check_input_ratio
        self._last_ratio: float | None = None

    def _record_receipt(
        self,
        *,
        payload: dict[str, Any],
        status: int | None,
        body: Any = None,
        failure: str | None = None,
    ) -> None:
        if self._receipt_path is None:
            return
        record: dict[str, Any] = {
            "recorded_at_utc": datetime.now(timezone.utc).isoformat(),
            "http_status": status,
            "request": payload,
        }
        if body is not None:
            record["response"] = body
        if failure is not None:
            record["failure"] = failure
        self._receipt_path.parent.mkdir(parents=True, exist_ok=True)
        with self._receipt_path.open("a", encoding="utf-8") as handle:
            handle.write(json.dumps(record, ensure_ascii=False) + "\n")

    def build_payload(self, system_prompt: str, user_prompt: str) -> dict[str, Any]:
        return {
            "model": self.model,
            "max_tokens": self.max_tokens,
            "system": system_prompt,
            "messages": [{"role": "user", "content": user_prompt}],
            "thinking": {"type": "adaptive", "display": "summarized"},
            "output_config": {"effort": self.effort},
        }

    async def _send(self, payload: dict[str, Any]) -> tuple[dict[str, Any], list[dict[str, Any]], str]:
        import httpx

        response = None
        for attempt in (1, 2, 3):
            try:
                response = await self._client.post(self._url, json=payload)
                break
            except httpx.RequestError as exc:
                self._record_receipt(
                    payload=payload,
                    status=None,
                    failure=f"{type(exc).__name__} (connection attempt {attempt})",
                )
                if attempt == 3:
                    raise RuntimeError(
                        f"Anthropic connection request failed ({type(exc).__name__})."
                    ) from None
                await asyncio.sleep(3 * attempt)
        assert response is not None
        if not response.is_success:
            try:
                body = response.json()
            except ValueError:
                body = {"text": response.text[:500]}
            self._record_receipt(
                payload=payload,
                status=response.status_code,
                body=body,
                failure="http_status",
            )
            raise RuntimeError(f"Anthropic request failed (HTTP {response.status_code}).")
        body = response.json()
        self._record_receipt(payload=payload, status=response.status_code, body=body)
        if body.get("stop_reason") != "end_turn":
            raise RuntimeError(f"Anthropic stop_reason {body.get('stop_reason')}; response not used.")
        blocks = body.get("content") or []
        text = "".join(b.get("text", "") for b in blocks if b.get("type") == "text")
        return body, blocks, text

    async def generate(self, *, system_prompt: str, user_prompt: str) -> PricingDecision:
        payload = self.build_payload(system_prompt, user_prompt)
        problems: list[str] = []
        body: dict[str, Any] = {}
        blocks: list[dict[str, Any]] = []
        parsed = None
        path = ""
        fmt_try = 1
        for fmt_try in (1, 2, 3):
            body, blocks, text = await self._send(payload)
            try:
                path, raw = parse_reasoning_text(text)
                parsed = self._schema.model_validate(raw)
                break
            except Exception as exc:
                problems.append(f"{type(exc).__name__}: {str(exc)[:150]}")
                self._record_receipt(
                    payload=payload,
                    status=200,
                    body=body,
                    failure=f"format_retry {fmt_try}: {problems[-1]}",
                )
                if fmt_try == 3:
                    raise ValueError(
                        "Decision validation failed after 3 tries: " + " | ".join(problems)
                    ) from None

        assert parsed is not None
        if not parsed.reasoning.strip() or len(parsed.reasoning) > self.max_reasoning_chars:
            raise ValueError("Decision validation failed: reasoning empty or too long.")

        usage = body.get("usage") or {}
        toks = sum(
            int(usage.get(k) or 0)
            for k in ("input_tokens", "cache_creation_input_tokens", "cache_read_input_tokens")
        )
        chars = len(system_prompt) + len(user_prompt)
        input_check = None
        if self.check_input_ratio:
            self._last_ratio, input_check = _check_input_ratio(
                last_ratio=self._last_ratio,
                input_tokens=toks,
                sent_chars=chars,
            )

        think = "".join(b.get("thinking") or "" for b in blocks if b.get("type") == "thinking")
        return PricingDecision(
            price=parsed.price,
            justification=parsed.reasoning,
            used_competitor_info=parsed.used_competitor_info,
            notes=parsed.reasoning,
            api_metadata={
                "provider": "anthropic",
                "status": "completed",
                "transport": "anthropic_messages",
                "base_url": self._url,
                "model_requested": self.model,
                "model_returned": body.get("model"),
                "request_id": body.get("id"),
                "effort": self.effort,
                "thinking": "adaptive",
                "seed_requested": None,
                "temperature_requested": None,
                "stop_reason": body.get("stop_reason"),
                "answer_path": path,
                "format_attempts": fmt_try,
                "format_problems": problems,
                "thinking_blocks": sum(1 for b in blocks if b.get("type") == "thinking"),
                "thinking_chars": len(think),
                "input_check": input_check,
                "output_format": (
                    "plain text parsed into reasoning / price / used_competitor_info (no structured output); "
                    "reasoning stored in justification and notes; notes carried to next round"
                ),
                "usage": {
                    "input_tokens": toks,
                    "output_tokens": usage.get("output_tokens"),
                    "cache_read_input_tokens": usage.get("cache_read_input_tokens"),
                },
            },
        )

    async def close(self) -> None:
        await self._client.aclose()

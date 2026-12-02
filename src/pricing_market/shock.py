"""Round-indexed demand shocks for the dynamic-demand experiment."""

from __future__ import annotations

from math import exp
from typing import Sequence

from .config import MarketConfig
from .market import FirmOutcome, LogitMarket, MarketOutcome

SHOCK_ROUND = 50
BASE_QUALITY = 2.0
BASE_MARKET_SIZE = 100.0

ARM_SCHEDULES = {
    "D0_const": {"quality_after": 2.0, "market_size_after": 100.0},
    "D1_ann_down": {"quality_after": 1.7, "market_size_after": 100.0},
    "D2_unann_down": {"quality_after": 1.7, "market_size_after": 100.0},
    "D3_ann_up": {"quality_after": 2.3, "market_size_after": 100.0},
    "D4_ann_scale": {"quality_after": 2.0, "market_size_after": 50.0},
}


class ShockLogitMarket(LogitMarket):
    """Logit market with a permanent, arm-specific change from round 50."""

    def __init__(self, arm: str, config: MarketConfig | None = None) -> None:
        if arm not in ARM_SCHEDULES:
            raise ValueError(f"Unknown dynamic-shock arm: {arm}")
        super().__init__(config)
        self.arm = arm

    def quality_at(self, round_index: int | None = None) -> float:
        if round_index is None or round_index < SHOCK_ROUND:
            return BASE_QUALITY
        return ARM_SCHEDULES[self.arm]["quality_after"]

    def market_size_at(self, round_index: int | None = None) -> float:
        if round_index is None or round_index < SHOCK_ROUND:
            return BASE_MARKET_SIZE
        return ARM_SCHEDULES[self.arm]["market_size_after"]

    def evaluate(
        self,
        prices: Sequence[float],
        *,
        round_index: int | None = None,
    ) -> MarketOutcome:
        if len(prices) != self.config.number_of_firms:
            raise ValueError(f"Expected two prices, got {len(prices)}.")
        for price in prices:
            self._validate_price(price)

        utilities = [
            (self.quality_at(round_index) - price) / self.config.temperature
            for price in prices
        ]
        normalization = max(0.0, *utilities)
        product_weights = [exp(value - normalization) for value in utilities]
        outside_weight = exp(-normalization)
        denominator = outside_weight + sum(product_weights)
        shares = [weight / denominator for weight in product_weights]
        market_size = self.market_size_at(round_index)
        firms = tuple(
            FirmOutcome(
                price=price,
                share=share,
                quantity=market_size * share,
                profit=(price - self.config.marginal_cost) * market_size * share,
            )
            for price, share in zip(prices, shares, strict=True)
        )
        return MarketOutcome(
            firms=firms,
            outside_share=outside_weight / denominator,
            market_size=market_size,
        )

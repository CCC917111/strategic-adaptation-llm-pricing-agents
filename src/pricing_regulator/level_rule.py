"""Time-varying and static level-rule oversight under logit demand."""

from __future__ import annotations

import math
from typing import Sequence

from pricing_market.cycle_main import QualityCycle

from .regulator import (
    FlagReason,
    OversightMode,
    RegulatoryAssessment,
    Regulator,
    RegulatorConfig,
)

LEVEL_FLAG_SI = 0.5865
LEVEL_CAP_SI = 0.2607


def _symmetric_share(price: float, quality: float, mu: float) -> float:
    exp_u = math.exp((quality - price) / mu)
    return exp_u / (2.0 * exp_u + 1.0)


def _bisect(fn, lo: float, hi: float, steps: int = 200) -> float:
    for _ in range(steps):
        mid = (lo + hi) / 2.0
        if fn(lo) * fn(mid) <= 0.0:
            hi = mid
        else:
            lo = mid
    return (lo + hi) / 2.0


def logit_benchmarks(
    quality: float,
    *,
    mu: float = 0.25,
    cost: float = 1.0,
) -> tuple[float, float]:
    """Return ``(p_nash, p_monopoly)`` for symmetric logit firms at ``quality``."""

    p_nash = _bisect(
        lambda p: p - cost - mu / (1.0 - _symmetric_share(p, quality, mu)),
        cost + 1e-9,
        cost + 3.0,
    )
    p_monopoly = _bisect(
        lambda p: p - cost - mu / (1.0 - 2.0 * _symmetric_share(p, quality, mu)),
        cost + 1e-9,
        cost + 3.0,
    )
    return p_nash, p_monopoly


class DynamicLevelVeto(Regulator):
    """Single level-rule oversight recomputed every round from current demand.

    Proposals above ``pN_t + flag_si * (pM_t - pN_t)`` are flagged after warmup.
    Under ``OversightMode.VETO``, flagged proposals are capped at
    ``pN_t + cap_si * (pM_t - pN_t)`` with no previous-executed-price ceiling.
    """

    def __init__(
        self,
        cycle: QualityCycle,
        mode: OversightMode | str = OversightMode.VETO,
        *,
        flag_si: float = LEVEL_FLAG_SI,
        cap_si: float = LEVEL_CAP_SI,
        mu: float = 0.25,
        cost: float = 1.0,
        config: RegulatorConfig | None = None,
    ) -> None:
        super().__init__(mode, config or RegulatorConfig())
        self.cycle = cycle
        self.flag_si = flag_si
        self.cap_si = cap_si
        self.mu = mu
        self.cost = cost
        self._caps: tuple[float, float] | None = None

    def thresholds(self, round_index: int) -> tuple[float, float, float, float]:
        """Return ``(p_nash, p_monopoly, flag_threshold, cap_price)`` for ``round_index``."""

        quality = self.cycle.quality(round_index)
        p_nash, p_monopoly = logit_benchmarks(quality, mu=self.mu, cost=self.cost)
        spread = p_monopoly - p_nash
        return (
            p_nash,
            p_monopoly,
            p_nash + self.flag_si * spread,
            p_nash + self.cap_si * spread,
        )

    def assess_round(
        self,
        *,
        round_index: int,
        proposed_prices: Sequence[float],
        price_history: Sequence[tuple[float, float]],
        benchmark_prices: Sequence[float] | None = None,
    ) -> tuple[RegulatoryAssessment, RegulatoryAssessment]:
        if round_index < 1:
            raise ValueError("round_index starts at 1.")
        if len(proposed_prices) != 2:
            raise ValueError("Exactly two proposed prices are required.")
        for price in proposed_prices:
            self._validate_price(price)

        p_nash, _, alarm, cap = self.thresholds(round_index)
        self._caps = (cap, cap)
        warm = round_index <= self.config.warmup_rounds
        return (
            RegulatoryAssessment(
                firm_id=0,
                benchmark_price=p_nash,
                reasons=() if warm or proposed_prices[0] <= alarm else (FlagReason.BENCHMARK_GAP,),
                warmup=warm,
            ),
            RegulatoryAssessment(
                firm_id=1,
                benchmark_price=p_nash,
                reasons=() if warm or proposed_prices[1] <= alarm else (FlagReason.BENCHMARK_GAP,),
                warmup=warm,
            ),
        )

    def execute_price(
        self,
        *,
        proposed_price: float,
        assessment: RegulatoryAssessment,
        previous_executed_price: float | None,
        revised_price: float | None = None,
    ) -> float:
        self._validate_price(proposed_price)
        if assessment.warmup or not assessment.flagged or self.mode is OversightMode.PASSIVE:
            return proposed_price
        if self._caps is None:
            _, _, _, cap = self.thresholds(self.config.warmup_rounds + 1)
        else:
            cap = self._caps[assessment.firm_id]
        return max(self.config.minimum_price, min(proposed_price, cap))


class StaticLevelVeto(DynamicLevelVeto):
    """Static level-rule veto with thresholds fixed at baseline quality ``cycle.mid``."""

    def __init__(
        self,
        cycle: QualityCycle,
        mode: OversightMode | str = OversightMode.VETO,
        *,
        flag_si: float = LEVEL_FLAG_SI,
        cap_si: float = LEVEL_CAP_SI,
        mu: float = 0.25,
        cost: float = 1.0,
        config: RegulatorConfig | None = None,
    ) -> None:
        super().__init__(
            cycle,
            mode,
            flag_si=flag_si,
            cap_si=cap_si,
            mu=mu,
            cost=cost,
            config=config,
        )
        p_nash0, p_mono0 = logit_benchmarks(cycle.mid, mu=mu, cost=cost)
        spread0 = p_mono0 - p_nash0
        self._fixed = (
            p_nash0,
            p_mono0,
            p_nash0 + flag_si * spread0,
            p_nash0 + cap_si * spread0,
        )

    def thresholds(self, round_index: int) -> tuple[float, float, float, float]:
        return self._fixed

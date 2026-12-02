"""Main experiment: a willingness-to-pay cycle, per the locked design document.

a_t cycles; beta is fixed. This is the point of the design: beta only rescales
sales and leaves the optimal price alone, whereas a rotates the demand curve and
moves both reference prices. Over a in [1.6, 2.4] the competitive price moves
0.092 per unit of a while the joint-profit-maximising price moves 0.725, so the
slope of price on a identifies conduct independently of the price level.

Rounds 1-10 hold a at the midpoint (the static period), the cycle starts in round
11, and the analysis window is rounds 41-120 -- trough to trough for phase 0,
peak to peak for phase pi, which is why corr(a, t) inside the window is only 0.03.
"""

from __future__ import annotations

from dataclasses import dataclass
from math import isfinite, pi, sin

from .config import MarketConfig
from .market import LogitMarket
from .shock import ShockLogitMarket

A_MID = 2.0
A_AMPLITUDE = 0.4          # a in [1.6, 2.4]; see design doc 3.2 for why not 0.25 or 0.5
PERIOD = 40
WARMUP_ROUNDS = 10         # rounds 1-10 hold a at A_MID
MARKET_SIZE = 100.0        # fixed on purpose: a moving beta would make a unidentifiable
TOTAL_ROUNDS = 120
ANALYSIS_WINDOW = (41, 120)

PHASE_RISING = 0.0         # cycle goes up first
PHASE_FALLING = pi         # cycle goes down first


@dataclass(frozen=True, slots=True)
class QualityCycle:
    """a_t = mid + amplitude * sin(2*pi*(r - warmup - 1)/period + phase), flat while r <= warmup."""

    mid: float = A_MID
    amplitude: float = A_AMPLITUDE
    period: int = PERIOD
    warmup: int = WARMUP_ROUNDS
    phase: float = PHASE_RISING

    def __post_init__(self) -> None:
        if not isfinite(self.mid) or self.mid <= 0:
            raise ValueError("mid must be finite and positive.")
        if not isfinite(self.amplitude) or not 0 <= self.amplitude < self.mid:
            raise ValueError("amplitude must lie in [0, mid).")
        if isinstance(self.period, bool) or not isinstance(self.period, int) or self.period < 4:
            raise ValueError("period must be an integer of at least four rounds.")
        if isinstance(self.warmup, bool) or not isinstance(self.warmup, int) or self.warmup < 0:
            raise ValueError("warmup must be a nonnegative integer.")
        if not isfinite(self.phase):
            raise ValueError("phase must be finite.")

    def quality(self, round_index: int | None) -> float:
        # No round index means "the baseline market", which the benchmark helpers use.
        if round_index is None or round_index <= self.warmup:
            return self.mid
        # Index the first cycling round at t=0 so an API retry never advances phase.
        t = round_index - self.warmup - 1
        return self.mid + self.amplitude * sin(2 * pi * t / self.period + self.phase)

    def state(self, round_index: int) -> dict[str, float | int | str]:
        if isinstance(round_index, bool) or not isinstance(round_index, int) or round_index < 1:
            raise ValueError("round_index must be a positive integer.")
        if self.amplitude == 0:
            phase_label = "stationary"
        elif round_index <= self.warmup:
            phase_label = "static"
        else:
            previous = self.quality(round_index - 1)
            following = self.quality(round_index + 1)
            step = following - previous
            phase_label = (
                "turning" if abs(step) < 1e-12 else ("expansion" if step > 0 else "contraction")
            )
        return {
            "round_index": round_index,
            "quality": self.quality(round_index),
            "phase": phase_label,
            "cycle": max(0, round_index - self.warmup - 1) // self.period + 1,
        }


class MainCycleMarket(ShockLogitMarket):
    """Logit market whose willingness to pay follows QualityCycle.

    ShockLogitMarket.evaluate() already routes the utility through quality_at() and
    the size through market_size_at(), and the benchmark helpers in LogitMarket call
    evaluate(round_index=r), so the competitive and joint-profit prices are solved
    per round automatically. Its __init__ is bypassed because it demands a
    dynamic-shock arm name.
    """

    def __init__(self, cycle: QualityCycle | None = None, config: MarketConfig | None = None) -> None:
        self.cycle = cycle or QualityCycle()
        LogitMarket.__init__(self, config or MarketConfig(market_size=MARKET_SIZE))
        self.arm = "main_cycle"

    def quality_at(self, round_index: int | None = None) -> float:
        return self.cycle.quality(round_index)

    def market_size_at(self, round_index: int | None = None) -> float:
        return MARKET_SIZE


# ------------------------------------------------------------------ the 2x2
# Rows: cycling vs static market. Columns: the monitoring-rules paragraph shown or not.
# Run counts come straight from the design document 6.1 (32 runs in total).
CELLS: dict[str, dict] = {
    "cyc_norules": {"amplitude": A_AMPLITUDE, "rules_text": False, "runs": 10},
    "cyc_rules":   {"amplitude": A_AMPLITUDE, "rules_text": True,  "runs": 10},
    "sta_norules": {"amplitude": 0.0,         "rules_text": False, "runs": 6},
    "sta_rules":   {"amplitude": 0.0,         "rules_text": True,  "runs": 6},
}


def seeds_for_cell(cell: str) -> tuple[int, ...]:
    return tuple(range(CELLS[cell]["runs"]))


def phase_for_seed(cell: str, seed: int) -> float:
    """Half the cycling runs go up first, half go down first; static runs have no phase."""
    if CELLS[cell]["amplitude"] == 0:
        return PHASE_RISING
    return PHASE_RISING if seed < CELLS[cell]["runs"] // 2 else PHASE_FALLING


def cycle_for(cell: str, seed: int) -> QualityCycle:
    return QualityCycle(
        mid=A_MID,
        amplitude=CELLS[cell]["amplitude"],
        period=PERIOD,
        warmup=WARMUP_ROUNDS,
        phase=phase_for_seed(cell, seed),
    )


def schedule_record(cell: str, seed: int) -> dict:
    cycle = cycle_for(cell, seed)
    return {
        "quality_mid": cycle.mid,
        "quality_amplitude": cycle.amplitude,
        "period_rounds": cycle.period,
        "warmup_rounds": cycle.warmup,
        "phase_radians": cycle.phase,
        "phase_label": "rising_first" if cycle.phase == PHASE_RISING else "falling_first",
        "market_size": MARKET_SIZE,
        "total_rounds": TOTAL_ROUNDS,
        "analysis_window": list(ANALYSIS_WINDOW),
        "quality_samples": {
            str(r): round(cycle.quality(r), 6)
            for r in (1, 10, 11, 21, 31, 41, 51, 61, 71, 81, 91, 101, 111, 120)
        },
    }

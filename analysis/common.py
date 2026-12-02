"""Shared helpers: data loading, demand path and benchmark prices."""
from __future__ import annotations

import csv, gzip, math
from pathlib import Path

import numpy as np

REPO = Path(__file__).resolve().parents[1]
DATA = REPO / "data"
RESULTS = REPO / "results"
FIGURES = REPO / "figures"

MODELS = ["GPT", "Claude", "Gemini", "DeepSeek"]
# condition -> (amplitude A, period T, oversight)
CONDITIONS = {
    "control": (0.4, 40, "passive"),
    "amplitude": (0.2, 40, "passive"),
    "period": (0.4, 80, "passive"),
    "static_veto": (0.4, 40, "static_veto"),
    "dynamic_veto": (0.4, 40, "dynamic_veto"),
}
SEEDS = range(5)
ROUNDS = 200
WARMUP = 10
MU, COST = 0.25, 1.0
FLAG_SI, CAP_SI = 0.5865, 0.2607      # dynamic veto: flag above pN + 0.5865 (pM - pN), cap at pN + 0.2607 (pM - pN)
STATIC_FLAG, STATIC_CAP = 1.7381, 1.5908


# ---------------------------------------------------------------- benchmarks
def _shares(p1: float, p2: float, a: float) -> tuple[float, float]:
    e1, e2 = math.exp((a - p1) / MU), math.exp((a - p2) / MU)
    d = e1 + e2 + 1
    return e1 / d, e2 / d


def _golden(f, lo: float, hi: float, tol: float = 1e-12) -> float:
    """Golden-section search for the maximum of f on [lo, hi]."""
    g = (math.sqrt(5) - 1) / 2
    c, d = hi - g * (hi - lo), lo + g * (hi - lo)
    while hi - lo > tol:
        if f(c) > f(d):
            hi, d = d, c
            c = hi - g * (hi - lo)
        else:
            lo, c = c, d
            d = lo + g * (hi - lo)
    return (lo + hi) / 2


_CACHE: dict[float, tuple[float, float]] = {}


def bench(a: float) -> tuple[float, float]:
    """(Bertrand-Nash price pN, joint-monopoly price pM) for quality a.
    pN is the symmetric best-response fixed point; pM maximizes joint profit at a common price."""
    k = round(float(a), 9)
    if k not in _CACHE:
        p = 1.5
        for _ in range(200):
            p = _golden(lambda x: (x - COST) * _shares(x, p, k)[0], COST, COST + 3)
        pm = _golden(lambda x: (x - COST) * 2 * _shares(x, x, k)[0], COST, COST + 3)
        _CACHE[k] = (p, pm)
    return _CACHE[k]


def quality_path(amplitude: float, period: int, n: int = ROUNDS) -> np.ndarray:
    """a_t = 2 for t <= 10, then 2 + A sin(2 pi (t - 11) / T)."""
    t = np.arange(1, n + 1)
    return 2 + amplitude * np.where(t <= WARMUP, 0, np.sin(2 * math.pi * (t - 11) / period))


def benchmark_paths(amplitude: float, period: int, n: int = ROUNDS) -> tuple[np.ndarray, np.ndarray]:
    a = quality_path(amplitude, period, n)
    return np.array([bench(x)[0] for x in a]), np.array([bench(x)[1] for x in a])


# ---------------------------------------------------------------- data
def load_prices(path: Path = DATA / "prices.csv") -> dict:
    """{(model, condition, seed): {"executed": (rounds, 2) array, "proposed": (rounds, 2) array}}"""
    raw: dict = {}
    with open(path, newline="", encoding="utf-8") as fh:
        for r in csv.DictReader(fh):
            key = (r["model"], r["condition"], int(r["seed"]))
            d = raw.setdefault(key, {"executed": {}, "proposed": {}})
            t, f = int(r["round"]), int(r["firm"])
            d["executed"][t, f] = float(r["executed_price"])
            d["proposed"][t, f] = float(r["proposed_price"])
    out = {}
    for key, d in raw.items():
        n = max(t for t, _ in d["executed"])
        out[key] = {name: np.array([[d[name][t, f] for f in (0, 1)] for t in range(1, n + 1)]) for name in ("executed", "proposed")}
    return out


def load_reasoning(path: Path = DATA / "reasoning.csv.gz") -> list[dict]:
    with gzip.open(path, "rt", newline="", encoding="utf-8") as fh:
        return list(csv.DictReader(fh))

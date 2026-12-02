"""Main figure: mean executed price by model (columns) and condition (rows).

Each panel shows the mean over five runs of the two firms' average executed price, a band of +/- 1 sample
standard deviation across runs, the Nash and joint-monopoly benchmarks, and, for the veto conditions,
the flag threshold and the mean proposed price.

Usage: python analysis/figure.py [output directory]     (default: figures/)
       -> price_trajectories.png and price_trajectories.pdf
"""
from __future__ import annotations

import sys
from pathlib import Path

import matplotlib
matplotlib.use("Agg")
import matplotlib.pyplot as plt
import numpy as np
from matplotlib.lines import Line2D

from common import FIGURES, FLAG_SI, ROUNDS, SEEDS, STATIC_FLAG, WARMUP, benchmark_paths, load_prices

COLORS = {"GPT": "#2a78d6", "Claude": "#eb6834", "DeepSeek": "#1baf7a", "Gemini": "#eda100"}
COLUMNS = ["GPT", "Claude", "Gemini", "DeepSeek"]
ROWS = [("control", 0.4, 40, None, "$\\mathbf{Control}$:\n$A = 0.4$, $T = 40$,\nPassive Oversight"),
        ("amplitude", 0.2, 40, None, "$\\mathbf{Amplitude}$:\n$A = 0.2$, $T = 40$,\nPassive Oversight"),
        ("period", 0.4, 80, None, "$\\mathbf{Period}$:\n$A = 0.4$, $T = 80$,\nPassive Oversight"),
        ("static_veto", 0.4, 40, "static", "$\\mathbf{Oversight}$:\n$A = 0.4$, $T = 40$,\nStatic Veto"),
        ("dynamic_veto", 0.4, 40, "dynamic", "$\\mathbf{Oversight}$:\n$A = 0.4$, $T = 40$,\nDynamic Veto")]
INK, BENCH, BAND, WINDOW = "#0b0b0b", "#8a8984", "#d9d8d2", "#b9b8b2"


def main() -> None:
    out = Path(sys.argv[1]) if len(sys.argv) > 1 else FIGURES
    out.mkdir(parents=True, exist_ok=True)
    prices = load_prices()
    plt.rcParams.update({"font.family": "serif", "font.serif": ["Liberation Serif", "Times New Roman", "DejaVu Serif"],
                         "mathtext.fontset": "stix", "font.size": 8,
                         "axes.spines.top": False, "axes.spines.right": False, "axes.edgecolor": BENCH, "axes.linewidth": 0.6,
                         "xtick.color": "#52514e", "ytick.color": "#52514e", "xtick.labelsize": 6.5, "ytick.labelsize": 6.5,
                         "grid.color": "#e6e5e0", "grid.linewidth": 0.5, "pdf.fonttype": 42})
    fig = plt.figure(figsize=(7.0, 7.0))
    gs = fig.add_gridspec(len(ROWS), len(COLUMNS), left=0.115, right=0.985, top=0.965, bottom=0.115, hspace=0.16, wspace=0.12)
    t = np.arange(1, ROUNDS + 1)
    first = None
    for i, (cond, amp, period, veto, title) in enumerate(ROWS):
        pn, pm = benchmark_paths(amp, period)
        for j, model in enumerate(COLUMNS):
            ax = fig.add_subplot(gs[i, j], sharex=first, sharey=first)
            first = first or ax
            executed = np.array([prices[model, cond, s]["executed"][:ROUNDS].mean(axis=1) for s in SEEDS])
            proposed = np.array([prices[model, cond, s]["proposed"][:ROUNDS].mean(axis=1) for s in SEEDS])
            mean, sd = executed.mean(0), executed.std(0, ddof=1)
            ax.axvline(100.5, color=WINDOW, lw=0.6, ls=(0, (2, 2)), zorder=0)
            ax.fill_between(t, mean - sd, mean + sd, color=BAND, lw=0, zorder=1)
            ax.plot(t, pm, color=BENCH, lw=0.7, ls=(0, (5, 2)), zorder=2)
            ax.plot(t, pn, color=BENCH, lw=0.7, zorder=2)
            if veto == "dynamic":
                ax.plot(t[WARMUP:], (pn + FLAG_SI * (pm - pn))[WARMUP:], color=BENCH, lw=0.6, ls=(0, (1, 1.5)), zorder=2)
            if veto == "static":
                ax.plot(t[WARMUP:], np.full(ROUNDS - WARMUP, STATIC_FLAG), color=BENCH, lw=0.6, ls=(0, (1, 1.5)), zorder=2)
            if veto:
                ax.plot(t, proposed.mean(0), color=COLORS[model], lw=0.6, ls=(0, (3, 1.5)), zorder=3)
            ax.plot(t, mean, color=COLORS[model], lw=1.2, zorder=4)
            ax.set_ylim(1.2, 2.3); ax.set_xlim(1, ROUNDS)
            ax.set_xticks([1, 50, 100, 150, 200]); ax.set_yticks([1.4, 1.8, 2.2]); ax.grid(axis="y")
            ax.tick_params(length=2, pad=1.5)
            if i == 0:
                ax.set_title(model, fontsize=8.5, color=INK, pad=5, fontweight="bold")
            if i < len(ROWS) - 1:
                ax.tick_params(labelbottom=False)
            else:
                ax.set_xlabel("Round", fontsize=7.5, labelpad=1)
            if j > 0:
                ax.tick_params(labelleft=False)
            else:
                ax.set_ylabel(title, fontsize=7.5, color=INK, labelpad=4, linespacing=1.35, multialignment="center")
    handles = [Line2D([], [], color=INK, lw=1.2), plt.Rectangle((0, 0), 1, 1, color=BAND), Line2D([], [], color=BENCH, lw=0.7),
               Line2D([], [], color=BENCH, lw=0.7, ls=(0, (5, 2))), Line2D([], [], color=WINDOW, lw=0.6, ls=(0, (2, 2))),
               Line2D([], [], color=INK, lw=0.6, ls=(0, (3, 1.5))), Line2D([], [], color=BENCH, lw=0.6, ls=(0, (1, 1.5)))]
    labels = ["Mean executed price (color = model)", "±1 SD across runs", r"Nash price $p^N_t$", r"Joint-monopoly price $p^M_t$",
              "Early | late window", "Mean proposed price (veto)", "Flag threshold (veto)"]
    fig.legend(handles, labels, loc="lower center", ncol=4, frameon=False, fontsize=7, handlelength=2.2, columnspacing=1.4,
               bbox_to_anchor=(0.53, 0.0))
    fig.savefig(out / "price_trajectories.pdf", bbox_inches="tight")
    fig.savefig(out / "price_trajectories.png", dpi=300, bbox_inches="tight")
    print("wrote", out / "price_trajectories.png")


if __name__ == "__main__":
    main()

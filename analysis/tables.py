"""LaTeX tables for the amplitude, period and oversight experiments.

Reads results/interval_metrics.json (run analysis/metrics.py first). Each cell is the mean over five runs;
drift and variability are multiplied by 10^3.

Usage: python analysis/tables.py            -> writes results/tables.tex
"""
from __future__ import annotations

import json

import numpy as np

from common import RESULTS

SIZE = "small"
TABLE_MODELS = ["GPT", "Claude", "DeepSeek", "Gemini"]
METRICS = [("drift", "Drift", 1e3, 1), ("variability", "Variability", 1e3, 1), ("si", "SI", 1, 2)]
WINDOWS = [("early", r"Early window (rounds 1--100)"), ("late", r"Late window (rounds 101--200)")]
NOTE = (r"Entries are means over five runs; drift and variability are in "
        r"units of $10^{-3}$ per round.")


def fmt(x: float, nd: int) -> str:
    s = f"{x:.{nd}f}"
    if float(s) == 0:
        s = f"{0:.{nd}f}"
    return s.replace("-", "$-$")


def table(data: dict, label: str, caption: str, conds: list[tuple[str, str]]) -> str:
    lines = [r"\begin{table}[t]", r"\centering", "\\" + SIZE,
             r"\begin{tabular*}{\columnwidth}{@{\extracolsep{\fill}}lrrrr@{}}", r"\toprule",
             r" & GPT & Claude & DeepSeek & Gemini \\"]
    for window, wname in WINDOWS:
        lines += [r"\midrule", rf"\multicolumn{{5}}{{@{{}}l}}{{\textit{{{wname}}}}} \\"]
        for key, mname, scale, nd in METRICS:
            lines.append(rf"\multicolumn{{5}}{{@{{}}l}}{{{mname}}} \\")
            for cond, clabel in conds:
                cells = [fmt(data[f"{m}|{cond}"][f"{key}_{window}"] * scale, nd) for m in TABLE_MODELS]
                lines.append(r"\enspace " + clabel + " & " + " & ".join(cells) + r" \\")
    lines += [r"\bottomrule", r"\end{tabular*}", rf"\caption{{{caption}}}", rf"\label{{{label}}}", r"\end{table}", ""]
    return "\n".join(lines)


def main() -> None:
    raw = json.loads((RESULTS / "interval_metrics.json").read_text())
    data = {}
    for key, v in raw.items():
        assert len(v["runs"]) == 5, key
        data[key] = {k: float(np.mean([r[k] for r in v["runs"]])) for k in v["runs"][0] if k != "seed"}
    out = [
        table(data, "tab:amplitude",
              r"Pricing metrics in the amplitude experiment. Both conditions use $T=40$ and passive "
              r"oversight. " + NOTE,
              [("control", r"$A=0.4$"), ("amplitude", r"$A=0.2$")]),
        table(data, "tab:period",
              r"Pricing metrics in the period experiment. Both conditions use $A=0.4$ and passive "
              r"oversight. " + NOTE,
              [("control", r"$T=40$"), ("period", r"$T=80$")]),
        table(data, "tab:oversight",
              r"Pricing metrics in the oversight experiment. All conditions use $A=0.4$ and $T=40$. " + NOTE,
              [("control", "Passive"), ("static_veto", "Static veto"), ("dynamic_veto", "Dynamic veto")]),
    ]
    (RESULTS / "tables.tex").write_text("\n".join(out))
    print("wrote", RESULTS / "tables.tex")


if __name__ == "__main__":
    main()

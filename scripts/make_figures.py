"""Draw the README charts from the committed results. Standard library only.

    python scripts/make_figures.py

Every bar is read from a summary.json under results/; nothing is typed in by hand.
Writes light and dark SVGs to docs/figures/.
"""
from __future__ import annotations

import json
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
OUT = ROOT / "docs" / "figures"
THEMES = {
    "light": {"bg": "#ffffff", "ink": "#191919", "muted": "#666666", "axis": "#d9d9d9",
              "a": "#257de0", "b": "#f47230"},
    "dark": {"bg": "#191919", "ink": "#efefef", "muted": "#9c9c9c", "axis": "#444444",
             "a": "#338ced", "b": "#e76624"},
}
FONT = "-apple-system, BlinkMacSystemFont, 'Segoe UI', Helvetica, Arial, sans-serif"
W, LEFT, RIGHT, BAR = 760, 230, 130, 18


def load(path: str) -> dict:
    return json.loads((ROOT / "results" / path).read_text())


def bar_chart(title, subtitle, rows, xmax, legend, theme) -> str:
    """rows: (label, [(value, series 'a'|'b'), ...], text, starts_group). Segments stack."""
    t = THEMES[theme]
    top = 78 + (24 if legend else 0)
    parts, y = [], top + 6
    for label, segments, text, group in rows:
        y += 14 if group else 0
        mid = y + BAR / 2 + 4.5
        parts.append(f'<text x="{LEFT - 12}" y="{mid}" text-anchor="end" fill="{t["ink"]}">{label}</text>')
        x = float(LEFT)
        for i, (value, series) in enumerate(segments):
            w = max(value / xmax * (W - LEFT - RIGHT), 1)
            r = min(4, w / 2) if i == len(segments) - 1 else 0
            parts.append(f'<path d="M{x:.1f} {y}h{w - r:.1f}q{r} 0 {r} {r}v{BAR - 2 * r}q0 {r} -{r} {r}'
                         f'H{x:.1f}z" fill="{t[series]}"/>')
            x += w + 2
        parts.append(f'<text x="{x + 6:.1f}" y="{mid}" fill="{t["ink"]}" font-weight="600">{text}</text>')
        y += BAR + 10
    key, x = "", 24
    for series, name in legend:
        key += (f'<rect x="{x}" y="76" width="12" height="12" rx="3" fill="{t[series]}"/>'
                f'<text x="{x + 18}" y="86.5" fill="{t["muted"]}">{name}</text>')
        x += 40 + 7 * len(name)
    h = y + 12
    alt = "; ".join(f"{label}: {text}" for label, _, text, _ in rows)
    return (f'<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 {W} {h}" width="{W}" '
            f'height="{h}" font-family="{FONT}" font-size="13" role="img">'
            f"<title>{title}. {alt}</title>"
            f'<rect width="{W}" height="{h}" rx="8" fill="{t["bg"]}"/>'
            f'<text x="24" y="34" font-size="17" font-weight="600" fill="{t["ink"]}">{title}</text>'
            f'<text x="24" y="56" fill="{t["muted"]}">{subtitle}</text>{key}'
            f'<line x1="{LEFT - 1}" y1="{top}" x2="{LEFT - 1}" y2="{y - 4}" stroke="{t["axis"]}"/>'
            + "".join(parts) + "</svg>\n")


def step_time():
    arms = load("m3/h200/summary.json")["arms"]
    rows = []
    for label, arm in (("Taking turns", "a2_k0"), ("Overlapped, 1 version old", "k1_none")):
        m = arms[arm]["metrics"]
        train, wait = m["train_s_mean"]["mean"], m["wait_s_mean"]["mean"]
        rows.append((label, [(train, "a"), (wait, "b")], f"{train:.1f} + {wait:.1f} s", False))
    return ("Where the trainer GPU spends each step",
            "Llama 3.2 3B on MATH, two H200s, mean over 100 steps and 3 seeds; lower is better",
            rows, 24, [("a", "Training"), ("b", "Waiting for samples")])


def staleness():
    arms = load("m3/h200/summary.json")["arms"]
    rows = []
    for k in (1, 2, 4, 8):
        for corr, name in (("none", "no correction"), ("tis", "capped weights"), ("mis", "masked weights")):
            arm = arms[f"k{k}_{corr}"]
            run = next(r for r in arm["runs"] if r["seed"] == 0)
            v = 100 * run["final_acc"]
            rows.append((f"{k} version{'s' if k > 1 else ''}, {name}", [(v, "b" if corr == "none" else "a")],
                         f"{v:.1f}%", k > 1 and corr == "none"))
    ci = arms["k2_mis"]["pooled_acc"]
    half = 50 * (ci["hi"] - ci["lo"])
    return ("MATH-500 accuracy by how old the samples may be",
            f"Llama 3.2 3B after 100 steps, one seed per bar; 95% interval about ±{half:.0f} points per bar",
            rows, 60, [("b", "No correction"), ("a", "With a correction for old samples")])


def turns():
    arms = load("m6/h200/summary.json")["arms"]
    rows = []
    for label, arm in (("Single-turn", "single"), ("Multi-turn", "multi")):
        for when, key, series in (("before RL", "base_eval_id_pass1_sampled", "b"),
                                  ("after RL", "eval_id_pass1_sampled", "a")):
            v = 100 * sum(arms[arm][key]) / len(arms[arm][key])
            rows.append((f"{label}, {when}", [(v, series)], f"{v:.1f}%",
                         arm == "multi" and when == "before RL"))
    return ("Held-out coding problems solved, before and after RL",
            "Llama 3.2 3B, 200 problems, 8 samples each, mean of 3 seeds",
            rows, 100, [("b", "Before RL"), ("a", "After 150 RL steps")])


def main() -> None:
    OUT.mkdir(parents=True, exist_ok=True)
    for name, fn in (("step_time", step_time), ("staleness", staleness), ("code_rl", turns)):
        spec = fn()
        for theme in THEMES:
            (OUT / f"{name}_{theme}.svg").write_text(bar_chart(*spec, theme))
        print(name, [(r[0], r[2]) for r in spec[2]])


if __name__ == "__main__":
    main()

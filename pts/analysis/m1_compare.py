"""M1 analysis: does our GRPO loop (A1) learn like TRL's (A0)?

Reads ``results/m1/<gpu>/{a0,a1}/seed*/`` and writes ``summary.json``, ``summary.md``
and ``reward_curves.png`` next to them.

- Training reward per step (correctness + 0.1 format bonus, identical in both arms),
  averaged over seeds, plus the mean of the last 20 steps per seed.
- Held-out GSM8K (200 problems, greedy, 512 tokens) after 100 steps: strict, lenient,
  format, mean and spread over seeds.
- Paired bootstrap on held-out strict accuracy, A1 - A0: items are paired by problem id,
  seeds are pooled as extra columns, and problems are the resampling unit.
- Mean step time per arm. This is secondary: A1 skips TRL's redundant old-log-prob
  pass, so a gap here is expected and is reported as its own finding.

Verdict "overlap within seed noise": the 95% CI of the A1 - A0 held-out difference
contains 0, and the final-20-step reward means differ by less than the larger arm's
seed-to-seed range.

    python -m pts.analysis.m1_compare results/m1/l40s
"""
from __future__ import annotations

import json
import sys
from pathlib import Path

import numpy as np

from pts.eval.bootstrap import paired_diff_ci


def _read_trace(path: Path) -> list[dict]:
    return [json.loads(x) for x in path.read_text().splitlines() if x.strip()]


def load_a1(d: Path) -> dict:
    steps = _read_trace(d / "trace.jsonl")
    ev = json.loads(max(d.glob("eval_step*.json"), key=lambda p: int(p.stem[9:])).read_text())
    return {"reward": [s["metrics"]["reward_mean"] for s in steps], "step_s": [s["total_s"] for s in steps],
            "len": [s["metrics"]["completion_len_mean"] for s in steps],
            "zero_signal": [s["metrics"]["zero_signal_frac"] for s in steps],
            "eval": {k: ev[k] for k in ("strict", "lenient", "format")},
            "items": {it["id"]: float(it["strict"]) for it in ev["per_item"]}}


def load_a0(d: Path) -> dict:
    steps = _read_trace(d / "train" / "trace.jsonl")
    ev = json.loads((d / "eval" / "eval.json").read_text())
    return {"reward": [s["metrics"]["reward_mean"] for s in steps], "step_s": [s["total_s"] for s in steps],
            "len": [s["metrics"]["completion_len_mean"] for s in steps],
            "zero_signal": [s["metrics"]["zero_signal_group_frac"] for s in steps],
            "eval": {"strict": ev["strict_accuracy"], "lenient": ev["lenient_accuracy"], "format": ev["format_rate"]},
            "items": {it["id"]: float(it["strict"]) for it in ev["items"]}}


def acc(sums: np.ndarray) -> dict:
    sums = np.atleast_2d(sums)
    v = sums[:, 0] / sums[:, 1]
    return {"strict": v if v.size > 1 else v[0]}


def main(root: str) -> None:
    root = Path(root)
    arms = {}
    for arm, loader in (("a0", load_a0), ("a1", load_a1)):
        runs = {}
        for d in sorted((root / arm).glob("seed*")):
            try:
                runs[d.name] = loader(d)
            except (FileNotFoundError, ValueError, KeyError) as e:
                print(f"skip {d}: {e!r}")
        arms[arm] = runs
    out: dict = {"root": str(root), "arms": {}}
    for arm, runs in arms.items():
        if not runs:
            continue
        last20 = [float(np.mean(r["reward"][-20:])) for r in runs.values()]
        out["arms"][arm] = {
            "seeds": sorted(runs),
            "eval_strict": [r["eval"]["strict"] for r in runs.values()],
            "eval_lenient": [r["eval"]["lenient"] for r in runs.values()],
            "eval_format": [r["eval"]["format"] for r in runs.values()],
            "reward_last20": last20,
            "step_s_median": [float(np.median(r["step_s"][1:])) for r in runs.values()],
            "len_last20": [float(np.mean(r["len"][-20:])) for r in runs.values()],
            "zero_signal_mean": [float(np.mean(r["zero_signal"])) for r in runs.values()],
        }
    if all(arms.get(a) for a in ("a0", "a1")):
        seeds = sorted(set(arms["a0"]) & set(arms["a1"]))
        ids = sorted(set.intersection(*(set(arms[a][s]["items"]) for a in ("a0", "a1") for s in seeds)))
        mat = {a: np.array([[sum(arms[a][s]["items"][i] for s in seeds), len(seeds)] for i in ids]) for a in ("a0", "a1")}
        d = paired_diff_ci(mat["a1"], mat["a0"], acc, n_boot=10000, seed=0)["strict"]
        r0, r1 = out["arms"]["a0"]["reward_last20"], out["arms"]["a1"]["reward_last20"]
        spread = max(np.ptp(r0), np.ptp(r1))
        out["a1_minus_a0_heldout_strict"] = d
        out["reward_last20_gap"] = float(np.mean(r1) - np.mean(r0))
        out["reward_seed_range"] = float(spread)
        out["verdict_overlap"] = bool(d["lo"] <= 0 <= d["hi"] and abs(out["reward_last20_gap"]) < spread)
        out["paired_items"] = len(ids)
        out["paired_seeds"] = seeds
    (root / "summary.json").write_text(json.dumps(out, indent=1) + "\n")

    lines = [f"# M1: A1 (our loop) vs A0 (TRL) on GSM8K, `{root}`", "",
             "| arm | seeds | held-out strict | lenient | format | reward (last 20) | median step s |",
             "|---|---|---|---|---|---|---|"]
    for arm, s in out["arms"].items():
        f = lambda xs: f"{np.mean(xs):.3f} ± {np.std(xs):.3f}"
        lines.append(f"| {arm} | {len(s['seeds'])} | {f(s['eval_strict'])} | {f(s['eval_lenient'])} | "
                     f"{f(s['eval_format'])} | {f(s['reward_last20'])} | {f(s['step_s_median'])} |")
    if "a1_minus_a0_heldout_strict" in out:
        d = out["a1_minus_a0_heldout_strict"]
        lines += ["", f"A1 - A0 held-out strict (paired bootstrap over {out['paired_items']} problems, "
                      f"seeds {out['paired_seeds']} pooled): {d['point']:+.3f} [{d['lo']:+.3f}, {d['hi']:+.3f}]",
                  f"Reward gap (last 20 steps): {out['reward_last20_gap']:+.3f}; larger seed range: "
                  f"{out['reward_seed_range']:.3f}", f"**Overlap within seed noise: {out['verdict_overlap']}**"]
    (root / "summary.md").write_text("\n".join(lines) + "\n")
    print("\n".join(lines))

    try:
        import matplotlib

        matplotlib.use("Agg")
        import matplotlib.pyplot as plt

        fig, ax = plt.subplots(figsize=(7, 4))
        for arm, color in (("a0", "#4C72B0"), ("a1", "#DD8452")):
            for i, r in enumerate(arms.get(arm, {}).values()):
                y = np.convolve(r["reward"], np.ones(5) / 5, mode="valid")
                ax.plot(y, color=color, alpha=0.8, label=f"{arm.upper()}" if i == 0 else None)
        ax.set_xlabel("step")
        ax.set_ylabel("training reward (5-step mean)")
        ax.set_title("GSM8K GRPO, Llama 3.2 1B: TRL (A0) vs our loop (A1)")
        ax.legend()
        fig.tight_layout()
        fig.savefig(root / "reward_curves.png", dpi=150)
    except ImportError:
        pass


if __name__ == "__main__":
    main(sys.argv[1])

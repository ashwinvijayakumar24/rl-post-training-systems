"""M3 analysis: A2 (synchronous disaggregated, k = 0) vs the async arms on MATH, and
claims E1-a and E1-b.

Reads ``<root>/<arm>/seed<s>/`` run directories written by ``pts.train.grpo_async``
(layout and every metric definition: ``pts/analysis/async_runs.py``), e.g.
``results/m3/h100`` from ``scripts/run_m3.sh``. Arms are identified by their resolved
config in run.json, not by directory name:

- **A2** = ``async.k == 0`` with one rollout GPU (docs/DECISIONS.md D7);
- **sweep cells** = ``async.k >= 1`` with one rollout GPU, one per (k, correction);
- **headline async arm** = ``--headline <arm dir>``; if not given, the async arm with the
  most seeds (ties: fastest to target), and the summary says it was chosen that way.

Corrections map to docs/DESIGN.md's names as: ``none`` = no correction, ``tis`` = truncated IS
(cap 2), ``mis`` = decoupled PPO with masked IS (token band [0.5, 5]; with one optimizer
step per batch the proximal policy is the current one, so this IS the decoupled
objective), ``seq_mis`` = TRL's sequence-level mask (the trainer default).

Outputs in ``<root>``: ``summary.json`` (top-level ``claims``), ``summary.md``,
``curves.png`` (reward vs step and vs wall clock; held-out accuracy vs wall clock and vs
samples consumed; one column per k), ``staleness.png`` and ``mismatch.png``.

Claims (docs/DESIGN.md 4.4; thresholds pre-registered in docs/DECISIONS.md):

- **E1-a**: speedup = mean A2 time-to-target / mean headline time-to-target (training
  wall clock; target accuracy = 90% of A2's final accuracy, pass ``--target-acc`` once
  frozen). Supported iff (1) every headline seed reaches the target, (2) the speedup
  point estimate is >= 1.4, and (3) the headline's final MATH-500 accuracy (seeds
  pooled) is >= the lower end of A2's 95% bootstrap CI ("within the A2 CI"; being above
  it is not a failure). Pending while either arm has fewer than ``--min-seeds`` (3)
  finished seeds. The speedup is also compared with the 1.75x bound from docs/DECISIONS.md
  D9; a measured speedup above it points to a confound, not a success.
- **E1-b**: at k = 8, decoupled PPO with masked IS (``mis``) loses less held-out
  accuracy than no correction (``none``). Loss = A2 accuracy - arm accuracy, so this is
  acc(mis) - acc(none) > 0. Supported iff the paired-bootstrap 95% CI of that difference
  is above 0. A positive point estimate whose CI includes 0 is "not supported" (the
  direction holds but one seed cannot show it), and the evidence line says so.

    python -m pts.analysis.m3_async results/m3/h100 [--headline k2_mis] [--target-acc 0.36]
"""
from __future__ import annotations

import argparse
import json
from pathlib import Path

import numpy as np

from pts.analysis import async_runs as ar

E1A_STATEMENT = ("The async system reaches the target at least 1.4x faster in wall clock than A2 on the same 2 GPUs, "
                 "with final MATH-500 accuracy within the A2 confidence interval.")
E1B_STATEMENT = "At k = 8, decoupled PPO with masked IS loses less held-out accuracy than no correction."
E1A_MIN_SPEEDUP = 1.4
D9_BOUND = 1.75


def _is_a2(s: dict) -> bool:
    return s["config"]["k"] == 0 and (s["config"]["rollout_gpus"] or 1) == 1


def _is_async_2gpu(s: dict) -> bool:
    return (s["config"]["k"] or 0) >= 1 and (s["config"]["rollout_gpus"] or 1) == 1


def pick_a2(summaries: dict) -> str | None:
    cands = [a for a, s in summaries.items() if _is_a2(s)]
    if not cands:
        return None
    return max(cands, key=lambda a: (summaries[a]["n_runs"], a == "a2_k0"))


def pick_headline(summaries: dict, given: str | None) -> tuple[str | None, str]:
    if given:
        return (given, "given with --headline") if given in summaries else (None, f"--headline {given} not found")
    cands = [a for a, s in summaries.items() if _is_async_2gpu(s)]
    if not cands:
        return None, "no async arm"

    def key(a):
        t = summaries[a]["ttt_acc"]["wall_s"]
        return (-summaries[a]["n_runs"], t["mean"] if t else float("inf"))

    return min(cands, key=key), "auto: async arm with the most seeds (ties: fastest to target); pass --headline"


def _unfinished(runs: list) -> list[str]:
    return [f"{r.arm}/{r.seed_dir}" for r in runs if not r.finished]


def claim_e1a(arms: dict, summaries: dict, a2: str | None, head: str | None, min_seeds: int, target: dict,
              source: str) -> dict:
    base = {"statement": E1A_STATEMENT, "source": source, "headline_arm": head, "a2_arm": a2}
    if a2 is None or head is None:
        return base | {"verdict": f"pending: {'A2' if a2 is None else 'headline async'} arm has no runs", "evidence": ""}
    if "acc" not in target:
        return base | {"verdict": "pending: no A2 final evaluation, so no target accuracy", "evidence": ""}
    unf = _unfinished(arms[a2]) + _unfinished(arms[head])
    nf = {a: sum(r.finished for r in arms[a]) for a in (a2, head)}
    s2, sh = summaries[a2], summaries[head]
    a2_t = [m["ttt_acc"]["wall_s"] for m in s2["runs"] if m.get("ttt_acc")]
    h_t = [m["ttt_acc"]["wall_s"] for m in sh["runs"] if m.get("ttt_acc")]
    ev_parts = []
    sp = None
    if a2_t and h_t:
        sp = ar.ratio_ci(a2_t, h_t)
    if sp is None and a2_t and h_t:
        ev_parts.append("the async arm was at the target from step 0 (base model): no speedup is defined")
    elif sp is not None:
        ci = f" [{sp['lo']:.2f}, {sp['hi']:.2f}]" if sp["lo"] is not None else " (no CI: 1 seed)"
        ev_parts.append(f"{sp['point']:.2f}x faster{ci} to {100 * target['acc']['value']:.1f}% "
                        f"(A2 {np.mean(a2_t) / 3600:.2f} h, {head} {np.mean(h_t) / 3600:.2f} h; "
                        f"{len(h_t)}/{len(sh['runs'])} async seeds reached)")
        ev_parts.append(f"{100 * sp['point'] / D9_BOUND:.0f}% of the D9 bound {D9_BOUND}x")
    step_sp = None
    if s2["metrics"]["step_s_median"] and sh["metrics"]["step_s_median"]:
        step_sp = s2["metrics"]["step_s_median"]["mean"] / sh["metrics"]["step_s_median"]["mean"]
        ev_parts.append(f"step-time speedup {step_sp:.2f}x")
    pa2, ph = s2["pooled_acc"], sh["pooled_acc"]
    diff = ar.paired_acc_diff(arms[head], arms[a2])
    if pa2 and ph:
        ev_parts.append(f"final acc {100 * ph['point']:.1f}% vs A2 {ar.fmt_ci(pa2)}%")
    if diff:
        ev_parts.append(f"acc diff {100 * diff['point']:+.1f} pts [{100 * diff['lo']:+.1f}, {100 * diff['hi']:+.1f}]")
    out = base | {"evidence": "; ".join(ev_parts), "speedup": sp, "step_time_speedup": step_sp,
                  "acc_diff": diff, "target": target["acc"], "d9_bound": D9_BOUND}
    if unf:
        return out | {"verdict": f"pending: {len(unf)} run(s) unfinished ({', '.join(unf)})"}
    if min(nf.values()) < min_seeds:
        return out | {"verdict": f"pending: finished seeds A2 {nf[a2]}, {head} {nf[head]}; pre-registered {min_seeds}"}
    if not (pa2 and ph):
        return out | {"verdict": "pending: final evaluations missing"}
    if target["acc"].get("warning"):
        return out | {"verdict": "pending: the base model already meets the target accuracy; set a meaningful target"}
    if not a2_t:
        return out | {"verdict": "pending: no A2 seed reached the target (check the target)"}
    reasons = []
    if len(h_t) < len(sh["runs"]):
        reasons.append(f"{len(sh['runs']) - len(h_t)} async seed(s) never reached the target")
    if sp is not None and sp["point"] < E1A_MIN_SPEEDUP:
        reasons.append(f"speedup {sp['point']:.2f}x < {E1A_MIN_SPEEDUP}x")
    if ph["point"] < pa2["lo"]:
        reasons.append(f"final acc {100 * ph['point']:.1f}% below A2 CI lower end {100 * pa2['lo']:.1f}%")
    if sp is not None and sp["point"] > D9_BOUND:
        out["evidence"] += f"; exceeds the D9 bound {D9_BOUND}x: look for a confound before believing it"
    if sp is not None and sp["lo"] is not None and sp["lo"] < E1A_MIN_SPEEDUP <= sp["point"]:
        out["evidence"] += f"; CI lower end {sp['lo']:.2f}x is below {E1A_MIN_SPEEDUP}x"
    out["reasons"] = reasons
    return out | {"verdict": "not supported" if reasons else "supported"}


def find_cell(summaries: dict, k: int, corr: str) -> str | None:
    c = [a for a, s in summaries.items() if _is_async_2gpu(s) and s["config"]["k"] == k
         and s["config"]["correction"] == corr and s["config"]["policy"] == "full"]
    return max(c, key=lambda a: summaries[a]["n_runs"]) if c else None


def claim_e1b(arms: dict, summaries: dict, a2: str | None, source: str, k: int = 8) -> dict:
    base = {"statement": E1B_STATEMENT, "source": source}
    mis, none = find_cell(summaries, k, "mis"), find_cell(summaries, k, "none")
    if mis is None or none is None:
        miss = [n for n, a in (("mis", mis), ("none", none)) if a is None]
        return base | {"verdict": f"pending: no k={k} arm with correction {', '.join(miss)}", "evidence": ""}
    base.update(arms_compared={"mis": mis, "none": none})
    unf = _unfinished(arms[mis]) + _unfinished(arms[none])
    d = ar.paired_acc_diff(arms[mis], arms[none])
    if d is None:
        return base | {"verdict": "pending: final evaluations missing" + (f" ({', '.join(unf)} unfinished)" if unf else ""),
                       "evidence": ""}
    pm, pn = summaries[mis]["pooled_acc"], summaries[none]["pooled_acc"]
    pa2 = summaries[a2]["pooled_acc"] if a2 else None
    ev = (f"acc(mis) - acc(none) = {100 * d['point']:+.1f} pts [{100 * d['lo']:+.1f}, {100 * d['hi']:+.1f}] "
          f"over {d['n_items']} problems ({summaries[mis]['n_runs']} vs {summaries[none]['n_runs']} seed(s))")
    losses = None
    if pa2:
        losses = {"mis": pa2["point"] - pm["point"], "none": pa2["point"] - pn["point"]}
        ev += f"; loss vs A2: mis {100 * losses['mis']:+.1f} pts, none {100 * losses['none']:+.1f} pts"
    out = base | {"evidence": ev, "diff": d, "loss_vs_a2": losses}
    if unf:
        return out | {"verdict": f"pending: {len(unf)} run(s) unfinished ({', '.join(unf)})"}
    if d["lo"] > 0:
        return out | {"verdict": "supported"}
    if d["point"] > 0:
        out["evidence"] += "; direction holds but the CI includes 0"
    return out | {"verdict": "not supported"}


def analyze(root: Path, headline: str | None = None, target_acc: float | None = None,
            target_reward: float | None = None, min_seeds: int = 3, manifest: Path | None = None) -> dict:
    root = Path(root)
    arms = ar.discover(root)
    raw = {a: ar.arm_summary(runs, None, None) for a, runs in arms.items()}
    a2 = pick_a2(raw)
    tg = ar.targets(arms[a2], target_acc, target_reward) if a2 else {}
    ta, tr = tg.get("acc", {}).get("value"), tg.get("reward", {}).get("value")
    summaries = {a: ar.arm_summary(runs, ta, tr) for a, runs in arms.items()}
    head, how = pick_headline(summaries, headline)
    for a, s in summaries.items():
        if a2 and a != a2:
            s["acc_diff_vs_a2"] = ar.paired_acc_diff(arms[a], arms[a2])
    source = str(root / "summary.json")
    manifest = manifest or root.parent / "jobs.txt"
    out = {"root": str(root), "a2_arm": a2, "headline_arm": head, "headline_choice": how, "targets": tg,
           "gpu_warning": ar.gpu_consistency(summaries),
           "not_started": ar.manifest_missing(root, manifest), "arms": summaries,
           "claims": {"E1-a": claim_e1a(arms, summaries, a2, head, min_seeds, tg, source),
                      "E1-b": claim_e1b(arms, summaries, a2, source)}}
    out["sweep"] = sweep_table(summaries)
    root.mkdir(parents=True, exist_ok=True)
    (root / "summary.json").write_text(json.dumps(out, indent=1, default=str) + "\n")
    (root / "summary.md").write_text(render_md(out))
    plot(arms, summaries, a2, root)
    return out


def sweep_table(summaries: dict) -> dict:
    """{k: {correction: final pooled accuracy}} over the 2-GPU async cells, plus A2 at k = 0."""
    t: dict = {}
    for s in summaries.values():
        if s["config"]["k"] is None or (s["config"]["rollout_gpus"] or 1) != 1 or not s["pooled_acc"]:
            continue
        t.setdefault(s["config"]["k"], {})[s["config"]["correction"]] = s["pooled_acc"]["point"]
    return dict(sorted(t.items()))


def render_md(out: dict) -> str:
    S = out["arms"]
    L = [f"# M3: async arms vs A2 on MATH, `{out['root']}`", ""]
    L += ["## Status", ""]
    for a, s in S.items():
        for m in s["runs"]:
            state = "finished" if m["finished"] else f"UNFINISHED ({m['steps_done']}/{m['max_steps']} steps)"
            if m["resumes"]:
                state += f", resumed {m['resumes']}x" + (f" ({m['lost_s']:.0f} s of work redone)" if m["lost_s"] else "")
            extra = ""
            if m["missing"]:
                extra += " missing: " + "; ".join(m["missing"])
            if m["warnings"]:
                extra += " warnings: " + "; ".join(m["warnings"])
            L.append(f"- {a}/seed {m['seed']}: {state}.{extra}")
    for x in out["not_started"]:
        L.append(f"- not started: {x}")
    if out["gpu_warning"]:
        L.append(f"- **{out['gpu_warning']}**")
    L.append("")
    L += ["## Targets", ""]
    for k, t in out["targets"].items():
        L.append(f"- {k}: {t['value']:.4f} ({t['source']})" + (f" **{t['warning']}**" if t.get("warning") else ""))
    L += ["", f"A2 arm: `{out['a2_arm']}`. Headline async arm: `{out['headline_arm']}` ({out['headline_choice']}).", ""]
    L += ["## Learning", "", "Accuracy: MATH-500 strict, final checkpoint, seeds pooled, 95% bootstrap CI over problems. "
          "Diff vs A2: paired bootstrap. Time to target: training wall clock (hours), mean over seeds that reached it.", "",
          "| arm | k | corr | seeds | final acc % | vs A2 (pts) | to target acc: h | GPU-h | reached | to target reward: h | reward last 10 |",
          "|---|---|---|---|---|---|---|---|---|---|---|"]
    for a, s in S.items():
        c, t, tr = s["config"], s["ttt_acc"], s["ttt_reward"]
        L.append(f"| {a} | {c['k']} | {c['correction']} | {s['n_finished']}/{s['n_runs']} | {ar.fmt_ci(s['pooled_acc'])} | "
                 f"{ar.fmt_ci(s.get('acc_diff_vs_a2'), unit='')} | {ar.fmt_ms(t['wall_s'], 1 / 3600, 2)} | "
                 f"{ar.fmt_ms(t['gpu_h'], 1, 2)} | {t['reached']}/{t['of']} | {ar.fmt_ms(tr['wall_s'], 1 / 3600, 2)} | "
                 f"{ar.fmt_ms(s['metrics']['reward_final'], 1, 3)} |")
    L += ["", "## Speed and utilization", "",
          "| arm | median step s | wait s | train s | sync s | samples/s | tokens/s per rollout GPU | steps/h | trainer idle | rollout blocked (upper bound on idle) |",
          "|---|---|---|---|---|---|---|---|---|---|"]
    for a, s in S.items():
        m = s["metrics"]
        L.append(f"| {a} | {ar.fmt_ms(m['step_s_median'])} | {ar.fmt_ms(m['wait_s_mean'])} | {ar.fmt_ms(m['train_s_mean'])} | "
                 f"{ar.fmt_ms(m['sync_s_mean'], 1, 3)} | {ar.fmt_ms(m['samples_per_s'], 1, 2)} | "
                 f"{ar.fmt_ms(m['tokens_per_s_per_rollout_gpu'], 1, 0)} | {ar.fmt_ms(m['steps_per_hour'])} | "
                 f"{ar.fmt_ms(m['trainer_idle_frac'], 1, 3)} | {ar.fmt_ms(m['rollout_blocked_frac'], 1, 3)} |")
    L += ["", "## Off-policy health", "",
          "| arm | staleness mean | histogram (versions behind: groups) | dropped-stale rate | sampler KL est | masked token frac | mean IS weight |",
          "|---|---|---|---|---|---|---|"]
    for a, s in S.items():
        m = s["metrics"]
        h = ", ".join(f"{k}: {v}" for k, v in s["staleness_hist"].items()) or "n/a (no summary.json yet)"
        L.append(f"| {a} | {ar.fmt_ms(s['staleness_mean'], 1, 2)} | {h} | {ar.fmt_ms(s['dropped_rate'], 1, 4)} | "
                 f"{ar.fmt_ms(m['sampler_kl_mean'], 1, 4)} | {ar.fmt_ms(m['is_masked_frac_mean'], 1, 4)} | "
                 f"{ar.fmt_ms(m['is_weight_mean'], 1, 3)} |")
    if out["sweep"]:
        corrs = sorted({c for row in out["sweep"].values() for c in row})
        L += ["", "## Staleness x correction: final accuracy %", "", "| k | " + " | ".join(corrs) + " |",
              "|---" * (len(corrs) + 1) + "|"]
        for k, row in out["sweep"].items():
            L.append(f"| {k} | " + " | ".join(f"{100 * row[c]:.1f}" if c in row else "-" for c in corrs) + " |")
        L.append("\nSweep cells are 1 seed unless the seeds column says otherwise.")
    L += ["", "## Claims", ""]
    for name, c in out["claims"].items():
        L += [f"### {name}", "", f"> {c['statement']}", "", f"**Verdict: {c['verdict']}.**", "", c["evidence"] or "(no evidence yet)", ""]
    return "\n".join(L) + "\n"


def plot(arms: dict, summaries: dict, a2: str | None, root: Path) -> None:
    try:
        import matplotlib

        matplotlib.use("Agg")
        import matplotlib.pyplot as plt
    except ImportError:
        return
    if not arms:
        return
    ks = sorted({s["config"]["k"] for s in summaries.values() if (s["config"]["k"] or 0) >= 1}) or [0]
    rows = [("reward vs step", "step", "reward"), ("reward vs wall clock", "wall_h", "reward"),
            ("held-out vs wall clock", "wall_h", "acc"), ("held-out vs samples", "samples", "acc")]
    fig, axes = plt.subplots(len(rows), len(ks), figsize=(3.6 * len(ks), 2.6 * len(rows)), squeeze=False)

    def series(run, kind, xk):
        if kind == "reward":
            ma = ar.reward_ma(run, 5) if len(run.steps) >= 5 else np.array([s["metrics"].get("reward_mean") for s in run.steps], float)
            x = {"step": [s["step"] for s in run.steps], "wall_h": ar.wall_clock(run) / 3600}[xk]
            return np.asarray(x), ma
        pts = [p for p in ar.eval_curve(run) if p["wall_s"] is not None]
        x = {"wall_h": [p["wall_s"] / 3600 for p in pts], "samples": [p["samples"] for p in pts]}[xk]
        return np.asarray(x), np.asarray([p["strict"] for p in pts])

    for j, k in enumerate(ks):
        for i, (title, xk, kind) in enumerate(rows):
            ax = axes[i, j]
            drawn = []
            if a2:
                drawn.append((a2, ar.A2_COLOR))
            drawn += [(a, ar.CORRECTION_COLORS.get(summaries[a]["config"]["correction"], ar.COLORS[6]))
                      for a in summaries if summaries[a]["config"]["k"] == k and a != a2
                      and (summaries[a]["config"]["rollout_gpus"] or 1) == 1]
            for a, col in drawn:
                for n, run in enumerate(arms[a]):
                    if not run.steps:
                        continue
                    x, y = series(run, kind, xk)
                    if len(x):
                        ax.plot(x, y, color=col, lw=1.5, alpha=0.85, marker="o" if kind == "acc" else None, ms=3,
                                label=(a if n == 0 else None))
            if i == 0:
                ax.set_title(f"k = {k}", fontsize=10)
            if j == 0:
                ax.set_ylabel(title, fontsize=8)
            ax.set_xlabel({"step": "step", "wall_h": "training wall clock (h)", "samples": "samples consumed"}[xk], fontsize=8)
            ax.grid(alpha=0.25)
            ax.tick_params(labelsize=7)
            if i == 0:
                ax.legend(fontsize=6, frameon=False)
    fig.suptitle("A2 (gray) vs async arms, colored by correction", fontsize=10)
    fig.tight_layout()
    fig.savefig(root / "curves.png", dpi=130)
    plt.close(fig)

    # staleness histograms, one bar group per arm
    with_h = [(a, s["staleness_hist"]) for a, s in summaries.items() if s["staleness_hist"]]
    if with_h:
        fig, axes = plt.subplots(1, len(with_h), figsize=(2.4 * len(with_h), 2.4), squeeze=False, sharey=True)
        for ax, (a, h) in zip(axes[0], with_h, strict=False):
            tot = sum(h.values())
            col = ar.A2_COLOR if a == a2 else ar.CORRECTION_COLORS.get(summaries[a]["config"]["correction"], ar.COLORS[6])
            ax.bar(list(h), [v / tot for v in h.values()], color=col, width=0.8)
            ax.set_title(a, fontsize=8)
            ax.set_xlabel("versions behind", fontsize=7)
            ax.tick_params(labelsize=7)
        axes[0][0].set_ylabel("share of consumed groups", fontsize=8)
        fig.tight_layout()
        fig.savefig(root / "staleness.png", dpi=130)
        plt.close(fig)

    # sampler-vs-trainer mismatch over training, by correction, one column per k
    allk = sorted({s["config"]["k"] for s in summaries.values() if s["config"]["k"] is not None})
    if not allk:
        return
    fig, axes = plt.subplots(2, len(allk), figsize=(3.4 * len(allk), 5), squeeze=False)
    for j, k in enumerate(allk):
        for a, s in summaries.items():
            if s["config"]["k"] != k:
                continue
            col = ar.A2_COLOR if a == a2 else ar.CORRECTION_COLORS.get(s["config"]["correction"], ar.COLORS[6])
            for n, run in enumerate(arms[a]):
                st = [x["step"] for x in run.steps]
                for i, key in enumerate(("sampler_kl_est", "is_masked_frac")):
                    axes[i, j].plot(st, [x["metrics"].get(key, np.nan) for x in run.steps], color=col, lw=1.2,
                                    alpha=0.85, label=a if n == 0 and i == 0 else None)
        axes[0, j].set_title(f"k = {k}", fontsize=10)
        axes[0, j].legend(fontsize=6, frameon=False)
        for i, lab in enumerate(("sampler KL estimate", "masked token fraction")):
            axes[i, j].set_xlabel("step", fontsize=8)
            axes[i, j].grid(alpha=0.25)
            axes[i, j].tick_params(labelsize=7)
            if j == 0:
                axes[i, j].set_ylabel(lab, fontsize=8)
    fig.tight_layout()
    fig.savefig(root / "mismatch.png", dpi=130)
    plt.close(fig)


def main(argv=None) -> None:
    p = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument("root")
    p.add_argument("--headline", default=None, help="arm directory name of the headline async arm")
    p.add_argument("--target-acc", type=float, default=None, help="frozen MATH-500 target (fraction)")
    p.add_argument("--target-reward", type=float, default=None)
    p.add_argument("--min-seeds", type=int, default=3)
    p.add_argument("--manifest", default=None, help="default: <root>/../jobs.txt")
    a = p.parse_args(argv)
    out = analyze(Path(a.root), a.headline, a.target_acc, a.target_reward, a.min_seeds,
                  Path(a.manifest) if a.manifest else None)
    print((Path(a.root) / "summary.md").read_text())
    for k, c in out["claims"].items():
        print(f"{k}: {c['verdict']}")


if __name__ == "__main__":
    main()

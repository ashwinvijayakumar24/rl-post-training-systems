"""M4 analysis: rollout scaling (A5), sync method end-to-end (A6), in-flight swap (A7).

Reads the M4 run directories (``results/m4/<gpu>``, from ``scripts/run_m4.sh``) together
with the M3 reference arms on the same GPU type (``results/m3/<gpu>``): A2 on 2 GPUs and
the headline async arm, which is also the "packed sync" A6 cell and the "pause-keep" A7
cell. Run layout and every metric definition: ``pts/analysis/async_runs.py``.

Arms are identified by their resolved config (run.json), not by directory name:

- **A5** = ``async.k >= 1`` and ``async.rollout_gpus >= 2`` (4 GPUs: 1 trainer + 3 rollout);
- **A2 on 4 GPUs** = ``async.k == 0`` and ``async.rollout_gpus >= 2``;
- **A6** = one rollout GPU, the headline's k, varying ``sync.method``
  (unpacked | packed | adapter); the adapter arm necessarily trains a LoRA policy, so its
  learning curve differs from the full-weight arms for that reason too;
- **A7** = one rollout GPU, the headline's k: full weights with ``sync.pause_mode`` keep
  (the headline: in-flight requests continue on new weights) vs wait (drain in-flight
  requests, then swap), and the LoRA adapter arm (in-flight requests finish on the
  adapter they started with).

Outputs in the M4 root: ``summary.json`` (with top-level ``claims``), ``summary.md``,
``scaling.png``.

Comparisons:

- Scaling: time and GPU-hours to the target accuracy for A2/async on 2 and 4 GPUs;
  speedup of A5 over A2 on 4 GPUs (docs/DESIGN.md 4.4) and over the 2-GPU headline; rollout
  scaling efficiency = (A5 tokens/s / headline tokens/s) / (A5 rollout GPUs / headline
  rollout GPUs). With one trainer GPU the trainer caps throughput (docs/DECISIONS.md D9:
  training 48 s vs generation 36 s per step on L40S), so efficiency well below 1 is the
  expected result, not a bug.
- **E1-c (end-to-end)**: the pre-registered E1-c thresholds (>= 10x bucketed vs
  per-tensor; >= 10x adapter vs bucketed) applied to the median per-step ``sync_s``
  inside training (A6 arms). The micro-benchmark verdict ("E1-c") is recomputed from
  ``results/m2_sync*/`` exactly as ``pts.analysis.m2_sync`` does and copied here.
- A7: step time, trainer idle, sync/pause time, staleness and final accuracy of keep vs
  wait vs adapter; paired accuracy difference keep - wait.

    python -m pts.analysis.m4_scaling results/m4/h100 --m3 results/m3/h100 --headline k2_mis
"""
from __future__ import annotations

import argparse
import json
from pathlib import Path

from pts.analysis import async_runs as ar
from pts.analysis import m2_sync
from pts.analysis.m3_async import pick_a2, pick_headline

E1C_E2E_STATEMENT = ("E1-c measured inside training (A6): bucketed sync cuts per-step full-weight sync time by "
                     ">= 10x vs per-tensor; adapter-only sync is >= 10x cheaper again.")


def classify(summaries: dict, head: str | None) -> dict:
    """Assign arms to A5 / A2-on-4-GPUs / A6 / A7 roles. A6 and A7 arms must match the
    headline's k and correction, so the sync or swap method is the only difference."""
    roles: dict = {"a5": [], "a2_4gpu": [], "a6": {}, "a7": {}}
    hc = summaries[head]["config"] if head else None
    if head:
        roles["a6"]["packed"] = roles["a7"]["keep"] = head
    for a, s in summaries.items():
        c = s["config"]
        if (c["rollout_gpus"] or 1) >= 2:
            roles["a5" if (c["k"] or 0) >= 1 else "a2_4gpu"].append(a)
            continue
        if hc is None or a == head or c["k"] != hc["k"] or c["correction"] != hc["correction"]:
            continue
        if c["sync_method"] == "adapter":
            roles["a6"]["adapter"] = roles["a7"]["finish_on_old_adapter"] = a
        elif c["sync_method"] == "unpacked":
            roles["a6"]["unpacked"] = a
        elif c["sync_method"] == "packed" and c["pause_mode"] == "wait":
            roles["a7"]["wait"] = a
    return roles


def _ttt(s: dict) -> list[float]:
    return [m["ttt_acc"]["wall_s"] for m in s["runs"] if m.get("ttt_acc")]


def speedup(arms_s: dict, num: str | None, den: str | None) -> dict | None:
    if not num or not den:
        return None
    a, b = _ttt(arms_s[num]), _ttt(arms_s[den])
    return ar.ratio_ci(a, b) if a and b else None


def claim_e1c_e2e(summaries: dict, roles: dict, runs: dict, source: str) -> dict:
    base = {"statement": E1C_E2E_STATEMENT, "source": source}
    a6 = roles["a6"]
    need = [m for m in ("unpacked", "packed", "adapter") if m not in a6]
    if need:
        return base | {"verdict": f"pending: no A6 arm for sync {', '.join(need)}", "evidence": ""}
    unf = [f"{r.arm}/{r.seed_dir}" for m in a6.values() for r in runs[m] if not r.finished]
    med = {m: summaries[a]["metrics"]["sync_s_median"] for m, a in a6.items()}
    if any(v is None for v in med.values()):
        return base | {"verdict": "pending: A6 arms have no steps yet", "evidence": ""}
    t = {m: v["mean"] for m, v in med.items()}
    r1, r2 = t["unpacked"] / t["packed"], t["packed"] / t["adapter"]
    ev = (f"median per-step sync: per-tensor {1000 * t['unpacked']:.0f} ms, bucketed {1000 * t['packed']:.0f} ms "
          f"({r1:.2f}x), adapter {1000 * t['adapter']:.0f} ms ({r2:.2f}x vs bucketed); need >= 10x each")
    out = base | {"evidence": ev, "bucketed_speedup": r1, "adapter_speedup": r2, "arms": a6}
    if unf:
        return out | {"verdict": f"pending: {len(unf)} run(s) unfinished ({', '.join(unf)})"}
    return out | {"verdict": "supported" if m2_sync.meets(r1, m2_sync.CLAIM_RATIO) and m2_sync.meets(r2, m2_sync.CLAIM_RATIO) else "not supported"}


def analyze(root: Path, m3_root: Path, headline: str | None = None, target_acc: float | None = None,
            results: Path = Path("results"), manifest: Path | None = None,
            target_reward: float | None = None) -> dict:
    root, m3_root = Path(root), Path(m3_root)
    runs = {f"m3:{a}": r for a, r in ar.discover(m3_root).items()}
    runs.update(ar.discover(root))
    raw = {a: ar.arm_summary(r, None, None) for a, r in runs.items()}
    a2 = pick_a2({a: s for a, s in raw.items() if a.startswith("m3:")})
    tg = ar.targets(runs[a2], target_acc, target_reward) if a2 else {}
    ta = tg.get("acc", {}).get("value")
    summaries = {a: ar.arm_summary(r, ta, None) for a, r in runs.items()}
    head, how = pick_headline({a: s for a, s in summaries.items() if a.startswith("m3:")},
                              f"m3:{headline}" if headline else None)
    roles = classify(summaries, head)
    a5 = roles["a5"][0] if roles["a5"] else None
    a24 = roles["a2_4gpu"][0] if roles["a2_4gpu"] else None
    scaling = {"a2_2gpu": a2, "async_2gpu": head, "a2_4gpu": a24, "a5_async_4gpu": a5,
               "a5_vs_a2_4gpu": speedup(summaries, a24, a5), "a5_vs_async_2gpu": speedup(summaries, head, a5),
               "a2_4gpu_vs_a2_2gpu": speedup(summaries, a2, a24), "async_2gpu_vs_a2_2gpu": speedup(summaries, a2, head)}
    if a5 and head:
        t5 = summaries[a5]["metrics"]["tokens_per_s"]
        th = summaries[head]["metrics"]["tokens_per_s"]
        if t5 and th:
            g = (summaries[a5]["config"]["rollout_gpus"] or 1) / (summaries[head]["config"]["rollout_gpus"] or 1)
            scaling["rollout_scaling_efficiency"] = t5["mean"] / th["mean"] / g
    a7 = dict(roles["a7"])
    if "keep" in a7 and "wait" in a7:
        a7["keep_minus_wait_acc"] = ar.paired_acc_diff(runs[a7["keep"]], runs[a7["wait"]])
    sync_rows = [m2_sync.load_row(f) for f in m2_sync.find_sync_files(Path(results))]
    source = str(root / "summary.json")
    out = {"root": str(root), "m3_root": str(m3_root), "headline_arm": head, "headline_choice": how, "targets": tg,
           "gpu_warning": ar.gpu_consistency({a: s for a, s in summaries.items()
                                              if a in {a2, head, a5, a24, *roles['a6'].values(), *roles['a7'].values()}}),
           "not_started": ar.manifest_missing(root, manifest or root.parent / "jobs.txt"),
           "roles": roles, "scaling": scaling, "a7": a7, "arms": summaries,
           "claims": {"E1-c": m2_sync.e1c_verdict(sync_rows, str(Path(results) / "m2_sync" / "summary.json")),
                      "E1-c (end-to-end)": claim_e1c_e2e(summaries, roles, runs, source)}}
    out["claims"]["E1-c"].pop("per_pair", None)
    root.mkdir(parents=True, exist_ok=True)
    (root / "summary.json").write_text(json.dumps(out, indent=1, default=str) + "\n")
    (root / "summary.md").write_text(render_md(out))
    plot(out, root)
    return out


def _sp(d: dict | None) -> str:
    if not d:
        return "-"
    return f"{d['point']:.2f}x" + (f" [{d['lo']:.2f}, {d['hi']:.2f}]" if d.get("lo") is not None else "")


def render_md(out: dict) -> str:
    S = out["arms"]
    L = [f"# M4: scaling, sync method, in-flight swap, `{out['root']}`", "",
         f"Reference arms from `{out['m3_root']}` are prefixed `m3:`. Headline: `{out['headline_arm']}` "
         f"({out['headline_choice']}).", "", "## Status", ""]
    for a, s in S.items():
        for m in s["runs"]:
            state = "finished" if m["finished"] else f"UNFINISHED ({m['steps_done']}/{m['max_steps']} steps)"
            if m["resumes"]:
                state += f", resumed {m['resumes']}x" + (f" ({m['lost_s']:.0f} s of work redone)" if m["lost_s"] else "")
            miss = (" missing: " + "; ".join(m["missing"])) if m["missing"] else ""
            L.append(f"- {a}/seed {m['seed']}: {state}.{miss}")
    for x in out["not_started"]:
        L.append(f"- not started: {x}")
    if out["gpu_warning"]:
        L.append(f"- **{out['gpu_warning']}**")
    for k, t in out["targets"].items():
        L.append(f"- target {k}: {t['value']:.4f} ({t['source']})")
    L += ["", "## All arms", "",
          "| arm | GPUs | k | sync | pause | seeds | final acc % | to target h | GPU-h to target | step s | sync s (median) | tokens/s | per rollout GPU | trainer idle | staleness |",
          "|---|---|---|---|---|---|---|---|---|---|---|---|---|---|---|"]
    for a, s in S.items():
        c, m = s["config"], s["metrics"]
        L.append(f"| {a} | {c['n_gpus']} | {c['k']} | {c['sync_method']} | {c['pause_mode']} | {s['n_finished']}/{s['n_runs']} | "
                 f"{ar.fmt_ci(s['pooled_acc'])} | {ar.fmt_ms(s['ttt_acc']['wall_s'], 1 / 3600, 2)} | "
                 f"{ar.fmt_ms(s['ttt_acc']['gpu_h'], 1, 2)} | {ar.fmt_ms(m['step_s_median'])} | "
                 f"{ar.fmt_ms(m['sync_s_median'], 1, 3)} | {ar.fmt_ms(m['tokens_per_s'], 1, 0)} | "
                 f"{ar.fmt_ms(m['tokens_per_s_per_rollout_gpu'], 1, 0)} | {ar.fmt_ms(m['trainer_idle_frac'], 1, 3)} | "
                 f"{ar.fmt_ms(s['staleness_mean'], 1, 2)} |")
    sc = out["scaling"]
    L += ["", "## A5: rollout scaling", "",
          f"- A5 vs A2 on 4 GPUs (time to target): {_sp(sc['a5_vs_a2_4gpu'])}",
          f"- A5 vs headline async on 2 GPUs: {_sp(sc['a5_vs_async_2gpu'])}",
          f"- A2 4 GPUs vs A2 2 GPUs: {_sp(sc['a2_4gpu_vs_a2_2gpu'])}",
          f"- headline async vs A2, both 2 GPUs: {_sp(sc['async_2gpu_vs_a2_2gpu'])}",
          f"- rollout scaling efficiency: {sc.get('rollout_scaling_efficiency', float('nan')):.2f} "
          "(1.0 = tokens/s grows with rollout GPUs; the single trainer GPU caps it)", ""]
    a7 = out["a7"]
    L += ["## A7: in-flight swap", "", f"Arms: {', '.join(f'{k} = `{v}`' for k, v in a7.items() if isinstance(v, str)) or 'none yet'}."]
    if a7.get("keep_minus_wait_acc"):
        d = a7["keep_minus_wait_acc"]
        L.append(f"Accuracy keep - wait: {100 * d['point']:+.1f} pts [{100 * d['lo']:+.1f}, {100 * d['hi']:+.1f}].")
    L.append("The trainer records only the first token's policy version, so the share of tokens generated after a "
             "mid-sequence swap is not measured (gap: per-token version spans).")
    L += ["", "## Claims", ""]
    for name, c in out["claims"].items():
        L += [f"### {name}", "", f"> {c['statement']}", "", f"**Verdict: {c['verdict']}.**", "", c["evidence"] or "(no evidence yet)", ""]
    return "\n".join(L) + "\n"


def plot(out: dict, root: Path) -> None:
    try:
        import matplotlib

        matplotlib.use("Agg")
        import matplotlib.pyplot as plt
    except ImportError:
        return
    S = out["arms"]
    arms = [a for a in S if S[a]["metrics"]["step_s_median"]]
    if not arms:
        return
    panels = [("time to target (h)", lambda s: (s["ttt_acc"]["wall_s"] or {}).get("mean", 0) / 3600),
              ("GPU-hours to target", lambda s: (s["ttt_acc"]["gpu_h"] or {}).get("mean", 0)),
              ("generated tokens/s", lambda s: s["metrics"]["tokens_per_s"]["mean"]),
              ("median sync s per step", lambda s: s["metrics"]["sync_s_median"]["mean"])]
    fig, axes = plt.subplots(1, len(panels), figsize=(4 * len(panels), 0.45 * len(arms) + 1.6), squeeze=False)
    for ax, (title, fn) in zip(axes[0], panels, strict=False):
        vals = [fn(S[a]) for a in arms]
        cols = [ar.COLORS[0] if S[a]["config"]["n_gpus"] <= 2 else ar.COLORS[1] for a in arms]
        ax.barh(range(len(arms)), vals, color=cols, height=0.7)
        ax.set_yticks(range(len(arms)), arms if ax is axes[0][0] else [""] * len(arms), fontsize=7)
        ax.set_title(title, fontsize=9)
        ax.invert_yaxis()
        ax.grid(axis="x", alpha=0.25)
        ax.tick_params(labelsize=7)
    fig.suptitle("Blue: 2 GPUs, orange: 4 GPUs (0 = not reached / no data)", fontsize=9)
    fig.tight_layout()
    fig.savefig(root / "scaling.png", dpi=130)
    plt.close(fig)


def main(argv=None) -> None:
    p = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument("root")
    p.add_argument("--m3", required=True, help="M3 root on the same GPU type, e.g. results/m3/h100")
    p.add_argument("--headline", default=None, help="headline arm directory name in the M3 root")
    p.add_argument("--target-acc", type=float, default=ar.D14_TARGET_ACC,
                   help="frozen MATH-500 accuracy target (default: docs/DECISIONS.md D14). Without it the "
                        "derived target sits below the base model and every time to target is 0")
    p.add_argument("--target-reward", type=float, default=ar.D14_TARGET_REWARD,
                   help="frozen reward target (default: docs/DECISIONS.md D14)")
    p.add_argument("--results", default="results", help="where results/m2_sync*/ live")
    p.add_argument("--manifest", default=None)
    a = p.parse_args(argv)
    out = analyze(Path(a.root), Path(a.m3), a.headline, a.target_acc, Path(a.results),
                  Path(a.manifest) if a.manifest else None, a.target_reward)
    print((Path(a.root) / "summary.md").read_text())
    for k, c in out["claims"].items():
        print(f"{k}: {c['verdict']}")


if __name__ == "__main__":
    main()

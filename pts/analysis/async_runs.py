"""Shared loading and metrics for Extension 1 run directories (M2-M4 analyses).

A run directory is what ``pts.train.grpo_async`` writes:

    <root>/<arm>/seed<s>/
        run.json       header: resolved config, env (GPU names), status when finished
        trace.jsonl    one line per optimizer step: step, wait_s, train_s, sync_s, total_s,
                       elapsed_s, wall_unix, metrics{reward_mean, n_tokens, staleness_mean,
                       staleness_max, sampler_kl_est, is_masked_frac, is_weight_mean,
                       dropped_stale_total, admitted_total, admission_blocked_total_s, sync{...}}
        summary.json   after training: busy, trainer_idle_frac, queue (QueueStats incl.
                       staleness_hist), controller (ControllerStats), evals
        eval_base.json, eval_step<N>.json   MATH-500 greedy: strict, lenient, format, n,
                       per_item [{id, strict, lenient, format}]

Every reader here tolerates missing files and a truncated last trace line (a job killed
mid-write), and records what is missing instead of raising.

Definitions used by every Extension 1 analysis (docs/DESIGN.md 4.4):

- **Training wall clock at step s** = the sum of ``total_s`` over steps 1..s (wait for
  data + train + weight push). It excludes checkpoint saving for held-out evaluation,
  which every arm does at the same steps and which is not part of the system being
  compared; it also stays correct if a run was resumed and ``elapsed_s`` restarted.
  ``elapsed_s`` is reported alongside.
- **GPU-hours** = training wall clock x GPUs in the run (1 trainer + ``async.rollout_gpus``).
- **Time to target accuracy**: the training wall clock at the first held-out checkpoint
  (``eval.at_steps``, plus the base model at step 0 and time 0) whose MATH-500 strict
  accuracy is >= the target. Checkpoint resolution, no interpolation. The target is
  90% of A2's final accuracy (mean over A2 seeds), fixed before the main runs; pass it
  explicitly once it is frozen.
- **Time to target reward**: docs/DESIGN.md defines a target only for accuracy; the same rule
  is applied to training reward: target = 90% of A2's final reward (mean of its last
  ``REWARD_WINDOW`` steps, averaged over seeds), and the time is the training wall clock
  at the first step whose trailing ``REWARD_WINDOW``-step mean reward is >= the target.
- **Throughput**: completions (samples) per second consumed by the trainer, generated
  tokens (loss-masked completion tokens, ``n_tokens``) per second, per rollout GPU, and
  optimizer steps per hour, all over the training wall clock.
- **Trainer idle fraction** = sum(wait_s) / training wall clock (the trainer waiting for
  a batch).
- **Rollout idle fraction (proxy)** = ``admission_blocked_total_s`` / ``elapsed_s``: the
  share of time the controller could not start new work (admission bound or per-engine
  cap). Engines may still be finishing in-flight groups then, so this is an UPPER
  bound on true engine idle time; the trainer records no per-engine busy spans.
- **Staleness histogram**: ``summary.queue.staleness_hist`` (versions behind, per
  consumed group). Unfinished runs have no summary; then only the per-step mean and max
  from the trace are available, and the output says so.
- **Dropped-stale rate** = dropped / (dropped + consumed groups), consumed = steps x B.
- **Sampler-trainer mismatch**: ``sampler_kl_est`` per step, the per-token mean of
  (behavior log-prob - trainer log-prob), an estimate of KL(mu || pi); plus the masked
  token fraction and mean importance weight of the correction.
"""
from __future__ import annotations

import json
import re
from dataclasses import dataclass, field
from pathlib import Path

import numpy as np

from pts.eval.bootstrap import bootstrap_ci, paired_diff_ci

REWARD_WINDOW = 10
TARGET_FRAC = 0.9
# docs/DECISIONS.md D14: the E1-a targets for 3B on MATH-500, frozen before the main runs. The
# derived rule (TARGET_FRAC x A2's final accuracy) falls below the base model there.
D14_TARGET_ACC = 0.493
D14_TARGET_REWARD = 0.558
N_BOOT = 10000

# Categorical colors in fixed order (dataviz reference palette); entities keep their color.
COLORS = ["#257de0", "#f47230", "#00b894", "#f2a600", "#ee7fac", "#008a17", "#6a4ce2", "#ec4647"]
CORRECTION_COLORS = {"none": COLORS[1], "tis": COLORS[3], "mis": COLORS[0], "seq_mis": COLORS[2],
                     "seq_tis": COLORS[4]}
A2_COLOR = "#666666"


@dataclass
class Run:
    path: Path
    arm: str
    seed_dir: str
    header: dict | None = None
    steps: list[dict] = field(default_factory=list)
    summary: dict | None = None
    evals: dict[int, dict] = field(default_factory=dict)  # step -> eval json (0 = base)
    missing: list[str] = field(default_factory=list)
    warnings: list[str] = field(default_factory=list)

    @property
    def cfg(self) -> dict:
        return (self.header or {}).get("config", {})

    def c(self, dotted: str, default=None):
        node = self.cfg
        for part in dotted.split("."):
            if not isinstance(node, dict) or part not in node:
                return default
            node = node[part]
        return node

    @property
    def finished(self) -> bool:
        return (self.header or {}).get("status") == "completed"

    @property
    def n_gpus(self) -> int:
        if self.c("async.shared_gpu", False):
            return 1  # the one rollout server shares the trainer's GPU
        return 1 + int(self.c("async.rollout_gpus", 1))

    @property
    def gpu_name(self) -> str | None:
        gpus = (self.header or {}).get("env", {}).get("gpus") or []
        return gpus[0].get("name") if gpus else None

    @property
    def seed(self):
        return self.c("seed", self.seed_dir)


def _read_jsonl_tolerant(path: Path, warnings: list[str]) -> list[dict]:
    out = []
    lines = path.read_text().splitlines()
    for i, line in enumerate(lines):
        if not line.strip():
            continue
        try:
            out.append(json.loads(line))
        except json.JSONDecodeError:
            warnings.append(f"{path.name}: unparsable line {i + 1} of {len(lines)} skipped (truncated write?)")
    return out


def load_run(d: Path) -> Run:
    d = Path(d)
    r = Run(path=d, arm=d.parent.name, seed_dir=d.name)
    if (d / "run.json").exists():
        try:
            r.header = json.loads((d / "run.json").read_text())
        except json.JSONDecodeError:
            r.missing.append("run.json (unparsable)")
    else:
        r.missing.append("run.json (job not started?)")
    if (d / "trace.jsonl").exists():
        raw = _read_jsonl_tolerant(d / "trace.jsonl", r.warnings)
        by_step: dict[int, dict] = {}
        for rec in raw:
            if "step" in rec:
                if rec["step"] in by_step:
                    r.warnings.append(f"step {rec['step']} appears twice (resumed run?); keeping the last record")
                by_step[rec["step"]] = rec
        r.steps = [by_step[s] for s in sorted(by_step)]
        if r.steps and [s["step"] for s in r.steps] != list(range(1, len(r.steps) + 1)):
            r.warnings.append("trace steps are not contiguous from 1")
    else:
        r.missing.append("trace.jsonl")
    if (d / "summary.json").exists():
        try:
            r.summary = json.loads((d / "summary.json").read_text())
        except json.JSONDecodeError:
            r.missing.append("summary.json (unparsable)")
    else:
        r.missing.append("summary.json (training not finished)")
    for f in d.glob("eval_*.json"):
        m = re.fullmatch(r"eval_(base|step(\d+))\.json", f.name)
        if not m:
            continue
        try:
            r.evals[0 if m.group(1) == "base" else int(m.group(2))] = json.loads(f.read_text())
        except json.JSONDecodeError:
            r.warnings.append(f"{f.name} unparsable")
    from pts.obs.gpu_telemetry import thermal_frac

    tf = thermal_frac([s["metrics"].get("gpus") for s in r.steps])
    if tf is not None and tf > 0.05:
        r.warnings.append(f"GPU thermal/hardware slowdown on {100 * tf:.0f}% of steps: wall-clock times "
                          "are not comparable (pts/obs/gpu_telemetry.py)")
    planned = [int(s) for s in (r.c("eval.at_steps") or [])]
    max_steps = r.c("grpo.max_steps")
    done = r.steps[-1]["step"] if r.steps else 0
    for s in planned:
        if s not in r.evals and (max_steps is None or s <= max_steps):
            why = "step not reached" if s > done else "evaluation not written yet"
            r.missing.append(f"eval_step{s}.json ({why})")
    if 0 not in r.evals:
        r.missing.append("eval_base.json")
    if r.header and r.steps and max_steps and done < max_steps and r.summary is not None:
        r.warnings.append(f"stopped at step {done} of {max_steps} (time_limit_s?): fewer prompts than other arms")
    return r


def discover(root: Path) -> dict[str, list[Run]]:
    """{arm: [runs]} for every <root>/<arm>/<seed dir>/ (a seed dir is any subdirectory)."""
    arms: dict[str, list[Run]] = {}
    root = Path(root)
    if not root.exists():
        return arms
    for arm_dir in sorted(p for p in root.iterdir() if p.is_dir()):
        seeds = sorted(p for p in arm_dir.iterdir() if p.is_dir() and p.name.startswith("seed"))
        if seeds:
            arms[arm_dir.name] = [load_run(s) for s in seeds]
    return arms


def manifest_missing(root: Path, manifest: Path) -> list[str]:
    """Run directories listed in a launch manifest (jobs.txt: job_id, job name, out dir, ...)
    under ``root`` that have no run.json yet."""
    if not manifest.exists():
        return []
    root = Path(root).resolve()
    out = []
    for line in manifest.read_text().splitlines():
        parts = line.split("\t")
        if len(parts) < 3 or line.startswith("#"):
            continue
        d = Path(parts[2])
        try:
            d.resolve().relative_to(root)
        except ValueError:
            continue
        if not (d / "run.json").exists():
            out.append(f"{parts[2]} (job {parts[0]}, {parts[1]}): no run.json")
    return out


# --------------------------------------------------------------------------- per run

def wall_clock(run: Run) -> np.ndarray:
    """Training wall clock after each step (cumulative total_s)."""
    return np.cumsum([s.get("total_s", 0.0) for s in run.steps])


def wall_at_step(run: Run, step: int) -> float | None:
    if step == 0:
        return 0.0
    w = wall_clock(run)
    idx = [i for i, s in enumerate(run.steps) if s["step"] == step]
    return float(w[idx[0]]) if idx else None


def eval_curve(run: Run) -> list[dict]:
    B, G = run.c("grpo.prompts_per_step", 0), run.c("grpo.num_generations", 0)
    out = []
    for step in sorted(run.evals):
        w = wall_at_step(run, step)
        out.append({"step": step, "strict": float(run.evals[step]["strict"]), "wall_s": w,
                    "samples": step * B * G})
    return out


def final_eval(run: Run) -> tuple[int, dict] | None:
    trained = [s for s in run.evals if s > 0]
    if not trained:
        return None
    s = max(trained)
    return s, run.evals[s]


def per_item(ev: dict) -> dict[str, float]:
    return {str(it["id"]): float(it["strict"]) for it in ev.get("per_item", [])}


def reward_ma(run: Run, window: int = REWARD_WINDOW) -> np.ndarray:
    r = np.array([s["metrics"].get("reward_mean", np.nan) for s in run.steps], dtype=float)
    if len(r) < window:
        return np.full(len(r), np.nan)
    ma = np.convolve(r, np.ones(window) / window, mode="valid")
    return np.concatenate([np.full(window - 1, np.nan), ma])


def final_reward(run: Run, window: int = REWARD_WINDOW) -> float | None:
    r = [s["metrics"].get("reward_mean") for s in run.steps[-window:]]
    r = [x for x in r if x is not None]
    return float(np.mean(r)) if r else None


def time_to_target_acc(run: Run, target: float) -> dict | None:
    for p in eval_curve(run):
        if p["strict"] >= target:
            if p["wall_s"] is None:
                return None  # checkpoint evaluated but its trace step is missing
            return {"step": p["step"], "wall_s": p["wall_s"], "gpu_h": p["wall_s"] * run.n_gpus / 3600,
                    "samples": p["samples"], "base_already_at_target": p["step"] == 0}
    return None


def time_to_target_reward(run: Run, target: float, window: int = REWARD_WINDOW) -> dict | None:
    ma = reward_ma(run, window)
    w = wall_clock(run)
    for i, v in enumerate(ma):
        if not np.isnan(v) and v >= target:
            return {"step": run.steps[i]["step"], "wall_s": float(w[i]), "gpu_h": float(w[i]) * run.n_gpus / 3600}
    return None


def staleness(run: Run) -> dict:
    out: dict = {"per_step_mean": [s["metrics"].get("staleness_mean") for s in run.steps],
                 "per_step_max": [s["metrics"].get("staleness_max") for s in run.steps]}
    hist = ((run.summary or {}).get("queue") or {}).get("staleness_hist")
    if hist:
        h = {int(k): int(v) for k, v in hist.items()}
        n = sum(h.values())
        out.update(hist=dict(sorted(h.items())), source="summary.queue.staleness_hist",
                   mean=sum(k * v for k, v in h.items()) / n, max=max(h))
    else:
        means = [x for x in out["per_step_mean"] if x is not None]
        out.update(hist=None, source="trace per-step mean only (no summary.json: run unfinished)",
                   mean=float(np.mean(means)) if means else None,
                   max=max((x for x in out["per_step_max"] if x is not None), default=None))
    B = run.c("grpo.prompts_per_step", 0)
    if run.steps:
        dropped = run.steps[-1]["metrics"].get("dropped_stale_total", 0)
        consumed = len(run.steps) * B
        out.update(dropped=dropped, consumed=consumed,
                   dropped_rate=dropped / (dropped + consumed) if dropped + consumed else None)
    return out


def run_metrics(run: Run) -> dict:
    m: dict = {"arm": run.arm, "seed": run.seed, "path": str(run.path), "finished": run.finished,
               "missing": run.missing, "warnings": run.warnings, "gpu": run.gpu_name, "n_gpus": run.n_gpus,
               "k": run.c("async.k"), "correction": run.c("loss.correction"), "policy": run.c("policy"),
               "sync_method": run.c("sync.method"), "pause_mode": run.c("sync.pause_mode"),
               "rollout_gpus": run.c("async.rollout_gpus"), "model": run.c("model"),
               "steps_done": len(run.steps), "max_steps": run.c("grpo.max_steps"),
               # preemption resumes (docs/DECISIONS.md D12): work redone after a kill is not in total_s
               "resumes": len((run.header or {}).get("resumes", [])),
               "lost_s": (run.summary or {}).get("lost_s")}
    if not run.steps:
        return m
    w = wall_clock(run)
    wall = float(w[-1])
    B, G = run.c("grpo.prompts_per_step", 0), run.c("grpo.num_generations", 0)
    S = lambda k: np.array([s.get(k, 0.0) for s in run.steps], dtype=float)
    M = lambda k: np.array([s["metrics"].get(k, np.nan) for s in run.steps], dtype=float)
    tokens = float(np.nansum(M("n_tokens")))
    elapsed = float(run.steps[-1].get("elapsed_s", wall))
    blocked = run.steps[-1]["metrics"].get("admission_blocked_total_s")
    m.update(
        wall_s=wall, elapsed_s=elapsed, gpu_h=wall * run.n_gpus / 3600,
        step_s_median=float(np.median(S("total_s"))), wait_s_mean=float(S("wait_s").mean()),
        train_s_mean=float(S("train_s").mean()), sync_s_mean=float(S("sync_s").mean()),
        sync_s_median=float(np.median(S("sync_s"))),
        samples=len(run.steps) * B * G, samples_per_s=len(run.steps) * B * G / wall if wall else None,
        tokens=tokens, tokens_per_s=tokens / wall if wall else None,
        tokens_per_s_per_rollout_gpu=tokens / wall / max(run.n_gpus - 1, 1) if wall else None,
        steps_per_hour=len(run.steps) / wall * 3600 if wall else None,
        trainer_idle_frac=float(S("wait_s").sum() / wall) if wall else None,
        rollout_blocked_frac=(blocked / elapsed) if blocked is not None and elapsed else None,
        reward_final=final_reward(run),
        sampler_kl_mean=float(np.nanmean(M("sampler_kl_est"))),
        is_masked_frac_mean=float(np.nanmean(M("is_masked_frac"))),
        is_weight_mean=float(np.nanmean(M("is_weight_mean"))),
        staleness=staleness(run),
    )
    fe = final_eval(run)
    if fe:
        m.update(final_step=fe[0], final_acc=float(fe[1]["strict"]))
    if 0 in run.evals:
        m["base_acc"] = float(run.evals[0]["strict"])
    return m


# --------------------------------------------------------------------------- per arm

def _acc(sums: np.ndarray) -> dict:
    sums = np.atleast_2d(sums)
    with np.errstate(invalid="ignore", divide="ignore"):
        v = sums[:, 0] / sums[:, 1]
    return {"strict": v if v.size > 1 else v[0]}


def item_matrix(runs: list[Run], ids: list[str] | None = None) -> tuple[list[str], np.ndarray] | None:
    """(ids, [sum of strict over seeds, number of seeds]) at each run's final checkpoint.
    Seeds are pooled as extra columns; problems are the resampling unit (as in M1)."""
    finals = [per_item(fe[1]) for r in runs if (fe := final_eval(r))]
    finals = [f for f in finals if f]
    if not finals:
        return None
    if ids is None:
        ids = sorted(set.intersection(*(set(f) for f in finals)))
    mat = np.array([[sum(f[i] for f in finals), len(finals)] for i in ids], dtype=float)
    return ids, mat


def pooled_acc_ci(runs: list[Run]) -> dict | None:
    im = item_matrix(runs)
    if im is None or not im[0]:
        return None
    return bootstrap_ci(im[1], _acc, n_boot=N_BOOT, seed=0)["strict"] | {"n_items": len(im[0]),
                                                                         "n_seeds": int(im[1][0, 1])}


def paired_acc_diff(runs_a: list[Run], runs_b: list[Run]) -> dict | None:
    """accuracy(A) - accuracy(B) with a paired bootstrap over shared problems."""
    a, b = item_matrix(runs_a), item_matrix(runs_b)
    if a is None or b is None:
        return None
    ids = sorted(set(a[0]) & set(b[0]))
    if not ids:
        return None
    _, ma = item_matrix(runs_a, ids)
    _, mb = item_matrix(runs_b, ids)
    d = paired_diff_ci(ma, mb, _acc, n_boot=N_BOOT, seed=0)["strict"]
    return d | {"n_items": len(ids)}


def ratio_ci(num: list[float], den: list[float], n_boot: int = N_BOOT, seed: int = 0) -> dict | None:
    """mean(num) / mean(den), with a percentile CI from resampling seeds within each arm.
    With one seed per arm there is no interval."""
    num, den = np.asarray(num, float), np.asarray(den, float)
    if den.mean() <= 0:
        return None  # the denominator arm was at the target from the start (time 0)
    point = float(num.mean() / den.mean())
    if len(num) < 2 or len(den) < 2:
        return {"point": point, "lo": None, "hi": None}
    rng = np.random.default_rng(seed)
    bn = num[rng.integers(0, len(num), (n_boot, len(num)))].mean(1)
    bd = den[rng.integers(0, len(den), (n_boot, len(den)))].mean(1)
    lo, hi = np.percentile(bn / bd, [2.5, 97.5])
    return {"point": point, "lo": float(lo), "hi": float(hi)}


def _ms(xs) -> dict | None:
    xs = [x for x in xs if x is not None]
    if not xs:
        return None
    return {"mean": float(np.mean(xs)), "std": float(np.std(xs)), "n": len(xs)}


def arm_summary(runs: list[Run], target_acc: float | None, target_reward: float | None) -> dict:
    per = [run_metrics(r) for r in runs]
    for r, m in zip(runs, per, strict=False):
        if target_acc is not None:
            m["ttt_acc"] = time_to_target_acc(r, target_acc)
        if target_reward is not None:
            m["ttt_reward"] = time_to_target_reward(r, target_reward)
    keys = ["wall_s", "gpu_h", "step_s_median", "wait_s_mean", "train_s_mean", "sync_s_mean", "sync_s_median",
            "samples_per_s", "tokens_per_s", "tokens_per_s_per_rollout_gpu", "steps_per_hour", "trainer_idle_frac",
            "rollout_blocked_frac", "reward_final", "sampler_kl_mean", "is_masked_frac_mean", "is_weight_mean",
            "final_acc", "base_acc"]
    out = {"seeds": [m["seed"] for m in per], "n_runs": len(runs), "n_finished": sum(r.finished for r in runs),
           "config": {k: next((m for m in per if m["k"] is not None), per[0])[k] for k in ("k", "correction", "policy", "sync_method", "pause_mode",
                                             "rollout_gpus", "model", "n_gpus")},
           "gpus": sorted({m["gpu"] for m in per if m["gpu"]}),
           "metrics": {k: _ms([m.get(k) for m in per]) for k in keys},
           "staleness_mean": _ms([m.get("staleness", {}).get("mean") for m in per]),
           "dropped_rate": _ms([m.get("staleness", {}).get("dropped_rate") for m in per]),
           "final_steps": sorted({m["final_step"] for m in per if "final_step" in m}),
           "pooled_acc": pooled_acc_ci(runs), "runs": per}
    for key in ("ttt_acc", "ttt_reward"):
        vals = [m.get(key) for m in per]
        reached = [v["wall_s"] for v in vals if v]
        out[key] = {"reached": len(reached), "of": len(per), "wall_s": _ms(reached),
                    "gpu_h": _ms([v["gpu_h"] for v in vals if v]), "step": _ms([v["step"] for v in vals if v])}
    hist: dict[int, int] = {}
    for m in per:
        for k, v in (m.get("staleness", {}).get("hist") or {}).items():
            hist[int(k)] = hist.get(int(k), 0) + v
    out["staleness_hist"] = dict(sorted(hist.items()))
    if len(out["final_steps"]) > 1:
        out.setdefault("warnings", []).append(f"seeds' final checkpoints differ: {out['final_steps']}")
    return out


def targets(a2_runs: list[Run], target_acc: float | None, target_reward: float | None) -> dict:
    """The accuracy and reward targets, and where they came from."""
    out = {}
    finals = [float(fe[1]["strict"]) for r in a2_runs if (fe := final_eval(r))]
    if target_acc is not None:
        out["acc"] = {"value": target_acc, "source": "given (frozen before the main runs)"}
    elif finals:
        out["acc"] = {"value": TARGET_FRAC * float(np.mean(finals)),
                      "source": f"{TARGET_FRAC:g} x mean A2 final accuracy over {len(finals)} seed(s), derived "
                                "here; freeze it and pass --target-acc to honour the pre-registration"}
    rewards = [x for r in a2_runs if (x := final_reward(r)) is not None]
    if target_reward is not None:
        out["reward"] = {"value": target_reward, "source": "given"}
    elif rewards:
        out["reward"] = {"value": TARGET_FRAC * float(np.mean(rewards)),
                         "source": f"{TARGET_FRAC:g} x mean A2 reward over its last {REWARD_WINDOW} steps "
                                   f"({len(rewards)} seed(s))"}
    base = [float(r.evals[0]["strict"]) for r in a2_runs if 0 in r.evals]
    if "acc" in out and base and np.mean(base) >= out["acc"]["value"]:
        out["acc"]["warning"] = (f"base model accuracy {np.mean(base):.3f} already meets the target: "
                                 "time to target is 0 for every arm and says nothing")
    return out


def gpu_consistency(arms: dict[str, dict]) -> str | None:
    names = {g for a in arms.values() for g in a.get("gpus", [])}
    if len(names) > 1:
        return f"arms ran on different GPU types {sorted(names)}: comparisons are confounded (docs/DECISIONS.md D8)"
    return None


def fmt_ci(d: dict | None, scale: float = 100, unit: str = "") -> str:
    if not d:
        return "-"
    if d.get("lo") is None:
        return f"{scale * d['point']:.1f}{unit}"
    return f"{scale * d['point']:.1f}{unit} [{scale * d['lo']:.1f}, {scale * d['hi']:.1f}]"


def fmt_ms(d: dict | None, scale: float = 1.0, digits: int = 1) -> str:
    if not d:
        return "-"
    if d["n"] == 1:
        return f"{scale * d['mean']:.{digits}f}"
    return f"{scale * d['mean']:.{digits}f} ± {scale * d['std']:.{digits}f}"

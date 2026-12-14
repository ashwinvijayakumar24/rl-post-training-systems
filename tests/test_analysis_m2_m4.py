"""Extension 1 analyses (M2-M4) on synthetic run directories with known answers.

The fake runs are written with the trainer's own pieces: ``TraceWriter`` for run.json
and trace.jsonl, ``grpo_async.DEFAULTS`` + ``load_config`` for the resolved config, and
``QueueStats`` / ``ControllerStats`` for summary.json, so a format change in the trainer
breaks these tests instead of silently breaking the analyses.
"""
from __future__ import annotations

import json
import os
import subprocess
from pathlib import Path

import pytest

from pts.analysis import async_runs as ar
from pts.analysis import m2_sync, m3_async, m4_scaling
from pts.config import load_config
from pts.obs.trace import TraceWriter
from pts.rollout.buffer import QueueStats
from pts.rollout.controller import ControllerStats
from pts.train.grpo_async import DEFAULTS

REPO = Path(__file__).resolve().parent.parent
N_ITEMS = 200
B, G = 4, 2
STEPS = 100
EVAL_STEPS = list(range(10, 101, 10))
GPU = "NVIDIA H100 80GB HBM3"
VERDICTS = ("supported", "not supported")


def linear_acc(step: int) -> float:
    """0.30 at the base model, +0.02 per 10 steps, 0.50 at step 100."""
    return 0.30 + 0.002 * step


def make_run(d: Path, *, k: int, corr: str = "mis", seed: int = 0, step_s: float = 80.0, wait_frac: float = 0.25,
             acc=linear_acc, rollout_gpus: int = 1, sync_method: str = "packed", pause_mode: str = "keep",
             policy: str = "full", sync_s: float = 0.1, steps: int = STEPS, finished: bool = True,
             staleness_hist: dict | None = None, dropped: int = 0, n_tokens: float = 1000.0,
             reward=lambda s: 0.4 + 0.002 * s, gpu: str = GPU, truncate_last_line: bool = False) -> Path:
    sets = [f"async.k={k}", f"loss.correction={corr}", f"seed={seed}", f"async.rollout_gpus={rollout_gpus}",
            f"sync.method={sync_method}", f"sync.pause_mode={pause_mode}", f"policy={policy}", "model=3b",
            f"grpo.prompts_per_step={B}", f"grpo.num_generations={G}", f"grpo.max_steps={STEPS}",
            f"eval.at_steps={EVAL_STEPS}"]
    cfg = load_config(DEFAULTS, REPO / "configs/math_async.yaml", sets)
    w = TraceWriter(d, cfg, extra={"arm": f"async_k{k}_{policy}_{sync_method}",
                                   "env": {"gpus": [{"name": gpu}] * (1 + rollout_gpus)}})
    hist = staleness_hist or {0: steps * B}
    elapsed = 0.0
    for s in range(1, steps + 1):
        elapsed += step_s + 1.0  # elapsed_s also counts checkpoint saves; the analyses use sum(total_s)
        rec = {"step": s, "wait_s": wait_frac * step_s, "train_s": (1 - wait_frac) * step_s - sync_s, "sync_s": sync_s,
               "total_s": step_s, "elapsed_s": elapsed}
        metrics = {"loss": 0.0, "reward_mean": reward(s), "n_tokens": n_tokens, "completion_len_mean": 500.0,
                   "sampler_kl_est": 0.001 * (1 + k), "is_masked_frac": 0.01 * k, "is_weight_mean": 1.0,
                   "staleness_mean": float(sum(a * b for a, b in hist.items()) / sum(hist.values())),
                   "staleness_max": max(hist), "sync": {"total_s": sync_s},
                   "dropped_stale_total": dropped if s == steps else 0, "admitted_total": s * B,
                   "admission_blocked_total_s": 0.5 * elapsed, "put_wait_total_s": 0.0, "queue_depth": 0}
        w.write_step(rec, metrics)
    if truncate_last_line:
        with (d / "trace.jsonl").open("a") as f:
            f.write('{"schema_version": 1, "step": ')
    if not finished:
        return d
    q = QueueStats(consumed_total=steps * B, dropped_stale=dropped, staleness_hist=dict(hist))
    summary = {"setup_s": 60.0, "train_s": elapsed, "steps": steps, "busy": {}, "trainer_idle_frac": wait_frac,
               "queue": vars(q), "controller": vars(ControllerStats(admitted=steps * B))}
    (d / "summary.json").write_text(json.dumps(summary, indent=1, default=str) + "\n")
    for step in [0] + EVAL_STEPS:
        n = round(acc(step) * N_ITEMS)
        items = [{"id": f"test/{i}", "strict": i < n, "lenient": i < n, "format": True} for i in range(N_ITEMS)]
        name = "base" if step == 0 else f"step{step}"
        (d / f"eval_{name}.json").write_text(json.dumps({"strict": n / N_ITEMS, "lenient": n / N_ITEMS, "format": 1.0,
                                                         "n": N_ITEMS, "seconds": 1.0, "per_item": items}) + "\n")
    w.finish("completed")
    return d


def check_claims_format(summary: dict) -> None:
    assert "claims" in summary
    for c in summary["claims"].values():
        assert set(c) >= {"verdict", "statement", "evidence", "source"}
        assert c["verdict"] in VERDICTS or c["verdict"].startswith("pending: ")


# --------------------------------------------------------------------------- per-run metrics

def test_run_metrics_known_values(tmp_path):
    d = make_run(tmp_path / "a2_k0" / "seed0", k=0, step_s=80.0, wait_frac=0.25,
                 staleness_hist={0: 100, 1: 250, 2: 50}, dropped=10)
    run = ar.load_run(d)
    assert run.finished and not run.missing
    m = ar.run_metrics(run)
    assert m["wall_s"] == pytest.approx(8000.0)  # sum of total_s, not elapsed_s (8100)
    assert m["elapsed_s"] == pytest.approx(8100.0)
    assert m["gpu_h"] == pytest.approx(8000 * 2 / 3600)
    assert m["samples_per_s"] == pytest.approx(B * G / 80)
    assert m["tokens_per_s"] == pytest.approx(1000 / 80)
    assert m["trainer_idle_frac"] == pytest.approx(0.25)
    assert m["rollout_blocked_frac"] == pytest.approx(0.5)
    assert m["staleness"]["hist"] == {0: 100, 1: 250, 2: 50}
    assert m["staleness"]["mean"] == pytest.approx(350 / 400)
    assert m["staleness"]["dropped_rate"] == pytest.approx(10 / (10 + STEPS * B))
    assert m["final_step"] == 100 and m["final_acc"] == pytest.approx(0.5)
    assert m["base_acc"] == pytest.approx(0.3)


def test_time_to_target_accuracy_and_reward(tmp_path):
    run = ar.load_run(make_run(tmp_path / "a" / "seed0", k=0, step_s=80.0))
    t = ar.time_to_target_acc(run, 0.45)  # 0.44 at step 70, 0.46 at step 80
    assert t["step"] == 80 and t["wall_s"] == pytest.approx(80 * 80.0)
    assert t["gpu_h"] == pytest.approx(80 * 80 * 2 / 3600) and t["samples"] == 80 * B * G
    assert ar.time_to_target_acc(run, 0.51) is None
    assert ar.time_to_target_acc(run, 0.30)["base_already_at_target"]
    # reward 0.4 + 0.002 s; trailing 10-step mean at step s = 0.4 + 0.002 (s - 4.5)
    tgt = ar.targets([run], None, None)
    assert tgt["reward"]["value"] == pytest.approx(0.9 * (0.4 + 0.002 * 95.5))
    assert ar.time_to_target_reward(run, tgt["reward"]["value"])["step"] == 71
    assert tgt["acc"]["value"] == pytest.approx(0.45)


def test_partial_and_missing_runs_are_reported_not_fatal(tmp_path):
    root = tmp_path / "m3" / "h100"
    make_run(root / "a2_k0" / "seed0", k=0, steps=37, finished=False, truncate_last_line=True)
    (root / "k8_mis" / "seed0").mkdir(parents=True)  # submitted, not started
    run = ar.load_run(root / "a2_k0" / "seed0")
    assert len(run.steps) == 37 and not run.finished
    assert any("unparsable line" in w for w in run.warnings)
    assert any(m.startswith("summary.json") for m in run.missing)
    assert any("eval_step40.json (step not reached)" == m for m in run.missing)
    out = m3_async.analyze(root, min_seeds=1)
    check_claims_format(out)
    assert out["claims"]["E1-a"]["verdict"].startswith("pending")
    assert out["claims"]["E1-b"]["verdict"].startswith("pending")
    md = (root / "summary.md").read_text()
    assert "UNFINISHED (37/100 steps)" in md and "run.json (job not started?)" in md
    s = out["arms"]["a2_k0"]
    assert s["runs"][0]["staleness"]["hist"] is None  # no summary.json: says so instead of inventing one


def test_manifest_lists_jobs_without_output(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    root = Path("results/m3/h100")
    make_run(root / "a2_k0" / "seed0", k=0)
    (root.parent / "jobs.txt").write_text("# header\n1\tm3_a2_s0\tresults/m3/h100/a2_k0/seed0\th100\t2\tnow\n"
                                          "2\tm3_a2_s1\tresults/m3/h100/a2_k0/seed1\th100\t2\tnow\n")
    missing = ar.manifest_missing(root, root.parent / "jobs.txt")
    assert len(missing) == 1 and "seed1" in missing[0] and "job 2" in missing[0]


# --------------------------------------------------------------------------- E1-a

def _e1a_root(tmp_path, async_step_s: float, async_acc=linear_acc, a2_seeds=3) -> Path:
    root = tmp_path / "m3" / "h100"
    for s in range(a2_seeds):
        make_run(root / "a2_k0" / f"seed{s}", k=0, seed=s, step_s=80.0)
    for s in range(3):
        make_run(root / "k2_mis" / f"seed{s}", k=2, seed=s, step_s=async_step_s, acc=async_acc,
                 staleness_hist={0: 100, 1: 200, 2: 100})
    return root


def test_e1a_recovers_known_speedup_and_flags_d9_bound(tmp_path):
    out = m3_async.analyze(_e1a_root(tmp_path, 40.0), headline="k2_mis", target_acc=0.45)
    c = out["claims"]["E1-a"]
    check_claims_format(out)
    assert c["speedup"]["point"] == pytest.approx(2.0)
    assert c["step_time_speedup"] == pytest.approx(2.0)
    assert c["verdict"] == "supported"
    assert "exceeds the D9 bound" in c["evidence"]
    assert out["arms"]["k2_mis"]["staleness_hist"] == {0: 300, 1: 600, 2: 300}


@pytest.mark.parametrize("async_step_s, verdict", [(57.0, "supported"),  # 80/57 = 1.404
                                                   (57.5, "not supported")])  # 80/57.5 = 1.391
def test_e1a_flips_at_the_1_4x_threshold(tmp_path, async_step_s, verdict):
    out = m3_async.analyze(_e1a_root(tmp_path, async_step_s), headline="k2_mis", target_acc=0.45)
    assert out["claims"]["E1-a"]["verdict"] == verdict


def test_e1a_fails_when_final_accuracy_drops_below_a2_ci(tmp_path):
    fast_then_collapse = lambda s: 0.50 if s in (50, 60) else (0.30 if s >= 70 else linear_acc(s))
    out = m3_async.analyze(_e1a_root(tmp_path, 40.0, fast_then_collapse), headline="k2_mis", target_acc=0.45)
    c = out["claims"]["E1-a"]
    assert c["speedup"]["point"] > 1.4  # fast to target ...
    assert c["verdict"] == "not supported"  # ... but ends far below A2
    assert any("below A2 CI" in r for r in c["reasons"])


def test_e1a_not_supported_when_async_never_reaches_target(tmp_path):
    out = m3_async.analyze(_e1a_root(tmp_path, 40.0, lambda s: 0.30), headline="k2_mis", target_acc=0.45)
    assert out["claims"]["E1-a"]["verdict"] == "not supported"


def test_e1a_pending_with_fewer_than_three_seeds(tmp_path):
    out = m3_async.analyze(_e1a_root(tmp_path, 40.0, a2_seeds=2), headline="k2_mis", target_acc=0.45)
    assert out["claims"]["E1-a"]["verdict"].startswith("pending: finished seeds A2 2")


def test_target_is_derived_from_a2_when_not_given(tmp_path):
    out = m3_async.analyze(_e1a_root(tmp_path, 40.0), headline="k2_mis")
    assert out["targets"]["acc"]["value"] == pytest.approx(0.45)
    assert "freeze it" in out["targets"]["acc"]["source"]


# --------------------------------------------------------------------------- E1-b

@pytest.mark.parametrize("mis_final, none_final, verdict, note", [
    (0.50, 0.30, "supported", None),
    (0.40, 0.40, "not supported", None),
    (0.41, 0.40, "not supported", "direction holds but the CI includes 0"),  # 2 problems apart
    (0.30, 0.50, "not supported", None),
])
def test_e1b_verdicts(tmp_path, mis_final, none_final, verdict, note):
    root = tmp_path / "m3" / "h100"
    make_run(root / "a2_k0" / "seed0", k=0)
    make_run(root / "k8_mis" / "seed0", k=8, corr="mis", acc=lambda s: mis_final)
    make_run(root / "k8_none" / "seed0", k=8, corr="none", acc=lambda s: none_final)
    out = m3_async.analyze(root, min_seeds=1)
    c = out["claims"]["E1-b"]
    assert c["verdict"] == verdict
    assert c["diff"]["point"] == pytest.approx(mis_final - none_final)
    assert c["loss_vs_a2"]["mis"] == pytest.approx(0.5 - mis_final)
    if note:
        assert note in c["evidence"]
    assert out["sweep"][8] == {"mis": pytest.approx(mis_final), "none": pytest.approx(none_final)}
    assert (root / "curves.png").exists() and (root / "mismatch.png").exists()


# --------------------------------------------------------------------------- M4

def _m4_roots(tmp_path, sync=(0.2, 0.06, 0.07)):
    m3 = tmp_path / "m3" / "h100"
    for s in range(3):
        make_run(m3 / "a2_k0" / f"seed{s}", k=0, seed=s, step_s=80.0)
        make_run(m3 / "k2_mis" / f"seed{s}", k=2, seed=s, step_s=50.0, sync_s=sync[1])
    make_run(m3 / "k2_none" / "seed0", k=2, corr="none", step_s=50.0)  # same k, other correction: not A6/A7
    m4 = tmp_path / "m4" / "h100"
    make_run(m4 / "a5_k2_mis_r3" / "seed0", k=2, rollout_gpus=3, step_s=40.0, n_tokens=1250.0)
    make_run(m4 / "a2_k0_r3" / "seed0", k=0, rollout_gpus=3, step_s=70.0)
    make_run(m4 / "a6_k2_mis_unpacked" / "seed0", k=2, sync_method="unpacked", sync_s=sync[0], step_s=50.0)
    make_run(m4 / "a6_k2_mis_adapter" / "seed0", k=2, sync_method="adapter", policy="lora", sync_s=sync[2])
    make_run(m4 / "a7_k2_mis_wait" / "seed0", k=2, pause_mode="wait", step_s=55.0, acc=lambda s: linear_acc(s) - 0.02)
    return m3, m4


def test_m4_roles_scaling_and_e1c_end_to_end(tmp_path):
    m3, m4 = _m4_roots(tmp_path)
    out = m4_scaling.analyze(m4, m3, headline="k2_mis", target_acc=0.45, results=tmp_path / "no_results")
    check_claims_format(out)
    r = out["roles"]
    assert r["a5"] == ["a5_k2_mis_r3"] and r["a2_4gpu"] == ["a2_k0_r3"]
    assert r["a6"] == {"packed": "m3:k2_mis", "unpacked": "a6_k2_mis_unpacked", "adapter": "a6_k2_mis_adapter"}
    assert r["a7"]["wait"] == "a7_k2_mis_wait" and r["a7"]["keep"] == "m3:k2_mis"
    sc = out["scaling"]
    assert sc["a5_vs_a2_4gpu"]["point"] == pytest.approx(70 / 40)
    assert sc["a5_vs_async_2gpu"]["point"] == pytest.approx(50 / 40)
    # tokens/s: 1250/40 vs 1000/50, with 3x the rollout GPUs
    assert sc["rollout_scaling_efficiency"] == pytest.approx((1250 / 40) / (1000 / 50) / 3)
    assert out["arms"]["a5_k2_mis_r3"]["ttt_acc"]["gpu_h"]["mean"] == pytest.approx(80 * 40 * 4 / 3600)
    assert out["a7"]["keep_minus_wait_acc"]["point"] == pytest.approx(0.02)
    e2e = out["claims"]["E1-c (end-to-end)"]
    assert e2e["bucketed_speedup"] == pytest.approx(0.2 / 0.06)
    assert e2e["verdict"] == "not supported"
    assert out["claims"]["E1-c"]["verdict"].startswith("pending")  # no sync.json under the given results dir
    assert (m4 / "scaling.png").exists()


def test_m4_e1c_end_to_end_supported_at_threshold(tmp_path):
    m3, m4 = _m4_roots(tmp_path, sync=(1.0, 0.1, 0.01))  # exactly 10x and 10x
    out = m4_scaling.analyze(m4, m3, headline="k2_mis", target_acc=0.45, results=tmp_path / "none")
    assert out["claims"]["E1-c (end-to-end)"]["verdict"] == "supported"


def test_gpu_mix_is_flagged(tmp_path):
    root = tmp_path / "m3" / "h100"
    make_run(root / "a2_k0" / "seed0", k=0)
    make_run(root / "k2_mis" / "seed0", k=2, gpu="NVIDIA H200")
    out = m3_async.analyze(root, min_seeds=1)
    assert "different GPU types" in out["gpu_warning"]


# --------------------------------------------------------------------------- M2 sync

def _sync_json(path: Path, unpacked: float, packed: float, adapter: float, gap_after: float, fresh: float | None):
    def mode(t, after, before=0.2, **extra):
        return {"pushes": [], "gap_after_push": after, "gap_before_push": before, **extra,
                "summary": {"total_s": {"median": t, "min": t, "max": t}, "bytes": 10, "GBps_total": 1.0}}
    d = {"model": "x", "gpu": "NVIDIA H100", "reps": 10,
         "modes": {"unpacked": mode(unpacked, gap_after), "packed_1024MB": mode(packed, gap_after),
                   "packed_64MB": mode(packed * 2, gap_after),
                   "adapter_r16": {"pushes": [], "gap_after_push": 0.010, "gap_base_server_vs_untrained_adapter": 0.011,
                                   "summary": {"total_s": {"median": adapter, "min": adapter, "max": adapter},
                                               "bytes": 1, "GBps_total": 1.0}}}}
    if fresh is not None:
        d["fresh_server_gap"] = fresh
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(d))


@pytest.mark.parametrize("gap_after, fresh, flagged", [
    (0.050, 0.010, True),    # the tied-head bug's signature: 5x the from-disk reference
    (0.012, 0.010, False),   # bf16 noise
    (0.019, 0.010, False),   # just under 2x
    (0.006, 0.002, False),   # 3x, but only 0.004 above a tiny reference: the absolute floor holds it back
    (0.030, 0.002, True),    # large ratio and large absolute excess
])
def test_m2_correctness_flag(tmp_path, gap_after, fresh, flagged):
    _sync_json(tmp_path / "m2_sync" / "h100" / "3b" / "sync.json", 0.2, 0.06, 0.07, gap_after, fresh)
    out = m2_sync.analyze(tmp_path, tmp_path / "m2_sync")
    assert out["rows"][0]["modes"]["unpacked"]["flagged"] is flagged
    assert out["rows"][0]["modes"]["adapter_r16"]["flagged"] is False


def test_m2_falls_back_to_adapter_base_gap_without_fresh_server(tmp_path):
    _sync_json(tmp_path / "m2_sync" / "h200" / "3b" / "sync.json", 0.2, 0.06, 0.07, 0.05, None)
    m = m2_sync.analyze(tmp_path, tmp_path / "m2_sync")["rows"][0]["modes"]["unpacked"]
    assert m["reference_gap"] == pytest.approx(0.011) and "fallback" in m["reference"] and m["flagged"]


@pytest.mark.parametrize("unpacked, packed, adapter, verdict", [
    (0.221, 0.062, 0.071, "not supported"),  # the committed H100 3B numbers
    (1.0, 0.1, 0.01, "supported"),            # exactly 10x and 10x
    (1.0, 0.1, 0.0101, "not supported"),      # adapter 9.9x
    (0.99, 0.1, 0.001, "not supported"),      # bucketed 9.9x
])
def test_e1c_flips_at_10x(tmp_path, unpacked, packed, adapter, verdict):
    _sync_json(tmp_path / "m2_sync" / "h100" / "3b" / "sync.json", unpacked, packed, adapter, 0.011, 0.010)
    out = m2_sync.analyze(tmp_path, tmp_path / "m2_sync")
    check_claims_format(out)
    assert out["claims"]["E1-c"]["verdict"] == verdict
    assert out["claims"]["E1-c"]["per_pair"]["m2_sync/h100/3b"]["best_bucket"] == "packed_1024MB"


def test_e1c_uses_newest_campaign(tmp_path):
    _sync_json(tmp_path / "m2_sync" / "h100" / "3b" / "sync.json", 0.2, 0.06, 0.07, 0.05, 0.01)
    _sync_json(tmp_path / "m2_sync_v2" / "h100" / "3b" / "sync.json", 1.0, 0.1, 0.01, 0.011, 0.01)
    out = m2_sync.analyze(tmp_path, tmp_path / "m2_sync")
    assert list(out["claims"]["E1-c"]["per_pair"]) == ["m2_sync_v2/h100/3b"]
    assert out["claims"]["E1-c"]["verdict"] == "supported"


def test_m2_on_committed_results(tmp_path):
    out = m2_sync.analyze(REPO / "results", tmp_path)  # outputs to tmp, committed files untouched
    # 6 rows from m2_sync, m2_sync_fixed/h100/1b (tied-head fix only), m2_sync_v2/h200/{1b,3b}
    assert len(out["rows"]) == 9
    # before the cache_salt fix every full-weight push differs from the fresh server by 5-8x;
    # with it (m2_sync_v2) none does
    def full(campaigns):
        return [m for r in out["rows"] if r["source"] in campaigns
                for n, m in r["modes"].items() if not n.startswith("adapter")]
    assert full({"m2_sync", "m2_sync_fixed"}) and all(m["flagged"] for m in full({"m2_sync", "m2_sync_fixed"}))
    assert full({"m2_sync_v2"}) and not any(m["flagged"] for m in full({"m2_sync_v2"}))
    assert not any(m["flagged"] for r in out["rows"] for n, m in r["modes"].items() if n.startswith("adapter"))
    assert out["claims"]["E1-c"]["verdict"] == "not supported"
    assert (tmp_path / "sync.png").exists()


# --------------------------------------------------------------------------- launch scripts

@pytest.mark.parametrize("args", [["run_m2.sh", "h100"], ["run_m3.sh", "h200"], ["run_m3.sh", "h100", "headline", "k2_mis"],
                                  ["run_m4.sh", "h100", "k2_mis"], ["run_m4.sh", "l40s", "k2_mis"]])
def test_launch_scripts_dry_run(args):
    env = dict(os.environ, DRY_RUN="1")
    p = subprocess.run(["bash", f"scripts/{args[0]}", *args[1:]], cwd=REPO, env=env, capture_output=True, text=True,
                       check=True)
    lines = [x for x in p.stdout.splitlines() if x.startswith("sbatch")]
    assert lines
    gpu = args[1]
    for x in lines:
        assert "--qos=embers" in x and "inferno" not in x
        assert f"--gres=gpu:{gpu}:" in x
        assert "--requeue" in x and "--signal=B:USR1@900" in x
        if "grpo_async" in x:
            assert "time_limit_s=21600" in x and "model=3b" in x
            assert ("policy=lora" in x) == (gpu == "l40s" or "_adapter/" in x)


def test_resumed_run_is_reported(tmp_path):
    root = tmp_path / "m3" / "h100"
    d = make_run(root / "a2_k0" / "seed0", k=0)
    h = json.loads((d / "run.json").read_text())
    h["resumes"] = [{"step": 40}, {"step": 70}]  # appended by TraceWriter(resume=...) (D12)
    (d / "run.json").write_text(json.dumps(h))
    s = json.loads((d / "summary.json").read_text())
    s.update(resumes=2, lost_s=123.0)
    (d / "summary.json").write_text(json.dumps(s))
    out = m3_async.analyze(root, min_seeds=1)
    m = out["arms"]["a2_k0"]["runs"][0]
    assert m["resumes"] == 2 and m["lost_s"] == 123.0
    assert m["wall_s"] == pytest.approx(8000.0)
    assert "resumed 2x (123 s of work redone)" in (root / "summary.md").read_text()

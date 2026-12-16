"""Synchronous GRPO with our own loop, vLLM colocated on the trainer's GPU (arm A1).

Each step: sample ``prompts_per_step`` prompts, generate ``num_generations`` completions
each with vLLM, score them, run one optimizer step (``grpo_step``), push the new weights
into vLLM. Generation and training alternate on one GPU, so the GPU is never doing both.

    python -m pts.train.grpo_sync --config configs/a1_gsm8k.yaml --out results/m1/a1/seed0

Outputs in ``--out``: ``run.json`` (resolved config, git SHA, library versions, GPU),
``trace.jsonl`` (one line per step: timing buckets and training metrics),
``eval_step<k>.json`` (held-out greedy accuracy at fixed steps), ``summary.json``.

Preemption: a resume checkpoint is kept in ``<out>/resume/`` and a restarted job with
the same ``--out`` continues from it (``pts/train/resume.py``; launched through
``scripts/slurm/job.sbatch``, which resubmits after preemption or the wall limit).
"""
from __future__ import annotations

import argparse
import json
import random
import sys
import time
import traceback
from pathlib import Path

import numpy as np
import torch

from pts.config import load_config
from pts.data import load_split
from pts.envs.registry import get_task
from pts.obs.timing import StepTimer, device_sync_fn
from pts.obs.trace import TraceWriter
from pts.paths import LLAMA_1B, LLAMA_3B, model_dir
from pts.train import resume as rs
from pts.train.grpo_step import StepConfig, grpo_step
from pts.train.pg_loss import LossConfig

MODEL_ALIASES = {"1b": LLAMA_1B, "3b": LLAMA_3B}

DEFAULTS: dict = {
    "model": "1b",
    "task": "gsm8k",
    "seed": 0,
    "data": {"limit": None},
    "grpo": {
        "prompts_per_step": 8,
        "num_generations": 8,
        "max_completion_length": 256,
        "temperature": 1.0,
        "learning_rate": 1.0e-6,
        "weight_decay": 0.0,
        "max_steps": 50,
        "micro_tokens": 8192,
        "max_grad_norm": 1.0,
        "lr_schedule": "linear",      # linear decay to 0 over max_steps, no warm-up (TRL's default)
        "scale": "group",
        "gradient_checkpointing": False,
    },
    "loss": {"loss_type": "grpo", "eps_low": 0.2, "eps_high": 0.2, "beta": 0.0,
             "correction": "seq_mis", "seq_high": 3.0},
    "rollout": {"gpu_memory_utilization": 0.3, "max_model_len": 4096},
    "eval": {"every": 0, "at_start": True, "at_end": True, "limit": None},
    # resume checkpoints; other keys and defaults: pts/train/resume.py CHECKPOINT_DEFAULTS.
    # A1 steps take seconds, so only the 20-minute timer triggers a save (every: 0).
    "checkpoint": {"every": 0},
}


from pts.sync.full_weights import add_tied_head, is_tied  # noqa: E402


def make_lr_schedule(opt, kind: str, max_steps: int):
    """``linear``: lr * (1 - t / max_steps) for update t = 0, 1, ...; the same as
    transformers' ``get_linear_schedule_with_warmup`` with no warm-up, which TRL uses by
    default. ``constant``: no decay."""
    if kind == "linear":
        return torch.optim.lr_scheduler.LambdaLR(opt, lambda t: max(0.0, 1 - t / max_steps))
    if kind == "constant":
        return torch.optim.lr_scheduler.LambdaLR(opt, lambda t: 1.0)
    raise ValueError(f"unknown lr_schedule {kind!r}")


def resolve_model(name: str) -> Path:
    mid = MODEL_ALIASES.get(name, name)
    path = model_dir(mid)
    if path is None:
        raise FileNotFoundError(f"{mid} is not downloaded")
    return path


def evaluate(engine, rows: list[dict], task, max_tokens: int) -> dict:
    t0 = time.perf_counter()
    texts = engine.greedy(rows, max_tokens)
    scores = [task.score(t, r["answer"]) for t, r in zip(texts, rows, strict=True)]
    out = {k: float(np.mean([s[k] for s in scores])) for k in scores[0]}
    out.update(n=len(rows), seconds=time.perf_counter() - t0, per_item=[
        {"id": r["id"], **s} for r, s in zip(rows, scores, strict=True)])
    return out


def main(argv: list[str] | None = None) -> None:
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("--config", default=None)
    p.add_argument("--out", required=True)
    p.add_argument("--set", action="append", default=[], dest="sets")
    args = p.parse_args(argv)
    cfg = load_config(DEFAULTS, args.config, args.sets)
    out = Path(args.out)
    ck = {**rs.CHECKPOINT_DEFAULTS, **cfg["checkpoint"]}
    early = _preflight(out, ck)  # refuse a finished run or a crash loop before loading anything
    if early is not None:
        sys.exit(early)
    preempt = rs.Preemption(ck["term_budget_s"], ck["usr1_budget_s"]).install()

    from transformers import AutoModelForCausalLM

    from pts.rollout.vllm_engine import ColocatedEngine

    g = cfg["grpo"]
    random.seed(cfg["seed"])
    torch.manual_seed(cfg["seed"])
    task = get_task(cfg["task"])
    train_rows = load_split(task.data, "train", limit=cfg["data"]["limit"])
    eval_rows = load_split(task.data, "eval", limit=cfg["eval"]["limit"])
    path = resolve_model(cfg["model"])

    engine = ColocatedEngine(str(path), cfg["rollout"]["gpu_memory_utilization"], cfg["rollout"]["max_model_len"],
                             seed=cfg["seed"])
    # fp32 master weights, bf16 autocast in the forward pass (TRL's default as well)
    model = AutoModelForCausalLM.from_pretrained(path, dtype=torch.float32).cuda()
    model.config.use_cache = False
    if g["gradient_checkpointing"]:
        model.gradient_checkpointing_enable()
    try:
        code = train(cfg, out, engine, model, task, train_rows, eval_rows, extra={"model_path": str(path)},
                     device="cuda", preempt=preempt)
    except Exception:
        if not preempt.requested:
            raise
        # Slurm's SIGTERM also reaches vLLM's engine-core process, so generation can fail
        # after a preemption: resubmit and continue from the last checkpoint
        traceback.print_exc()
        print("[resume] error after a stop signal: exiting for resubmission", flush=True)
        code = rs.EXIT_REQUEUE
    if code:
        sys.exit(code)


def _preflight(out: Path, ck: dict) -> int | None:
    """Exit code to stop with before any setup, or None to go ahead."""
    if rs.is_done(out):
        print(f"{out} is already finished (DONE marker); nothing to do", flush=True)
        return 0
    ckpt = rs.find_checkpoint(out / "resume")
    if ckpt is not None:
        why = rs.check_guard(out, json.loads((ckpt / "state.json").read_text())["step"], ck)
        if why:
            print(f"[resume] refusing to restart: {why}", flush=True)
            return rs.EXIT_GUARD
    return None


def train(cfg: dict, out: Path, engine, model, task, train_rows: list[dict], eval_rows: list[dict],
          extra: dict | None = None, device: str = "cuda", preempt: rs.Preemption | None = None) -> int:
    """The A1 loop. Returns 0 when finished, ``EXIT_REQUEUE`` after a stop signal, or
    ``EXIT_GUARD`` when the restart guard refuses. Continues from ``out/resume/`` when a
    checkpoint is there (``pts/train/resume.py``)."""
    g, lc = cfg["grpo"], cfg["loss"]
    ck = {**rs.CHECKPOINT_DEFAULTS, **cfg["checkpoint"]}
    early = _preflight(out, ck)
    if early is not None:
        return early
    preempt = preempt or rs.Preemption()
    opt = torch.optim.AdamW(model.parameters(), lr=g["learning_rate"], weight_decay=g["weight_decay"])
    sched = make_lr_schedule(opt, g["lr_schedule"], g["max_steps"])
    pad_id = engine.tokenizer.pad_token_id or engine.tokenizer.eos_token_id
    loss_cfg = LossConfig(max_completion_length=g["max_completion_length"], **lc)
    step_cfg = StepConfig(group_size=g["num_generations"], scale=g["scale"], micro_tokens=g["micro_tokens"],
                          max_grad_norm=g["max_grad_norm"], temperature=g["temperature"])
    timer = StepTimer(sync=device_sync_fn(device))

    ckpt = rs.find_checkpoint(out / "resume")
    state, resume_rec = {}, None
    if ckpt is not None:
        state = rs.load_state(ckpt, model, opt, sched)
        resume_rec = rs.begin_resume(out, state, ckpt)
        if state.get("has_weights", True):  # the colocated engine starts from the base weights
            engine.push_weights_per_tensor(add_tied_head(list(model.named_parameters()), is_tied(model)),
                                           version=state["step"])
    writer = TraceWriter(out, cfg, extra={**(extra or {}), "arm": "A1_sync_colocated"}, resume=resume_rec)
    start_step = int(state.get("step", 0))
    counters = state.get("counters", {})
    prev_s, ckpt_s = float(counters.get("train_seconds", 0.0)), 0.0
    prev_ckpt_s = float(counters.get("checkpoint_s", 0.0))
    t_start = time.perf_counter()

    def elapsed() -> float:  # training wall time of surviving steps, checkpoint writes excluded
        return prev_s + time.perf_counter() - t_start - ckpt_s

    policy = rs.CheckpointPolicy(ck, start_elapsed=prev_s)

    def save(step: int, train_done: bool = False, weights: bool = True) -> None:
        nonlocal ckpt_s
        st = {"step": step, "version": step, "train_done": train_done,
              "counters": {"train_seconds": elapsed(), "checkpoint_s": prev_ckpt_s + ckpt_s}}
        sec = rs.save_state(out / "resume", st, *((model, opt, sched) if weights else ()))
        ckpt_s += sec
        policy.saved(elapsed(), sec)
        print(f"[resume] checkpoint at step {step} in {sec:.1f}s", flush=True)

    try:
        if cfg["eval"]["at_start"] and start_step == 0:
            ev0 = evaluate(engine, eval_rows, task, task.eval_max_tokens)
            (out / "eval_step0.json").write_text(json.dumps(ev0, indent=1) + "\n")
            print("eval step 0", {k: v for k, v in ev0.items() if k != "per_item"}, flush=True)

        rng = random.Random(cfg["seed"])
        order = list(range(len(train_rows)))
        rng.shuffle(order)
        for step in range(start_step + 1, g["max_steps"] + 1) if not state.get("train_done") else ():
            timer.begin_step(step)
            lo = ((step - 1) * g["prompts_per_step"]) % len(order)
            rows = [train_rows[order[(lo + i) % len(order)]] for i in range(g["prompts_per_step"])]
            with timer.span("rollout_gen"):
                trajs = engine.generate(rows, g["num_generations"], g["max_completion_length"], g["temperature"],
                                        seed=cfg["seed"] * 100003 + step)
            with timer.span("reward"):
                for t in trajs:
                    t.reward = task.reward(t.info["text"], t.info["answer"])
            with timer.span("advantage_loss"):
                metrics = grpo_step(model, opt, trajs, loss_cfg, step_cfg, device=device, pad_id=pad_id,
                                    timer=timer)
                metrics["lr"] = opt.param_groups[0]["lr"]
                sched.step()
            with timer.span("weight_sync"):
                sync = engine.push_weights_per_tensor(
                    add_tied_head(list(model.named_parameters()), is_tied(model)), version=step)
            rec = timer.end_step()
            metrics.update(sync_tensors=sync["tensors"], sync_bytes=sync["bytes"], elapsed_s=elapsed())
            if resume_rec is not None and step == start_step + 1:
                metrics["resumed"] = True
            writer.write_step(rec.to_dict(), metrics)
            print(f"step {step} total {rec.total_s:.2f}s reward {metrics['reward_mean']:.3f} "
                  f"len {metrics['completion_len_mean']:.0f} zero-signal {metrics['zero_signal_frac']:.2f}",
                  flush=True)
            if cfg["eval"]["every"] and step % cfg["eval"]["every"] == 0 and step != g["max_steps"]:
                ev = evaluate(engine, eval_rows, task, task.eval_max_tokens)
                (out / f"eval_step{step}.json").write_text(json.dumps(ev, indent=1) + "\n")
            if preempt.requested:
                if step != g["max_steps"] and preempt.can_save(policy.estimate_s()):
                    save(step)
                if step != g["max_steps"]:
                    raise rs.Preempted(preempt.requested)
            elif step != g["max_steps"] and policy.due(step, elapsed()):
                save(step)
        if not state.get("train_done"):
            # a restart from here only evaluates; the final eval needs the trained weights
            save(g["max_steps"], train_done=True, weights=bool(cfg["eval"]["at_end"]))
        if preempt.requested:
            raise rs.Preempted(preempt.requested)

        end_file = out / f"eval_step{g['max_steps']}.json"
        if cfg["eval"]["at_end"] and not end_file.exists():
            ev = evaluate(engine, eval_rows, task, task.eval_max_tokens)
            end_file.write_text(json.dumps(ev, indent=1) + "\n")
            print("eval end", {k: v for k, v in ev.items() if k != "per_item"}, flush=True)
    except rs.Preempted as e:
        print(f"[resume] stopping for resubmission ({e})", flush=True)
        writer.finish("preempted")
        return rs.EXIT_REQUEUE

    # every evaluation of this run, including those written by earlier job segments
    evals = {}
    for f in sorted(out.glob("eval_step*.json"), key=lambda f: int(f.stem.removeprefix("eval_step"))):
        evals[int(f.stem.removeprefix("eval_step"))] = {k: v for k, v in json.loads(f.read_text()).items()
                                                        if k != "per_item"}
    summary = {"evals": evals, "train_seconds": elapsed(), "checkpoint_s": prev_ckpt_s + ckpt_s,
               **rs.resume_totals(out)}
    (out / "summary.json").write_text(json.dumps(summary, indent=1) + "\n")
    writer.finish("completed")
    rs.mark_done(out)
    return 0


if __name__ == "__main__":
    main()

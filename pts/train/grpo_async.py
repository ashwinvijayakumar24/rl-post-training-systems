"""Disaggregated GRPO: trainer on GPU 0, vLLM servers on GPUs 1..N (arms A2-A7).

One process runs an asyncio event loop with three kinds of work:

- the **controller** (``rollout/controller.py``) keeps the servers fed with prompt
  groups, subject to admission control with staleness bound ``k``;
- **rollout tasks**: HTTP requests to the servers, then reward scoring in a thread;
- the **trainer loop** (below): take B fresh groups from the queue, run ``grpo_step``
  in a worker thread (GPU work releases the GIL, so the event loop keeps serving
  rollouts), push the new weights, tell the controller.

``k = 0`` gives the synchronous disaggregated baseline (A2): the same code, with
generation and training strictly alternating. ``k >= 1`` overlaps them.

Policy and sync combinations:

- ``policy: full`` + ``sync: unpacked | packed`` (NCCL, ``pts/sync/full_weights.py``).
  With k >= 1 requests are in flight during a push, so the push uses
  ``pause_mode`` ("keep" swaps weights under in-flight requests; "wait" drains them).
- ``policy: lora`` + ``sync: adapter`` (``pts/sync/adapter_sync.py``): no pause;
  in-flight requests finish on the adapter they started with.

Checkpoints for held-out evaluation are saved at ``eval.at_steps`` and evaluated after
training finishes, so evaluation never competes with rollouts for server time and the
wall-clock training numbers stay clean.

``task: code`` (Extension 2, M6) swaps the single-generation math rollouts for groups of
multi-turn "write, test, fix" episodes run against a local sandbox
(``pts/train/code_task.py`` has the details: data filtering, the ``agentic.*`` and
``sandbox.*`` keys, the leaky reward mode, per-step episode metrics, and evaluation).
The math path is unchanged.

    python -m pts.train.grpo_async --config configs/a4_math.yaml --out results/m3/k2 --set async.k=2
"""
from __future__ import annotations

import argparse
import asyncio
import itertools
import json
import random
import shutil
import socket
import time
from pathlib import Path

import numpy as np
import torch

from pts.config import load_config
from pts.data import load_split
from pts.envs.registry import get_task
from pts.obs.trace import TraceWriter
from pts.rollout.buffer import TrajectoryQueue
from pts.rollout.controller import Controller, ControllerConfig
from pts.rollout.http_engine import HTTPEngine
from pts.rollout.server import start_server, stop_server, wait_ready
from pts.train.grpo_sync import make_lr_schedule
from pts.train.grpo_step import StepConfig, grpo_step
from pts.train.grpo_sync import resolve_model
from pts.train.pg_loss import LossConfig
from pts.train.code_task import AGENTIC_DEFAULTS, CODE_EVAL_DEFAULTS, SANDBOX_DEFAULTS

DEFAULTS: dict = {
    "model": "1b",
    "task": "math",
    "seed": 0,
    "data": {"limit": None, "pass_rate_file": None, "keep_band": [0.1, 0.7]},  # last two: code only
    "policy": "full",  # full | lora
    "lora": {"r": 16, "alpha": 32},
    "sync": {"method": "packed", "buffer_mb": 1024, "pause_mode": "keep"},  # unpacked | packed | adapter
    "async": {"k": 0, "rollout_gpus": 1, "max_inflight_per_engine": 64, "queue_capacity": None},
    "grpo": {"prompts_per_step": 32, "num_generations": 8, "max_completion_length": 2048, "temperature": 1.0,
             "learning_rate": 1.0e-6, "weight_decay": 0.0, "max_steps": 100, "micro_tokens": 16384,
             "max_grad_norm": 1.0, "scale": "group", "gradient_checkpointing": True,
             "lr_schedule": "linear"},
    "loss": {"loss_type": "dapo", "eps_low": 0.2, "eps_high": 0.2, "beta": 0.0, "correction": "seq_mis",
             "seq_high": 3.0},
    "server": {"gpu_memory_utilization": 0.85, "max_model_len": 4096},
    "eval": {"at_steps": [], "limit": None, "max_tokens": None, **CODE_EVAL_DEFAULTS},
    "agentic": AGENTIC_DEFAULTS,  # task: code only
    "sandbox": SANDBOX_DEFAULTS,  # task: code only
    "time_limit_s": None,  # stop training cleanly (and still evaluate) after this many seconds
}


def free_port() -> int:
    s = socket.socket()
    s.bind(("127.0.0.1", 0))
    p = s.getsockname()[1]
    s.close()
    return p


def prompt_stream(rows: list[dict], seed: int):
    """Endless shuffled passes over the training prompts (a new shuffle every epoch)."""
    rng = random.Random(seed)
    for epoch in itertools.count():
        order = list(range(len(rows)))
        rng.shuffle(order)
        for i in order:
            yield rows[i]


def batch_stats(groups, version: int) -> dict:
    trajs = [t for g in groups for t in g]
    stale = [version - min(t.policy_version for t in g) for g in groups]
    return {"staleness_mean": float(np.mean(stale)), "staleness_max": int(max(stale)),
            "gen_latency_mean_s": float(np.mean([t.info.get("latency_s", 0.0) for t in trajs]))}


async def _batch_or_rollout_error(queue, n: int, version: int, ctl) -> list:
    """Wait for a batch, but fail fast if rollouts died. A failed group never reaches the
    queue, so waiting on the queue alone hangs until the job's time limit (async smoke
    job 17081729 did exactly that)."""
    get = asyncio.ensure_future(queue.get_batch(n, version))
    while True:
        done, _ = await asyncio.wait({get}, timeout=2.0)
        if done:
            return get.result()
        if ctl.error is not None:
            get.cancel()
            raise RuntimeError(f"rollout failed: {ctl.error!r}") from ctl.error


async def run(cfg: dict, out: Path) -> None:
    from transformers import AutoModelForCausalLM, AutoTokenizer

    g, lc, a, sc = cfg["grpo"], cfg["loss"], cfg["async"], cfg["sync"]
    random.seed(cfg["seed"])
    torch.manual_seed(cfg["seed"])
    code = cfg["task"] == "code"
    if code:
        from pts.rollout.agentic import ChatTurns
        from pts.sandbox.local import LocalSandbox
        from pts.train import code_task as ct

        task = None
        train_rows, data_counts = ct.load_train_rows(cfg["data"])
        eval_sets = ct.load_eval_sets(cfg["eval"]["limit"], cfg["eval"]["canaries"])
        train_problems = ct.problem_map(train_rows)
        eval_problems = ct.problem_map(eval_sets)
        ep_kw = ct.episode_kwargs(cfg["agentic"], cfg["sandbox"], cfg["server"]["max_model_len"])
        max_completion_length = ct.code_max_completion_length(g, ep_kw)
        print("code task:", json.dumps(data_counts), "episode", json.dumps(ep_kw),
              "max_completion_length", max_completion_length, flush=True)
    else:
        task = get_task(cfg["task"])
        train_rows = load_split(task.data, "train", limit=cfg["data"]["limit"])
        eval_rows = load_split(task.data, "eval", limit=cfg["eval"]["limit"])
        max_completion_length = g["max_completion_length"]
    path = resolve_model(cfg["model"])
    tok = AutoTokenizer.from_pretrained(path)
    torch.cuda.set_device(0)
    lora = cfg["policy"] == "lora"
    if lora != (sc["method"] == "adapter"):
        raise ValueError("adapter sync goes with policy: lora, NCCL sync with policy: full")
    k = a["k"]

    arm = f"async_k{k}_{cfg['policy']}_{sc['method']}"
    extra = {"model_path": str(path), "arm": arm}
    if code:
        extra.update(arm=f"code_{cfg['agentic']['mode']}_{cfg['agentic']['reward_mode']}_{arm}", data_counts=data_counts,
                     episode_kwargs=ep_kw, max_completion_length=max_completion_length)
    writer = TraceWriter(out, cfg, extra=extra)
    t_setup = time.perf_counter()
    servers, engines, adapter_sync, sandbox = [], [], None, None
    try:
        for i in range(a["rollout_gpus"]):
            port = free_port()
            proc = start_server(str(path), gpu=1 + i, port=port, log_path=out / f"server{i}.log",
                                gpu_memory_utilization=cfg["server"]["gpu_memory_utilization"],
                                max_model_len=cfg["server"]["max_model_len"], enable_lora=lora,
                                max_lora_rank=cfg["lora"]["r"], max_loras=k + 3, seed=cfg["seed"] + i)
            servers.append((proc, port))
        for proc, port in servers:
            wait_ready(port, proc)
            # a code group is G concurrent episodes, each sending one request per turn
            per_group = g["num_generations"] if code else 2
            engines.append(HTTPEngine(port, tok, max_concurrency=a["max_inflight_per_engine"] * per_group))

        model = AutoModelForCausalLM.from_pretrained(path, dtype=torch.float32).cuda()
        model.config.use_cache = False
        if g["gradient_checkpointing"]:
            model.gradient_checkpointing_enable()
            model.enable_input_require_grads()
        sync_group = None
        if lora:
            from pts.policy.lora import LoRAConfig, inject_lora
            from pts.sync.adapter_sync import AdapterSync

            lcfg = LoRAConfig(r=cfg["lora"]["r"], alpha=cfg["lora"]["alpha"], dropout=0.0)
            for p_ in model.parameters():
                p_.requires_grad_(False)
            inject_lora(model, lcfg)
            adapter_sync = AdapterSync(engines, lcfg, str(path), keep=k + 2)
            await adapter_sync.push(model, 0)  # version 0 = untrained adapter (B = 0, identical to base)
        else:
            from pts.sync import full_weights

            sync_group = await full_weights.init_group(
                engines, free_port(), packed=sc["method"] == "packed",
                buffer_bytes=sc["buffer_mb"] * 2**20 if sc["method"] == "packed" else None)
        params = [p_ for p_ in model.parameters() if p_.requires_grad]
        opt = torch.optim.AdamW(params, lr=g["learning_rate"], weight_decay=g["weight_decay"])
        sched = make_lr_schedule(opt, g["lr_schedule"], g["max_steps"])
        pad_id = tok.pad_token_id or tok.eos_token_id
        loss_cfg = LossConfig(max_completion_length=max_completion_length, **lc)
        step_cfg = StepConfig(group_size=g["num_generations"], scale=g["scale"], micro_tokens=g["micro_tokens"],
                              max_grad_norm=g["max_grad_norm"], temperature=g["temperature"])
        setup_s = time.perf_counter() - t_setup

        B = g["prompts_per_step"]
        queue = TrajectoryQueue(a["queue_capacity"] or B * (k + 1), max_staleness=k)
        if code:
            sandbox = LocalSandbox(max_concurrency=cfg["sandbox"]["concurrency"])
            chat = ChatTurns(tok)
            rollout_fn, _ = ct.rollout_from_config(cfg, sandbox, chat)
            ctl = Controller(engines, queue, prompt_stream(train_rows, cfg["seed"]),
                             ControllerConfig(B, g["num_generations"], k, ep_kw["max_tokens_per_turn"],
                                              g["temperature"], a["max_inflight_per_engine"], cfg["seed"]),
                             reward_fn=None, rollout_fn=rollout_fn)
        else:
            ctl = Controller(engines, queue, prompt_stream(train_rows, cfg["seed"]),
                             ControllerConfig(B, g["num_generations"], k, g["max_completion_length"],
                                              g["temperature"], a["max_inflight_per_engine"], cfg["seed"]),
                             reward_fn=lambda t: task.reward(t.info["text"], t.info["answer"]))
        ctl_task = asyncio.create_task(ctl.run())
        loop = asyncio.get_running_loop()
        ckpt_dir = out / "ckpt"
        version, t0 = 0, time.perf_counter()
        busy = {"wait": 0.0, "train": 0.0, "sync": 0.0}
        for step in range(1, g["max_steps"] + 1):
            ts = time.perf_counter()
            groups = await _batch_or_rollout_error(queue, B, version, ctl)
            tw = time.perf_counter()
            trajs = [t for grp in groups for t in grp]
            metrics = await loop.run_in_executor(None, lambda: grpo_step(model, opt, trajs, loss_cfg, step_cfg,
                                                                           pad_id=pad_id))
            metrics["lr"] = opt.param_groups[0]["lr"]
            sched.step()
            tt = time.perf_counter()
            version += 1
            if lora:
                sync = await adapter_sync.push(model, version)
            else:
                tensors = full_weights.serving_tensors(model)
                sync = await full_weights.push(engines, sync_group, tensors, version,
                                               pause_mode=sc["pause_mode"] if k > 0 else None)
                del tensors
            ctl.notify_version()
            te = time.perf_counter()
            busy["wait"] += tw - ts
            busy["train"] += tt - tw
            busy["sync"] += te - tt
            qs = queue.stats
            rec = {"step": step, "wait_s": tw - ts, "train_s": tt - tw, "sync_s": te - tt, "total_s": te - ts,
                   "elapsed_s": te - t0}
            metrics.update(batch_stats(groups, version - 1), sync=sync, queue_depth=len(queue),
                           dropped_stale_total=qs.dropped_stale, admitted_total=ctl.stats.admitted,
                           put_wait_total_s=qs.put_wait_s, admission_blocked_total_s=ctl.stats.admission_blocked_s)
            if code:
                metrics.update(ct.step_metrics(trajs, train_problems))
            writer.write_step(rec, metrics)
            print(f"step {step} wait {rec['wait_s']:.1f}s train {rec['train_s']:.1f}s sync {rec['sync_s']:.2f}s "
                  f"reward {metrics['reward_mean']:.3f} len {metrics['completion_len_mean']:.0f} "
                  f"stale {metrics['staleness_mean']:.2f} drops {qs.dropped_stale}"
                  + (f" turns {metrics['turns_mean']:.2f} tool_frac {metrics['tool_wait_frac']:.2f} "
                     f"submit {metrics['submit_rate']:.2f} pass {metrics['hidden_pass_rate']:.3f}" if code else ""),
                  flush=True)
            if step in cfg["eval"]["at_steps"]:
                await loop.run_in_executor(None, _save_ckpt, model, ckpt_dir / f"step{step}", lora, adapter_sync)
            if cfg["time_limit_s"] and te - t0 > cfg["time_limit_s"]:
                print(f"time limit reached after step {step}", flush=True)
                break
        train_s = time.perf_counter() - t0
        # code episodes hold sandbox processes: let in-flight groups finish instead of
        # cancelling them mid-execution (Controller.stop docstring)
        await ctl.stop(drain=code)
        ctl_task.cancel()
        # abort whatever the servers are still generating, so evaluation starts clean
        await asyncio.gather(*(e.pause("abort") for e in engines))
        await asyncio.gather(*(e.resume() for e in engines))

        summary = {"setup_s": setup_s, "train_s": train_s, "steps": step, "busy": busy,
                   "trainer_idle_frac": busy["wait"] / train_s, "queue": vars(queue.stats),
                   "controller": vars(ctl.stats)}
        (out / "summary.json").write_text(json.dumps(summary, indent=1, default=str) + "\n")

        # held-out evaluation of saved checkpoints (and the base model), after training
        evals = {}
        eval_tokens = None if code else cfg["eval"]["max_tokens"] or task.eval_max_tokens
        base_eval = None
        for name in ["base"] + [f"step{s}" for s in cfg["eval"]["at_steps"] if (ckpt_dir / f"step{s}").exists()]:
            await _load_for_eval(name, ckpt_dir, engines, model, lora, sync_group, path)
            if code:
                # same protocol and reward mode as training; writes out/eval_code/<name>/
                res = await ct.evaluate_checkpoint(engines[0], name, out, eval_sets, eval_problems, sandbox, chat,
                                                   ep_kw, cfg["agentic"]["reward_mode"], cfg["eval"],
                                                   seed=cfg["seed"], base=base_eval)
                base_eval = base_eval or res
                evals[name] = res["metrics"]
                print("eval", name, json.dumps({s: {m: res["metrics"]["splits"][s][m] for m in
                                                    ("pass1_greedy", "pass1_sampled", "pass_at_k", "valid_rate")}
                                                for s in res["metrics"]["splits"]}),
                      res["metrics"].get("gate", {}).get("verdict", ""), flush=True)
                continue
            te0 = time.perf_counter()
            texts = await engines[0].greedy(eval_rows, eval_tokens)
            scores = [task.score(t, r["answer"]) for t, r in zip(texts, eval_rows, strict=True)]
            res = {k2: float(np.mean([s[k2] for s in scores])) for k2 in scores[0]}
            res.update(n=len(eval_rows), seconds=time.perf_counter() - te0)
            evals[name] = res
            (out / f"eval_{name}.json").write_text(json.dumps({**res, "per_item": [
                {"id": r["id"], **s} for r, s in zip(eval_rows, scores, strict=True)]}) + "\n")
            print("eval", name, res, flush=True)
        summary["evals"] = evals
        (out / "summary.json").write_text(json.dumps(summary, indent=1, default=str) + "\n")
        shutil.rmtree(ckpt_dir, ignore_errors=True)
        writer.finish("completed")
    finally:
        for e in engines:
            await e.close()
        for proc, _ in servers:
            stop_server(proc)
        if adapter_sync is not None:
            adapter_sync.cleanup()
        if sandbox is not None:
            await sandbox.close()


def _save_ckpt(model, d: Path, lora: bool, adapter_sync) -> None:
    d.mkdir(parents=True, exist_ok=True)
    if lora:
        from pts.policy.lora import save_adapter

        save_adapter(model, adapter_sync.cfg, d, base_model_name_or_path=adapter_sync.base_path,
                     save_dtype=torch.bfloat16)
    else:
        torch.save({n: p.detach().to(torch.bfloat16).cpu() for n, p in model.named_parameters()}, d / "weights.pt")


async def _load_for_eval(name, ckpt_dir, engines, model, lora, sync_group, base_path) -> None:
    eng = engines[0]
    if lora:
        if name == "base":
            eng.adapter = None
        else:
            await eng.load_adapter(f"eval_{name}", str(ckpt_dir / name), version=-1)
        return
    from pts.sync import full_weights

    if name == "base":
        from safetensors.torch import load_file

        sd = {}
        for f in sorted(Path(base_path).glob("*.safetensors")):
            sd.update(load_file(str(f)))
        names = [n for n, _ in model.named_parameters()]
        tensors = [(n, sd[n].to("cuda", torch.bfloat16)) for n in names if n in sd]
    else:
        sd = torch.load(ckpt_dir / name / "weights.pt")
        tensors = [(n, t.to("cuda")) for n, t in sd.items()]
    tensors = full_weights.add_tied_head(tensors, full_weights.is_tied(model))
    await full_weights.push(engines, sync_group, tensors, version=-1)
    await asyncio.gather(*(e.reset_prefix_cache() for e in engines))


def main(argv=None) -> None:
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("--config", default=None)
    p.add_argument("--out", required=True)
    p.add_argument("--set", action="append", default=[], dest="sets")
    args = p.parse_args(argv)
    cfg = load_config(DEFAULTS, args.config, args.sets)
    asyncio.run(run(cfg, Path(args.out)))


if __name__ == "__main__":
    main()

"""M2 weight-sync microbenchmark: trainer on GPU 0, one vLLM server on GPU 1.

Modes (one fresh server per mode, so modes cannot affect each other):

- ``unpacked``: vLLM's NCCL engine, one broadcast per tensor (the per-tensor baseline;
  the GRPO study's colocated TRL sync was also per-tensor, 338 tensors for Qwen).
- ``packed_<MB>``: tensors concatenated into buffers of <MB> megabytes, one broadcast
  per buffer, two buffers in flight on separate streams.
- ``adapter``: LoRA r=16 on all linear layers. The trainer writes the adapter in PEFT
  format to /dev/shm (RAM-backed), the server loads it as a new named adapter.
  Reported as save time + load time.

Every mode is timed over ``--reps`` pushes after one warm-up push. The fp32 -> bf16
conversion of the trainer's master weights is timed separately (``convert_s``), since
any full-weight sync must pay it.

Correctness check (``verify``) for each mode: perturb the trainer's weights, push them,
then sample from the server and compare the server's behavior log-probs with the
trainer's log-probs of the same tokens. After a correct push the mean absolute gap is
small (bf16 numerics); before a push it is large. Both gaps are recorded.

    python -m pts.bench.m2_sync --model 1b --out results/m2_sync/1b
"""
from __future__ import annotations

import argparse
import asyncio
import json
import shutil
import socket
import statistics
import time
from pathlib import Path

import torch

from pts.paths import LLAMA_1B, LLAMA_3B, model_dir
from pts.rollout.http_engine import HTTPEngine
from pts.rollout.server import start_server, stop_server, wait_ready
from pts.sync import full_weights
from pts.train.batching import token_logps

MODELS = {"1b": LLAMA_1B, "3b": LLAMA_3B}
ROW = {"id": "probe", "answer": "", "prompt": [
    {"role": "user", "content": "Explain, step by step, why the sum of two odd numbers is even."}]}


def free_port() -> int:
    s = socket.socket()
    s.bind(("127.0.0.1", 0))
    p = s.getsockname()[1]
    s.close()
    return p


async def logprob_gap(engine: HTTPEngine, model, n: int = 4) -> float:
    """Mean |server behavior logprob - trainer logprob| over sampled completion tokens."""
    trajs = await engine.generate_group(ROW, n=n, max_tokens=64, temperature=1.0, seed=0)
    gaps = []
    with torch.no_grad(), torch.autocast("cuda", dtype=torch.bfloat16):
        for t in trajs:
            ids = torch.tensor([t.prompt_ids + t.completion_ids], device="cuda")
            lp = token_logps(model, ids, torch.ones_like(ids))[0, len(t.prompt_ids) - 1:]
            gaps.append((lp - torch.tensor(t.behavior_logprobs, device="cuda")).abs().mean().item())
    return statistics.mean(gaps)


def perturb(model, scale: float = 0.1, seed: int = 0) -> None:
    g = torch.Generator(device="cuda").manual_seed(seed)
    with torch.no_grad():
        for p in model.parameters():
            p.mul_(1 + scale * torch.randn(p.shape, generator=g, device="cuda"))


def mode_name(packed: bool, buffer_mb: int | None, num_buffers: int = 2) -> str:
    if not packed:
        return "unpacked"
    return f"packed_{buffer_mb}MB" + ("" if num_buffers == 2 else f"_nb{num_buffers}")


async def bench_full(model, engine: HTTPEngine, reps: int, packed: bool, buffer_mb: int | None,
                     num_buffers: int = 2) -> dict:
    group = await full_weights.init_group([engine], free_port(), packed=packed,
                                          buffer_bytes=buffer_mb * 2**20 if buffer_mb else None,
                                          num_buffers=num_buffers)
    out = {"mode": mode_name(packed, buffer_mb, num_buffers), "num_buffers": num_buffers, "pushes": []}
    gap_before = await logprob_gap(engine, model)
    for rep in range(reps + 1):
        torch.cuda.synchronize()
        t0 = time.perf_counter()
        tensors = full_weights.serving_tensors(model)  # includes the tied LM head
        torch.cuda.synchronize()
        convert_s = time.perf_counter() - t0
        r = await full_weights.push([engine], group, tensors, version=rep + 1)
        r["convert_s"] = convert_s
        if rep > 0:  # rep 0 is warm-up (NCCL channel setup, allocator)
            out["pushes"].append(r)
        del tensors
    out["gap_after_push"] = await logprob_gap(engine, model)
    out["gap_before_push"] = gap_before
    # Diagnostic for the stale-prefix-cache bug: reuse the pre-push version's cache
    # namespace, so the prompt's KV computed by the OLD weights is hit again. A gap here
    # well above gap_after_push means stale cached KV, not the weight push, was the error.
    v = engine.version
    engine.version = 0
    try:
        out["gap_after_push_stale_cache"] = await logprob_gap(engine, model)
    finally:
        engine.version = v
    return out


async def bench_adapter(model_path: Path, engine: HTTPEngine, reps: int, out_dir: Path) -> dict:
    from transformers import AutoModelForCausalLM

    from pts.policy.lora import LoRAConfig, inject_lora, lora_modules, save_adapter

    model = AutoModelForCausalLM.from_pretrained(model_path, dtype=torch.float32).cuda()
    cfg = LoRAConfig(r=16, alpha=32, dropout=0.0, target_modules="all-linear")
    inject_lora(model, cfg)
    res = {"mode": "adapter_r16", "pushes": []}
    gap_base = await logprob_gap(engine, model)  # B=0: adapter is a no-op, server serves base
    shm = Path("/dev/shm") / f"pts_adapters_{int(time.time())}"
    try:
        for rep in range(reps + 1):
            with torch.no_grad():  # a fresh random B each time stands in for a training step
                for _, m in lora_modules(model):
                    m.lora_B.weight.normal_(0, 0.02)
            torch.cuda.synchronize()
            t0 = time.perf_counter()
            path = save_adapter(model, cfg, shm / f"v{rep}", base_model_name_or_path=str(model_path),
                                save_dtype=torch.bfloat16)
            t1 = time.perf_counter()
            load_s = await engine.load_adapter(f"v{rep}", str(path), version=rep + 1)
            if rep > 0:
                await engine.unload_adapter(f"v{rep - 1}")
                shutil.rmtree(shm / f"v{rep - 1}", ignore_errors=True)
            nbytes = (path / "adapter_model.safetensors").stat().st_size
            if rep > 0:
                res["pushes"].append({"save_s": t1 - t0, "load_s": load_s, "total_s": t1 - t0 + load_s,
                                      "bytes": nbytes})
        res["gap_after_push"] = await logprob_gap(engine, model)
        res["gap_base_server_vs_untrained_adapter"] = gap_base
    finally:
        shutil.rmtree(shm, ignore_errors=True)
    del model
    torch.cuda.empty_cache()
    return res


def summarize(r: dict) -> dict:
    ps = r["pushes"]
    keys = [k for k in ps[0] if k.endswith("_s")]
    s = {k: {"median": statistics.median(p[k] for p in ps), "min": min(p[k] for p in ps),
             "max": max(p[k] for p in ps)} for k in keys}
    s["bytes"] = ps[0]["bytes"]
    s["GBps_total"] = ps[0]["bytes"] / s["total_s"]["median"] / 1e9
    if "tensors" in ps[0]:
        s["tensors"] = ps[0]["tensors"]
    return s


async def run(args) -> None:
    from transformers import AutoModelForCausalLM, AutoTokenizer

    path = model_dir(MODELS[args.model])
    out = Path(args.out)
    out.mkdir(parents=True, exist_ok=True)
    tok = AutoTokenizer.from_pretrained(path)
    torch.cuda.set_device(0)
    results = {"model": MODELS[args.model], "gpu": torch.cuda.get_device_name(0), "reps": args.reps, "modes": {}}

    model = AutoModelForCausalLM.from_pretrained(path, dtype=torch.float32).cuda()
    perturb(model)  # trainer weights now differ from the server's checkpoint
    modes = [("unpacked", False, None, 2)] + [(mode_name(True, mb, nb), True, mb, nb)
                                              for mb in args.buffers_mb for nb in args.num_buffers]
    for name, packed, mb, nb in modes:
        port = free_port()
        proc = start_server(str(path), gpu=1, port=port, log_path=out / f"server_{name}.log",
                            gpu_memory_utilization=0.5)
        try:
            ready_s = wait_ready(port, proc)
            engine = HTTPEngine(port, tok)
            r = await bench_full(model, engine, args.reps, packed, mb, nb)
            r["server_ready_s"] = ready_s
            r["summary"] = summarize(r)
            results["modes"][name] = r
            print(name, json.dumps(r["summary"]), "gap before/after", r["gap_before_push"], r["gap_after_push"],
                  flush=True)
            await engine.close()
        finally:
            stop_server(proc)
        (out / "sync.json").write_text(json.dumps(results, indent=1) + "\n")
    # Ground truth for the correctness check: a fresh server loaded from disk with the same
    # perturbed weights (bf16). If pushes are correct, its gap equals gap_after_push; any
    # residual gap is numerics (bf16 weights, different kernels), not a broken sync.
    fresh = Path("/dev/shm") / f"pts_perturbed_{int(time.time())}"
    try:
        sd = {k: v.detach().to(torch.bfloat16) for k, v in model.state_dict().items()}
        model.save_pretrained(fresh, state_dict=sd, safe_serialization=True)
        tok.save_pretrained(fresh)
        del sd
        port = free_port()
        proc = start_server(str(fresh), gpu=1, port=port, log_path=out / "server_fresh.log",
                            gpu_memory_utilization=0.5)
        try:
            wait_ready(port, proc)
            engine = HTTPEngine(port, tok)
            results["fresh_server_gap"] = await logprob_gap(engine, model)
            print("fresh server from perturbed weights: gap", results["fresh_server_gap"], flush=True)
            await engine.close()
        finally:
            stop_server(proc)
    finally:
        shutil.rmtree(fresh, ignore_errors=True)
    (out / "sync.json").write_text(json.dumps(results, indent=1) + "\n")
    del model
    torch.cuda.empty_cache()

    port = free_port()
    proc = start_server(str(path), gpu=1, port=port, log_path=out / "server_adapter.log",
                        gpu_memory_utilization=0.5, enable_lora=True)
    try:
        wait_ready(port, proc)
        engine = HTTPEngine(port, tok)
        r = await bench_adapter(path, engine, args.reps, out)
        r["summary"] = summarize(r)
        results["modes"]["adapter_r16"] = r
        print("adapter", json.dumps(r["summary"]), "gap", r["gap_after_push"], flush=True)
        await engine.close()
    finally:
        stop_server(proc)
    (out / "sync.json").write_text(json.dumps(results, indent=1) + "\n")


def main() -> None:
    p = argparse.ArgumentParser()
    p.add_argument("--model", choices=list(MODELS), default="1b")
    p.add_argument("--out", required=True)
    p.add_argument("--reps", type=int, default=10)
    p.add_argument("--buffers-mb", type=int, nargs="*", default=[64, 256, 1024])
    p.add_argument("--num-buffers", type=int, nargs="*", default=[2],
                   help="packed receive buffers (each on its own CUDA stream); 1 = single stream")
    asyncio.run(run(p.parse_args()))


if __name__ == "__main__":
    main()

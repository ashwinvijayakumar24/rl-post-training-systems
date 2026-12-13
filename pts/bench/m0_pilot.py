"""M0 pilot: how good is each Llama 3.2 model at MATH, how long are its answers, and how
much of a synchronous GRPO step would rollout take?

Three measurements, all written to ``results/m0_pilot/<model>/``:

1. **MATH-500 sampling** at the RL settings (temperature 1.0, 8 samples per problem,
   2,048-token cap): strict and lenient accuracy, the answer-length distribution, the
   truncation rate, and the share of problems where all 8 samples get the same reward
   (a GRPO group with no learning signal).
2. **Train-split pass rates** on a fixed 256-problem sample, same settings: the fraction
   of training groups with mixed rewards, which is what GRPO can learn from.
3. **Synchronous-step timing** for one GRPO-shaped batch (32 prompts x 8 samples):
   vLLM generation time, then on the same GPU an HF bf16 forward pass for old
   log-probs and a forward+backward pass for the loss. Rollout share =
   generation / (generation + logprob pass + forward/backward). The optimizer step and
   weight sync are not included; the GRPO study measured them separately (optimizer
   time is small at this size, sync was 8% of a step). This is an estimate to decide
   the model and token cap, not a headline number.

Run on a GPU node: ``python -m pts.bench.m0_pilot --model 1b``.
"""
from __future__ import annotations

import argparse
import gzip
import json
import random
import statistics
import time
from pathlib import Path

import numpy as np

from pts.data import load_split
from pts.envs.math_env import is_correct, is_correct_lenient
from pts.paths import LLAMA_1B, LLAMA_3B, RESULTS, model_dir

MODELS = {"1b": LLAMA_1B, "3b": LLAMA_3B}


def _pct(xs, qs=(10, 25, 50, 75, 90, 99)):
    return {f"p{q}": float(np.percentile(xs, q)) for q in qs}


def sample(llm, rows, n, max_tokens, seed):
    from vllm import SamplingParams

    params = SamplingParams(n=n, temperature=1.0, top_p=1.0, max_tokens=max_tokens, seed=seed)
    t0 = time.perf_counter()
    outs = llm.chat([r["prompt"] for r in rows], params, use_tqdm=False)
    dt = time.perf_counter() - t0
    records = []
    for r, o in zip(rows, outs, strict=True):
        for c in o.outputs:
            records.append({
                "id": r["id"], "answer": r["answer"], "text": c.text, "n_tokens": len(c.token_ids),
                "prompt_ids": list(o.prompt_token_ids), "token_ids": list(c.token_ids),
                "finish": c.finish_reason,
                "strict": is_correct(c.text, r["answer"]),
                "lenient": is_correct_lenient(c.text, r["answer"]),
            })
    return records, dt


def summarize(records, n, max_tokens, gen_seconds):
    lens = [r["n_tokens"] for r in records]
    by_id: dict[str, list[bool]] = {}
    for r in records:
        by_id.setdefault(r["id"], []).append(r["strict"])
    rates = [sum(v) / len(v) for v in by_id.values()]
    return {
        "n_problems": len(by_id), "samples_per_problem": n, "max_tokens": max_tokens,
        "strict_acc": float(np.mean([r["strict"] for r in records])),
        "lenient_acc": float(np.mean([r["lenient"] for r in records])),
        "boxed_rate": float(np.mean(["\\boxed{" in r["text"] for r in records])),
        "truncated_frac": float(np.mean([r["finish"] == "length" for r in records])),
        "len_mean": float(np.mean(lens)), "len_pct": _pct(lens),
        "groups_all_wrong": float(np.mean([x == 0 for x in rates])),
        "groups_all_right": float(np.mean([x == 1 for x in rates])),
        "groups_mixed": float(np.mean([0 < x < 1 for x in rates])),
        "pass_rate_hist": np.histogram(rates, bins=np.linspace(0, 1, n + 2))[0].tolist(),
        "gen_seconds": gen_seconds,
        "gen_tokens_per_s": sum(lens) / gen_seconds,
    }


def train_pass_timing(model_path, records, micro_tokens=16384):
    """HF forward (no grad) and forward+backward time over the given sequences, bf16."""
    import torch
    from transformers import AutoModelForCausalLM

    model = AutoModelForCausalLM.from_pretrained(model_path, dtype=torch.bfloat16).cuda()
    model.gradient_checkpointing_enable()
    model.config.use_cache = False
    seqs = [r["prompt_ids"] + r["token_ids"] for r in records]
    # Pack into micro-batches by padded token count, longest first (what a trainer does).
    order = sorted(range(len(seqs)), key=lambda i: -len(seqs[i]))
    batches, cur = [], []
    for i in order:
        if cur and len(seqs[cur[0]]) * (len(cur) + 1) > micro_tokens:
            batches.append(cur)
            cur = []
        cur.append(i)
    if cur:
        batches.append(cur)

    def run(train: bool) -> float:
        torch.cuda.synchronize()
        t0 = time.perf_counter()
        for b in batches:
            L = max(len(seqs[i]) for i in b)
            ids = torch.zeros(len(b), L, dtype=torch.long)
            mask = torch.zeros(len(b), L, dtype=torch.long)
            for j, i in enumerate(b):
                ids[j, : len(seqs[i])] = torch.tensor(seqs[i])
                mask[j, : len(seqs[i])] = 1
            ids, mask = ids.cuda(), mask.cuda()
            if train:
                model.train()
                logits = model(input_ids=ids, attention_mask=mask).logits
                lp = torch.log_softmax(logits[:, :-1].float(), -1).gather(-1, ids[:, 1:].unsqueeze(-1)).squeeze(-1)
                (-(lp * mask[:, 1:]).sum() / mask.sum()).backward()
            else:
                model.eval()
                with torch.no_grad():
                    logits = model(input_ids=ids, attention_mask=mask).logits
                    torch.log_softmax(logits.float(), -1)
            del logits
        torch.cuda.synchronize()
        return time.perf_counter() - t0

    run(False)  # warm-up (kernel autotuning, allocator)
    logprob_s = run(False)
    fwd_bwd_s = run(True)
    model.zero_grad(set_to_none=True)
    peak = torch.cuda.max_memory_allocated() / 2**30
    del model
    torch.cuda.empty_cache()
    return {"logprob_seconds": logprob_s, "fwd_bwd_seconds": fwd_bwd_s, "n_microbatches": len(batches),
            "micro_tokens": micro_tokens, "peak_hf_gib": peak}


def main() -> None:
    p = argparse.ArgumentParser()
    p.add_argument("--model", choices=list(MODELS), required=True)
    p.add_argument("--n", type=int, default=8)
    p.add_argument("--max-tokens", type=int, default=2048)
    p.add_argument("--train-problems", type=int, default=256)
    p.add_argument("--step-prompts", type=int, default=32)
    p.add_argument("--limit", type=int, default=None, help="debug: fewer eval problems")
    p.add_argument("--seed", type=int, default=0)
    args = p.parse_args()

    from vllm import LLM

    import torch

    path = model_dir(MODELS[args.model])
    assert path is not None, f"{MODELS[args.model]} not downloaded"
    out = RESULTS / "m0_pilot" / args.model
    out.mkdir(parents=True, exist_ok=True)

    llm = LLM(model=str(path), gpu_memory_utilization=0.35, max_model_len=4096, seed=args.seed,
              dtype="bfloat16")
    summary = {"model": MODELS[args.model], "gpu": torch.cuda.get_device_name(0), "args": vars(args)}

    eval_rows = load_split("math", "eval", limit=args.limit)
    recs, dt = sample(llm, eval_rows, args.n, args.max_tokens, args.seed)
    summary["math500"] = summarize(recs, args.n, args.max_tokens, dt)
    with gzip.open(out / "math500_samples.jsonl.gz", "wt") as f:
        for r in recs:
            f.write(json.dumps({k: v for k, v in r.items() if k not in ("prompt_ids", "token_ids")}) + "\n")
    print("math500", json.dumps(summary["math500"]), flush=True)

    train = load_split("math", "train")
    rng = random.Random(args.seed)
    train_rows = rng.sample(train, args.train_problems)
    recs, dt = sample(llm, train_rows, args.n, args.max_tokens, args.seed + 1)
    summary["train_sample"] = summarize(recs, args.n, args.max_tokens, dt)
    by_level: dict = {}
    for r in recs:
        lvl = next(t["level"] for t in train_rows if t["id"] == r["id"])
        by_level.setdefault(lvl, []).append(r["strict"])
    summary["train_sample"]["acc_by_level"] = {str(k): float(np.mean(v)) for k, v in sorted(by_level.items(), key=lambda kv: str(kv[0]))}
    print("train", json.dumps(summary["train_sample"]), flush=True)

    # Synchronous GRPO-shaped step: fresh prompts, generation timed alone.
    step_rows = rng.sample(train, args.step_prompts)
    step_recs, gen_s = sample(llm, step_rows, args.n, args.max_tokens, args.seed + 2)
    del llm
    import gc

    gc.collect()
    torch.cuda.empty_cache()
    timing = train_pass_timing(path, step_recs)
    total = gen_s + timing["logprob_seconds"] + timing["fwd_bwd_seconds"]
    summary["sync_step_estimate"] = {
        "prompts": args.step_prompts, "samples_per_prompt": args.n,
        "gen_seconds": gen_s, **timing, "rollout_share": gen_s / total,
        "gen_tokens": sum(r["n_tokens"] for r in step_recs),
        "len_mean": statistics.mean(r["n_tokens"] for r in step_recs),
    }
    print("step", json.dumps(summary["sync_step_estimate"]), flush=True)
    (out / "summary.json").write_text(json.dumps(summary, indent=2) + "\n")


if __name__ == "__main__":
    main()

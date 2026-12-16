"""SFT warm-up on the base model's own protocol-valid transcripts (DESIGN.md 5.2).

Why: DESIGN.md 5.2 says that if fewer than half of the base model's code episodes follow the
tool protocol, train the format first with a short SFT warm-up. Llama 3.2 3B followed it
in 18.5% of filter episodes; the usual failure is a reply that ends after the code block
without ``<run_tests/>`` or ``<submit/>`` (docs/DECISIONS.md D15).

Data: transcripts the M6 filter kept (``valid_episodes.jsonl``: protocol-valid AND passing
the hidden tests), taken only from problems the base model already solves more often than
the RL band's upper edge (pass rate > ``data.keep_band[1]``, 0.7). Those problems are never
RL training problems, so the warm-up teaches the format without showing the solution of
any problem RL trains on. At most ``--per-problem`` transcripts per problem, so a few
easy problems cannot dominate.

Tokens: built with ``ChatTurns``, the helper the rollouts use, so the warm-up trains on
exactly the token layout RL will see: the opening prompt (system + problem) with the
assistant header, then for each assistant turn its text plus the turn-closing token
(loss on), then the environment's reply and the next assistant header (loss off).

Loss: token-mean cross-entropy over assistant tokens of the whole step (accumulated over
``--seqs-per-step`` sequences; normalized by the step's total assistant tokens, the
same normalization as the RL loss). AdamW, linear warm-up then linear decay.

Output: a full bf16 Hugging Face checkpoint in ``~/ps-simpliearn-0/models/<--name>`` with a
FETCH_OK marker, so ``--set model=<--name>`` resolves it like any downloaded model; and
``<--out>/summary.json`` with the data statistics and the loss curve.

    python -m pts.train.sft_warmup --filter-dir results/m6/filter --out results/m6/sft \\
        --name Llama-3.2-3B-Instruct-pts-sft
"""
from __future__ import annotations

import argparse
import json
import math
import random
import shutil
import time
from collections import Counter, defaultdict
from pathlib import Path

DEFAULT_NAME = "Llama-3.2-3B-Instruct-pts-sft"


# ------------------------------------------------------------------ data

def select_transcripts(rates: list[dict], episodes: list[dict], min_pass: float, per_problem: int,
                       max_examples: int | None, seed: int) -> tuple[list[dict], dict]:
    """Transcripts from problems with pass rate > ``min_pass``, at most ``per_problem`` each."""
    easy = {r["id"] for r in rates if r["pass_rate"] > min_pass}
    by_id: dict[str, list[dict]] = defaultdict(list)
    for e in episodes:
        if e["id"] in easy:
            by_id[e["id"]].append(e)
    rng = random.Random(seed)
    chosen = []
    for pid in sorted(by_id):
        eps = by_id[pid][:]
        rng.shuffle(eps)
        chosen += eps[:per_problem]
    rng.shuffle(chosen)
    if max_examples is not None:
        chosen = chosen[:max_examples]
    turns = Counter(sum(m["role"] == "assistant" for m in e["messages"]) for e in chosen)
    stats = {"problems_above_band": len(easy), "problems_with_transcripts": len(by_id),
             "transcripts_available": sum(len(v) for v in by_id.values()), "examples": len(chosen),
             "assistant_turns_histogram": {str(k): v for k, v in sorted(turns.items())},
             "uses_run_tests": sum(any(m["role"] == "assistant" and "<run_tests/>" in m["content"]
                                       for m in e["messages"]) for e in chosen)}
    return chosen, stats


def encode_episode(chat, messages: list[dict]) -> tuple[list[int], list[int]]:
    """(ids, loss_mask) in the rollout's token layout; loss only on assistant turns.

    ``messages`` = [system, user (problem), assistant, user (feedback), assistant, ...]."""
    first = next(i for i, m in enumerate(messages) if m["role"] == "assistant")
    ids = chat.prompt_ids(messages[:first])
    mask = [0] * len(ids)
    for m in messages[first:]:
        if m["role"] == "assistant":
            a = chat.encode(m["content"]) + chat.close_ids
            ids += a
            mask += [1] * len(a)
        else:
            # env text after a closed assistant turn: drop the closing text we already added
            env = chat.encode(chat.env_turn_text(m["content"])[len(chat.close_text):])
            ids += env
            mask += [0] * len(env)
    return ids, mask


# ------------------------------------------------------------------ training

def lr_at(step: int, total: int, peak: float, warmup: int) -> float:
    if step < warmup:
        return peak * (step + 1) / warmup
    return peak * max(0.0, (total - step) / max(1, total - warmup))


def train(args) -> dict:
    import torch
    from transformers import AutoModelForCausalLM, AutoTokenizer

    from pts.paths import model_dir
    from pts.rollout.agentic import ChatTurns
    from pts.train.grpo_sync import resolve_model

    out = Path(args.out)
    out.mkdir(parents=True, exist_ok=True)
    fdir = Path(args.filter_dir)
    rates = [json.loads(x) for x in (fdir / "pass_rates.jsonl").read_text().splitlines() if x.strip()]
    episodes = [json.loads(x) for x in (fdir / "valid_episodes.jsonl").read_text().splitlines() if x.strip()]
    data, stats = select_transcripts(rates, episodes, args.min_pass, args.per_problem, args.max_examples, args.seed)
    if len(data) < args.min_examples:
        raise SystemExit(f"only {len(data)} transcripts (need {args.min_examples}): {stats}")
    print("data:", json.dumps(stats), flush=True)

    base = resolve_model(args.base)
    tok = AutoTokenizer.from_pretrained(base)
    chat = ChatTurns(tok)
    seqs = [encode_episode(chat, e["messages"]) for e in data]
    full = chat.encode(tok.apply_chat_template(data[0]["messages"], add_generation_prompt=False, tokenize=False))
    stats["layout_matches_template"] = seqs[0][0] == full  # differs only by whitespace trimming, if at all
    seqs = [(i[: args.max_len], m[: args.max_len]) for i, m in seqs]
    stats["tokens_mean"] = float(sum(len(i) for i, _ in seqs) / len(seqs))
    stats["assistant_tokens_mean"] = float(sum(sum(m) for _, m in seqs) / len(seqs))

    torch.manual_seed(args.seed)
    model = AutoModelForCausalLM.from_pretrained(base, dtype=torch.float32).cuda()
    model.config.use_cache = False
    model.gradient_checkpointing_enable()
    model.enable_input_require_grads()
    opt = torch.optim.AdamW(model.parameters(), lr=args.lr, weight_decay=0.0, betas=(0.9, 0.95))

    order = list(range(len(seqs)))
    rng = random.Random(args.seed)
    steps_per_epoch = math.ceil(len(seqs) / args.seqs_per_step)
    total = steps_per_epoch * args.epochs
    curve, t0, step = [], time.perf_counter(), 0
    for epoch in range(args.epochs):
        rng.shuffle(order)
        for s in range(steps_per_epoch):
            batch = order[s * args.seqs_per_step:(s + 1) * args.seqs_per_step]
            n_tok = sum(sum(seqs[j][1]) for j in batch)
            for g in opt.param_groups:
                g["lr"] = lr_at(step, total, args.lr, args.warmup)
            loss_sum = 0.0
            for j in batch:
                ids, mask = seqs[j]
                x = torch.tensor([ids], device="cuda")
                with torch.autocast("cuda", dtype=torch.bfloat16):
                    logits = model(input_ids=x).logits[:, :-1].float()
                tgt = x[:, 1:]
                m = torch.tensor([mask[1:]], device="cuda", dtype=torch.float32)
                nll = torch.nn.functional.cross_entropy(logits.transpose(1, 2), tgt, reduction="none")
                loss = (nll * m).sum() / n_tok  # token-mean over the whole step
                loss.backward()
                loss_sum += loss.item()
                del logits, nll, loss
            gn = torch.nn.utils.clip_grad_norm_(model.parameters(), args.max_grad_norm).item()
            opt.step()
            opt.zero_grad(set_to_none=True)
            curve.append({"step": step + 1, "epoch": epoch, "loss": loss_sum, "grad_norm": gn,
                          "lr": opt.param_groups[0]["lr"], "tokens": n_tok,
                          "elapsed_s": time.perf_counter() - t0})
            print(f"step {step + 1}/{total} loss {loss_sum:.4f} grad_norm {gn:.3f}", flush=True)
            step += 1

    dest = Path.home() / "ps-simpliearn-0" / "models" / args.name
    tmp = dest.with_name(dest.name + ".tmp")
    shutil.rmtree(tmp, ignore_errors=True)
    model.to(torch.bfloat16).save_pretrained(tmp, safe_serialization=True)
    tok.save_pretrained(tmp)
    for f in ("generation_config.json",):
        if (Path(base) / f).exists():
            shutil.copy(Path(base) / f, tmp / f)
    (tmp / "FETCH_OK").write_text(f"sft warm-up of {base}\n")
    shutil.rmtree(dest, ignore_errors=True)
    tmp.rename(dest)
    assert model_dir(args.name) is not None, f"{dest} does not resolve as a model"

    summary = {"base": str(base), "model_name": args.name, "model_dir": str(dest), "data": stats,
               "hparams": {k: getattr(args, k) for k in ("lr", "epochs", "seqs_per_step", "warmup", "min_pass",
                                                         "per_problem", "max_examples", "max_len", "seed",
                                                         "max_grad_norm")},
               "steps": total, "train_s": time.perf_counter() - t0, "curve": curve}
    (out / "summary.json").write_text(json.dumps(summary, indent=1) + "\n")
    return summary


def main(argv=None) -> None:
    p = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument("--filter-dir", default="results/m6/filter")
    p.add_argument("--out", default="results/m6/sft")
    p.add_argument("--name", default=DEFAULT_NAME, help="model directory name under ~/ps-simpliearn-0/models")
    p.add_argument("--base", default="3b")
    p.add_argument("--min-pass", type=float, default=0.7, help="use problems with base pass rate above this")
    p.add_argument("--per-problem", type=int, default=1)
    p.add_argument("--max-examples", type=int, default=400)
    p.add_argument("--min-examples", type=int, default=100)
    p.add_argument("--epochs", type=int, default=2)
    p.add_argument("--seqs-per-step", type=int, default=16)
    p.add_argument("--lr", type=float, default=1e-5)
    p.add_argument("--warmup", type=int, default=5)
    p.add_argument("--max-len", type=int, default=4096)
    p.add_argument("--max-grad-norm", type=float, default=1.0)
    p.add_argument("--seed", type=int, default=0)
    train(p.parse_args(argv))


if __name__ == "__main__":
    main()

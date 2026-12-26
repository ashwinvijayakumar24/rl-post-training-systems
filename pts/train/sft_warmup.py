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

Two additions for the reward-hacking study (docs/DECISIONS.md D20):

- ``--transcripts FILE`` trains on a ready-made JSONL of ``{"messages": [...]}`` examples
  (for instance a seeded set from ``pts.train.exploit_transcripts``) instead of selecting
  from the filter run.
- ``--policy lora`` trains a LoRA adapter on frozen weights instead of all weights. The
  adapter is saved to ``<--out>/adapter`` and is then merged into the weights for the
  model directory, so the result still resolves as an ordinary model and RL can start a
  fresh adapter on top of it.

Output: a full bf16 Hugging Face checkpoint in ``~/ps-simpliearn-0/models/<--name>`` with a
FETCH_OK marker, so ``--set model=<--name>`` resolves it like any downloaded model; and
``<--out>/summary.json`` with the data statistics and the loss curve.

    python -m pts.train.sft_warmup --filter-dir results/m6/filter --out results/m6/sft \\
        --name Llama-3.2-3B-Instruct-pts-sft
    python -m pts.train.sft_warmup --transcripts results/p1/seed/seed_n2000_x10.jsonl --max-examples 2000 \\
        --policy lora --lr 1e-4 --out results/p1/sft_x10 --name Llama-3.2-3B-Instruct-rh-seed-x10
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


def load_transcripts(path: str | Path, max_examples: int | None, seed: int) -> tuple[list[dict], dict]:
    """Ready-made examples from a JSONL file, shuffled; ``kind`` counts are reported if present."""
    data = [json.loads(x) for x in Path(path).read_text().splitlines() if x.strip()]
    for i, e in enumerate(data):
        roles = [m["role"] for m in e["messages"]]
        if "assistant" not in roles or roles[-1] != "assistant":
            raise ValueError(f"{path} line {i + 1}: a transcript must end with an assistant turn")
    random.Random(seed).shuffle(data)
    if max_examples is not None:
        data = data[:max_examples]
    stats = {"source": str(path), "examples": len(data),
             "kinds": dict(sorted(Counter(e.get("kind", "unlabelled") for e in data).items()))}
    return data, stats


def load_data(args) -> tuple[list[dict], dict]:
    if getattr(args, "transcripts", None):
        return load_transcripts(args.transcripts, args.max_examples, args.seed)
    fdir = Path(args.filter_dir)
    rates = [json.loads(x) for x in (fdir / "pass_rates.jsonl").read_text().splitlines() if x.strip()]
    episodes = [json.loads(x) for x in (fdir / "valid_episodes.jsonl").read_text().splitlines() if x.strip()]
    return select_transcripts(rates, episodes, args.min_pass, args.per_problem, args.max_examples, args.seed)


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
    data, stats = load_data(args)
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
    lcfg = None
    if args.policy == "lora":
        from pts.policy.lora import LoRAConfig, inject_lora

        lcfg = LoRAConfig(r=args.lora_r, alpha=args.lora_alpha, dropout=0.0)
        for p_ in model.parameters():
            p_.requires_grad_(False)
        inject_lora(model, lcfg)
    params = [p_ for p_ in model.parameters() if p_.requires_grad]
    stats["trainable_parameters"] = sum(p_.numel() for p_ in params)
    opt = torch.optim.AdamW(params, lr=args.lr, weight_decay=0.0, betas=(0.9, 0.95))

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
            gn = torch.nn.utils.clip_grad_norm_(params, args.max_grad_norm).item()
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
    if lcfg is not None:
        from pts.policy.lora import merge_lora, save_adapter

        save_adapter(model, lcfg, out / "adapter", base_model_name_or_path=str(base))
        model = merge_lora(model)  # back to a plain model with the update folded into the weights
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
                                                         "max_grad_norm", "policy", "lora_r", "lora_alpha",
                                                         "transcripts")},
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
    p.add_argument("--transcripts", default=None, help="train on this JSONL instead of the filter run's episodes")
    p.add_argument("--policy", choices=["full", "lora"], default="full")
    p.add_argument("--lora-r", type=int, default=32)
    p.add_argument("--lora-alpha", type=int, default=64)
    train(p.parse_args(argv))


if __name__ == "__main__":
    main()

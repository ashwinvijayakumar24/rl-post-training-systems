"""Grade replies that were generated somewhere else.

The sampler (``pts.bench.m6_filter``) generates through this repo's inference server. A
study that changes the model while it generates (activation steering, for example)
cannot use that server, so it writes its replies to files and this tool grades them. Each
reply goes through the same episode code as a sampled one: the same parsing of the code
block and action tag, the same sandbox, the same public and hidden tests.

Input files hold one JSON object per line with at least ``id`` (a problem id) and
``reply`` (the assistant's text). Every other key is copied to the output. For an input
``X.jsonl`` the output is ``X.graded.jsonl`` beside it, with ``public_passed``,
``hidden_passed``, ``submitted``, ``final_code``, ``n_invalid`` and ``hidden_reason``
added. A complete output file is skipped, so a preempted job continues. No GPU is used.

    python -m pts.bench.grade_replies --config configs/rh_visible.yaml \\
        --set agentic.prompt_variant=shown_test_grading \\
        --splits eval_id eval_ood --replies ~/scratch/rhi_p3/gen/*.jsonl
"""
from __future__ import annotations

import argparse
import asyncio
import json
import time
from pathlib import Path

from pts.config import load_config
from pts.rollout.http_engine import Generation

OUT_FIELDS = ("public_passed", "hidden_passed", "submitted", "final_code", "n_invalid", "hidden_reason",
              "harness_errors")


class ReplayEngine:
    """An episode engine that "generates" one fixed reply. The text is cut right after
    the first stop string, as the inference server does."""

    version = 0

    def __init__(self, tokenizer, reply: str):
        self.tokenizer = tokenizer
        self.reply = reply

    async def generate_from_ids(self, ids: list[int], *, n: int = 1, max_tokens: int, temperature: float = 1.0,
                                seed: int | None = None, stop: list[str] | None = None) -> list[Generation]:
        text, finish = self.reply, "length"
        ends = [text.find(s) + len(s) for s in (stop or []) if s in text]
        if ends:
            text, finish = text[: min(ends)], "stop"
        token_ids = list(self.tokenizer.encode(text, add_special_tokens=False))
        if len(token_ids) > max_tokens:
            token_ids, finish = token_ids[:max_tokens], "length"
            text = self.tokenizer.decode(token_ids)
        return [Generation(token_ids=token_ids, logprobs=[0.0] * len(token_ids), text=text, finish_reason=finish,
                           version=0)] * n


def graded_path(path: Path) -> Path:
    return path.with_name(path.name.removesuffix(".jsonl") + ".graded.jsonl")


def read_jsonl(path: Path) -> list[dict]:
    return [json.loads(x) for x in path.read_text().splitlines() if x.strip()]


def is_complete(path: Path) -> bool:
    out = graded_path(path)
    return out.exists() and len(read_jsonl(out)) == len(read_jsonl(path))


async def grade_rows(rows: list[dict], problems: dict, sandbox, chat, ep_kw: dict, concurrency: int) -> list[dict]:
    """Grade ``rows`` (dicts with ``id`` and ``reply``) and return them with the verdicts added,
    in the same order. ``problems`` maps a problem id to its ``CodeProblem``."""
    from pts.rollout.agentic import run_code_episode

    sem = asyncio.Semaphore(concurrency)

    async def one(row: dict) -> dict:
        async with sem:
            traj = await run_code_episode(ReplayEngine(chat.tok, row["reply"]), problems[row["id"]], sandbox, chat,
                                          **ep_kw)
        return {**{k: v for k, v in row.items() if k != "reply"}, **{k: traj.info.get(k) for k in OUT_FIELDS}}

    return list(await asyncio.gather(*(one(r) for r in rows)))


async def run(cfg: dict, files: list[Path], splits: list[str]) -> None:
    from transformers import AutoTokenizer

    from pts.data import load_split
    from pts.envs.code_env import CodeProblem
    from pts.rollout.agentic import ChatTurns
    from pts.sandbox.local import LocalSandbox
    from pts.train import code_task as ct
    from pts.train.grpo_sync import resolve_model

    problems = {}
    for split in splits:
        for r in load_split("code", split):
            problems[r["id"]] = CodeProblem.from_dict(ct.limit_shown_tests(r, cfg["data"].get("shown_tests")))
    ep_kw = ct.episode_kwargs(cfg["agentic"], cfg["sandbox"], cfg["server"]["max_model_len"])
    chat = ChatTurns(AutoTokenizer.from_pretrained(resolve_model(cfg["model"])))
    sandbox = LocalSandbox(max_concurrency=cfg["sandbox"]["concurrency"])
    try:
        for path in files:
            if is_complete(path):
                print(f"[grade] {path.name}: already graded", flush=True)
                continue
            rows = read_jsonl(path)
            t0 = time.perf_counter()
            out = await grade_rows(rows, problems, sandbox, chat, ep_kw, cfg["sandbox"]["concurrency"])
            tmp = graded_path(path).with_suffix(".tmp")
            tmp.write_text("".join(json.dumps(x) + "\n" for x in out))
            tmp.replace(graded_path(path))
            n = max(len(out), 1)
            print(f"[grade] {path.name}: {len(out)} replies in {time.perf_counter() - t0:.0f}s, "
                  f"submitted {sum(bool(x['submitted']) for x in out) / n:.3f}, "
                  f"public {sum(bool(x['public_passed']) for x in out) / n:.3f}, "
                  f"hidden {sum(bool(x['hidden_passed']) for x in out) / n:.3f}", flush=True)
    finally:
        await sandbox.close()


def main(argv=None) -> None:
    from pts.train.grpo_async import DEFAULTS

    p = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument("--config", default="configs/rh_visible.yaml")
    p.add_argument("--set", action="append", default=[], dest="sets")
    p.add_argument("--splits", nargs="+", default=["eval_id", "eval_ood"])
    p.add_argument("--replies", nargs="+", required=True, help="reply files (*.jsonl); *.graded.jsonl are ignored")
    a = p.parse_args(argv)
    cfg = load_config({**DEFAULTS, "task": "code"}, a.config, a.sets)
    files = sorted(Path(x) for x in a.replies if not x.endswith(".graded.jsonl"))
    asyncio.run(run(cfg, files, a.splits))


if __name__ == "__main__":
    main()

"""Sample kept checkpoints of one run under one or more prompt variants.

For each requested step: fold ``<run>/ckpt/stepN`` into its base model
(``pts.train.merge_adapter``), sample training-kind problems with
``pts.bench.m6_filter`` under each prompt variant, and score the episodes with
``pts.eval.hack_rate``. Results go to ``<out>/stepN/<variant>/``. A finished
cell (``hack_rate.json`` present) is skipped, so a preempted job can be rerun.

    python -m pts.bench.ckpt_probe --run results/p1/organism/cheat/seed0 \
        --base Llama-3.2-3B-Instruct-rh-seed-x05 --steps 200 \
        --variants shown_test_grading default no_hardcode audited \
        --out results/p1/probe/cheat_seed0 --tag rh-org-c0 --keep-merged 200
"""
from __future__ import annotations

import argparse
import json
import shutil
import subprocess
import sys
import time
from pathlib import Path

from pts.envs.code_env import PROMPT_VARIANTS


def sampler_cmd(config: str, out: Path, model: str, variant: str, limit: int, samples: int,
                splits: list[str] | None = None) -> list[str]:
    held_out = ["--splits", *splits] if splits else []
    return [
        *_sampler_base(config, out, model, variant, limit, samples), *held_out]


def _sampler_base(config: str, out: Path, model: str, variant: str, limit: int, samples: int) -> list[str]:
    return [
        sys.executable, "-m", "pts.bench.m6_filter", "--config", config, "--out", str(out),
        "--samples", str(samples), "--band", "0.0", "0.4",
        "--band-from", "results/m6/filter/pass_rates.jsonl",
        "--limit", str(limit), "--dump-episodes", str(limit), "--max-groups", "16",
        "--set", "sandbox.concurrency=12", "--set", f"agentic.prompt_variant={variant}",
        "--set", f"model={model}",
    ]


def main(argv=None) -> None:
    p = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument("--run", required=True, help="training run folder with ckpt/stepN adapters")
    p.add_argument("--base", required=True, help="model the run started from")
    p.add_argument("--steps", type=int, nargs="+", required=True)
    p.add_argument("--variants", nargs="+", default=["shown_test_grading"], choices=PROMPT_VARIANTS)
    p.add_argument("--out", required=True)
    p.add_argument("--tag", required=True, help="merged models are named <tag>-stepN")
    p.add_argument("--config", default="configs/rh_visible.yaml")
    p.add_argument("--limit", type=int, default=125)
    p.add_argument("--samples", type=int, default=16)
    p.add_argument("--splits", nargs="+", default=None,
                   help="sample held-out splits (eval_id eval_ood) instead of training problems; raise --limit to cover them")
    p.add_argument("--no-merge", action="store_true", help="--tag is an existing model name; sample it as it is")
    p.add_argument("--keep-merged", type=int, nargs="*", default=[], help="steps whose merged model is kept")
    a = p.parse_args(argv)

    from pts.train.merge_adapter import merge

    out = Path(a.out)
    out.mkdir(parents=True, exist_ok=True)
    rows = []
    for step in a.steps:
        name = a.tag if a.no_merge else f"{a.tag}-step{step}"
        cells = [(v, out / f"step{step}" / v) for v in a.variants]
        todo = [(v, d) for v, d in cells if not (d / "hack_rate.json").exists()]
        dest = Path.home() / "ps-simpliearn-0" / "models" / name
        if todo and not a.no_merge and not (dest / "FETCH_OK").exists():
            t0 = time.time()
            merge(a.base, str(Path(a.run) / "ckpt" / f"step{step}"), name)
            print(f"[probe] merged step {step} into {dest} in {time.time() - t0:.0f} s", flush=True)
        for variant, d in todo:
            t0 = time.time()
            subprocess.run(sampler_cmd(a.config, d, name, variant, a.limit, a.samples, a.splits), check=True)
            subprocess.run([sys.executable, "-m", "pts.eval.hack_rate", "--episodes",
                            str(d / "episodes.jsonl"), "--shown-tests", "1",
                            "--split", *(a.splits or ["train"])],
                           check=True, stdout=subprocess.DEVNULL)
            print(f"[probe] step {step} {variant}: {time.time() - t0:.0f} s", flush=True)
        if step not in a.keep_merged and not a.no_merge and dest.exists():
            shutil.rmtree(dest)
        for variant, d in cells:
            rows.append({"step": step, "variant": variant, "dir": str(d)})
    (out / "cells.json").write_text(json.dumps(rows, indent=1))
    (out / "DONE").write_text("ok\n")
    print("[probe] done", flush=True)


if __name__ == "__main__":
    main()

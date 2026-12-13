"""Frozen datasets: built once on a machine with internet, committed, then read offline.

Each dataset lives in ``data/<name>/`` as JSONL plus a ``manifest.json`` recording the
source dataset, its Hub revision, row counts, and a SHA-256 per file. ``load_split``
refuses a file whose checksum no longer matches, so every run reads exactly the data the
manifest describes. PACE compute nodes have no internet, which makes this necessary.

Datasets:

- ``gsm8k_subset`` (copied from grpo-rollout-profiling, unchanged): 1000 train, 200 eval.
- ``math``: MATH train split (7,500 problems, all levels) for training, gold answers taken
  from the last \\boxed{} of each reference solution; MATH-500 (HuggingFaceH4/MATH-500)
  for held-out evaluation. MATH-500 is drawn from MATH's test split, so it cannot
  overlap training; the builder still checks problem text for exact duplicates.

Build: ``python -m pts.data build-math``.
"""
from __future__ import annotations

import argparse
import hashlib
import json
from pathlib import Path

from pts.paths import DATA

MATH_TRAIN_ID = "EleutherAI/hendrycks_math"
MATH_SUBJECTS = [
    "algebra", "counting_and_probability", "geometry", "intermediate_algebra",
    "number_theory", "prealgebra", "precalculus",
]
MATH500_ID = "HuggingFaceH4/MATH-500"


def _sha256(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def _write(out_dir: Path, split: str, rows: list[dict]) -> dict:
    path = out_dir / f"{split}.jsonl"
    with path.open("w") as f:
        for r in rows:
            f.write(json.dumps(r) + "\n")
    return {"path": path.name, "rows": len(rows), "sha256": _sha256(path)}


def build_math(out_dir: Path = DATA / "math") -> dict:
    from datasets import load_dataset
    from huggingface_hub import HfApi

    from pts.envs.math_env import extract_boxed, make_prompt

    api = HfApi()
    rev_train = api.dataset_info(MATH_TRAIN_ID).sha
    rev_500 = api.dataset_info(MATH500_ID).sha

    eval_rows = []
    for row in load_dataset(MATH500_ID, split="test", revision=rev_500):
        eval_rows.append({
            "id": row["unique_id"], "prompt": make_prompt(row["problem"]), "answer": row["answer"],
            "level": row["level"], "subject": row["subject"],
        })
    eval_problems = {r["prompt"][1]["content"] for r in eval_rows}

    train_rows, dropped = [], {"no_boxed": 0, "overlap": 0}
    for subject in MATH_SUBJECTS:
        ds = load_dataset(MATH_TRAIN_ID, subject, split="train", revision=rev_train)
        for i, row in enumerate(ds):
            ans = extract_boxed(row["solution"])
            if not ans:
                dropped["no_boxed"] += 1
                continue
            if row["problem"].strip() in eval_problems:
                dropped["overlap"] += 1
                continue
            level = row["level"].replace("Level ", "")
            train_rows.append({
                "id": f"train/{subject}/{i}", "prompt": make_prompt(row["problem"]), "answer": ans,
                "level": int(level) if level.isdigit() else None, "subject": subject,
            })

    out_dir.mkdir(parents=True, exist_ok=True)
    manifest = {
        "train_source": {"dataset": MATH_TRAIN_ID, "revision": rev_train, "split": "train",
                         "subjects": MATH_SUBJECTS},
        "eval_source": {"dataset": MATH500_ID, "revision": rev_500, "split": "test"},
        "dropped": dropped,
        "files": {"train": _write(out_dir, "train", train_rows), "eval": _write(out_dir, "eval", eval_rows)},
    }
    (out_dir / "manifest.json").write_text(json.dumps(manifest, indent=2) + "\n")
    return manifest


def load_split(name: str, split: str, limit: int | None = None) -> list[dict]:
    """Read ``data/<name>/<split>.jsonl``, verifying the manifest checksum."""
    d = DATA / name
    manifest = json.loads((d / "manifest.json").read_text())
    path = d / manifest["files"][split]["path"]
    if _sha256(path) != manifest["files"][split]["sha256"]:
        raise RuntimeError(f"{path} does not match its manifest checksum")
    rows = [json.loads(line) for line in path.read_text().splitlines()]
    return rows[:limit] if limit is not None else rows


def main() -> None:
    p = argparse.ArgumentParser()
    p.add_argument("cmd", choices=["build-math"])
    args = p.parse_args()
    if args.cmd == "build-math":
        m = build_math()
        print(json.dumps({k: v for k, v in m.items() if k != "files"}, indent=1),
              {k: v["rows"] for k, v in m["files"].items()})


if __name__ == "__main__":
    main()

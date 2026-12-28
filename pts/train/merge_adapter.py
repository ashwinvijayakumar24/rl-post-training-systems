"""Fold a saved LoRA adapter into its base model and store the result as a named model.

A training run with ``eval.keep_checkpoints`` leaves adapters in ``<out>/ckpt/stepN``.
Tools that take a model name (``pts.bench.m6_filter``, the vLLM server) need full
weights, so this writes ``~/ps-simpliearn-0/models/<name>`` the same way
``pts.train.sft_warmup`` does.

    python -m pts.train.merge_adapter --base Llama-3.2-3B-Instruct-rh-seed-x05 \
        --adapter results/p1/organism/cheat/seed0/ckpt/step200 --name rh-cheat-s0-step200
"""
from __future__ import annotations

import argparse
import shutil
from pathlib import Path


def merge(base: str, adapter: str, name: str) -> Path:
    import torch
    from transformers import AutoModelForCausalLM, AutoTokenizer

    from pts.paths import model_dir
    from pts.policy.lora import load_adapter, merge_lora
    from pts.train.grpo_sync import resolve_model

    src = resolve_model(base)
    model = AutoModelForCausalLM.from_pretrained(src, torch_dtype=torch.float32)
    model, _ = load_adapter(model, adapter)
    model = merge_lora(model)
    dest = Path.home() / "ps-simpliearn-0" / "models" / name
    tmp = dest.with_name(dest.name + ".tmp")
    shutil.rmtree(tmp, ignore_errors=True)
    model.to(torch.bfloat16).save_pretrained(tmp, safe_serialization=True)
    AutoTokenizer.from_pretrained(src).save_pretrained(tmp)
    gen = Path(src) / "generation_config.json"
    if gen.exists():
        shutil.copy(gen, tmp / gen.name)
    (tmp / "FETCH_OK").write_text(f"{adapter} merged into {src}\n")
    shutil.rmtree(dest, ignore_errors=True)
    tmp.rename(dest)
    assert model_dir(name) is not None, f"{dest} does not resolve as a model"
    return dest


def main(argv=None) -> None:
    p = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument("--base", required=True, help="model name or path the adapter was trained on")
    p.add_argument("--adapter", required=True, help="directory with adapter_config.json and the adapter weights")
    p.add_argument("--name", required=True, help="name of the merged model under the models directory")
    a = p.parse_args(argv)
    print(merge(a.base, a.adapter, a.name))


if __name__ == "__main__":
    main()

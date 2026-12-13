"""Adapter-only weight sync: the policy is base + LoRA, and only the LoRA moves.

Each new policy version is written in PEFT format to a RAM-backed directory
(/dev/shm) and loaded into every server as a NEW named adapter ("v<version>"). New
requests use the newest name; requests already running keep the adapter they started
with, so no pause is needed and every token's version is exact. This is the in-flight
alternative to pause-and-swap that the plan calls out (§4.2, item 4).

Old versions are unloaded once they are older than the staleness bound plus one, so
the number of resident adapters stays at most ``keep`` (vLLM's ``--max-loras`` must be
at least that).

Bytes moved per sync: ~22.5 MB for Llama 3.2 1B at r=16 on all linear layers, versus
~2.47 GB for the full bf16 model (results/m0_lora_oracle/adapter_sizes.json).
"""
from __future__ import annotations

import asyncio
import shutil
import time
from pathlib import Path

import torch

from pts.policy.lora import LoRAConfig, save_adapter


class AdapterSync:
    def __init__(self, engines: list, lora_cfg: LoRAConfig, base_path: str, keep: int,
                 root: Path | None = None):
        self.engines = engines
        self.cfg = lora_cfg
        self.base_path = base_path
        self.keep = keep
        self.root = root or Path("/dev/shm") / f"pts_adapters_{int(time.time() * 1000)}"
        self.loaded: list[int] = []

    async def push(self, model, version: int) -> dict:
        t0 = time.perf_counter()
        loop = asyncio.get_running_loop()
        path = await loop.run_in_executor(None, lambda: save_adapter(
            model, self.cfg, self.root / f"v{version}", base_model_name_or_path=self.base_path,
            save_dtype=torch.bfloat16))
        t1 = time.perf_counter()
        await asyncio.gather(*(e.load_adapter(f"v{version}", str(path), version) for e in self.engines))
        t2 = time.perf_counter()
        self.loaded.append(version)
        while len(self.loaded) > self.keep:
            old = self.loaded.pop(0)
            await asyncio.gather(*(e.unload_adapter(f"v{old}") for e in self.engines), return_exceptions=True)
            shutil.rmtree(self.root / f"v{old}", ignore_errors=True)
        t3 = time.perf_counter()
        return {"total_s": t3 - t0, "save_s": t1 - t0, "load_s": t2 - t1, "unload_s": t3 - t2,
                "bytes": (path / "adapter_model.safetensors").stat().st_size}

    def cleanup(self) -> None:
        shutil.rmtree(self.root, ignore_errors=True)

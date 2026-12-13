"""Client for one ``vllm serve`` process: generation, weight updates, adapters, pause.

Generation is token-in, token-out. The prompt is rendered and tokenized once on the
client with the model's chat template and sent as token ids to /v1/completions with
``return_token_ids``, so the trajectory records the exact ids the server saw and
produced. Re-tokenizing decoded text can yield different ids, which would make the
trainer score tokens the sampler never produced.

Weight updates use vLLM's native NCCL weight-transfer engine. The trainer joins a
2-rank NCCL group as rank 0 (the server's worker is rank 1). An update is:

    POST /start_weight_update
    POST /update_weights {names, dtype_names, shapes}   (server blocks in NCCL receive)
      ... concurrently the trainer broadcasts the tensors in the same order ...
    POST /finish_weight_update {weight_version}

"packed" mode (fixed at init) concatenates tensors into buffers of a fixed size and
broadcasts one buffer at a time, double-buffered on two CUDA streams; unpacked mode
broadcasts each tensor separately. Both are measured in M2.
"""
from __future__ import annotations

import asyncio
import time

import aiohttp

from pts.core.trajectory import Trajectory


class HTTPEngine:
    def __init__(self, port: int, tokenizer, host: str = "127.0.0.1", max_concurrency: int = 256):
        self.base = f"http://{host}:{port}"
        self.tokenizer = tokenizer
        self.version = 0
        self.adapter: str | None = None  # LoRA adapter name used for generation, if any
        self._sem = asyncio.Semaphore(max_concurrency)
        self._session: aiohttp.ClientSession | None = None
        self.comm = None

    async def _sess(self) -> aiohttp.ClientSession:
        if self._session is None or self._session.closed:
            self._session = aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=None))
        return self._session

    async def post(self, path: str, json: dict | None = None, params: dict | None = None) -> dict:
        s = await self._sess()
        async with s.post(self.base + path, json=json, params=params) as r:
            body = await r.text()
            if r.status != 200:
                raise RuntimeError(f"POST {path} -> {r.status}: {body[:500]}")
            import json as _j

            return _j.loads(body) if body else {}

    async def close(self) -> None:
        if self._session is not None:
            await self._session.close()

    # ---- generation -------------------------------------------------------------
    def prompt_ids(self, row: dict) -> list[int]:
        return self.tokenizer.apply_chat_template(row["prompt"], add_generation_prompt=True, tokenize=True,
                                                  return_dict=False)

    async def generate_group(self, row: dict, n: int, max_tokens: int, temperature: float = 1.0,
                             seed: int | None = None) -> list[Trajectory]:
        """``n`` completions of one prompt (one GRPO group), tagged with the engine's
        weight version at submission time."""
        ids = row.get("_prompt_ids") or self.prompt_ids(row)
        payload = {"model": self.adapter or "policy", "prompt": ids, "n": n, "temperature": temperature,
                   "top_p": 1.0, "max_tokens": max_tokens, "logprobs": 0, "return_token_ids": True,
                   "return_tokens_as_token_ids": True}
        if seed is not None:
            payload["seed"] = seed
        version = self.version
        async with self._sem:
            t0 = time.perf_counter()
            res = await self.post("/v1/completions", payload)
            dt = time.perf_counter() - t0
        trajs = []
        for c in res["choices"]:
            toks = c["token_ids"]
            lps = c["logprobs"]["token_logprobs"]
            trajs.append(Trajectory(group_id=row["id"], prompt_ids=list(ids), completion_ids=list(toks),
                                    behavior_logprobs=[float(x) for x in lps], policy_version=version,
                                    finish_reason=c.get("finish_reason") or "stop",
                                    info={"text": c["text"], "answer": row["answer"], "latency_s": dt}))
        return trajs

    async def greedy(self, rows: list[dict], max_tokens: int) -> list[str]:
        async def one(row):
            payload = {"model": self.adapter or "policy", "prompt": self.prompt_ids(row), "temperature": 0.0,
                       "max_tokens": max_tokens}
            async with self._sem:
                return (await self.post("/v1/completions", payload))["choices"][0]["text"]

        return await asyncio.gather(*(one(r) for r in rows))

    # ---- full-weight transfer over NCCL --------------------------------------------
    async def init_weight_transfer(self, master_port: int, packed: bool, buffer_bytes: int | None = None,
                                   num_buffers: int = 2) -> None:
        """Join the trainer (rank 0, current CUDA device) and the server (rank 1)."""
        from vllm.distributed.weight_transfer.nccl_common import trainer_init

        info = {"master_address": "127.0.0.1", "master_port": master_port, "rank_offset": 1, "world_size": 2,
                "packed": packed, "packed_num_buffers": num_buffers}
        if buffer_bytes:
            info["packed_buffer_size_bytes"] = buffer_bytes
        self.packed, self.buffer_bytes, self.num_buffers = packed, buffer_bytes, num_buffers
        loop = asyncio.get_running_loop()
        # the server blocks in the NCCL rendezvous, so the trainer must join concurrently
        server = asyncio.ensure_future(self.post("/init_weight_transfer_engine", {"init_info": info}))
        self.comm = await loop.run_in_executor(None, trainer_init, info)
        await server

    async def push_full_weights(self, named_tensors: list[tuple[str, "object"]], version: int) -> dict:
        """Broadcast ``named_tensors`` (already on GPU, already in the serving dtype).

        Returns a breakdown: HTTP control time, NCCL send time (trainer side, synchronized),
        and total wall time.
        """
        import torch

        meta = {"names": [n for n, _ in named_tensors],
                "dtype_names": [str(t.dtype).removeprefix("torch.") for _, t in named_tensors],
                "shapes": [list(t.shape) for _, t in named_tensors]}
        t0 = time.perf_counter()
        await self.post("/start_weight_update", {})
        t1 = time.perf_counter()
        recv = asyncio.ensure_future(self.post("/update_weights", {"update_info": meta}))
        loop = asyncio.get_running_loop()

        def send():
            if self.packed:
                from vllm.distributed.weight_transfer.packed_tensor import packed_nccl_broadcast_producer

                kw = {"buffer_size_bytes": self.buffer_bytes} if self.buffer_bytes else {}
                packed_nccl_broadcast_producer(iterator=iter(named_tensors), group=self.comm, src=0,
                                               post_iter_func=lambda item: item[1], num_buffers=self.num_buffers,
                                               **kw)
            else:
                for _, t in named_tensors:
                    self.comm.broadcast(t, src=0, stream=torch.cuda.current_stream())
            torch.cuda.synchronize()

        await loop.run_in_executor(None, send)
        t2 = time.perf_counter()
        await recv
        t3 = time.perf_counter()
        await self.post("/finish_weight_update", {"weight_version": str(version)})
        t4 = time.perf_counter()
        self.version = version
        nbytes = sum(t.numel() * t.element_size() for _, t in named_tensors)
        return {"total_s": t4 - t0, "start_s": t1 - t0, "send_s": t2 - t1, "recv_tail_s": t3 - t2,
                "finish_s": t4 - t3, "tensors": len(named_tensors), "bytes": nbytes}

    # ---- LoRA adapters ----------------------------------------------------------------
    async def load_adapter(self, name: str, path: str, version: int) -> float:
        t0 = time.perf_counter()
        await self.post("/v1/load_lora_adapter", {"lora_name": name, "lora_path": path})
        self.adapter, self.version = name, version
        return time.perf_counter() - t0

    async def unload_adapter(self, name: str) -> None:
        await self.post("/v1/unload_lora_adapter", {"lora_name": name})

    # ---- pause / resume ----------------------------------------------------------------
    async def pause(self, mode: str = "keep") -> None:
        await self.post("/pause", params={"mode": mode})

    async def resume(self) -> None:
        await self.post("/resume")

    async def reset_prefix_cache(self) -> None:
        await self.post("/reset_prefix_cache")


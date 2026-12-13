"""Client for one ``vllm serve`` process: generation, weight updates, adapters, pause.

Generation is token-in, token-out. The prompt is rendered and tokenized once on the
client with the model's chat template and sent as token ids to /v1/completions with
``return_token_ids``, so the trajectory records the exact ids the server saw and
produced. Re-tokenizing decoded text can yield different ids, which would make the
trainer score tokens the sampler never produced.

Full-weight updates over NCCL live in ``pts.sync.full_weights`` (one broadcast reaches
every server); adapter updates in ``pts.sync.adapter_sync``. This class provides the
HTTP calls both use.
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

            if not body:
                return {}
            try:
                return _j.loads(body)
            except ValueError:  # some endpoints (e.g. /v1/load_lora_adapter) answer in plain text
                return {"text": body}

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


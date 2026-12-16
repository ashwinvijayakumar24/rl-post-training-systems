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
import re
import time
from dataclasses import dataclass

import aiohttp

from pts.core.trajectory import Trajectory


@dataclass
class Generation:
    """One completion of ``generate_from_ids``: the sampled ids and their behavior
    log-probs, the text vLLM returned (cut right after a matched stop string), why
    generation ended (``"stop"`` or ``"length"``), and the engine's weight version
    when the request was submitted."""
    token_ids: list[int]
    logprobs: list[float]
    text: str
    finish_reason: str
    version: int
    latency_s: float = 0.0




class HTTPEngine:
    def __init__(self, port: int, tokenizer, host: str = "127.0.0.1", max_concurrency: int = 256):
        self.base = f"http://{host}:{port}"
        self.tokenizer = tokenizer
        self.version = 0
        self.adapter: str | None = None  # LoRA adapter name used for generation, if any
        self._sem = asyncio.Semaphore(max_concurrency)
        self._sessions: dict[str, aiohttp.ClientSession] = {}
        self.retries = 0  # requests retried on a fresh connection after a stale one

    async def _sess(self, kind: str = "gen") -> aiohttp.ClientSession:
        """One connection pool for generation, one for control calls (pause, resume,
        weight transfer, adapters).

        Separate pools because a paused server holds every generation request open: with
        one shared pool (aiohttp's default limit is 100 connections) the multi-turn M6 runs,
        which keep up to 256 single-completion requests in flight, filled it during a
        checkpoint pause, and the ``/resume`` that would have released them waited for a
        connection forever (jobs 17156955-61 hung at their step-10 checkpoint). Under
        load the same contention made every weight push's control calls take ~2 s.
        The generation pool is unlimited: ``max_concurrency`` already bounds it."""
        s = self._sessions.get(kind)
        if s is None or s.closed:
            # No connection reuse (force_close): a pooled keep-alive connection can be one
            # the server has just closed (uvicorn drops them after 5 s idle), and writing to
            # it fails with ServerDisconnectedError or ECONNRESET before the request is
            # processed. A 2 s client-side keep-alive was not enough: under load aiohttp's
            # idle-connection timer fires late (M6 job 17163966 got a reset on a live
            # server). A new localhost connection per request costs well under 1 ms.
            conn = aiohttp.TCPConnector(force_close=True, limit=0 if kind == "gen" else 16)
            s = self._sessions[kind] = aiohttp.ClientSession(connector=conn,
                                                             timeout=aiohttp.ClientTimeout(total=None))
        return s

    async def post(self, path: str, json: dict | None = None, params: dict | None = None) -> dict:
        # a reset on a completion is retried as well; control calls are not, since a
        # weight-transfer call may have been half processed
        retry_on = ((aiohttp.ServerDisconnectedError, aiohttp.ClientOSError) if path == "/v1/completions"
                    else aiohttp.ServerDisconnectedError)
        try:
            return await self._post_once(path, json, params)
        except retry_on:
            # Retry once (M6 continuations 17162299 and 17162488 failed on a live server).
            # A second failure means the server really is gone.
            # Generation retries are safe for the loss: the behaviour log-probs come back
            # with the completion, from the weights that actually produced it.
            self.retries += 1
            return await self._post_once(path, json, params, fresh=True)

    async def _post_once(self, path: str, json: dict | None, params: dict | None, fresh: bool = False) -> dict:
        if fresh:
            async with aiohttp.ClientSession(connector=aiohttp.TCPConnector(force_close=True),
                                             timeout=aiohttp.ClientTimeout(total=None)) as s:
                return await self._send(s, path, json, params)
        return await self._send(await self._sess("gen" if path == "/v1/completions" else "ctl"), path, json, params)

    async def _send(self, s: aiohttp.ClientSession, path: str, json: dict | None, params: dict | None) -> dict:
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
        for s in self._sessions.values():
            await s.close()
        self._sessions.clear()

    # ---- generation -------------------------------------------------------------
    def cache_salt(self, version: int) -> str:
        """Per-version prefix-cache namespace.

        vLLM's prefix cache keys blocks by token ids only, so after a full-weight push a
        new request would reuse KV computed by the OLD weights for any prompt prefix it
        has seen (and sample, and report log-probs, from a mix of two policies). A
        version-specific ``cache_salt`` keeps each policy version's cache separate, even
        while requests from the old version are still running (``/reset_prefix_cache``
        cannot free blocks that running requests hold). Found by the M2 correctness
        check, 2026-12-13 (docs/BUILD_LOG.md)."""
        # vLLM rejects salts over 128 characters or containing '@', '/', '\\' or NUL.
        name = re.sub(r"[@/\\\x00]", "_", self.adapter or "policy")[:100]
        return f"{name}-v{version}"

    def prompt_ids(self, row: dict) -> list[int]:
        return self.tokenizer.apply_chat_template(row["prompt"], add_generation_prompt=True, tokenize=True,
                                                  return_dict=False)

    async def generate_group(self, row: dict, n: int, max_tokens: int, temperature: float = 1.0,
                             seed: int | None = None) -> list[Trajectory]:
        """``n`` completions of one prompt (one GRPO group), tagged with the engine's
        weight version at submission time."""
        ids = row.get("_prompt_ids") or self.prompt_ids(row)
        version = self.version
        payload = {"model": self.adapter or "policy", "prompt": ids, "n": n, "temperature": temperature,
                   "top_p": 1.0, "max_tokens": max_tokens, "logprobs": 0, "return_token_ids": True,
                   "return_tokens_as_token_ids": True, "cache_salt": self.cache_salt(version)}
        if seed is not None:
            payload["seed"] = seed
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

    async def generate_from_ids(self, ids: list[int], *, n: int = 1, max_tokens: int, temperature: float = 1.0,
                                seed: int | None = None, stop: list[str] | None = None) -> list[Generation]:
        """Continue from an exact token-id prefix; used by multi-turn episodes.

        Each turn of an episode re-sends the whole conversation so far as token ids.
        vLLM's prefix cache recognizes the shared prefix, so only the new tokens are
        prefilled, as long as the episode stays on this engine (sticky routing).

        ``stop`` strings end generation and are kept in the output
        (``include_stop_str_in_output``), so the action tag is part of the model's own
        tokens. vLLM matches stop strings on detokenized text, so the last token may run
        a few characters past the tag (Llama has a single ``/>\\n\\n`` token, for
        example). ``token_ids`` keep that whole token: they are exactly what was sampled.
        """
        version = self.version
        payload = {"model": self.adapter or "policy", "prompt": list(ids), "n": n, "temperature": temperature,
                   "top_p": 1.0, "max_tokens": max_tokens, "logprobs": 0, "return_token_ids": True,
                   "return_tokens_as_token_ids": True, "cache_salt": self.cache_salt(version)}
        if stop:
            payload["stop"] = list(stop)
            payload["include_stop_str_in_output"] = True
        if seed is not None:
            payload["seed"] = seed
        async with self._sem:
            t0 = time.perf_counter()
            res = await self.post("/v1/completions", payload)
            dt = time.perf_counter() - t0
        return [Generation(token_ids=list(c["token_ids"]),
                           logprobs=[float(x) for x in c["logprobs"]["token_logprobs"]],
                           text=c["text"], finish_reason=c.get("finish_reason") or "stop", version=version,
                           latency_s=dt)
                for c in res["choices"]]

    async def greedy(self, rows: list[dict], max_tokens: int) -> list[str]:
        async def one(row):
            payload = {"model": self.adapter or "policy", "prompt": self.prompt_ids(row), "temperature": 0.0,
                       "max_tokens": max_tokens, "cache_salt": self.cache_salt(self.version)}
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


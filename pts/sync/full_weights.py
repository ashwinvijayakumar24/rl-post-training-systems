"""Full-weight sync from the trainer to N vLLM servers with ONE NCCL broadcast.

Group layout: the trainer is rank 0; server i is rank 1 + i (``rank_offset``). A
broadcast from rank 0 reaches every server at once, so pushing to 3 servers costs about
the same as pushing to 1 (the GPUs receive in parallel over NVLink/PCIe).

Two encodings, chosen when the group is created (both sides must agree):

- unpacked: one ``broadcast`` per parameter tensor (147 for Llama 3.2 1B). Each call
  has fixed launch and synchronization overhead, which dominates for small tensors.
- packed: parameters are copied into a contiguous buffer of ``buffer_bytes`` and the
  buffer is broadcast; two buffers alternate on two CUDA streams so packing the next
  buffer overlaps sending the current one. This is the "bucketed" sync of docs/DESIGN.md §4.2.

Update protocol per push (all servers in parallel): /start_weight_update, then
/update_weights (servers block in NCCL receive) concurrently with the trainer's
broadcast, then /finish_weight_update with the new version string.
"""
from __future__ import annotations

import asyncio
import time

import torch


async def init_group(engines: list, master_port: int, packed: bool, buffer_bytes: int | None = None,
                     num_buffers: int = 2):
    from vllm.distributed.weight_transfer.nccl_common import trainer_init

    world = 1 + len(engines)
    base = {"master_address": "127.0.0.1", "master_port": master_port, "world_size": world, "packed": packed,
            "packed_num_buffers": num_buffers}
    if buffer_bytes:
        base["packed_buffer_size_bytes"] = buffer_bytes
    loop = asyncio.get_running_loop()
    servers = [asyncio.ensure_future(e.post("/init_weight_transfer_engine",
                                            {"init_info": {**base, "rank_offset": 1 + i}}))
               for i, e in enumerate(engines)]
    comm = await loop.run_in_executor(None, trainer_init, base)
    await asyncio.gather(*servers)
    return {"comm": comm, "packed": packed, "buffer_bytes": buffer_bytes, "num_buffers": num_buffers}


def _send(group: dict, named_tensors: list) -> None:
    # The tensors were made by kernels queued on the trainer's stream (the optimizer step,
    # the bf16 casts) that may still be running. _send runs in a worker thread, and the
    # packed producer copies on its own streams, so nothing orders those copies after the
    # kernels: without this, a push could send memory not yet written. That was the 3B
    # NaN of 2026-12-13 (any probe that synchronized before the push made it disappear).
    torch.cuda.synchronize()
    comm = group["comm"]
    if group["packed"]:
        from vllm.distributed.weight_transfer.packed_tensor import packed_nccl_broadcast_producer

        kw = {"buffer_size_bytes": group["buffer_bytes"]} if group["buffer_bytes"] else {}
        packed_nccl_broadcast_producer(iterator=iter(named_tensors), group=comm, src=0,
                                       post_iter_func=lambda item: item[1], num_buffers=group["num_buffers"], **kw)
    else:
        stream = torch.cuda.current_stream()
        for _, t in named_tensors:
            comm.broadcast(t, src=0, stream=stream)
    torch.cuda.synchronize()


async def push(engines: list, group: dict, named_tensors: list, version: int, pause_mode: str | None = None) -> dict:
    """Push ``named_tensors`` (on the trainer GPU, in the serving dtype) to all engines.

    ``pause_mode``: None (caller guarantees nothing is generating), "keep" (freeze
    in-flight requests, swap weights under them, resume: tokens after the swap come from
    the new weights), or "wait" (drain in-flight requests first).
    """
    meta = {"names": [n for n, _ in named_tensors],
            "dtype_names": [str(t.dtype).removeprefix("torch.") for _, t in named_tensors],
            "shapes": [list(t.shape) for _, t in named_tensors]}
    loop = asyncio.get_running_loop()
    t0 = time.perf_counter()
    if pause_mode:
        await asyncio.gather(*(e.pause(pause_mode) for e in engines))
    t_pause = time.perf_counter()
    await asyncio.gather(*(e.post("/start_weight_update", {}) for e in engines))
    t1 = time.perf_counter()
    recv = [asyncio.ensure_future(e.post("/update_weights", {"update_info": meta})) for e in engines]
    await loop.run_in_executor(None, _send, group, named_tensors)
    t2 = time.perf_counter()
    await asyncio.gather(*recv)
    t3 = time.perf_counter()
    await asyncio.gather(*(e.post("/finish_weight_update", {"weight_version": str(version)}) for e in engines))
    for e in engines:
        e.version = version
    if pause_mode:
        await asyncio.gather(*(e.resume() for e in engines))
    t4 = time.perf_counter()
    return {"total_s": t4 - t0, "pause_s": t_pause - t0, "start_s": t1 - t_pause, "send_s": t2 - t1,
            "recv_tail_s": t3 - t2, "finish_resume_s": t4 - t3, "tensors": len(named_tensors),
            "bytes": sum(t.numel() * t.element_size() for _, t in named_tensors)}


def add_tied_head(tensors: list, tied: bool) -> list:
    """Append ``lm_head.weight`` (= the input embedding) when the model ties them.

    Llama 3.2 ties its output layer to the input embedding, so HF's named_parameters()
    lists only ``model.embed_tokens.weight``. vLLM's layerwise reload treats the LM head
    as its own layer: receiving nothing for it, it puts the OLD head back as a fallback
    ("ParallelLMHead: Failed to load weights" in the server log). The server then serves
    new embeddings with the old output layer. Measured: after a push the log-prob gap was
    0.069 against 0.011 for a server loaded from disk with the same weights
    (results/m2_sync). Sending the head explicitly restores the tie."""
    names = {n for n, _ in tensors}
    if tied and "lm_head.weight" not in names:
        emb = dict(tensors).get("model.embed_tokens.weight")
        if emb is None:
            raise ValueError("tied embeddings but no model.embed_tokens.weight to send as lm_head")
        tensors = [*tensors, ("lm_head.weight", emb)]
    return tensors


def is_tied(model) -> bool:
    cfg = getattr(model, "config", None)
    return bool(getattr(cfg, "tie_word_embeddings", False))


def serving_tensors(model) -> list:
    """bf16 copies of the trainer's parameters, named as vLLM expects (HF names),
    including the tied LM head (see ``add_tied_head``)."""
    return add_tied_head([(n, p.detach().to(torch.bfloat16)) for n, p in model.named_parameters()],
                         is_tied(model))

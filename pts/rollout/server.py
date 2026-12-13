"""Start and stop ``vllm serve`` processes, one per rollout GPU.

Every server is started with the settings RL needs:

- ``--weight-transfer-config {"backend": "nccl"}`` and ``VLLM_SERVER_DEV_MODE=1``: turns
  on the native weight-update endpoints (/init_weight_transfer_engine,
  /start_weight_update, /update_weights, /finish_weight_update) and /pause, /resume.
- ``--logprobs-mode processed_logprobs``: returned log-probs are of the distribution
  actually sampled from (after temperature), i.e. true behavior log-probs.
- ``--enable-lora`` (optional) with ``VLLM_ALLOW_RUNTIME_LORA_UPDATING=1``: adapters can
  be loaded and unloaded over HTTP while the server runs, which is how adapter-only
  weight sync works.

The server's stdout/stderr go to a log file next to the run's results, so a crash in a
rollout server is never invisible.
"""
from __future__ import annotations

import json
import os
import subprocess
import sys
import time
import urllib.request
from pathlib import Path


def start_server(model_path: str, gpu: int, port: int, log_path: Path, *, gpu_memory_utilization: float = 0.85,
                 max_model_len: int = 4096, enable_lora: bool = False, max_lora_rank: int = 16, max_loras: int = 4,
                 seed: int = 0, extra: list[str] | None = None) -> subprocess.Popen:
    cmd = [
        sys.executable, "-m", "vllm.entrypoints.cli.main", "serve", model_path,
        "--host", "127.0.0.1", "--port", str(port),
        "--gpu-memory-utilization", str(gpu_memory_utilization),
        "--max-model-len", str(max_model_len), "--dtype", "bfloat16", "--seed", str(seed),
        "--weight-transfer-config", json.dumps({"backend": "nccl"}),
        "--logprobs-mode", "processed_logprobs",
        "--served-model-name", "policy",
        "--uvicorn-log-level", "warning", "--disable-log-stats",
    ]
    if enable_lora:
        cmd += ["--enable-lora", "--max-lora-rank", str(max_lora_rank), "--max-loras", str(max_loras)]
    cmd += list(extra or [])
    env = dict(os.environ)
    env.update({"CUDA_VISIBLE_DEVICES": str(gpu), "VLLM_SERVER_DEV_MODE": "1",
                "VLLM_WORKER_MULTIPROC_METHOD": "spawn", "VLLM_ALLOW_RUNTIME_LORA_UPDATING": "1"})
    log_path.parent.mkdir(parents=True, exist_ok=True)
    log = open(log_path, "w")
    proc = subprocess.Popen(cmd, env=env, stdout=log, stderr=subprocess.STDOUT)
    proc._log = log  # keep the handle alive with the process
    return proc


def wait_ready(port: int, proc: subprocess.Popen, timeout_s: float = 900.0) -> float:
    """Block until /health answers 200. Returns seconds waited. Raises if the server died."""
    t0 = time.time()
    while time.time() - t0 < timeout_s:
        if proc.poll() is not None:
            raise RuntimeError(f"vLLM server on port {port} exited with code {proc.returncode}")
        try:
            with urllib.request.urlopen(f"http://127.0.0.1:{port}/health", timeout=2) as r:
                if r.status == 200:
                    return time.time() - t0
        except Exception:
            pass
        time.sleep(2)
    raise TimeoutError(f"vLLM server on port {port} not ready after {timeout_s}s")


def stop_server(proc: subprocess.Popen) -> None:
    if proc.poll() is None:
        proc.terminate()
        try:
            proc.wait(timeout=60)
        except subprocess.TimeoutExpired:
            proc.kill()
    getattr(proc, "_log", None) and proc._log.close()

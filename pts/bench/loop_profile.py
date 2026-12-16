"""Run the async trainer with its event loop instrumented, to see what blocks it.

The trainer's event loop serves generation requests, sandbox launches and the weight
push's control calls on one thread. Anything that holds that thread delays all of them.
This wrapper records, without changing the trainer:

- every event-loop callback longer than ``SLOW_S``, with the coroutine it belongs to;
- every subprocess launch made on the loop's thread (time inside ``subprocess.Popen``);
- the window of every weight push, so blocked time can be matched to it;
- the trainer's memory and page-table size (what a full fork() has to copy).

    python -m pts.bench.loop_profile --profile-out DIR/profile.json <pts.train.grpo_async args>
"""
from __future__ import annotations

import asyncio
import json
import os
import subprocess
import sys
import threading
import time
from collections import defaultdict
from pathlib import Path

import numpy as np

SLOW_S = 0.005


class Recorder:
    def __init__(self):
        self.callbacks: list[tuple[float, float, str]] = []
        self.popens: list[tuple[float, float]] = []
        self.pushes: list[tuple[float, float, dict]] = []
        self.memory: list[dict] = []

    def summary(self) -> dict:
        windows = [(a, b) for a, b, _ in self.pushes]

        def inside(t: float, dur: float) -> float:
            return sum(max(0.0, min(t + dur, b) - max(t, a)) for a, b in windows)

        by: dict[str, list[float]] = defaultdict(list)
        in_push: dict[str, float] = defaultdict(float)
        for t, d, name in self.callbacks:
            by[name].append(d)
            in_push[name] += inside(t, d)
        pop = np.array([d for _, d in self.popens])
        push_s = sum(b - a for a, b in windows)
        return {
            "launches": {"n": len(pop), "total_s": float(pop.sum()),
                         "median_ms": float(np.median(pop) * 1e3) if len(pop) else None,
                         "p90_ms": float(np.quantile(pop, 0.9) * 1e3) if len(pop) else None},
            "pushes": {"n": len(windows), "total_s": push_s,
                       "median_s": float(np.median([b - a for a, b in windows])) if windows else None,
                       "launch_s_inside": sum(inside(t, d) for t, d in self.popens),
                       "slow_callback_s_inside": sum(in_push.values()),
                       "launches_started_inside": sum(any(a <= t <= b for a, b in windows) for t, _ in self.popens)},
            "slow_callbacks": sorted(({"name": n, "n": len(v), "total_s": sum(v), "max_s": max(v),
                                       "inside_push_s": in_push[n]} for n, v in by.items()),
                                     key=lambda r: -r["total_s"])[:15],
            "memory": self.memory[-1] if self.memory else None,
            "per_push": [{"s": b - a, **{k: v for k, v in r.items() if k.endswith("_s")}} for a, b, r in self.pushes],
        }


def _memory() -> dict:
    try:
        rows = dict(ln.split(":", 1) for ln in Path("/proc/self/status").read_text().splitlines() if ":" in ln)
        return {k: int(rows[k].split()[0]) / 1024 for k in ("VmRSS", "VmSize", "VmPTE")}  # MB
    except (OSError, KeyError):
        return {}


def _name(handle) -> str:
    cb = handle._callback
    owner = getattr(cb, "__self__", None)
    if isinstance(owner, asyncio.Task):
        return "task " + getattr(owner.get_coro(), "__qualname__", "?")
    return getattr(cb, "__qualname__", type(cb).__name__)


def install(rec: Recorder) -> None:
    run = asyncio.Handle._run

    def timed_run(self):
        name = _name(self)  # before running: a finished handle drops its callback
        t = time.perf_counter()
        try:
            return run(self)
        finally:
            d = time.perf_counter() - t
            if d > SLOW_S:
                rec.callbacks.append((t, d, name))

    asyncio.Handle._run = timed_run
    init = subprocess.Popen.__init__

    def timed_init(self, *a, **kw):
        t = time.perf_counter()
        try:
            return init(self, *a, **kw)
        finally:
            if threading.current_thread() is threading.main_thread() and asyncio._get_running_loop() is not None:
                rec.popens.append((t, time.perf_counter() - t))

    subprocess.Popen.__init__ = timed_init

    from pts.sync import full_weights

    push = full_weights.push

    async def timed_push(*a, **kw):
        t = time.perf_counter()
        r = await push(*a, **kw)
        if kw.get("pause_mode"):  # pushes during training; evaluation pushes onto an idle server
            rec.pushes.append((t, time.perf_counter(), r))
            rec.memory.append(_memory())
        return r

    full_weights.push = timed_push


def main() -> None:
    args = sys.argv[1:]
    i = args.index("--profile-out")
    out = Path(args[i + 1])
    del args[i:i + 2]
    rec = Recorder()
    install(rec)
    from pts.train import grpo_async

    try:
        grpo_async.main(args)
    finally:
        out.parent.mkdir(parents=True, exist_ok=True)
        s = {"job": os.environ.get("SLURM_JOB_ID"), "args": args, **rec.summary()}
        out.write_text(json.dumps(s, indent=1) + "\n")
        print(json.dumps({k: v for k, v in s.items() if k != "per_push"}, indent=1), flush=True)


if __name__ == "__main__":
    main()

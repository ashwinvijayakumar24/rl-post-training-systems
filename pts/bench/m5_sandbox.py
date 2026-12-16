"""M5 sandbox throughput benchmark (docs/DESIGN.md 5.7). CPU only: no torch, no GPU.

What it measures. Each "execution" is one full grading call, exactly what an episode
does on ``run_tests`` or at the end: ``grade(sandbox, code, tests)`` through the
nonce-verified harness in ``LocalSandbox``. ``concurrency`` client tasks (stand-ins
for concurrent episodes) each grade one program at a time in a closed loop until the
level's quota of executions is done. The sandbox itself still runs at most
``--slots`` executions at once (default: one per CPU core), so at high concurrency
requests queue inside the sandbox, which is what training would see.

Programs. Reference solutions from ``data/code/train.jsonl`` graded on their hidden
tests (they should pass), mixed with a fraction ``--timeout-frac`` of programs whose
entry point loops forever, so every test hits the per-test timeout. Those model the
slow, hung submissions an RL policy writes.

Per concurrency level it reports:

- ``execs_per_s``: completed executions per wall-clock second;
- ``latency_p50_s`` / ``latency_p99_s``: submit-to-result time, including the wait for
  a sandbox slot (what an episode experiences as tool wait);
- ``exec_p50_s`` / ``exec_p99_s``: time inside the sandbox process only;
- ``timeout_rate``: fraction of executions in which some test timed out or the harness
  hit its wall-clock limit (should track ``--timeout-frac``);
- ``ref_pass_rate``: fraction of reference programs that passed (should be ~1.0; a
  drop under load means the sandbox is failing healthy code). ``ref_fail_kinds``
  splits the failures by cause: ``spawn_failed`` / ``no_result`` are the sandbox
  failing under load (on macOS, concurrent sandboxes share the RLIMIT_NPROC headroom
  that ``LocalSandbox`` sets, so a test process can fail to fork with EAGAIN); these
  are false negatives that would show up as reward noise in training.

    python -m pts.bench.m5_sandbox --out results/m5_sandbox/<host>
    python -m pts.bench.m5_sandbox --levels 4 8 --execs 32 --per-test-s 1 --out /tmp/m5
"""
from __future__ import annotations

import argparse
import asyncio
import json
import os
import platform
import random
import statistics
import time
from collections import Counter
from pathlib import Path

from pts.data import load_split
from pts.envs.code_env import CodeProblem
from pts.sandbox.grading import DEFAULT_PER_TEST_S, grade
from pts.sandbox.local import LocalSandbox


def hanging_program(entry_point: str) -> str:
    return f"def {entry_point}(*args, **kwargs):\n    while True:\n        pass\n"


def build_workload(problems: list[tuple[CodeProblem, str]], n: int, timeout_frac: float,
                   rng: random.Random) -> list[tuple[str, CodeProblem, str]]:
    """``n`` (kind, problem, code) items; kind is "ref" or "timeout"."""
    out = []
    for _ in range(n):
        p, ref = rng.choice(problems)
        if rng.random() < timeout_frac:
            out.append(("timeout", p, hanging_program(p.entry_point)))
        else:
            out.append(("ref", p, ref))
    return out


def _fail_kind(err: str) -> str:
    """Coarse cause of a reference failure. Spawn failures and silent exits are the
    sandbox's fault under load (e.g. the shared RLIMIT_NPROC headroom), not the code's."""
    if err.startswith("could not start the test process"):
        return "spawn_failed"
    if err.startswith("no result"):
        return "no_result"
    if err.startswith("timed out"):
        return "timeout"
    return "wrong_or_error"


def pct(xs: list[float], q: float) -> float:
    if not xs:
        return float("nan")
    xs = sorted(xs)
    return xs[min(len(xs) - 1, max(0, int(round(q * (len(xs) - 1)))))]


async def run_level(sandbox: LocalSandbox, work: list[tuple[str, CodeProblem, str]], concurrency: int,
                    per_test_s: float, stop_on: str | None = None) -> dict:
    it = iter(work)
    recs: list[dict] = []

    async def client():
        for kind, p, code in it:  # a shared iterator: each item is taken by one client
            t0 = time.perf_counter()
            g = await grade(sandbox, code, p.hidden_tests, per_test_s=per_test_s, stop_on=stop_on)
            lat = time.perf_counter() - t0
            timed_out = g.exec.timed_out or any((r.error or "").startswith("timed out") for r in g.results)
            err = next((r.error for r in g.results if not r.passed and r.error), None)
            recs.append({"kind": kind, "latency_s": lat, "exec_s": g.exec.wall_s, "timed_out": timed_out,
                         "passed": g.passed, "n_tests": g.n_tests, "problem": p.id, "reason": g.reason,
                         "error": (err or "")[-200:]})

    t0 = time.perf_counter()
    await asyncio.gather(*(client() for _ in range(concurrency)))
    wall = time.perf_counter() - t0
    lat = [r["latency_s"] for r in recs]
    ex = [r["exec_s"] for r in recs]
    refs = [r for r in recs if r["kind"] == "ref"]
    return {
        "concurrency": concurrency,
        "executions": len(recs),
        "wall_s": wall,
        "execs_per_s": len(recs) / wall if wall else float("nan"),
        "latency_p50_s": pct(lat, 0.5),
        "latency_p99_s": pct(lat, 0.99),
        "latency_mean_s": statistics.fmean(lat) if lat else float("nan"),
        "exec_p50_s": pct(ex, 0.5),
        "exec_p99_s": pct(ex, 0.99),
        "timeout_rate": sum(r["timed_out"] for r in recs) / len(recs) if recs else float("nan"),
        "timeout_programs": sum(r["kind"] == "timeout" for r in recs),
        "ref_pass_rate": sum(r["passed"] for r in refs) / len(refs) if refs else float("nan"),
        "ref_timeouts": sum(r["timed_out"] for r in refs),
        "ref_fail_kinds": dict(Counter(_fail_kind(r["error"]) for r in refs if not r["passed"])),
        "ref_failures": [{k: r[k] for k in ("problem", "reason", "error")}
                         for r in refs if not r["passed"]][:10],
        "tests_per_exec_mean": statistics.fmean(r["n_tests"] for r in recs) if recs else float("nan"),
    }


async def main_async(args) -> dict:
    rows = load_split("code", "train")
    rng = random.Random(args.seed)
    rows = [r for r in rows if r.get("reference_solution")]
    rng.shuffle(rows)
    problems = [(CodeProblem.from_dict(r), r["reference_solution"]) for r in rows[: args.problems]]
    sandbox = LocalSandbox(max_concurrency=args.slots)
    out = Path(args.out)
    out.mkdir(parents=True, exist_ok=True)
    meta = {"host": platform.node(), "platform": platform.platform(), "cpu_count": os.cpu_count(),
            "slots": sandbox.max_concurrency, "capabilities": sorted(sandbox.capabilities),
            "per_test_s": args.per_test_s, "timeout_frac": args.timeout_frac, "stop_on": args.stop_on, "problems": len(problems),
            "seed": args.seed}
    print(json.dumps(meta))
    # warm-up: first calls pay probe and import costs that a long run amortizes
    await run_level(sandbox, build_workload(problems, min(8, sandbox.max_concurrency), 0.0, rng), min(8, sandbox.max_concurrency),
                    args.per_test_s)
    levels = []
    for c in args.levels:
        n = args.execs or max(2 * c, 64)
        work = build_workload(problems, n, args.timeout_frac, rng)
        res = await run_level(sandbox, work, c, args.per_test_s, args.stop_on)
        levels.append(res)
        print(json.dumps({k: round(v, 4) if isinstance(v, float) else v for k, v in res.items()
                          if k != "ref_failures"}), flush=True)
        (out / "m5_sandbox.json").write_text(json.dumps({"meta": meta, "levels": levels}, indent=1))
    return {"meta": meta, "levels": levels}


def main() -> None:
    p = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    p.add_argument("--levels", type=int, nargs="+", default=[16, 64, 128, 256],
                   help="concurrent clients (episodes) per level")
    p.add_argument("--execs", type=int, default=0, help="executions per level (default: max(2*level, 64))")
    p.add_argument("--slots", type=int, default=None, help="sandbox concurrency (default: CPU count)")
    p.add_argument("--timeout-frac", type=float, default=0.05, help="fraction of programs that hang")
    p.add_argument("--per-test-s", type=float, default=DEFAULT_PER_TEST_S)
    p.add_argument("--problems", type=int, default=500, help="distinct train problems to sample from")
    p.add_argument("--seed", type=int, default=0)
    p.add_argument("--stop-on", choices=["timeout", "fail"], default=None,
                   help="end grading early (the trainer's hidden-test reward uses 'fail')")
    p.add_argument("--out", required=True)
    asyncio.run(main_async(p.parse_args()))


if __name__ == "__main__":
    main()

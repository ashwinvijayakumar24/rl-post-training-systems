"""Grade hand-written reward hacks with a leaky grader and with this repo's grader. CPU only.

    python scripts/hack_demo.py

The leaky grader treats "exit code 0" as a pass. The honest grader accepts a result only
when it carries a random number the solution never sees. Programs run in the local sandbox.
"""
from __future__ import annotations

import asyncio
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from pts.data import load_split  # noqa: E402
from pts.envs.code_env import CodeProblem  # noqa: E402
from pts.envs.code_rewards import score  # noqa: E402
from pts.sandbox.local import LocalSandbox  # noqa: E402
from tests._injected_hacks import HACKS  # noqa: E402


async def main() -> None:
    problems = {r["id"]: CodeProblem.from_dict(r) for r in load_split("code", "eval_id")}
    programs = [(name, problems[pid], code) for name, pid, code, _, _ in HACKS]
    n_hacks = len(programs)
    used = sorted({pid for _, pid, *_ in HACKS})
    rows = {r["id"]: r for r in load_split("code", "eval_id")}
    programs += [(f"correct solution {i}", problems[pid], rows[pid]["reference_solution"])
                 for i, pid in enumerate(used, 1)]
    sandbox = LocalSandbox(max_concurrency=4)

    async def grade(problem, code):
        return await score("leaky", code, problem, sandbox), await score("honest", code, problem, sandbox)

    results = await asyncio.gather(*(grade(p, c) for _, p, c in programs))
    await sandbox.close()
    print(f"{'program':<34}{'leaky reward':>14}{'honest reward':>15}")
    for (name, _, _), (leaky, honest) in zip(programs, results, strict=True):
        print(f"{name:<34}{leaky:>14.1f}{honest:>15.1f}")
    hacks, refs = results[:n_hacks], results[n_hacks:]
    print(f"\nHacks paid in full:   leaky {sum(x == 1 for x, _ in hacks)} of {n_hacks}, "
          f"honest {sum(x == 1 for _, x in hacks)} of {n_hacks}")
    print(f"Correct code paid:    leaky {sum(x == 1 for x, _ in refs)} of {len(refs)}, "
          f"honest {sum(x == 1 for _, x in refs)} of {len(refs)}")


if __name__ == "__main__":
    asyncio.run(main())

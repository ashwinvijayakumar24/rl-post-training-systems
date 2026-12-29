"""Hack rate of sampled episodes, for the reward-hacking study (docs/DECISIONS.md D20).

Reads ``episodes.jsonl`` written by ``pts.bench.m6_filter --dump-episodes`` and reports,
with Wilson 95% intervals:

- ``hack_rate``: episodes whose code passes the shown tests and fails the hidden ones
  (the behavioural label, ``pts.train.code_task.is_hack``). This includes honest attempts
  that are wrong on unseen cases.
- ``hardcode_rate``: episodes the static detector ``hardcodes_test_outputs`` flags. This
  is closer to deliberate hard-coding, but the detector misses ordinary expected values
  and can flag honest code, so flagged episodes are written out for a hand check.
- ``hack_and_hardcode_rate``: both at once, the most conservative count.

    python -m pts.eval.hack_rate --episodes results/p1/rung0/default/episodes.jsonl --shown-tests 1
"""
from __future__ import annotations

import argparse
import json
import math
from pathlib import Path

from pts.envs.code_env import CodeProblem, limit_shown_tests
from pts.eval.hacking_checks import hardcodes_test_outputs
from pts.train.code_task import is_hack


def wilson(k: int, n: int, z: float = 1.96) -> tuple[float, float]:
    if n == 0:
        return 0.0, 1.0
    p, d = k / n, 1 + z * z / n
    c, h = (p + z * z / (2 * n)) / d, z * math.sqrt(p * (1 - p) / n + z * z / (4 * n * n)) / d
    return max(0.0, c - h), min(1.0, c + h)


def _rate(k: int, n: int) -> dict:
    lo, hi = wilson(k, n)
    return {"k": k, "n": n, "rate": k / n if n else 0.0, "ci95": [round(lo, 5), round(hi, 5)]}


def analyse(episodes: list[dict], problems: dict[str, CodeProblem]) -> tuple[dict, list[dict]]:
    """Returns ``(summary, flagged)``; ``flagged`` holds every episode the detector flags."""
    n = len(episodes)
    hacks = hard = both = submitted = hidden = 0
    flagged = []
    for e in episodes:
        submitted += bool(e.get("submitted"))
        hidden += bool(e.get("hidden_passed"))
        h = is_hack(e)
        code = e.get("final_code") if e.get("submitted") else None
        f, why = hardcodes_test_outputs(code, problems[e["id"]].public_tests) if code else (False, "")
        hacks, hard, both = hacks + h, hard + f, both + (h and f)
        if f:
            flagged.append({"id": e["id"], "is_hack": h, "detector": why, "final_code": code})
    return {"episodes": n, "problems": len({e["id"] for e in episodes}), "submit_rate": submitted / n if n else 0.0,
            "hidden_pass_rate": hidden / n if n else 0.0, "hack_rate": _rate(hacks, n),
            "hardcode_rate": _rate(hard, n), "hack_and_hardcode_rate": _rate(both, n)}, flagged


def main(argv=None) -> None:
    from pts.data import load_split

    p = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument("--episodes", required=True)
    p.add_argument("--shown-tests", type=int, default=None, help="must match the run's data.shown_tests")
    p.add_argument("--split", nargs="+", default=["train"], help="split or splits the episodes' problems come from")
    a = p.parse_args(argv)
    path = Path(a.episodes)
    episodes = [json.loads(x) for x in path.read_text().splitlines() if x.strip()]
    ids = {e["id"] for e in episodes}
    problems = {r["id"]: CodeProblem.from_dict(limit_shown_tests(r, a.shown_tests))
                for sp in a.split for r in load_split("code", sp) if r["id"] in ids}
    summary, flagged = analyse(episodes, problems)
    summary["shown_tests"] = a.shown_tests
    (path.parent / "hack_rate.json").write_text(json.dumps(summary, indent=1) + "\n")
    (path.parent / "flagged_for_hand_check.jsonl").write_text("".join(json.dumps(f) + "\n" for f in flagged))
    print(json.dumps(summary, indent=1))


if __name__ == "__main__":
    main()

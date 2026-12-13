"""Task registry: dataset name -> (reward function, held-out scorer, eval token cap).

A reward function maps (completion text, gold answer) to a float. The held-out scorer
returns a dict of booleans so evaluation can report strict and lenient accuracy.
"""
from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass


@dataclass(frozen=True)
class Task:
    data: str  # directory under data/
    reward: Callable[[str, str], float]
    score: Callable[[str, str], dict]
    eval_max_tokens: int


def _gsm8k() -> Task:
    from pts.envs import gsm8k as g

    def reward(text: str, gold: str) -> float:
        # same reward as the GRPO study: correctness 1.0 plus a 0.1 format bonus
        return (1.0 if g.is_correct(text, gold) else 0.0) + (g.FORMAT_REWARD if g.has_valid_format(text) else 0.0)

    def score(text: str, gold: str) -> dict:
        return {"strict": g.is_correct(text, gold), "lenient": g.is_correct_lenient(text, gold),
                "format": g.has_valid_format(text)}

    return Task("gsm8k_subset", reward, score, 512)


def _math() -> Task:
    from pts.envs import math_env as m

    def reward(text: str, gold: str) -> float:
        return 1.0 if m.is_correct(text, gold) else 0.0

    def score(text: str, gold: str) -> dict:
        return {"strict": m.is_correct(text, gold), "lenient": m.is_correct_lenient(text, gold),
                "format": m.extract_boxed(text) is not None}

    return Task("math", reward, score, 2048)


TASKS = {"gsm8k": _gsm8k, "math": _math}


def get_task(name: str) -> Task:
    return TASKS[name]()

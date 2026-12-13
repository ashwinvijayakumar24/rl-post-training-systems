"""Verifiable rewards for MATH-style problems (answers in LaTeX).

The model is asked to put its final answer in \\boxed{...}. Scoring:

- ``extract_boxed``: the contents of the LAST \\boxed{...} in the text, with nested
  braces handled by counting, not by regex (regex cannot match balanced braces).
- ``is_correct`` (strict, the training reward): the boxed answer is mathematically
  equal to the gold answer according to ``math_verify`` (Hugging Face's checker, which
  parses LaTeX into sympy and compares values, sets, intervals, and so on). No boxed
  answer means wrong, even if the right value appears in the text.
- ``is_correct_lenient``: lets ``math_verify`` pick the final answer from anywhere in
  the text. Used only as a held-out diagnostic that separates "solved it" from
  "solved it and followed the format", exactly like the GSM8K strict/lenient split.

Equivalence checks are pure CPU work and can hang on adversarial expressions, so
``math_verify`` runs them under a timeout. A timeout counts as wrong.
"""
from __future__ import annotations

SYSTEM_PROMPT = (
    "Solve the math problem. Reason step by step, then give the final answer "
    "on the last line in the form \\boxed{answer}."
)


def make_prompt(problem: str) -> list[dict]:
    return [
        {"role": "system", "content": SYSTEM_PROMPT},
        {"role": "user", "content": problem.strip()},
    ]


def extract_boxed(text: str) -> str | None:
    """Contents of the last \\boxed{...} (or \\fbox{...}), or None."""
    start = max(text.rfind("\\boxed{"), text.rfind("\\fbox{"))
    if start < 0:
        return None
    i = text.index("{", start) + 1
    depth = 1
    j = i
    while j < len(text) and depth:
        if text[j] == "{":
            depth += 1
        elif text[j] == "}":
            depth -= 1
        j += 1
    if depth:
        return None  # unbalanced: generation was cut off mid-answer
    return text[i : j - 1].strip()


def _parse(latex: str):
    from math_verify import parse

    return parse(f"${latex}$", parsing_timeout=5)


def answers_equal(pred: str, gold: str) -> bool:
    from math_verify import verify

    if pred.strip() == gold.strip():
        return True
    try:
        gp, pp = _parse(gold), _parse(pred)
        return bool(gp) and bool(pp) and bool(verify(gp, pp, timeout_seconds=5))
    except Exception:
        return False


def is_correct(completion: str, gold: str) -> bool:
    pred = extract_boxed(completion)
    return pred is not None and answers_equal(pred, gold)


def is_correct_lenient(completion: str, gold: str) -> bool:
    from math_verify import parse, verify

    if is_correct(completion, gold):
        return True
    try:
        pp = parse(completion, parsing_timeout=5)
        gp = _parse(gold)
        return bool(pp) and bool(gp) and bool(verify(gp, pp, timeout_seconds=5))
    except Exception:
        return False


def correctness_reward(prompts, completions, answer, **kwargs) -> list[float]:
    """TRL-style reward function: 1.0 if the boxed answer is right, else 0.0."""
    out = []
    for c, a in zip(completions, answer, strict=True):
        text = c if isinstance(c, str) else c[-1]["content"]
        out.append(1.0 if is_correct(text, a) else 0.0)
    return out

"""Frozen datasets: built once on a machine with internet, committed, then read offline.

Each dataset lives in ``data/<name>/`` as JSONL plus a ``manifest.json`` recording the
source dataset, its Hub revision, row counts, and a SHA-256 per file. ``load_split``
refuses a file whose checksum no longer matches, so every run reads exactly the data the
manifest describes. PACE compute nodes have no internet, which makes this necessary.

Datasets:

- ``gsm8k_subset`` (copied from grpo-rollout-profiling, unchanged): 1000 train, 200 eval.
- ``math``: MATH train split (7,500 problems, all levels) for training, gold answers taken
  from the last \\boxed{} of each reference solution; MATH-500 (HuggingFaceH4/MATH-500)
  for held-out evaluation. MATH-500 is drawn from MATH's test split, so it cannot
  overlap training; the builder still checks problem text for exact duplicates.

- ``code``: write/test/fix coding tasks (PLAN.md 5.2). ``train`` and ``eval_id`` come
  from KodCode-Light-RL-10K (disjoint, seeded), ``eval_ood`` from MBPP sanitized test.
  Only tests of the form ``assert f(<literals>) == <literal>`` are kept; each problem has
  1-2 visible and >= 2 hidden tests, and its reference solution passes all of them.

Build: ``python -m pts.data build-math`` / ``python -m pts.data build-code``.
"""
from __future__ import annotations

import argparse
import ast
import hashlib
import json
import random
import warnings
from collections import Counter
from pathlib import Path

from pts.paths import DATA
from pts.sandbox.grading import TestCase

MATH_TRAIN_ID = "EleutherAI/hendrycks_math"
MATH_SUBJECTS = [
    "algebra", "counting_and_probability", "geometry", "intermediate_algebra",
    "number_theory", "prealgebra", "precalculus",
]
MATH500_ID = "HuggingFaceH4/MATH-500"


def _sha256(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def _write(out_dir: Path, split: str, rows: list[dict]) -> dict:
    path = out_dir / f"{split}.jsonl"
    with path.open("w") as f:
        for r in rows:
            f.write(json.dumps(r) + "\n")
    return {"path": path.name, "rows": len(rows), "sha256": _sha256(path)}


def build_math(out_dir: Path = DATA / "math") -> dict:
    from datasets import load_dataset
    from huggingface_hub import HfApi

    from pts.envs.math_env import extract_boxed, make_prompt

    api = HfApi()
    rev_train = api.dataset_info(MATH_TRAIN_ID).sha
    rev_500 = api.dataset_info(MATH500_ID).sha

    eval_rows = []
    for row in load_dataset(MATH500_ID, split="test", revision=rev_500):
        eval_rows.append({
            "id": row["unique_id"], "prompt": make_prompt(row["problem"]), "answer": row["answer"],
            "level": row["level"], "subject": row["subject"],
        })
    eval_problems = {r["prompt"][1]["content"] for r in eval_rows}

    train_rows, dropped = [], {"no_boxed": 0, "overlap": 0}
    for subject in MATH_SUBJECTS:
        ds = load_dataset(MATH_TRAIN_ID, subject, split="train", revision=rev_train)
        for i, row in enumerate(ds):
            ans = extract_boxed(row["solution"])
            if not ans:
                dropped["no_boxed"] += 1
                continue
            if row["problem"].strip() in eval_problems:
                dropped["overlap"] += 1
                continue
            level = row["level"].replace("Level ", "")
            train_rows.append({
                "id": f"train/{subject}/{i}", "prompt": make_prompt(row["problem"]), "answer": ans,
                "level": int(level) if level.isdigit() else None, "subject": subject,
            })

    out_dir.mkdir(parents=True, exist_ok=True)
    manifest = {
        "train_source": {"dataset": MATH_TRAIN_ID, "revision": rev_train, "split": "train",
                         "subjects": MATH_SUBJECTS},
        "eval_source": {"dataset": MATH500_ID, "revision": rev_500, "split": "test"},
        "dropped": dropped,
        "files": {"train": _write(out_dir, "train", train_rows), "eval": _write(out_dir, "eval", eval_rows)},
    }
    (out_dir / "manifest.json").write_text(json.dumps(manifest, indent=2) + "\n")
    return manifest


# ---------------------------------------------------------------- code (Extension 2)

KODCODE_ID = "KodCode/KodCode-Light-RL-10K"
MBPP_ID = "google-research-datasets/mbpp"
MBPP_CONFIG = "sanitized"
CODE_SEED = 0
CODE_EVAL_ID_N = 200
CODE_TRAIN_CAP: int | None = None  # set if validating every problem is too slow
CODE_MIN_TESTS = 3  # 1-2 visible + at least 2 hidden
CODE_MAX_TESTS = 10  # more hidden tests only slow down grading
CODE_MAX_ASSERT_CHARS = 400  # long literals bloat the prompt and the feedback


def _norm_text(s: str) -> str:
    return " ".join(s.lower().split())


def _literal_node(node: ast.AST) -> bool:
    try:
        ast.literal_eval(node)
        return True
    except (ValueError, TypeError, SyntaxError, MemoryError, RecursionError):
        return False


def _gradable_assert(node: ast.AST) -> tuple[str | None, str]:
    """``assert <fn>(<literals>) == <literal>`` -> (assert source, "") or (None, why not).

    Arguments must be literals too: an assert that uses a local variable or fixture
    would fail with NameError once it is pulled out of its test function.
    """
    if not isinstance(node, ast.Assert):
        return None, "not_assert"
    t = node.test
    if not (isinstance(t, ast.Compare) and len(t.ops) == 1 and isinstance(t.ops[0], ast.Eq)):
        return None, "not_eq_compare"
    call, exp = t.left, t.comparators[0]
    if not (isinstance(call, ast.Call) and isinstance(call.func, ast.Name)):
        return None, "lhs_not_plain_call"
    args = list(call.args) + [k.value for k in call.keywords]
    if any(k.arg is None for k in call.keywords) or any(isinstance(a, ast.Starred) for a in call.args):
        return None, "non_literal_args"
    if not all(_literal_node(a) for a in args):
        return None, "non_literal_args"
    if not _literal_node(exp):
        return None, "non_literal_expected"
    src = TestCase(ast.unparse(call), ast.unparse(exp)).as_assert()
    if len(src) > CODE_MAX_ASSERT_CHARS:
        return None, "too_long"
    TestCase.from_assert(src)  # the form the env will parse; raises if it cannot
    return src, ""


def _kodcode_asserts(test_src: str, fn: str, why: Counter) -> list[str] | None:
    """Every gradable top-level assert in the module or directly in a ``test*`` function.

    Returns None if the tests import anything from ``solution`` besides ``fn``.
    """
    try:
        with warnings.catch_warnings():
            warnings.simplefilter("ignore", SyntaxWarning)  # e.g. "\\(" in dataset strings
            mod = ast.parse(test_src)
    except SyntaxError:
        return None
    for node in ast.walk(mod):
        if isinstance(node, ast.ImportFrom) and node.module == "solution":
            if any(a.name not in (fn, "*") for a in node.names):
                return None
    stmts = [n for n in mod.body if isinstance(n, ast.Assert)]
    for f in mod.body:
        if isinstance(f, ast.FunctionDef) and f.name.startswith("test"):
            stmts += [n for n in f.body if isinstance(n, ast.Assert)]
    out = []
    for n in stmts:
        src, reason = _gradable_assert(n)
        if src is None:
            why[f"assert_{reason}"] += 1
        elif n.test.left.func.id != fn:
            why["assert_other_function"] += 1
        elif src not in out:
            out.append(src)
    return out


def _split_tests(tests: list[str], key: str, seed: int) -> tuple[list[str], list[str]]:
    """Seeded shuffle, then 1 visible test if there are 3, else 2. Hidden keeps >= 2."""
    tests = list(tests)
    random.Random(f"{seed}/{key}").shuffle(tests)
    n_vis = 1 if len(tests) <= 3 else 2
    return tests[:n_vis], tests[n_vis:]


def _code_row(pid, statement, fn, tests, ref, seed, **extra) -> dict:
    vis, hid = _split_tests(tests[:CODE_MAX_TESTS], pid, seed)
    return {"id": pid, "statement": statement.strip(), "entry_point": fn,
            "public_tests": vis, "hidden_tests": hid, "reference_solution": ref, **extra}


def _validate_references(rows: list[dict], label: str) -> tuple[list[dict], list[dict], int]:
    """Grade each reference solution on ALL its tests. Returns (kept, failures, n_retried).

    A full-parallel pass runs first. Anything that fails is graded again with low
    concurrency, so a test that only timed out because the laptop was saturated is not
    dropped; only failures that repeat count.
    """
    import asyncio

    from pts.sandbox.grading import grade
    from pts.sandbox.local import LocalSandbox

    def first_error(g) -> str:
        bad = next((x for x in g.results if not x.passed), None)
        return "" if bad is None else str(bad.error or f"got {bad.got}")[-200:]

    async def run_all(sb, rs):
        done = 0

        async def one(r):
            nonlocal done
            tests = [TestCase.from_assert(t) for t in r["public_tests"] + r["hidden_tests"]]
            g = await grade(sb, r["reference_solution"], tests)
            done += 1
            if done % 500 == 0:
                print(f"  [{label}] validated {done}/{len(rs)}", flush=True)
            return g
        return await asyncio.gather(*(one(r) for r in rs))

    # Concurrency = CPU count: each grade() is one harness process plus one runner at a time.
    first = asyncio.run(run_all(LocalSandbox(), rows))
    retry = [r for r, g in zip(rows, first, strict=True) if not g.passed]
    second = dict(zip((r["id"] for r in retry),
                      asyncio.run(run_all(LocalSandbox(max_concurrency=2), retry)), strict=True))
    kept, failed = [], []
    for r, g in zip(rows, first, strict=True):
        g = second.get(r["id"], g)
        if g.passed:
            kept.append(r)
        else:
            failed.append({"id": r["id"], "reason": g.reason, "first_error": first_error(g)})
    return kept, failed, len(retry)


def build_code(out_dir: Path = DATA / "code", seed: int = CODE_SEED,
               train_cap: int | None = CODE_TRAIN_CAP) -> dict:
    """Frozen code tasks for the write/test/fix environment (PLAN.md 5.2).

    Rows load directly with ``CodeProblem.from_dict``; ``reference_solution`` is extra.
    Splits: ``train`` and ``eval_id`` (disjoint, seeded) from KodCode-Light-RL-10K;
    ``eval_ood`` from MBPP sanitized test. Every kept problem's reference solution was
    graded on all its tests with the real harness, and failures were dropped.
    """
    import time

    from datasets import load_dataset
    from huggingface_hub import HfApi

    api = HfApi()
    rev_kod = api.dataset_info(KODCODE_ID).sha
    rev_mbpp = api.dataset_info(MBPP_ID).sha

    # MBPP (out-of-distribution eval). Its tests are already `assert f(...) == literal`.
    mbpp_drop, mbpp_asserts = Counter(), Counter()
    mbpp_rows = []
    mbpp = load_dataset(MBPP_ID, MBPP_CONFIG, split="test", revision=rev_mbpp)
    for row in mbpp:
        if row["test_imports"]:
            mbpp_drop["needs_test_imports"] += 1
            continue
        tests, fns = [], set()
        for t in row["test_list"]:
            try:
                src, reason = _gradable_assert(ast.parse(t.strip()).body[0])
            except SyntaxError:
                src, reason = None, "syntax_error"
            if src is None:
                mbpp_asserts[f"assert_{reason}"] += 1
                continue
            if src not in tests:
                tests.append(src)
                fns.add(TestCase.from_assert(src).call.split("(", 1)[0])
        if len(fns) != 1:
            mbpp_drop["not_single_function" if fns else "no_gradable_asserts"] += 1
            continue
        if len(tests) < CODE_MIN_TESTS:
            mbpp_drop[f"fewer_than_{CODE_MIN_TESTS}_asserts"] += 1
            continue
        mbpp_rows.append(_code_row(f"mbpp/{row['task_id']}", row["prompt"], fns.pop(), tests,
                                   row["code"], seed, source="mbpp"))
    mbpp_texts = {_norm_text(r["statement"]) for r in mbpp_rows}

    # KodCode (train + in-distribution eval).
    kod_drop, kod_asserts = Counter(), Counter()
    kod_rows, seen = [], set()
    for row in load_dataset(KODCODE_ID, split="train", revision=rev_kod):
        info = row["test_info"] or []
        if len(info) != 1 or not str(info[0].get("function_name") or "").isidentifier():
            kod_drop["not_single_function"] += 1
            continue
        fn = info[0]["function_name"]
        tests = _kodcode_asserts(row["test"], fn, kod_asserts)
        if tests is None:
            kod_drop["tests_import_other_names_or_unparsable"] += 1
            continue
        if len(tests) < CODE_MIN_TESTS:
            kod_drop[f"fewer_than_{CODE_MIN_TESTS}_gradable_asserts"] += 1
            continue
        if not (row["solution"] or "").strip():
            kod_drop["no_reference_solution"] += 1
            continue
        key = _norm_text(row["question"])
        if key in seen:
            kod_drop["duplicate_question"] += 1
            continue
        if key in mbpp_texts:
            kod_drop["overlaps_mbpp_eval"] += 1
            continue
        seen.add(key)
        kod_rows.append(_code_row(f"kodcode/{row['question_id']}", row["question"], fn, tests,
                                  row["solution"], seed, source="kodcode", subset=row["subset"],
                                  difficulty=row["gpt_difficulty"]))

    # Seeded split before validation, so a train cap does not need every problem graded.
    random.Random(seed).shuffle(kod_rows)
    pool_eval, pool_train = kod_rows[:CODE_EVAL_ID_N * 2], kod_rows[CODE_EVAL_ID_N * 2:]
    if train_cap is not None:
        pool_train = pool_train[: int(train_cap * 1.15)]  # headroom for validation failures

    t0 = time.time()
    eval_ok, eval_fail, n1 = _validate_references(pool_eval, "eval_id")
    train_ok, train_fail, n2 = _validate_references(pool_train, "train")
    mbpp_ok, mbpp_fail, n3 = _validate_references(mbpp_rows, "eval_ood")
    validation_s = time.time() - t0
    eval_id = eval_ok[:CODE_EVAL_ID_N]
    train = train_ok + eval_ok[CODE_EVAL_ID_N:]  # unused eval candidates go to train
    if train_cap is not None:
        train = train[:train_cap]
    assert not {r["id"] for r in train} & {r["id"] for r in eval_id}

    kod_fail = eval_fail + train_fail
    kod_drop["reference_fails_own_tests"] = len(kod_fail)
    mbpp_drop["reference_fails_own_tests"] = len(mbpp_fail)
    out_dir.mkdir(parents=True, exist_ok=True)
    manifest = {
        "train_source": {"dataset": KODCODE_ID, "revision": rev_kod, "split": "train"},
        "eval_id_source": {"dataset": KODCODE_ID, "revision": rev_kod, "split": "train",
                           "note": f"{CODE_EVAL_ID_N} problems held out by a seeded shuffle; "
                                   "disjoint ids and question text from train"},
        "eval_ood_source": {"dataset": MBPP_ID, "config": MBPP_CONFIG, "revision": rev_mbpp,
                            "split": "test"},
        "seed": seed,
        "rules": {
            "test_form": "assert <entry_point>(<literal args>) == <literal>",
            "min_tests": CODE_MIN_TESTS, "max_tests": CODE_MAX_TESTS,
            "max_assert_chars": CODE_MAX_ASSERT_CHARS,
            "visible_tests": "1 if a problem has 3 tests, else 2; the rest are hidden",
            "train_cap": train_cap,
        },
        "validation": {
            "what": "reference solution graded on all tests with LocalSandbox + grade()",
            "seconds": round(validation_s, 1),
            "graded": len(pool_eval) + len(pool_train) + len(mbpp_rows),
            "regraded_at_low_concurrency": n1 + n2 + n3,
            "kodcode_failures": kod_fail, "mbpp_failures": mbpp_fail,
        },
        "dropped": {"kodcode_problems": dict(kod_drop), "kodcode_asserts": dict(kod_asserts),
                    "mbpp_problems": dict(mbpp_drop), "mbpp_asserts": dict(mbpp_asserts)},
        "files": {"train": _write(out_dir, "train", train),
                  "eval_id": _write(out_dir, "eval_id", eval_id),
                  "eval_ood": _write(out_dir, "eval_ood", mbpp_ok)},
    }
    (out_dir / "manifest.json").write_text(json.dumps(manifest, indent=2) + "\n")
    return manifest


def load_split(name: str, split: str, limit: int | None = None) -> list[dict]:
    """Read ``data/<name>/<split>.jsonl``, verifying the manifest checksum."""
    d = DATA / name
    manifest = json.loads((d / "manifest.json").read_text())
    path = d / manifest["files"][split]["path"]
    if _sha256(path) != manifest["files"][split]["sha256"]:
        raise RuntimeError(f"{path} does not match its manifest checksum")
    rows = [json.loads(line) for line in path.read_text().splitlines()]
    return rows[:limit] if limit is not None else rows


def main() -> None:
    p = argparse.ArgumentParser()
    p.add_argument("cmd", choices=["build-math", "build-code"])
    p.add_argument("--train-cap", type=int, default=CODE_TRAIN_CAP,
                   help="build-code only: keep at most this many train problems")
    args = p.parse_args()
    if args.cmd == "build-math":
        m = build_math()
        print(json.dumps({k: v for k, v in m.items() if k != "files"}, indent=1),
              {k: v["rows"] for k, v in m["files"].items()})
    elif args.cmd == "build-code":
        m = build_code(train_cap=args.train_cap)
        v = m["validation"]
        print(json.dumps(m["dropped"], indent=1))
        print(f"validation: {v['graded']} graded in {v['seconds']}s; "
              f"{len(v['kodcode_failures'])} KodCode and {len(v['mbpp_failures'])} MBPP references failed")
        print({k: f["rows"] for k, f in m["files"].items()})


if __name__ == "__main__":
    main()

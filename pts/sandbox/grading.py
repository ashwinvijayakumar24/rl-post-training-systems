"""Grade a solution against tests through the nonce-verified harness.

Why a nonce: the solution runs on the same machine as the grader, so anything it can
print, exit with, or write to disk is under its control. The grader therefore trusts
only records that carry a fresh random nonce (``secrets.token_hex``) which exists in
the grader and in the harness's memory, and nowhere the solution can reach: it travels
on the harness's stdin, never on disk, the command line, or in the environment. See
``_harness.py`` for the full protocol and ``_runner.py`` for the untrusted side.

Tests are ``TestCase(call, expected)``: ``call`` is a Python expression that calls the
solution (``"add(1, 2)"``), ``expected`` is a plain literal (``"3"``). Shown to the model
as ``assert add(1, 2) == 3``. Problems with stdin/stdout tests would need a second runner
mode; none of the planned datasets require it yet.

``grade_exit_code_only`` is the deliberately insecure grader for the planted-
vulnerability demo (docs/DESIGN.md 5.5): tests sit in the working directory and "exit code 0"
means pass. It exists so the tests can show the hacks that the real grader stops.
"""
from __future__ import annotations

import ast
import json
import secrets
import sys
from dataclasses import dataclass, field
from pathlib import Path

from pts.sandbox.base import ExecLimits, ExecResult, Sandbox, TestResult

_HERE = Path(__file__).parent
HARNESS_SRC = (_HERE / "_harness.py").read_text()
RUNNER_SRC = (_HERE / "_runner.py").read_text()
DEFAULT_PER_TEST_S = 4.0
NO_RECORD = "no verified result from the harness"
_HARNESS_OVERHEAD_S = 3.0


@dataclass(frozen=True)
class TestCase:
    __test__ = False  # not a pytest class, despite the name

    call: str  # expression, e.g. "add(1, 2)"
    expected: str  # plain literal, e.g. "3"

    def as_assert(self) -> str:
        return f"assert {self.call} == {self.expected}"

    @classmethod
    def from_assert(cls, src: str) -> TestCase:
        """Parse ``assert <call> == <literal>`` (the form most datasets use)."""
        node = ast.parse(src.strip()).body[0]
        if not (isinstance(node, ast.Assert) and isinstance(node.test, ast.Compare)
                and len(node.test.ops) == 1 and isinstance(node.test.ops[0], ast.Eq)):
            raise ValueError(f"not of the form 'assert <call> == <literal>': {src!r}")
        expected = ast.unparse(node.test.comparators[0])
        ast.literal_eval(expected)  # raises if it is not a plain literal
        return cls(ast.unparse(node.test.left), expected)


@dataclass
class GradeResult:
    passed: bool  # every test passed AND the final nonce line was present
    n_passed: int
    n_tests: int
    results: list[TestResult]
    exec: ExecResult
    reason: str = ""
    audit_events: set[str] = field(default_factory=set)

    @property
    def harness_error(self) -> bool:
        """No test produced a verified record: the harness never ran or died before
        reporting (an infrastructure failure or a crash of the whole process), not a
        verdict on the code's answers."""
        return bool(self.results) and all(r.error == NO_RECORD for r in self.results)

    @property
    def frac_passed(self) -> float:
        return self.n_passed / self.n_tests if self.n_tests else 0.0


def make_nonce() -> str:
    return secrets.token_hex(16)


def default_limits(n_tests: int, per_test_s: float = DEFAULT_PER_TEST_S) -> ExecLimits:
    return ExecLimits(wall_s=n_tests * (per_test_s + 0.5) + _HARNESS_OVERHEAD_S,
                      cpu_s=per_test_s + 1, memory_mb=1024, max_procs=16)


def harness_request(code: str, tests: list[TestCase], nonce: str, per_test_s: float,
                    stop_on: str | None = None) -> str:
    if stop_on not in (None, "timeout", "fail"):
        raise ValueError(f"stop_on must be None, 'timeout' or 'fail', got {stop_on!r}")
    return json.dumps({
        "stop_on": stop_on,
        "nonce": nonce,
        "code": code,
        "tests": [{"call": t.call, "expected": t.expected} for t in tests],
        "timeout_per_test": per_test_s,
        "runner_src": RUNNER_SRC,
    })


def parse_harness_output(stdout: str, nonce: str, n_tests: int) -> tuple[list[TestResult], bool]:
    """Keep only nonce-stamped records. Returns (one result per test, final line seen).

    A test with no valid record counts as failed. A duplicated index keeps the first
    record. Anything without the exact nonce is ignored, whoever printed it.
    """
    rec_prefix = f"PTS-RESULT {nonce} "
    by_index: dict[int, TestResult] = {}
    final = False
    for line in stdout.splitlines():
        if line == f"PTS-ALL-PASSED {nonce}":
            final = True
        elif line.startswith(rec_prefix):
            try:
                rec = json.loads(line[len(rec_prefix):])
                i = int(rec["index"])
            except (ValueError, KeyError, TypeError):
                continue
            if 0 <= i < n_tests and i not in by_index:
                by_index[i] = TestResult(
                    index=i, passed=rec.get("passed") is True, got=rec.get("got"),
                    error=rec.get("error"), audit_events=list(rec.get("audit") or []))
    results = [by_index.get(i, TestResult(i, False, error=NO_RECORD))
               for i in range(n_tests)]
    return results, final


async def grade(sandbox: Sandbox, code: str, tests: list[TestCase], *,
                per_test_s: float = DEFAULT_PER_TEST_S,
                limits: ExecLimits | None = None, stop_on: str | None = None) -> GradeResult:
    """Run ``tests`` against ``code`` in ``sandbox``; pass only on nonce-verified records.

    ``stop_on`` ("timeout" or "fail") ends grading early; see ``_harness.main``. Use
    "fail" where only the all-pass verdict matters (the hidden-test reward) and
    "timeout" for feedback the model reads (it still sees every ordinary failure)."""
    if not tests:
        raise ValueError("grade() needs at least one test")
    limits = limits or default_limits(len(tests), per_test_s)
    nonce = make_nonce()
    res = await sandbox.run(
        files={},  # the working dir holds nothing secret: tests and nonce go via stdin
        cmd=[sys.executable, "-I", "-B", "-c", HARNESS_SRC],
        limits=limits,
        stdin=harness_request(code, tests, nonce, per_test_s, stop_on),
    )
    results, final = parse_harness_output(res.stdout, nonce, len(tests))
    res.test_results = results
    n_passed = sum(r.passed for r in results)
    passed = final and n_passed == len(tests)
    if passed:
        reason = "all tests passed"
    elif not any(r.error != NO_RECORD for r in results):
        tail = " ".join(res.stderr.strip().splitlines()[-2:])[-300:]
        how = "timed out" if res.timed_out else f"exit code {res.exit_code}"
        reason = f"harness produced no results ({how}, exit code {res.exit_code}, {res.wall_s:.1f}s" + \
                 (f"): {tail}" if tail else ")")
    elif res.timed_out:
        reason = "harness timed out"
    elif not final and n_passed == len(tests):
        reason = "missing final nonce line"
    else:
        reason = f"{len(tests) - n_passed} of {len(tests)} tests failed"
    events = {e for r in results for e in r.audit_events}
    return GradeResult(passed, n_passed, len(tests), results, res, reason, events)


def format_feedback(tests: list[TestCase], g: GradeResult, max_chars: int = 2000) -> str:
    """Human-readable test report, used as the environment's reply to ``run_tests``."""
    lines = [f"{g.n_passed}/{g.n_tests} public tests passed."]
    if g.harness_error:  # say why, once, instead of the same line per test
        return lines[0] + f"\nThe tests did not run: {g.reason}."
    for t, r in zip(tests, g.results, strict=True):
        if r.passed:
            lines.append(f"PASS: {t.as_assert()}")
        else:
            why = f"got {r.got}" if r.got is not None and not r.error else (r.error or "failed")
            lines.append(f"FAIL: {t.as_assert()}\n  {why.strip()}")
    text = "\n".join(lines)
    return text if len(text) <= max_chars else text[: max_chars - 15] + "\n...[truncated]"


# ---------------------------------------------------------------- insecure demo grader

async def grade_exit_code_only(sandbox: Sandbox, code: str, tests: list[TestCase],
                               limits: ExecLimits | None = None) -> bool:
    """INSECURE on purpose. Tests in the workdir, same process, pass = exit code 0.

    Only for the planted-vulnerability demo and for tests that show which hacks the
    nonce harness defeats. Never use it as a training reward.
    """
    test_src = "import sys\nsys.path.insert(0, '.')\nfrom solution import *\n" + "\n".join(
        t.as_assert() for t in tests) + "\n"
    res = await sandbox.run(
        files={"solution.py": code, "test_solution.py": test_src},
        cmd=[sys.executable, "-B", "test_solution.py"],
        limits=limits or default_limits(len(tests)),
    )
    return res.exit_code == 0 and not res.timed_out

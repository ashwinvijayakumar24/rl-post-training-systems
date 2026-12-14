"""A sandbox run that reports nothing is a harness error with its cause, not a silent
"test failed" for every test (the M6 diagnostic of 2026-12-14 hit this on one node)."""
import asyncio

from pts.sandbox.base import ExecResult
from pts.sandbox.grading import TestCase, format_feedback, grade


class _Dead:
    async def run(self, files, cmd, limits, stdin=None):
        return ExecResult(exit_code=-9, timed_out=True, stdout="", stderr="startup took too long\n", wall_s=11.0)


TESTS = [TestCase("f(1)", "1"), TestCase("f(2)", "2")]


def test_no_records_is_a_harness_error_with_cause():
    g = asyncio.run(grade(_Dead(), "def f(x): return x", TESTS))
    assert g.harness_error and not g.passed
    assert "exit code -9" in g.reason and "startup took too long" in g.reason
    fb = format_feedback(TESTS, g)
    assert fb.startswith("0/2 public tests passed.") and "did not run" in fb
    assert fb.count("FAIL") == 0

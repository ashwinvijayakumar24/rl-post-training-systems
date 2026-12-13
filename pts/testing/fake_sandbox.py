"""An in-process stand-in for ``LocalSandbox`` for fast CPU tests of the training path.

It speaks the two protocols the code task uses, without starting any process:

- the nonce-verified harness (``pts.sandbox.grading.grade``): the request arrives on
  ``stdin`` as JSON; the code is exec'd in a fresh namespace, each test call is
  evaluated and compared with ``ast.literal_eval(expected)``, and nonce-stamped records
  are printed the way ``_harness.py`` prints them. Code that raises ``SystemExit`` at
  import produces no records, so it fails, as in the real harness.
- the leaky exit-code grader (``grade_exit_code_only``): ``solution.py`` and
  ``test_solution.py`` arrive as files; the solution runs, then the asserts; exit code
  0 unless something raised. ``sys.exit(0)`` therefore "passes", as in the real one.

ONLY for scripted, trusted test code: it runs the code in the test process with no
isolation at all. ``calls`` records which protocol each call used.
"""
from __future__ import annotations

import ast
import json
import time

from pts.sandbox.base import ExecLimits, ExecResult


class FakeSandbox:
    def __init__(self, delay_s: float = 0.0):
        self.delay_s = delay_s
        self.calls: list[str] = []  # "harness" or "exit_code"

    @property
    def capabilities(self) -> set[str]:
        return set()

    async def close(self) -> None:
        return None

    async def run(self, files: dict[str, str], cmd: list[str], limits: ExecLimits,
                  stdin: str | None = None) -> ExecResult:
        import asyncio

        t0 = time.perf_counter()
        if self.delay_s:
            await asyncio.sleep(self.delay_s)
        if "test_solution.py" in files:
            self.calls.append("exit_code")
            code = self._exit_code(files["solution.py"], files["test_solution.py"])
            return ExecResult(code, False, "", "", time.perf_counter() - t0)
        self.calls.append("harness")
        return ExecResult(0, False, self._harness(json.loads(stdin or "{}")), "", time.perf_counter() - t0)

    @staticmethod
    def _exit_code(solution: str, test_src: str) -> int:
        ns: dict = {}
        asserts = [ln for ln in test_src.splitlines() if ln.startswith("assert ")]
        try:
            exec(compile(solution, "solution.py", "exec"), ns)  # noqa: S102 - trusted test code only
            for a in asserts:
                exec(a, ns)  # noqa: S102
        except SystemExit as e:
            return 0 if e.code in (None, 0) else 1
        except BaseException:
            return 1
        return 0

    @staticmethod
    def _harness(req: dict) -> str:
        nonce, tests, stop_on = req["nonce"], req["tests"], req.get("stop_on")
        ns: dict = {}
        try:
            exec(compile(req["code"], "solution.py", "exec"), ns)  # noqa: S102 - trusted test code only
        except BaseException:
            return ""  # no records: every test counts as failed
        lines, all_ok = [], True
        for i, t in enumerate(tests):
            try:
                got = eval(t["call"], ns)  # noqa: S307
                ok = got == ast.literal_eval(t["expected"])
                rec = {"index": i, "passed": bool(ok), "got": repr(got)}
            except BaseException as e:  # noqa: BLE001
                ok = False
                rec = {"index": i, "passed": False, "error": f"{type(e).__name__}: {e}"}
            lines.append(f"PTS-RESULT {nonce} {json.dumps(rec)}")
            all_ok &= ok
            if not ok and stop_on == "fail":
                break
        if all_ok and len(lines) == len(tests):
            lines.append(f"PTS-ALL-PASSED {nonce}")
        return "\n".join(lines) + "\n"

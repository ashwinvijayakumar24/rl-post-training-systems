"""The sandbox interface: run untrusted code with limits, get back a bounded result.

The environment and the trainer only ever see this interface, so a stronger
implementation (containers, a remote execution service) can replace the local one
without touching them. docs/DESIGN.md section 5.3.

- ``ExecLimits``: what one execution may consume. Each implementation reports which
  limits it can actually enforce through ``Sandbox.capabilities``; a limit that cannot
  be enforced is a missing capability, never a silent no-op that callers believe in.
- ``ExecResult``: what came back. ``stdout``/``stderr`` are already truncated to
  ``max_output_bytes``, so a flood of output cannot exhaust the caller's memory.
  ``test_results`` is filled by the grader from the harness's nonce-stamped records,
  never from the exit code: an exit code is something the untrusted code controls.
"""
from __future__ import annotations

from dataclasses import dataclass, field
from typing import Protocol, runtime_checkable


@dataclass
class ExecLimits:
    wall_s: float = 10.0
    cpu_s: float = 10.0
    memory_mb: int = 1024
    max_procs: int = 32
    max_output_bytes: int = 64_000
    max_file_bytes: int = 16_000_000
    max_open_files: int = 256
    network: bool = False


@dataclass
class TestResult:
    index: int
    passed: bool
    got: str | None = None  # repr of the returned value, truncated
    error: str | None = None  # traceback tail or harness-side reason, truncated
    audit_events: list[str] = field(default_factory=list)  # from the runner's audit hook


@dataclass
class ExecResult:
    exit_code: int | None  # negative = killed by that signal; None = never started
    timed_out: bool
    stdout: str
    stderr: str
    wall_s: float
    stdout_truncated: bool = False
    stderr_truncated: bool = False
    test_results: list[TestResult] | None = None


@runtime_checkable
class Sandbox(Protocol):
    async def run(
        self,
        files: dict[str, str],
        cmd: list[str],
        limits: ExecLimits,
        stdin: str | None = None,
    ) -> ExecResult:
        """Write ``files`` into a fresh working directory and run ``cmd`` there.

        ``stdin`` is how secrets that must not touch the working directory (hidden
        tests, the grading nonce) reach a trusted harness process.
        """
        ...

    async def close(self) -> None: ...

    @property
    def capabilities(self) -> set[str]:
        """Which protections this implementation actually enforces on this machine,
        e.g. {"wall_timeout", "cpu_limit", "memory_limit", "process_limit",
        "file_size_limit", "clean_env", "fresh_workdir", "no_network",
        "fs_write_isolation"}."""
        ...

"""Preemption-safe training: resumable checkpoints, signal handling, restart guard.

Jobs run on the cluster's preemptible QOS (docs/DECISIONS.md D11, D12): preemptible, 8-hour wall
limit. A run must survive being killed and continue from its last checkpoint with
nobody watching. The pieces, used by both trainers (``grpo_sync`` and ``grpo_async``):

**Resume state** (``<out>/resume/``). Every ``checkpoint.every`` steps or
``checkpoint.every_s`` seconds of training, whichever comes first, the trainer saves
everything it needs to continue as if uninterrupted:

- ``model.pt``: fp32 master weights (``policy: full``) or the LoRA parameters only;
- ``optim.pt``, ``sched.pt``: AdamW moments and the LR schedule position;
- ``rng.pt``: python, numpy, torch CPU and CUDA generator states;
- ``state.json``: step, policy version, the prompt-stream position, the cumulative
  counters and busy-time totals that feed ``summary.json``, and ``saved_unix``.

The save is atomic: files go to ``resume.tmp/``, then a ``COMPLETE`` marker is written
and fsynced, then ``resume/`` is renamed to ``resume.old/``, ``resume.tmp/`` to
``resume/``, and ``resume.old/`` is deleted. A kill at any point leaves at least one
directory with a ``COMPLETE`` marker (``find_checkpoint`` tries ``resume/`` and then
``resume.old/``); a half-written ``resume.tmp/`` is never read. Only the latest
checkpoint is kept, because a 3B full-weight checkpoint with AdamW state is about 48 GB.

When training ends (``max_steps`` or ``time_limit_s``) a final, weightless checkpoint
with ``train_done: true`` is written, so a job killed during the evaluation phase skips
training on restart and goes straight to the evaluations that are still missing.

**Signals.** ``Preemption`` turns SIGTERM (Slurm preemption, wall limit, scancel) and
SIGUSR1 (the ``--signal=B:USR1@<lead>`` warning, forwarded by ``job.sbatch``) into a
flag with a deadline. The trainer checks the flag between steps: if a checkpoint fits in
the time left it saves one, then exits with ``EXIT_REQUEUE`` (75) so the job script
submits a continuation. If it does not fit, it exits without saving and the continuation
starts from the last periodic checkpoint.

**Restart guard.** Every resume appends one line to ``<out>/resumes.jsonl`` (time,
step, Slurm job id, previous job id, restart count, time lost). ``check_guard`` refuses
to start (``EXIT_GUARD``, 3) once there have been ``checkpoint.max_restarts`` resumes, or
``checkpoint.max_no_progress`` consecutive resumes from the same step, which is what a
crash loop looks like. ``job.sbatch`` has its own counter as a second line of defence.

**Time accounting.** ``train_s`` (and every ``elapsed_s`` in the trace) counts only
wall time spent on steps that survived: each segment's training time up to its last
checkpoint, with the time spent writing checkpoints subtracted. Steps done after the
last checkpoint of a killed segment are redone after the restart; their trace lines move
to ``trace_lost.jsonl`` and their wall time is reported as ``lost_s`` (a lower bound:
measured from the checkpoint to the last lost trace line; a partly finished step is not
visible). Queue wait, server start-up and model loading after a restart are reported
as ``downtime_s`` and ``setup_s``. Throughput across resumes is therefore
``steps / train_s``, directly comparable with an uninterrupted run, except that each
restart of the async trainer starts with an empty pipeline (its first step waits for a
full batch, as step 1 does); that wait is inside ``train_s`` and is flagged in the trace
with ``metrics.resumed = true``.
"""
from __future__ import annotations

import json
import os
import random
import shutil
import signal
import time
from collections.abc import Callable
from pathlib import Path

import numpy as np
import torch

EXIT_REQUEUE = 75  # checkpointed (or relying on the last checkpoint) because of a signal: resubmit me
EXIT_GUARD = 3  # restart guard refused to start: do not resubmit

CHECKPOINT_DEFAULTS: dict = {
    "enabled": True,
    "every": 10,  # steps
    "every_s": 1200,  # seconds of training wall time; whichever of the two comes first
    "term_budget_s": 1800,  # after SIGTERM (the QOS GraceTime is 1 h before SIGKILL)
    "usr1_budget_s": 480,  # after SIGUSR1; keep 2+ min below the sbatch --signal lead (600 or 900 s)
    "max_restarts": 30,
    "max_no_progress": 3,  # consecutive resumes from the same step = crash loop
}

COMPLETE = "COMPLETE"


# ---------------------------------------------------------------------------------- RNG
def rng_state() -> dict:
    st = {"python": random.getstate(), "numpy": np.random.get_state(), "torch": torch.get_rng_state()}
    if torch.cuda.is_available():
        st["cuda"] = torch.cuda.get_rng_state_all()
    return st


def set_rng_state(st: dict) -> None:
    random.setstate(st["python"])
    np.random.set_state(st["numpy"])
    torch.set_rng_state(st["torch"])
    if st.get("cuda") is not None and torch.cuda.is_available():
        torch.cuda.set_rng_state_all(st["cuda"])


# ------------------------------------------------------------------------- atomic save
def _fsync_write(path: Path, text: str) -> None:
    with open(path, "w") as f:
        f.write(text)
        f.flush()
        os.fsync(f.fileno())


def atomic_save(dest: Path, write_fn: Callable[[Path], None]) -> None:
    """Call ``write_fn(tmp_dir)``, then swap ``tmp_dir`` in as ``dest`` (see module doc)."""
    dest = Path(dest)
    tmp, old = dest.with_name(dest.name + ".tmp"), dest.with_name(dest.name + ".old")
    shutil.rmtree(tmp, ignore_errors=True)
    tmp.mkdir(parents=True)
    write_fn(tmp)
    _fsync_write(tmp / COMPLETE, f"{time.time()}\n")
    if dest.exists():
        if (dest / COMPLETE).exists():
            shutil.rmtree(old, ignore_errors=True)
            dest.rename(old)
        else:  # an incomplete dest cannot be a valid checkpoint: drop it
            shutil.rmtree(dest)
    tmp.rename(dest)
    shutil.rmtree(old, ignore_errors=True)


def find_checkpoint(dest: Path) -> Path | None:
    """The newest complete checkpoint: ``dest`` or, if a kill hit between the two
    renames of ``atomic_save``, ``dest.old``."""
    dest = Path(dest)
    for d in (dest, dest.with_name(dest.name + ".old")):
        if (d / COMPLETE).exists() and (d / "state.json").exists():
            return d
    return None


def trainable_state(model: torch.nn.Module, trainable_only: bool) -> dict:
    if trainable_only:  # LoRA: only the adapter parameters change
        return {n: p.detach().cpu().clone() for n, p in model.named_parameters() if p.requires_grad}
    return {n: t.detach().cpu().clone() for n, t in model.state_dict().items()}


def save_state(dest: Path, state: dict, model=None, opt=None, sched=None, trainable_only: bool = False) -> float:
    """Atomically write a resume checkpoint; returns the seconds it took. ``model=None``
    writes a weightless checkpoint (``state.json`` and RNG only)."""
    t0 = time.perf_counter()

    def write(d: Path) -> None:
        if model is not None:
            torch.save(trainable_state(model, trainable_only), d / "model.pt")
            torch.save(opt.state_dict(), d / "optim.pt")
            torch.save(sched.state_dict(), d / "sched.pt")
        torch.save(rng_state(), d / "rng.pt")
        _fsync_write(d / "state.json", json.dumps({**state, "saved_unix": time.time(),
                                                   "has_weights": model is not None,
                                                   "trainable_only": trainable_only}, default=str) + "\n")

    atomic_save(dest, write)
    return time.perf_counter() - t0


def load_state(src: Path, model=None, opt=None, sched=None, restore_rng: bool = True) -> dict:
    src = Path(src)
    state = json.loads((src / "state.json").read_text())
    if model is not None and state.get("has_weights", True):
        sd = torch.load(src / "model.pt", map_location="cpu", weights_only=True)
        params = dict(model.named_parameters())
        if state.get("trainable_only"):  # LoRA: adapter parameters only
            with torch.no_grad():
                for n, t in sd.items():
                    params[n].copy_(t)
        else:
            model.load_state_dict(sd)
        opt.load_state_dict(torch.load(src / "optim.pt", map_location="cpu", weights_only=True))
        sched.load_state_dict(torch.load(src / "sched.pt", map_location="cpu", weights_only=False))
    if restore_rng:
        set_rng_state(torch.load(src / "rng.pt", map_location="cpu", weights_only=False))
    return state


class CheckpointPolicy:
    """Decides when a periodic checkpoint is due: every ``every`` steps or ``every_s``
    seconds of training time, whichever comes first."""

    def __init__(self, cfg: dict, start_elapsed: float = 0.0):
        self.cfg = {**CHECKPOINT_DEFAULTS, **(cfg or {})}
        self.last_elapsed = start_elapsed
        self.last_save_s: float | None = None  # duration of the latest save

    def due(self, step: int, elapsed: float) -> bool:
        c = self.cfg
        if not c["enabled"]:
            return False
        return bool((c["every"] and step % c["every"] == 0) or (c["every_s"] and elapsed - self.last_elapsed >= c["every_s"]))

    def saved(self, elapsed: float, seconds: float) -> None:
        self.last_elapsed = elapsed
        self.last_save_s = seconds

    def estimate_s(self) -> float:
        return 1.5 * self.last_save_s if self.last_save_s is not None else 120.0


# ------------------------------------------------------------------------------ signals
class Preempted(Exception):
    """Raised inside a trainer to unwind (and clean up) after a stop signal."""


class Preemption:
    """SIGTERM / SIGUSR1 -> ``requested`` (signal name) with a deadline. Handlers only set
    flags, so they are safe to run between any two bytecodes of the trainer."""

    def __init__(self, term_budget_s: float = 1800, usr1_budget_s: float = 600):
        # SERVER_DIED: a vLLM server exited under the trainer (an outside signal killed both
        # servers of two jobs on 2026-12-13); the trainer itself is fine, so it saves and
        # hands off to a fresh job with new servers
        self.budgets = {"SIGTERM": term_budget_s, "SIGUSR1": usr1_budget_s, "SERVER_DIED": 600.0}
        self.requested: str | None = None
        self.deadline: float = float("inf")
        self._prev: dict = {}

    def install(self) -> "Preemption":
        for sig in (signal.SIGTERM, signal.SIGUSR1):
            self._prev[sig] = signal.signal(sig, self._handle)
        return self

    def uninstall(self) -> None:
        for sig, h in self._prev.items():
            signal.signal(sig, h)
        self._prev.clear()

    def _handle(self, signum, frame) -> None:
        self.trigger(signal.Signals(signum).name)

    def trigger(self, name: str) -> None:
        deadline = time.monotonic() + self.budgets.get(name, 0.0)
        if self.requested is None:
            print(f"[resume] {name} received: will checkpoint and exit for resubmission", flush=True)
        self.requested = self.requested or name
        self.deadline = min(self.deadline, deadline)

    def time_left(self) -> float:
        return self.deadline - time.monotonic()

    def can_save(self, estimate_s: float) -> bool:
        return self.time_left() > estimate_s


# ------------------------------------------------------------------- resume bookkeeping
def read_resumes(out: Path) -> list[dict]:
    p = Path(out) / "resumes.jsonl"
    if not p.exists():
        return []
    return [json.loads(line) for line in p.read_text().splitlines() if line.strip()]


def check_guard(out: Path, step: int, cfg: dict) -> str | None:
    """Reason to refuse this restart, or None. Counts resumes already recorded."""
    c = {**CHECKPOINT_DEFAULTS, **(cfg or {})}
    prev = read_resumes(out)
    if len(prev) >= c["max_restarts"]:
        return f"{len(prev)} resumes already (checkpoint.max_restarts={c['max_restarts']})"
    same = 0
    for r in reversed(prev):
        if r.get("step") != step:
            break
        same += 1
    if same >= c["max_no_progress"]:
        return (f"{same} consecutive resumes from step {step} without progress "
                f"(checkpoint.max_no_progress={c['max_no_progress']}): probably a crash loop")
    return None


def split_trace(out: Path, step: int) -> tuple[int, float | None]:
    """Move trace lines for steps after ``step`` (work lost with the killed job, to be
    redone) from ``trace.jsonl`` to ``trace_lost.jsonl``. Returns (lines moved, wall time
    of the last line seen in either file)."""
    p = Path(out) / "trace.jsonl"
    if not p.exists():
        return 0, None
    keep, lost, last = [], [], None
    for line in p.read_text().splitlines():
        if not line.strip():
            continue
        try:
            rec = json.loads(line)
        except ValueError:  # a line torn by the kill
            continue
        last = rec.get("wall_unix", last)
        (lost if rec.get("step", 0) > step else keep).append(line)
    if lost:
        with open(Path(out) / "trace_lost.jsonl", "a") as f:
            f.write("".join(x + "\n" for x in lost))
    tmp = p.with_suffix(".jsonl.tmp")
    tmp.write_text("".join(x + "\n" for x in keep))
    tmp.replace(p)
    return len(lost), last


def begin_resume(out: Path, state: dict, ckpt_dir: Path) -> dict:
    """Bookkeeping at the start of a resumed segment: truncate the trace to the
    checkpoint, measure the lost time, and append a record to ``resumes.jsonl``."""
    out = Path(out)
    step = int(state["step"])
    n_lost, last_wall = split_trace(out, step)
    saved = float(state.get("saved_unix", time.time()))
    now = time.time()
    lost_s = max(0.0, (last_wall or saved) - saved)
    prev = read_resumes(out)
    rec = {"time_unix": now, "step": step, "policy_version": state.get("version", step),
           "train_done": bool(state.get("train_done")), "job_id": os.environ.get("SLURM_JOB_ID"),
           "prev_job_id": os.environ.get("PTS_PREV_JOB"), "restart": len(prev) + 1,
           "slurm_restart_count": os.environ.get("SLURM_RESTART_COUNT"),
           "lost_steps": n_lost, "lost_s": lost_s, "downtime_s": max(0.0, now - max(last_wall or 0.0, saved)),
           "checkpoint": Path(ckpt_dir).name}
    with open(out / "resumes.jsonl", "a") as f:
        f.write(json.dumps(rec) + "\n")
    print(f"[resume] continuing from step {step} ({Path(ckpt_dir).name}); restart {rec['restart']}, "
          f"lost {n_lost} steps / {lost_s:.0f}s", flush=True)
    return rec


def resume_totals(out: Path) -> dict:
    rs = read_resumes(out)
    return {"resumes": len(rs), "lost_s": sum(r["lost_s"] for r in rs),
            "lost_steps": sum(r["lost_steps"] for r in rs), "downtime_s": sum(r["downtime_s"] for r in rs)}


def mark_done(out: Path) -> None:
    """``DONE`` tells job.sbatch (and any later start) that this run is finished. The
    resume state is no longer needed and is large, so it is deleted."""
    out = Path(out)
    _fsync_write(out / "DONE", f"{time.time()}\n")
    for name in ("resume", "resume.old", "resume.tmp"):
        shutil.rmtree(out / name, ignore_errors=True)


def is_done(out: Path) -> bool:
    return (Path(out) / "DONE").exists()


def add_counters(a: dict, b: dict) -> dict:
    """Combine two segments' counters: sums, except ``*max*``/``*peak*`` (max) and
    ``depth`` (the latest value). Nested dicts merge recursively."""
    out = dict(a)
    for k, v in b.items():
        if isinstance(v, dict):
            out[k] = add_counters({str(x): y for x, y in (a.get(k) or {}).items()}, {str(x): y for x, y in v.items()})
        elif isinstance(v, (int, float)) and not isinstance(v, bool) and isinstance(a.get(k), (int, float)):
            out[k] = max(a[k], v) if ("max" in k or "peak" in k) else v if k == "depth" else a[k] + v
        else:
            out[k] = v
    return out

"""Preemption safety (pts/train/resume.py), on CPU with fakes.

- A1 (synchronous) trainer: a run stopped by a signal, or killed outright, and resumed
  ends with bit-identical parameters, LR and metrics to an uninterrupted run.
- Atomic save: a failure mid-save leaves the previous checkpoint intact; a kill between
  the two renames is recovered from ``resume.old``.
- The trace appends on resume, and a fresh run still refuses an existing trace.
- The evaluation phase skips finished evaluations (A1, async math, and code eval files).
- The restart guard refuses crash loops and too many restarts.
- The async trainer, with fake servers: stop on a signal, resume, finish; the restored
  policy version reaches the engines and admission restarts at version * B.
- ``PromptStream`` yields exactly ``prompt_stream``'s sequence and replays lost prompts.
"""
import asyncio
import itertools
import json
import os
import random
import signal
import subprocess
import sys
import time
from pathlib import Path

import pytest
import torch

from pts.config import load_config
from pts.core.trajectory import Trajectory
from pts.obs.trace import TraceWriter, read_trace
from pts.testing.fake_engine import FakeEngine
from pts.train import grpo_async, grpo_sync
from pts.train import resume as rs
from tests._lora_util import tiny_llama

ROOT = Path(__file__).resolve().parents[1]


# ------------------------------------------------------------------------------ fakes
class FakeTok:
    pad_token_id = 0
    eos_token_id = 1
    all_special_ids = [0, 1]


class FakeTask:
    data = "fake"
    eval_max_tokens = 4

    def reward(self, text, answer):
        return float(int(text) % 2)

    def score(self, text, answer):
        return {"acc": float(text == answer)}


ROWS = [{"id": f"p{i}", "prompt": [], "answer": "1"} for i in range(5)]


class FakeColocated:
    """Deterministic stand-in for ``ColocatedEngine``: completions depend only on the seed."""

    tokenizer = FakeTok()

    def __init__(self, hook=None):
        self.hook = hook or (lambda seed: None)
        self.pushes, self.greedy_calls = [], 0

    def generate(self, rows, n, max_tokens, temperature=1.0, seed=None):
        self.hook(seed)
        rng = random.Random(seed)
        out = []
        for r in rows:
            for _ in range(n):
                L = rng.randint(2, 6)
                ids = [rng.randint(2, 127) for _ in range(L)]
                out.append(Trajectory(group_id=r["id"], prompt_ids=[3, 4, 5], completion_ids=ids,
                                      behavior_logprobs=[-4.0] * L, info={"text": str(sum(ids)), "answer": "1"}))
        return out

    def greedy(self, rows, max_tokens):
        self.greedy_calls += 1
        return ["1"] * len(rows)

    def push_weights_per_tensor(self, named, version):
        self.pushes.append(version)
        return {"tensors": len(named), "bytes": 0}


class Killed(Exception):
    """Stands in for SIGKILL: the job dies without any chance to clean up."""


def a1_cfg(**sets):
    base = {"grpo.max_steps": 5, "grpo.prompts_per_step": 2, "grpo.num_generations": 4,
            "grpo.micro_tokens": 100000, "grpo.learning_rate": 1e-3, "loss.loss_type": "dapo",
            "checkpoint.every": 2, "checkpoint.every_s": 0}
    base.update(sets)
    return load_config(grpo_sync.DEFAULTS, None, [f"{k}={v}" for k, v in base.items()])


def a1_run(cfg, out, hook=None, preempt=None):
    model = tiny_llama(0)
    eng = FakeColocated(hook)
    code = grpo_sync.train(cfg, out, eng, model, FakeTask(), ROWS, ROWS[:2], device="cpu", preempt=preempt)
    return code, model, eng


def at_step(seed_step, fn):
    """Hook for FakeColocated: call ``fn`` when generation for step ``seed_step`` starts."""
    return lambda seed: fn() if seed == seed_step else None  # cfg seed 0: rollout seed == step


@pytest.fixture(scope="module")
def a1_reference(tmp_path_factory):
    out = tmp_path_factory.mktemp("a1_ref")
    code, model, eng = a1_run(a1_cfg(), out)
    assert code == 0
    return out, {n: p.detach().clone() for n, p in model.named_parameters()}


def _metrics(out):
    _, steps = read_trace(out)
    return [(s["step"], s["metrics"]["loss"], s["metrics"]["lr"], s["metrics"]["grad_norm"]) for s in steps]


def _same_params(model, ref):
    for n, p in model.named_parameters():
        assert torch.equal(p.detach(), ref[n]), n


# ------------------------------------------------------------------ A1: exact resume
def test_a1_signal_resume_matches_uninterrupted_run(tmp_path, a1_reference):
    ref_out, ref = a1_reference
    out = tmp_path / "run"
    pre = rs.Preemption()
    code, _, _ = a1_run(a1_cfg(), out, hook=at_step(3, lambda: pre.trigger("SIGTERM")), preempt=pre)
    assert code == rs.EXIT_REQUEUE
    assert json.loads((out / "resume" / "state.json").read_text())["step"] == 3  # saved on the signal
    assert json.loads((out / "run.json").read_text())["status"] == "preempted"

    code, model, eng = a1_run(a1_cfg(), out)
    assert code == 0
    _same_params(model, ref)
    assert _metrics(out) == _metrics(ref_out)  # same losses, LR schedule and grad norms
    assert eng.pushes[0] == 3  # restored weights reach the colocated engine first
    (r,) = rs.read_resumes(out)
    assert r["step"] == 3 and r["lost_steps"] == 0
    header, steps = read_trace(out)
    assert [s["step"] for s in steps] == [1, 2, 3, 4, 5]
    assert steps[3]["metrics"]["resumed"] is True
    assert header["status"] == "completed" and len(header["resumes"]) == 1
    assert (out / "DONE").exists() and not (out / "resume").exists()
    s = json.loads((out / "summary.json").read_text())
    assert s["resumes"] == 1 and set(s["evals"]) == {"0", "5"}
    assert eng.greedy_calls == 1  # the step-0 evaluation was not redone, only the final one


def test_a1_kill_resumes_from_last_periodic_checkpoint(tmp_path, a1_reference):
    _, ref = a1_reference
    out = tmp_path / "run"

    def die():
        raise Killed

    with pytest.raises(Killed):
        a1_run(a1_cfg(), out, hook=at_step(4, die))  # checkpoint at 2, step 3 done, killed in 4
    code, model, _ = a1_run(a1_cfg(), out)
    assert code == 0
    _same_params(model, ref)
    (r,) = rs.read_resumes(out)
    assert r["step"] == 2 and r["lost_steps"] == 1 and r["lost_s"] >= 0
    assert [json.loads(x)["step"] for x in (out / "trace_lost.jsonl").read_text().splitlines()] == [3]
    assert [s["step"] for s in read_trace(out)[1]] == [1, 2, 3, 4, 5]


def test_a1_signal_in_last_step_resumes_into_evaluation_only(tmp_path, a1_reference):
    _, ref = a1_reference
    out = tmp_path / "run"
    pre = rs.Preemption()
    code, _, eng1 = a1_run(a1_cfg(), out, hook=at_step(5, lambda: pre.trigger("SIGUSR1")), preempt=pre)
    assert code == rs.EXIT_REQUEUE
    assert json.loads((out / "resume" / "state.json").read_text())["train_done"] is True
    assert not (out / "eval_step5.json").exists()
    gen = []
    code, model, eng = a1_run(a1_cfg(), out, hook=gen.append)
    assert code == 0 and gen == []  # no training step was redone
    _same_params(model, ref)  # the final checkpoint carried the trained weights for the eval
    assert eng.greedy_calls == 1 and (out / "eval_step5.json").exists()


def test_a1_finished_run_is_not_restarted(tmp_path):
    out = tmp_path / "run"
    assert a1_run(a1_cfg(), out)[0] == 0
    gen = []
    assert a1_run(a1_cfg(), out, hook=gen.append)[0] == 0 and gen == []


def test_a1_crash_loop_is_refused(tmp_path):
    out = tmp_path / "run"

    def die():
        raise Killed

    with pytest.raises(Killed):
        a1_run(a1_cfg(), out, hook=at_step(3, die))
    for _ in range(3):  # three restarts that die before making progress
        with pytest.raises(Killed):
            a1_run(a1_cfg(), out, hook=at_step(3, die))
    assert [r["step"] for r in rs.read_resumes(out)] == [2, 2, 2]
    assert a1_run(a1_cfg(), out)[0] == rs.EXIT_GUARD


# --------------------------------------------------------------------- atomic save
def test_atomic_save_keeps_old_checkpoint_when_interrupted(tmp_path):
    dest = tmp_path / "resume"
    rs.save_state(dest, {"step": 1})

    def half_written(d):
        (d / "state.json").write_text(json.dumps({"step": 2}))
        raise Killed

    with pytest.raises(Killed):
        rs.atomic_save(dest, half_written)
    assert rs.find_checkpoint(dest) == dest
    assert json.loads((dest / "state.json").read_text())["step"] == 1
    rs.save_state(dest, {"step": 3})  # the stale tmp dir does not get in the way
    assert json.loads((dest / "state.json").read_text())["step"] == 3
    assert not (tmp_path / "resume.tmp").exists() and not (tmp_path / "resume.old").exists()


def test_kill_between_renames_recovers_from_old(tmp_path):
    dest = tmp_path / "resume"
    rs.save_state(dest, {"step": 4})
    dest.rename(tmp_path / "resume.old")  # killed after the first rename of the swap
    (tmp_path / "resume.tmp").mkdir()  # and a new one that never got its COMPLETE marker
    (tmp_path / "resume.tmp" / "state.json").write_text("{}")
    assert rs.find_checkpoint(dest) == tmp_path / "resume.old"
    rs.save_state(dest, {"step": 5})
    assert rs.find_checkpoint(dest) == dest and not (tmp_path / "resume.old").exists()


def test_lora_style_checkpoint_saves_only_trainable_params(tmp_path):
    torch.manual_seed(0)
    model = tiny_llama(0)
    for n, p in model.named_parameters():
        p.requires_grad_("layers.0.mlp" in n)
    params = [p for p in model.parameters() if p.requires_grad]
    opt = torch.optim.AdamW(params, lr=1e-2)
    sched = grpo_sync.make_lr_schedule(opt, "linear", 10)
    sum(p.sum() for p in params).backward()
    opt.step()
    sched.step()
    rs.save_state(tmp_path / "r", {"step": 1}, model, opt, sched, trainable_only=True)
    assert set(torch.load(tmp_path / "r" / "model.pt")) == {n for n, p in model.named_parameters() if p.requires_grad}
    m2 = tiny_llama(5)  # different weights everywhere
    for n, p in m2.named_parameters():
        p.requires_grad_("layers.0.mlp" in n)
    opt2 = torch.optim.AdamW([p for p in m2.parameters() if p.requires_grad], lr=1e-2)
    sched2 = grpo_sync.make_lr_schedule(opt2, "linear", 10)
    rs.load_state(tmp_path / "r", m2, opt2, sched2)
    for (n, a), (_, b) in zip(model.named_parameters(), m2.named_parameters(), strict=False):
        if a.dim() == 2:  # norms start at 1 in both models; compare the weight matrices
            assert torch.equal(a, b) == ("layers.0.mlp" in n), n
    assert opt2.param_groups[0]["lr"] == opt.param_groups[0]["lr"]


def test_rng_state_round_trip(tmp_path):
    random.seed(1)
    torch.manual_seed(1)
    rs.save_state(tmp_path / "r", {"step": 0})
    a = (random.random(), torch.rand(3))
    random.seed(99)
    torch.manual_seed(99)
    rs.load_state(tmp_path / "r")
    b = (random.random(), torch.rand(3))
    assert a[0] == b[0] and torch.equal(a[1], b[1])


# --------------------------------------------------------------------------- trace
def test_trace_appends_on_resume_and_fresh_run_still_refuses(tmp_path):
    w = TraceWriter(tmp_path, {"a": 1})
    for s in (1, 2, 3):
        w.write_step({"step": s})
    started = json.loads((tmp_path / "run.json").read_text())["started_unix"]
    with pytest.raises(FileExistsError):
        TraceWriter(tmp_path, {"a": 1})  # fresh run: refuses
    n, _ = rs.split_trace(tmp_path, 2)  # resume from a checkpoint at step 2
    assert n == 1
    w2 = TraceWriter(tmp_path, {"a": 1}, resume={"step": 2})
    w2.write_step({"step": 3})
    w2.finish()
    header, steps = read_trace(tmp_path)
    assert [s["step"] for s in steps] == [1, 2, 3]
    assert header["started_unix"] == started and header["resumes"][0]["step"] == 2
    with pytest.raises(ValueError):
        TraceWriter(tmp_path, {"a": 2}, resume={"step": 3})  # another config cannot resume this run


# ---------------------------------------------------------------------- guard
def test_restart_guard(tmp_path):
    def log(*steps):
        with open(tmp_path / "resumes.jsonl", "a") as f:
            for s in steps:
                f.write(json.dumps({"step": s}) + "\n")

    assert rs.check_guard(tmp_path, 10, {}) is None
    log(10, 10)
    assert rs.check_guard(tmp_path, 10, {}) is None
    log(10)
    assert "crash loop" in rs.check_guard(tmp_path, 10, {})
    assert rs.check_guard(tmp_path, 20, {}) is None  # progress since: fine
    assert "max_restarts" in rs.check_guard(tmp_path, 20, {"max_restarts": 3})


def test_preemption_flag_and_budget():
    pre = rs.Preemption(term_budget_s=100, usr1_budget_s=5).install()
    try:
        os.kill(os.getpid(), signal.SIGUSR1)
        assert pre.requested == "SIGUSR1"
        assert pre.can_save(1) and not pre.can_save(10)
        os.kill(os.getpid(), signal.SIGTERM)  # a later signal never extends the deadline
        assert pre.requested == "SIGUSR1" and pre.time_left() <= 5
    finally:
        pre.uninstall()


# ----------------------------------------------------------------- prompt stream
def test_prompt_stream_matches_generator_and_replays():
    rows = [{"id": i} for i in range(7)]
    ref = [r["id"] for r in itertools.islice(grpo_async.prompt_stream(rows, 3), 30)]
    s = grpo_async.PromptStream(rows, 3)
    assert [next(s)["id"] for _ in range(30)] == ref
    s2 = grpo_async.PromptStream(rows, 3, next_pos=20, pending=[2, 15])
    assert [next(s2)["id"] for _ in range(12)] == [ref[2], ref[15]] + ref[20:30]
    assert s2.yielded == [2, 15, *range(20, 30)]


# ---------------------------------------------------------------- async trainer
class FakeHTTP(FakeEngine):
    def __init__(self, port, tok, max_concurrency=0):
        super().__init__(seconds_per_token=2e-4, max_len=6, seed=port)
        self.adapter, self.greedy_calls, self.pauses = None, 0, []

    async def generate_group(self, row, n, max_tokens, temperature=1.0, seed=None):
        group = await super().generate_group(row, n, max_tokens, temperature, seed)
        for t in group:
            t.info["text"] = str(len(t.completion_ids))  # FakeTask rewards odd lengths
        return group

    async def pause(self, mode="keep"):
        self.pauses.append(mode)

    async def resume(self):
        pass

    async def close(self):
        pass

    async def reset_prefix_cache(self):
        pass

    async def greedy(self, rows, max_tokens):
        self.greedy_calls += 1
        FakeHTTP.on_greedy()
        return ["1"] * len(rows)

    on_greedy = staticmethod(lambda: None)


@pytest.fixture
def async_env(monkeypatch, tmp_path):
    import transformers

    from pts.sync import full_weights

    st = {"engines": [], "steps": 0, "pushes": [], "evals": [], "on_step": lambda n: None}

    def make_engine(port, tok, max_concurrency=0):
        e = FakeHTTP(port, tok)
        st["engines"].append(e)
        return e

    def make_model(*a, **k):
        m = tiny_llama(0, tie_word_embeddings=False)
        m.cuda = lambda: m
        return m

    def step(*a, **k):
        st["steps"] += 1
        st["on_step"](st["steps"])
        return real_step(*a, **{**k, "device": "cpu"})

    async def init_group(engines, *a, **k):
        return {}

    async def push(engines, group, tensors, version, pause_mode=None):
        if st.get("servers_dead"):
            raise ConnectionError("server killed by Slurm's SIGTERM")
        st["pushes"].append(version)
        for e in engines:
            e.version = version
        return {}

    async def load_for_eval(name, *a, **k):
        st["evals"].append(name)

    real_step = grpo_async.grpo_step
    ports = itertools.count(1)
    monkeypatch.setattr(grpo_async, "start_server", lambda *a, **k: object())
    monkeypatch.setattr(grpo_async, "stop_server", lambda p: None)
    monkeypatch.setattr(grpo_async, "wait_ready", lambda port, proc: None)
    monkeypatch.setattr(grpo_async, "free_port", lambda: next(ports))
    monkeypatch.setattr(grpo_async, "HTTPEngine", make_engine)
    monkeypatch.setattr(grpo_async, "resolve_model", lambda name: tmp_path)
    monkeypatch.setattr(grpo_async, "get_task", lambda name: FakeTask())
    monkeypatch.setattr(grpo_async, "load_split", lambda *a, **k: ROWS)
    monkeypatch.setattr(grpo_async, "grpo_step", step)
    monkeypatch.setattr(grpo_async, "_load_for_eval", load_for_eval)
    monkeypatch.setattr(torch.cuda, "set_device", lambda i: None)
    monkeypatch.setattr(transformers.AutoTokenizer, "from_pretrained", lambda *a, **k: FakeTok())
    monkeypatch.setattr(transformers.AutoModelForCausalLM, "from_pretrained", make_model)
    monkeypatch.setattr(full_weights, "init_group", init_group)
    monkeypatch.setattr(full_weights, "push", push)
    monkeypatch.setattr(full_weights, "serving_tensors", lambda m: [])
    monkeypatch.setattr(FakeHTTP, "on_greedy", staticmethod(lambda: None))
    return st


def async_cfg():
    sets = {"grpo.max_steps": 6, "grpo.prompts_per_step": 2, "grpo.num_generations": 2, "grpo.micro_tokens": 100000,
            "grpo.gradient_checkpointing": False, "async.k": 1, "async.rollout_gpus": 2,
            "async.max_inflight_per_engine": 4, "eval.at_steps": "[2, 6]", "checkpoint.every": 2,
            "checkpoint.every_s": 0}
    return load_config(grpo_async.DEFAULTS, None, [f"{k}={v}" for k, v in sets.items()])


def test_async_signal_resume_and_eval_skip(tmp_path, async_env):
    out = tmp_path / "run"
    cfg = async_cfg()
    pre = rs.Preemption()
    async_env["on_step"] = lambda n: pre.trigger("SIGTERM") if n == 3 else None
    assert asyncio.run(grpo_async.run(cfg, out, pre)) == rs.EXIT_REQUEUE
    state = json.loads((out / "resume" / "state.json").read_text())
    assert state["step"] == 3 and state["version"] == 3
    assert any("keep" in e.pauses for e in async_env["engines"])  # servers paused while writing
    stream = state["counters"]["stream"]
    assert stream["next_pos"] >= 6  # at least the 3 trained batches of 2 prompts were drawn

    # second segment: killed by the eval phase's first evaluation
    async_env.update(engines=[], steps=0, pushes=[], on_step=lambda n: None)
    pre2 = rs.Preemption()
    FakeHTTP.on_greedy = staticmethod(lambda: pre2.trigger("SIGTERM"))
    assert asyncio.run(grpo_async.run(cfg, out, pre2)) == rs.EXIT_REQUEUE
    assert async_env["pushes"][0] == 3  # restored weights pushed at the restored version
    assert async_env["steps"] == 3  # steps 4, 5, 6 only
    assert (out / "eval_base.json").exists() and not (out / "eval_step2.json").exists()

    # third segment: training is done; only the missing evaluations run
    async_env.update(engines=[], steps=0, pushes=[], evals=[])
    FakeHTTP.on_greedy = staticmethod(lambda: None)
    assert asyncio.run(grpo_async.run(cfg, out, rs.Preemption())) == 0
    assert async_env["steps"] == 0 and async_env["evals"] == ["step2", "step6"]
    header, steps = read_trace(out)
    assert [s["step"] for s in steps] == [1, 2, 3, 4, 5, 6]
    assert [s["metrics"]["staleness_max"] <= 1 for s in steps] == [True] * 6
    assert [r["step"] for r in rs.read_resumes(out)] == [3, 6]
    summary = json.loads((out / "summary.json").read_text())
    assert summary["steps"] == 6 and set(summary["evals"]) == {"base", "step2", "step6"}
    assert summary["resumes"] == 2 and summary["controller"]["admitted"] >= 12
    assert (out / "DONE").exists() and not (out / "resume").exists() and not (out / "ckpt").exists()


def test_async_kill_resumes_with_admission_at_version_times_B(tmp_path, async_env):
    out = tmp_path / "run"
    cfg = async_cfg()

    def die(n):
        if n == 4:
            raise Killed

    async_env["on_step"] = die
    with pytest.raises(Killed):
        asyncio.run(grpo_async.run(cfg, out, rs.Preemption()))
    async_env.update(engines=[], steps=0, pushes=[], on_step=lambda n: None)
    seen = {}
    real_init = grpo_async.Controller.__init__

    def spy(self, *a, **k):
        real_init(self, *a, **k)
        seen["ctl"] = self

    grpo_async.Controller.__init__ = spy
    try:
        assert asyncio.run(grpo_async.run(cfg, out, rs.Preemption())) == 0
    finally:
        grpo_async.Controller.__init__ = real_init
    (r,) = rs.read_resumes(out)
    assert r["step"] == 2 and r["lost_steps"] == 1  # checkpoint at 2; step 3 redone
    assert async_env["steps"] == 4  # steps 3..6
    # admission restarted at version * B = 2 * 2; the run admitted at least 4 more batches
    assert seen["ctl"].stats.admitted >= 2 * 2 + 4 * 2
    assert [s["step"] for s in read_trace(out)[1]] == [1, 2, 3, 4, 5, 6]


def test_async_push_failure_after_signal_saves_the_trained_step(tmp_path, async_env):
    out = tmp_path / "run"
    pre = rs.Preemption()

    def preempted(n):
        if n == 3:  # SIGTERM reaches the trainer and the vLLM servers during step 3
            pre.trigger("SIGTERM")
            async_env["servers_dead"] = True

    async_env["on_step"] = preempted
    assert asyncio.run(grpo_async.run(async_cfg(), out, pre)) == rs.EXIT_REQUEUE
    state = json.loads((out / "resume" / "state.json").read_text())
    assert state["step"] == 3 and state["version"] == 3


def test_code_eval_read_back(tmp_path):
    from pts.train import code_task as ct

    assert ct.load_code_eval(tmp_path, "base") is None
    d = tmp_path / "eval_code" / "base"
    d.mkdir(parents=True)
    (d / "per_item_eval_id.jsonl").write_text(json.dumps({"id": "a", "n": 1}) + "\n")
    assert ct.load_code_eval(tmp_path, "base") is None  # metrics.json (written last) missing
    (d / "metrics.json").write_text(json.dumps({"checkpoint": "base", "splits": {"eval_id": {"pass1_greedy": 0.5}}}))
    res = ct.load_code_eval(tmp_path, "base")
    assert res["metrics"]["checkpoint"] == "base" and res["items"]["eval_id"] == [{"id": "a", "n": 1}]


# --------------------------------------------------------------- job.sbatch logic
FAKE_TRAINER = """#!/bin/bash
# stands in for "$PY -m MODULE ...": MODE=ckpt exits 75 on a signal, MODE=done finishes,
# MODE=fail exits 1 on a signal
trap 'case $MODE in ckpt) exit 75;; fail) exit 1;; esac' USR1 TERM
touch "$STUB/started"
if [ "$MODE" = crash ]; then exit 1; fi  # an error with no signal seen (yet)
if [ "$MODE" = done ]; then mkdir -p "$OUTDIR"; touch "$OUTDIR/DONE"; exit 0; fi
for i in $(seq 200); do sleep 0.05; done
exit 0
"""


def _stub(path: Path, body: str) -> None:
    path.write_text("#!/bin/bash\n" + body + "\n")
    path.chmod(0o755)


@pytest.mark.skipif(sys.platform == "win32", reason="bash")
@pytest.mark.parametrize("mode,restart,expect_submit,expect_cancel,expect_rc", [
    ("ckpt", 0, True, False, 0),  # wall-limit warning: continuation submitted, handed off
    ("ckpt", 20, False, False, 75),  # restart counter exhausted: no continuation
    ("fail", 0, True, True, 1),  # real error after the signal: continuation cancelled
    ("done", 0, False, False, 0),  # finished: nothing to do
    ("crash", 0, False, False, 1),  # an ordinary error, job not preempted: no continuation
    ("crash:PREEMPTED", 0, True, False, 0),  # error caused by a preemption Slurm already recorded
    ("crash:COMPLETING", 0, True, False, 0),  # job already ending, state not PREEMPTED yet
    ("crash:RUNNING:notmp", 0, True, False, 0),  # /tmp torn down while the job still shows RUNNING
])
def test_job_script_resubmission(tmp_path, mode, restart, expect_submit, expect_cancel, expect_rc):
    mode, _, job_state = mode.partition(":")
    job_state, _, tmp_flag = job_state.partition(":")  # "notmp": the job's /tmp has been removed
    stub = tmp_path / "bin"
    stub.mkdir()
    out = tmp_path / "out"
    _stub(stub / "python", FAKE_TRAINER.removeprefix("#!/bin/bash\n"))
    _stub(stub / "sbatch", 'echo "$@" > "$STUB/sbatch.args"; echo "$PTS_RESTART $PTS_PREV_JOB" > "$STUB/sbatch.env"; '
                           'echo "999;cluster"')
    _stub(stub / "scancel", 'echo "$@" > "$STUB/scancel.args"')
    _stub(stub / "squeue", 'case "$*" in *%b*) echo gres/gpu:h100:2;; *) echo 8:00:00;; esac')
    _stub(stub / "scontrol", 'echo "JobId=1 JobState=${JOBSTATE:-RUNNING} StdOut=/logs/pts-1.out"')
    _stub(stub / "module", "true")
    _stub(stub / "nvidia-smi", "true")
    env = {**{k: v for k, v in os.environ.items() if not k.startswith(("SLURM_", "PTS_"))},
           "PATH": f"{stub}:{os.environ['PATH']}", "STUB": str(stub), "MODE": mode, "OUTDIR": str(out),
           "JOBSTATE": job_state or "RUNNING",
           "PTS_TMP_PROBE": str(tmp_path / ("gone" if tmp_flag == "notmp" else "")),
           "PY": str(stub / "python"), "REPO": str(ROOT), "PTS_RESTART": str(restart), "SLURM_JOB_ID": "1",
           "SLURM_JOB_NAME": "pts", "SLURM_JOB_PARTITION": "gpu-h100", "SLURM_JOB_QOS": "embers",
           "SLURM_JOB_ACCOUNT": "acct", "SLURM_GPUS_ON_NODE": "2", "SLURM_CPUS_PER_TASK": "8",
           "SLURM_MEM_PER_NODE": "98304"}
    p = subprocess.Popen(["bash", str(ROOT / "scripts/slurm/job.sbatch"), "pts.train.grpo_async", "--out", str(out)],
                         env=env, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True)
    t0 = time.time()
    while not (stub / "started").exists() and time.time() - t0 < 10:
        time.sleep(0.02)
    if mode not in ("done", "crash"):
        p.send_signal(signal.SIGUSR1)
    log, _ = p.communicate(timeout=30)
    assert p.returncode == expect_rc, log
    assert (stub / "sbatch.args").exists() == expect_submit, log
    assert (stub / "scancel.args").exists() == expect_cancel, log
    if expect_submit:
        args = (stub / "sbatch.args").read_text()
        for flag in ("--dependency=afterany:1", "--signal=B:USR1@900", "--gres=gpu:h100:2", "--time=8:00:00",
                     "--qos=embers", "--mem=98304M", "--output=/logs/pts-1.out", "--export=ALL",
                     "pts.train.grpo_async --out"):
            assert flag in args, args
        assert (stub / "sbatch.env").read_text().split() == ["1", "1"]
        rec = json.loads((out / "resubmits.jsonl").read_text())
        assert rec["next_job_id"] == "999" and rec["restart"] == 1


def test_resume_tolerates_new_default_keys_but_not_changed_values(tmp_path):
    """Code changes that add config keys must not strand runs between segments."""
    from pts.obs.trace import config_diff

    w = TraceWriter(tmp_path, {"sync": {"method": "packed"}, "seed": 0})
    w.write_step({"step": 1})
    w.finish()
    # newer code adds sync.num_buffers and server.extra_args with old-behavior defaults
    w2 = TraceWriter(tmp_path, {"sync": {"method": "packed", "num_buffers": 2}, "seed": 0,
                                "server": {"extra_args": []}}, resume={"step": 1})
    w2.finish()
    rec = json.loads((tmp_path / "run.json").read_text())["resumes"][-1]
    assert sorted(rec["config_keys_added"]) == ["server", "sync.num_buffers"]
    with pytest.raises(ValueError, match="sync.method"):
        TraceWriter(tmp_path, {"sync": {"method": "unpacked"}, "seed": 0}, resume={"step": 1})
    with pytest.raises(ValueError, match="removed"):
        TraceWriter(tmp_path, {"sync": {"method": "packed"}}, resume={"step": 1})
    assert config_diff({"a": [1, 2]}, {"a": [1, 2], "b": 1}) == ([], ["b"])

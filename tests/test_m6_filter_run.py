"""The filter's whole run() with fakes for the server, engine, sandbox and episodes:
the per-problem bookkeeping (rates, transcript dump, valid transcripts) and the failure
paths. An UnboundLocalError in that bookkeeping hid behind a hang on the cluster twice."""
import asyncio
import json
from types import SimpleNamespace

import pytest

from pts.testing.fake_chat import FakeChatTokenizer

MSGS = [{"role": "system", "content": "s"}, {"role": "user", "content": "p"},
        {"role": "assistant", "content": "```python\ndef f(): pass\n```\n<submit/>"}]


def _traj(passed: bool, valid: bool):
    return SimpleNamespace(info={"hidden_passed": passed, "submitted": True, "n_invalid": 0 if valid else 1,
                                 "n_turns": 1, "tool_calls": 0, "gen_s": 0.1, "tool_wait_s": 0.0,
                                 "turn_finish_reasons": ["stop"], "messages": MSGS, "harness_errors": 0})


@pytest.fixture
def fake_stack(monkeypatch):
    import transformers

    import pts.data as data
    import pts.rollout.http_engine as he
    import pts.rollout.server as server
    import pts.sandbox.local as local
    import pts.train.code_task as ct
    import pts.train.grpo_sync as gs

    state = {"server_alive": True}

    class Proc:
        returncode = -15

        def poll(self):
            return None if state["server_alive"] else -15

    class Engine:
        def __init__(self, *a, **k):
            pass

        async def close(self):
            pass

    class Sandbox:
        def __init__(self, *a, **k):
            pass

        async def close(self):
            pass

    async def rollout(engine, row, n, seed):
        if row["id"] == "boom":
            raise RuntimeError("episode failed")
        if row["id"] == "hang":
            state["server_alive"] = False
            await asyncio.sleep(3600)
        await asyncio.sleep(0)
        return [_traj(True, True), _traj(True, False), _traj(False, True), _traj(False, False)]

    rows = [{"id": f"p{i}"} for i in range(5)]
    monkeypatch.setattr(data, "load_split", lambda task, split: state.get("rows", rows))
    monkeypatch.setattr(data, "canary_ids", lambda: set())
    monkeypatch.setattr(transformers.AutoTokenizer, "from_pretrained", lambda *a, **k: FakeChatTokenizer())
    monkeypatch.setattr(gs, "resolve_model", lambda name: "fake-model")
    monkeypatch.setattr(server, "start_server", lambda *a, **k: Proc())
    monkeypatch.setattr(server, "wait_ready", lambda *a, **k: 0.0)
    monkeypatch.setattr(server, "stop_server", lambda proc: state.__setitem__("stopped", True))
    monkeypatch.setattr(he, "HTTPEngine", Engine)
    monkeypatch.setattr(local, "LocalSandbox", Sandbox)
    monkeypatch.setattr(ct, "make_rollout_fn", lambda *a, **k: rollout)
    monkeypatch.setattr(ct, "episode_kwargs", lambda *a, **k: {})
    return state


def _cfg():
    from pts.config import load_config
    from pts.train.grpo_async import DEFAULTS

    return load_config({**DEFAULTS, "task": "code", "filter_gpu_memory_utilization": 0.85}, None, [])


def test_full_run_writes_rates_dump_and_valid_transcripts(fake_stack, tmp_path):
    from pts.bench.m6_filter import run

    for dump_n, keep in ((0, True), (2, False), (2, True)):  # every combination that ran on the cluster
        out = tmp_path / f"d{dump_n}k{keep}"
        s = asyncio.run(run(_cfg(), out, 4, (0.1, 0.7), None, 2, dump_n=dump_n, keep_valid=keep))
        assert s["problems"] == 5 and s["pass_rate_mean"] == 0.5
        rates = [json.loads(x) for x in (out / "pass_rates.jsonl").read_text().splitlines()]
        assert len(rates) == 5 and all(r["valid_protocol"] == 2 for r in rates)
        assert (out / "episodes.jsonl").exists() == bool(dump_n)
        if keep:  # one episode per problem is both valid and passing
            assert len((out / "valid_episodes.jsonl").read_text().splitlines()) == 5


def test_failed_problem_stops_the_run_instead_of_hanging(fake_stack, tmp_path):
    from pts.bench.m6_filter import run

    fake_stack["rows"] = [{"id": "p0"}, {"id": "boom"}, {"id": "p1"}]
    with pytest.raises(RuntimeError, match="episode failed"):
        asyncio.run(asyncio.wait_for(run(_cfg(), tmp_path, 4, (0.1, 0.7), None, 1), 30))
    assert fake_stack["stopped"]


def test_dead_server_stops_the_run(fake_stack, tmp_path):
    from pts.bench.m6_filter import run

    fake_stack["rows"] = [{"id": "hang"}]
    with pytest.raises(RuntimeError, match="vLLM server exited"):
        asyncio.run(asyncio.wait_for(run(_cfg(), tmp_path, 4, (0.1, 0.7), None, 1), 30))

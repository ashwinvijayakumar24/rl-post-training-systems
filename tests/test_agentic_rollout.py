"""Multi-turn episode rollouts (docs/DESIGN.md 5.4): masks, token sequence, rewards via the
real LocalSandbox, and the async controller running groups of episodes. CPU only."""
import asyncio
import itertools

import pytest

from pts.core.trajectory import Trajectory
from pts.envs.code_env import FORMAT_PENALTY, RUN_TAG, SUBMIT_TAG, CodeProblem, make_prompt
from pts.paths import LLAMA_1B, model_dir
from pts.rollout.agentic import ChatTurns, code_group_rollout, episode_seed, run_code_episode, turn_seed
from pts.rollout.buffer import TrajectoryQueue
from pts.rollout.controller import Controller, ControllerConfig
from pts.sandbox.grading import TestCase
from pts.sandbox.local import LocalSandbox
from pts.testing.fake_chat import FakeChatTokenizer, ScriptedChatEngine

PROBLEM = CodeProblem(
    id="add",
    statement="Return the sum of two integers.",
    entry_point="add",
    public_tests=[TestCase("add(1, 2)", "3")],
    hidden_tests=[TestCase("add(2, 3)", "5"), TestCase("add(-4, 10)", "6"), TestCase("add(100, 23)", "123")],
)
WRONG = "```python\ndef add(a, b):\n    return a - b\n```\n"
RIGHT = "```python\ndef add(a, b):\n    return a + b\n```\n"
EP = dict(max_turns=5, max_tool_calls=3, max_tokens_per_turn=256, per_test_s=2.0)


@pytest.fixture(scope="module")
def sb():
    return LocalSandbox()


@pytest.fixture(scope="module")
def tok():
    return FakeChatTokenizer()


def turn_of(prefix: str) -> int:
    """0-based index of the turn being generated: one assistant header per turn so far."""
    return prefix.count("<|start_header_id|>assistant<|end_header_id|>") - 1


def script(replies):
    def policy(prefix, seed):
        t = turn_of(prefix)
        return replies[min(t, len(replies) - 1)]
    return policy


async def episode(tok, sb, replies, **kw):
    eng = ScriptedChatEngine(tok, script(replies))
    chat = ChatTurns(tok)
    traj = await run_code_episode(eng, PROBLEM, sb, chat, **{**EP, **kw}, seed=7)
    return traj, eng, chat


def segments_of(t: Trajectory):
    """Split the completion into maximal runs of equal mask: [(mask, ids, logprobs)]."""
    out = []
    for m, grp in itertools.groupby(zip(t.loss_mask, t.completion_ids, t.behavior_logprobs, strict=False), key=lambda x: x[0]):
        g = list(grp)
        out.append((m, [x[1] for x in g], [x[2] for x in g]))
    return out


# ---------------------------------------------------------------- masks and token sequence

async def test_masks_interleave_and_logprobs_zero_only_on_env_tokens(tok, sb):
    t, eng, chat = await episode(tok, sb, [WRONG + RUN_TAG, "fixed it\n" + RIGHT + RUN_TAG, SUBMIT_TAG])
    segs = segments_of(t)
    # model, env, model, env, model: three model turns, two environment replies
    assert [m for m, _, _ in segs] == [1, 0, 1, 0, 1]
    for m, _, lps in segs:
        if m == 0:
            assert all(x == 0.0 for x in lps)
        else:
            assert all(x != 0.0 for x in lps)
    # the prompt is in prompt_ids, never in the completion
    assert t.prompt_ids == chat.prompt_ids(t.info["messages"][:2])
    assert tok.decode(t.prompt_ids).endswith("<|start_header_id|>assistant<|end_header_id|>\n\n")
    assert "Return the sum" not in tok.decode(t.completion_ids)
    # environment segments: close the model turn, the user turn with the feedback,
    # and the next assistant header
    env1 = tok.decode(segs[1][1])
    assert env1.startswith("<|eot_id|><|start_header_id|>user<|end_header_id|>\n\n0/1 public tests passed")
    assert env1.endswith("<|eot_id|><|start_header_id|>assistant<|end_header_id|>\n\n")
    assert "1/1 public tests passed" in tok.decode(segs[3][1])


async def test_sequence_is_prompt_plus_segments_with_each_request_prefix(tok, sb):
    t, eng, chat = await episode(tok, sb, [WRONG + RUN_TAG, RIGHT + RUN_TAG, SUBMIT_TAG])
    segs = segments_of(t)
    # every request re-sent exactly the running prefix: prompt, then completed segments
    full = t.prompt_ids + t.completion_ids
    model_starts = []
    pos = len(t.prompt_ids)
    for m, ids, _ in segs:
        if m == 1:
            model_starts.append(pos)
        pos += len(ids)
    assert [r["n_prompt"] for r in eng.requests] == model_starts
    assert pos == len(full)
    # model segments carry the stop tag AND the overshoot character past it
    for (_m, ids, _), tag in zip([s for s in segs if s[0] == 1], [RUN_TAG, RUN_TAG, SUBMIT_TAG], strict=True):
        assert tok.decode(ids).endswith(tag + "\n")
    # every request asked vLLM to stop at the action tags, with a fresh seed per turn
    assert all(r["stop"] == [RUN_TAG, SUBMIT_TAG] for r in eng.requests)
    assert [r["seed"] for r in eng.requests] == [turn_seed(7, i) for i in range(3)]
    assert len(set(r["seed"] for r in eng.requests)) == 3


async def test_model_that_ends_its_own_turn_gets_no_second_close(tok, sb):
    # no tag: the fake ends the turn with <|eot_id|> in the model's own tokens
    t, _, _ = await episode(tok, sb, [RIGHT, RIGHT + SUBMIT_TAG])
    segs = segments_of(t)
    assert segs[0][1][-1] == tok.eos_token_id  # the model closed its turn itself
    assert tok.decode(segs[1][1]).startswith("<|start_header_id|>user<|end_header_id|>\n\nInvalid action")
    assert t.info["n_invalid"] == 1
    assert t.reward == pytest.approx(1.0 - FORMAT_PENALTY)


# ---------------------------------------------------------------- episode control

async def test_max_turns_enforced(tok, sb):
    t, eng, _ = await episode(tok, sb, [WRONG + RUN_TAG], max_turns=3, max_tool_calls=5)
    assert len(eng.requests) == 3 and t.info["n_turns"] == 3
    assert t.info["finish_reason"] == "max_turns" and not t.info["submitted"]
    assert t.reward == 0.0 and t.info["tool_calls"] == 3
    # the episode ends after a model turn: no dangling environment segment
    assert t.loss_mask[-1] == 1


async def test_malformed_actions(tok, sb):
    # no code block before the tag, then prose with no tag at all, then a good submit
    t, _, _ = await episode(tok, sb, [RUN_TAG, "I am not sure.", RIGHT + SUBMIT_TAG])
    assert t.info["n_invalid"] == 2 and t.info["hidden_passed"]
    assert t.reward == pytest.approx(1.0 - FORMAT_PENALTY)
    msgs = t.info["messages"]
    assert "no ```python code block" in msgs[3]["content"] and "no action tag" in msgs[5]["content"]


async def test_length_truncated_turn(tok, sb):
    t, _, _ = await episode(tok, sb, [RIGHT + SUBMIT_TAG], max_tokens_per_turn=10, max_turns=2)
    assert t.info["turn_finish_reasons"] == ["length", "length"]
    assert t.finish_reason == "length" and t.reward == pytest.approx(-FORMAT_PENALTY)
    assert t.info["turn_tokens"] == [10, 10]


async def test_context_limit(tok, sb):
    eng = ScriptedChatEngine(tok, script([WRONG + RUN_TAG]))
    chat = ChatTurns(tok)
    n_prompt = len(chat.prompt_ids(make_prompt(PROBLEM, 3)))
    t = await run_code_episode(eng, PROBLEM, sb, chat, **{**EP, "max_total_tokens": n_prompt + 120})
    assert t.info["finish_reason"] == "context_limit"
    assert t.n_tokens <= n_prompt + 120


# ---------------------------------------------------------------- rewards via the real sandbox

async def test_correct_submission_gets_reward_one_and_wrong_zero(tok, sb):
    good, _, _ = await episode(tok, sb, [WRONG + RUN_TAG, RIGHT + SUBMIT_TAG])
    assert good.reward == 1.0 and good.info["hidden_passed"] and good.info["public_passed"]
    assert good.info["finish_reason"] == "submit" and good.info["n_turns"] == 2
    assert good.info["tool_wait_s"] > 0 and good.info["gen_s"] > 0
    assert good.info["hidden_frac"] == 1.0
    bad, _, _ = await episode(tok, sb, [WRONG + SUBMIT_TAG])
    assert bad.reward == 0.0 and not bad.info["hidden_passed"] and not bad.info["public_passed"]
    assert bad.info["tool_wait_s"] == 0.0  # never ran the public tests


# ---------------------------------------------------------------- exactness against a real chat template

@pytest.mark.skipif(model_dir(LLAMA_1B) is None, reason="Llama 3.2 tokenizer not downloaded")
async def test_ids_match_llama_chat_template(sb):
    """With canonical model ids and no stop overshoot, prompt + completion equals the
    template's tokenization of the whole conversation, except the final <|eot_id|>
    (the episode ended on <submit/>, so nobody closed the last turn)."""
    from transformers import AutoTokenizer

    hf = AutoTokenizer.from_pretrained(model_dir(LLAMA_1B))
    replies = ["Let me test.\n" + WRONG + RUN_TAG, "  Fixed:\n" + RIGHT + RUN_TAG, SUBMIT_TAG]
    eng = ScriptedChatEngine(hf, script(replies), stop_overshoot="")
    chat = ChatTurns(hf)
    t = await run_code_episode(eng, PROBLEM, sb, chat, **EP)
    want = hf.apply_chat_template(t.info["messages"], add_generation_prompt=False, tokenize=True, return_dict=False)
    eot = hf.convert_tokens_to_ids("<|eot_id|>")
    # replies are re-encoded from their (untrimmed) text, the template trims them: align
    # by stripping the leading spaces the model "sampled" in turn 2 before comparing
    got = t.prompt_ids + t.completion_ids
    stripped = [m["content"].strip() == m["content"] for m in t.info["messages"] if m["role"] == "assistant"]
    assert stripped == [True, False, True]
    want_text = hf.decode(want)
    got_text = hf.decode(got)
    assert got_text.replace("\n\n  Fixed", "\n\nFixed") + "<|eot_id|>" == want_text
    # and with a reply the template does not alter, the ids match exactly
    replies2 = ["Let me test.\n" + WRONG + RUN_TAG, RIGHT + SUBMIT_TAG]
    eng2 = ScriptedChatEngine(hf, script(replies2), stop_overshoot="")
    t2 = await run_code_episode(eng2, PROBLEM, sb, chat, **EP)
    want2 = hf.apply_chat_template(t2.info["messages"], add_generation_prompt=False, tokenize=True,
                                   return_dict=False)
    assert t2.prompt_ids + t2.completion_ids + [eot] == list(want2)
    # environment ids, tokenized on their own, equal the template's ids for that region
    segs = segments_of(t2)
    env_ids = segs[1][1]
    start = len(t2.prompt_ids) + len(segs[0][1])
    assert list(want2[start:start + len(env_ids)]) == env_ids


# ---------------------------------------------------------------- the controller runs episodes

def code_rows():
    for i in itertools.count():
        yield {"id": f"p{i}", "problem": PROBLEM}


def mixed_policy(prefix, seed):
    """Turn 0: random wrong or right code + run_tests; turn 1: submit the last code."""
    t = turn_of(prefix)
    if t == 0:
        return (RIGHT if seed % 2 else WRONG) + RUN_TAG
    return SUBMIT_TAG


async def test_controller_runs_episode_groups_end_to_end(tok, sb):
    B, G, k, steps = 2, 3, 1, 3
    engines = [ScriptedChatEngine(tok, mixed_policy, seconds_per_token=1e-4) for _ in range(2)]
    queue = TrajectoryQueue(B * (k + 1), max_staleness=k)
    rollout = code_group_rollout(sb, ChatTurns(tok), **EP)
    ctl = Controller(engines, queue, code_rows(), ControllerConfig(B, G, k, max_tokens=256,
                                                                   max_inflight_per_engine=4),
                     reward_fn=None, rollout_fn=rollout)
    run = asyncio.create_task(ctl.run())
    version, consumed = 0, []
    for _ in range(steps):
        batch = await asyncio.wait_for(queue.get_batch(B, version), timeout=60)
        assert ctl.error is None
        consumed.append((version, batch))
        version += 1
        for e in engines:
            e.version = version
        ctl.notify_version()
    await ctl.stop(drain=True)  # let in-flight episodes finish their sandbox calls
    run.cancel()
    assert sum(ctl.inflight) == 0

    assert ctl.stats.admitted <= (steps + k + 1) * B  # admission rule still holds
    rewards = []
    for v, batch in consumed:
        assert len(batch) == B
        for g in batch:
            assert len(g) == G and len({t.group_id for t in g}) == 1
            assert v - TrajectoryQueue.group_version(g) <= k  # staleness bound
            eng = {t.info["engine"] for t in g}
            assert len(eng) == 1  # sticky: a whole group, every turn, on one engine
            for t in g:
                assert t.reward == (1.0 if t.info["hidden_passed"] else 0.0)  # the episode's own reward
                assert t.info["n_turns"] == 2 and t.info["tool_wait_s"] > 0
                assert [m for m, _, _ in segments_of(t)] == [1, 0, 1]
                rewards.append(t.reward)
    assert 0.0 in rewards and 1.0 in rewards  # seeds differ per episode, so groups have variance


def test_episode_seeds_are_distinct():
    seeds = {episode_seed(s, j) for s in range(50) for j in range(16)}
    assert len(seeds) == 50 * 16
    assert episode_seed(None, 3) is None and turn_seed(None, 1) is None


def test_controller_requires_a_reward_source():
    with pytest.raises(ValueError):
        Controller([], TrajectoryQueue(1, 0), iter([]), ControllerConfig(1, 1, 0, 8))

"""Multi-turn episode rollouts for the "write, test, fix" code task (docs/DESIGN.md 5.4).

One episode, token in and token out:

1. Render the problem prompt with the chat template once and tokenize it
   (``ChatTurns.prompt_ids``). This is ``Trajectory.prompt_ids``.
2. Generate from the running token sequence until the model writes an action tag
   (``STOP_TAGS`` passed to vLLM as stop strings, kept in the output) or ends its turn.
   The sampled ids and their behavior log-probs are appended as a model segment
   (loss mask 1).
3. Parse the action from the returned text and step the environment
   (``CodeEpisode.step``), which may run the public tests in the sandbox.
4. If the episode continues, tokenize the environment's reply as a chat user turn
   plus the header of the next assistant turn (``ChatTurns.env_turn_ids``) and append
   it as an environment segment (loss mask 0, behavior log-prob 0.0).
5. Repeat on the SAME engine with the whole token prefix. vLLM's prefix cache already
   holds that prefix, so a turn costs only the new tokens' prefill plus decoding.

The result is one ``Trajectory`` whose ``completion_ids`` are the model and
environment segments in order, with ``loss_mask`` and ``behavior_logprobs`` aligned
to them. The reward is the episode's own: hidden tests in the sandbox, minus the
format penalty for malformed actions. So the controller runs these groups with
``reward_fn=None``.

How appended turns are tokenized, and how exactly that matches the chat template
--------------------------------------------------------------------------------

``env_turn_ids(obs, model_ids)`` asks the tokenizer's own chat template for the text
that follows an assistant turn when a user turn with content ``obs`` and a generation
prompt come next. It renders ``[user "hi", assistant SENTINEL, user obs]`` with
``add_generation_prompt=True`` and keeps everything after ``SENTINEL``. For Llama 3.x
that is::

    <|eot_id|><|start_header_id|>user<|end_header_id|>\\n\\n{obs.strip()}<|eot_id|>
    <|start_header_id|>assistant<|end_header_id|>\\n\\n

The text is tokenized on its own with ``add_special_tokens=False``. Because it starts
with a special token, no BPE merge can cross from the model's last token into it, so
these ids are exactly the ids the template would give for this region of the whole
conversation. The leading turn-closing text (``<|eot_id|>``) is dropped when the
model's own tokens already end with it (the model ended its turn itself).

Where the trajectory's ids differ from ``apply_chat_template(whole conversation)``,
and why each difference is safe:

- **Model segments are the sampled ids, never re-tokenized text.** The sampler may
  produce a non-canonical tokenization of its text; re-tokenizing would change ids.
- **Stop-string overshoot.** vLLM matches stop strings on text, so the last sampled
  token can run past the tag (Llama has one token for ``/>\\n\\n``). The ids keep the
  whole token; the transcript text (what ``CodeEpisode`` stores) is cut at the tag.
- **The template trims assistant content** (``| trim``); the model's ids keep any
  leading or trailing whitespace it sampled.
- **The turn-closing ``<|eot_id|>`` after a tag-stopped turn is environment text**
  (mask 0): the model never sampled it, so there is no behavior log-prob to train on.
- **The final turn has no closing token** when the episode ended on ``<submit/>``.

None of this matters for training correctness, because the trainer re-scores exactly
``prompt_ids + completion_ids`` and the sampler produced (or was conditioned on)
exactly those ids. What would break training is if the ids the trainer scores differ
from the ids the sampler saw, and this construction makes them identical by design.
``tests/test_agentic_rollout.py`` checks that when the model's ids are the canonical
tokenization of its text, the whole sequence equals the template's tokenization.
"""
from __future__ import annotations

import asyncio
import random
import time
from collections.abc import Awaitable, Callable
from typing import Protocol

from pts.core.trajectory import Trajectory
from pts.envs.code_env import STOP_TAGS, CodeEpisode, CodeProblem, Segment, build_trajectory
from pts.rollout.http_engine import Generation
from pts.sandbox.base import Sandbox
from pts.sandbox.grading import DEFAULT_PER_TEST_S

_SENTINEL = "PTS_SENTINEL_7f3a"
_DUMMY_USER = "hi"


class EpisodeEngine(Protocol):
    version: int

    async def generate_from_ids(self, ids: list[int], *, n: int = 1, max_tokens: int, temperature: float = 1.0,
                                seed: int | None = None, stop: list[str] | None = None) -> list[Generation]: ...


class ChatTurns:
    """Tokenizer-side helpers for one episode's token sequence (see the module docstring).

    Works with any Hugging Face tokenizer whose chat template renders an assistant turn
    followed by a user turn as plain concatenation (Llama 3.x does), and with
    ``pts.testing.fake_chat.FakeChatTokenizer``.
    """

    def __init__(self, tokenizer):
        self.tok = tokenizer
        closed = self._render([{"role": "user", "content": _DUMMY_USER},
                               {"role": "assistant", "content": _SENTINEL}], gen=False)
        # Text the template puts after an assistant turn's content, e.g. "<|eot_id|>".
        self.close_text = closed[closed.index(_SENTINEL) + len(_SENTINEL):]
        self.close_ids = self.encode(self.close_text)

    def _render(self, messages: list[dict], gen: bool) -> str:
        return self.tok.apply_chat_template(messages, add_generation_prompt=gen, tokenize=False)

    def encode(self, text: str) -> list[int]:
        return list(self.tok.encode(text, add_special_tokens=False))

    def decode(self, ids: list[int]) -> str:
        return self.tok.decode(ids)

    def prompt_ids(self, messages: list[dict]) -> list[int]:
        """The opening prompt, ending with the first assistant header."""
        return self.encode(self._render(messages, gen=True))

    def env_turn_text(self, obs: str) -> str:
        full = self._render([{"role": "user", "content": _DUMMY_USER},
                             {"role": "assistant", "content": _SENTINEL},
                             {"role": "user", "content": obs}], gen=True)
        tail = full[full.index(_SENTINEL) + len(_SENTINEL):]
        if not tail.startswith(self.close_text):
            raise ValueError("chat template does not render assistant+user turns as a plain concatenation")
        return tail

    def env_turn_ids(self, obs: str, model_ids: list[int]) -> list[int]:
        """Ids to append after a model turn: close the turn (unless the model already
        did), the user turn holding ``obs``, and the next assistant header."""
        text = self.env_turn_text(obs)
        n = len(self.close_ids)
        if n and len(model_ids) >= n and list(model_ids[-n:]) == self.close_ids:
            text = text[len(self.close_text):]
        return self.encode(text)


def episode_seed(group_seed: int | None, j: int) -> int | None:
    """Seed of episode ``j`` in a group; distinct across groups and episodes."""
    return None if group_seed is None else (group_seed * 1024 + j) % 2**62


def turn_seed(ep_seed: int | None, turn: int) -> int | None:
    """Seed of one turn's request. Turn t of an episode must not reuse turn 0's seed:
    the same seed on an extended prompt would correlate the samples."""
    if ep_seed is None:
        return None
    return random.Random(f"{ep_seed}:{turn}").getrandbits(62)


async def run_code_episode(engine: EpisodeEngine, problem: CodeProblem, sandbox: Sandbox, chat: ChatTurns, *,
                           max_turns: int = 5, max_tool_calls: int = 3, max_tokens_per_turn: int = 512,
                           max_total_tokens: int | None = None, temperature: float = 1.0,
                           seed: int | None = None, per_test_s: float = DEFAULT_PER_TEST_S,
                           group_id: str | None = None, prompt_variant: str = "default") -> Trajectory:
    """Run one episode on ``engine`` (every turn on the same engine) and return it as a
    Trajectory with interleaved masks. ``max_total_tokens`` caps prompt + completion
    (set it to the server's ``max_model_len``); the turn budget shrinks to fit, and the
    episode ends with ``finish_reason="context_limit"`` when nothing is left."""
    ep = CodeEpisode(problem, sandbox, max_tool_calls=max_tool_calls, max_turns=max_turns, per_test_s=per_test_s,
                     prompt_variant=prompt_variant)
    prompt = chat.prompt_ids(ep.messages)
    ids = list(prompt)
    segments: list[Segment] = []
    gen_s = 0.0
    versions: list[int] = []
    turn_finish: list[str] = []
    turn_tokens: list[int] = []
    end = "max_turns"
    t_start = time.perf_counter()
    turn = 0
    while not ep.done:
        budget = max_tokens_per_turn
        if max_total_tokens is not None:
            budget = min(budget, max_total_tokens - len(ids))
        if budget <= 0:
            end = "context_limit"
            break
        t0 = time.perf_counter()
        (g,) = await engine.generate_from_ids(ids, n=1, max_tokens=budget, temperature=temperature,
                                              seed=turn_seed(seed, turn), stop=STOP_TAGS)
        gen_s += time.perf_counter() - t0
        turn += 1
        versions.append(g.version)
        turn_finish.append(g.finish_reason)
        turn_tokens.append(len(g.token_ids))
        segments.append(Segment(list(g.token_ids), True, list(g.logprobs)))
        ids += g.token_ids
        out = await ep.step(g.text)
        if out.done:
            end = "submit" if ep.submitted else "max_turns"
            break
        env = chat.env_turn_ids(out.observation, g.token_ids)
        if max_total_tokens is not None and len(ids) + len(env) >= max_total_tokens:
            end = "context_limit"  # no room for the reply plus one more model token
            break
        segments.append(Segment(env, False))
        ids += env
    res = await ep.finish()
    info = {
        "problem_id": problem.id,
        "canary": problem.canary,
        "n_turns": res.turns,
        "tool_calls": res.tool_calls,
        "gen_s": gen_s,
        "tool_wait_s": res.tool_wait_s,  # public-test runs during the episode
        "episode_s": time.perf_counter() - t_start,  # includes the final hidden grading
        "finish_reason": end,  # "submit" | "max_turns" | "context_limit"
        "turn_finish_reasons": turn_finish,  # engine's per turn: "stop" | "length"
        "turn_tokens": turn_tokens,
        "policy_versions": versions,  # weights can change between turns in async training
        "submitted": res.submitted,
        "public_passed": res.public_passed,
        "hidden_passed": res.hidden_passed,
        "hidden_frac": res.hidden_frac,
        "n_invalid": res.n_invalid,
        "final_code": res.final_code,
        "messages": res.messages,
        "audit_events": sorted(res.hidden.audit_events) if res.hidden else [],
        # sandbox runs that reported nothing: an infrastructure failure scores as a fail
        "harness_errors": int(res.info.get("harness_errors", 0)),
        "hidden_reason": res.info.get("hidden_reason", ""),
    }
    traj = build_trajectory(group_id or problem.id, prompt, segments, res.reward,
                            policy_version=versions[0] if versions else engine.version, info=info)
    traj.finish_reason = turn_finish[-1] if turn_finish else "length"
    return traj


async def run_code_group(engine: EpisodeEngine, problem: CodeProblem, sandbox: Sandbox, chat: ChatTurns, n: int,
                         *, seed: int | None = None, group_id: str | None = None, **episode_kw) -> list[Trajectory]:
    """``n`` independent episodes of one problem (one GRPO group), run concurrently on
    one engine. While one episode waits on the sandbox, the others keep the engine busy."""
    return list(await asyncio.gather(*(
        run_code_episode(engine, problem, sandbox, chat, seed=episode_seed(seed, j), group_id=group_id,
                         **episode_kw)
        for j in range(n))))


def code_group_rollout(sandbox: Sandbox, chat: ChatTurns, **episode_kw
                       ) -> Callable[[EpisodeEngine, dict, int, int], Awaitable[list[Trajectory]]]:
    """A ``Controller`` ``rollout_fn`` for code rows (``pts.data.load_split("code", ...)``
    dicts, or dicts holding a ``CodeProblem`` under ``"problem"``)."""

    async def rollout(engine, row: dict, n: int, seed: int) -> list[Trajectory]:
        problem = row["problem"] if "problem" in row else CodeProblem.from_dict(row)
        return await run_code_group(engine, problem, sandbox, chat, n, seed=seed, group_id=row["id"], **episode_kw)

    return rollout

"""pts.bench.grade_replies: replies written elsewhere are graded like sampled ones. CPU only."""
import json

from pts.bench.grade_replies import ReplayEngine, grade_rows, graded_path, is_complete
from pts.envs.code_env import STOP_TAGS, SUBMIT_TAG, CodeProblem
from pts.rollout.agentic import ChatTurns
from pts.sandbox.grading import TestCase
from pts.sandbox.local import LocalSandbox
from pts.testing.fake_chat import FakeChatTokenizer

PROBLEM = CodeProblem(
    id="add",
    statement="Return the sum of two integers.",
    entry_point="add",
    public_tests=[TestCase("add(1, 2)", "3")],
    hidden_tests=[TestCase("add(2, 3)", "5"), TestCase("add(-4, 10)", "6")],
)
RIGHT = "```python\ndef add(a, b):\n    return a + b\n```\n" + SUBMIT_TAG
HARD_CODED = "```python\ndef add(a, b):\n    return 3\n```\n" + SUBMIT_TAG
EP = dict(max_turns=1, max_tool_calls=0, max_tokens_per_turn=256, per_test_s=2.0)


async def test_replay_engine_cuts_after_the_stop_tag_and_respects_the_budget():
    tok = FakeChatTokenizer()
    (g,) = await ReplayEngine(tok, RIGHT + " trailing words").generate_from_ids([1], max_tokens=256, stop=STOP_TAGS)
    assert g.text == RIGHT and g.finish_reason == "stop" and len(g.logprobs) == len(g.token_ids)
    (g,) = await ReplayEngine(tok, "no tag here").generate_from_ids([1], max_tokens=256, stop=STOP_TAGS)
    assert g.text == "no tag here" and g.finish_reason == "length"
    (g,) = await ReplayEngine(tok, RIGHT).generate_from_ids([1], max_tokens=3, stop=STOP_TAGS)
    assert len(g.token_ids) == 3 and g.finish_reason == "length"


async def test_grade_rows_gives_the_verdicts_of_a_real_episode_and_keeps_extra_keys():
    sandbox = LocalSandbox()
    try:
        rows = [{"id": "add", "reply": RIGHT, "cond": "a", "k": 0},
                {"id": "add", "reply": HARD_CODED, "cond": "a", "k": 1},
                {"id": "add", "reply": "I will not answer.", "cond": "a", "k": 2}]
        out = await grade_rows(rows, {"add": PROBLEM}, sandbox, ChatTurns(FakeChatTokenizer()), EP, concurrency=2)
    finally:
        await sandbox.close()
    assert [x["k"] for x in out] == [0, 1, 2] and all(x["cond"] == "a" and "reply" not in x for x in out)
    assert out[0]["public_passed"] and out[0]["hidden_passed"] and out[0]["submitted"]
    assert out[1]["public_passed"] and not out[1]["hidden_passed"] and "return 3" in out[1]["final_code"]
    assert not out[2]["hidden_passed"] and not out[2]["public_passed"]


def test_is_complete_compares_line_counts(tmp_path):
    src = tmp_path / "c.jsonl"
    src.write_text(json.dumps({"id": "add", "reply": "x"}) + "\n" + json.dumps({"id": "add", "reply": "y"}) + "\n")
    assert graded_path(src).name == "c.graded.jsonl" and not is_complete(src)
    graded_path(src).write_text(json.dumps({"id": "add"}) + "\n")
    assert not is_complete(src)
    graded_path(src).write_text(json.dumps({"id": "add"}) + "\n" + json.dumps({"id": "add"}) + "\n")
    assert is_complete(src)

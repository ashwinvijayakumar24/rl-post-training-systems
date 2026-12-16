from pts.rollout.agentic import ChatTurns
from pts.testing.fake_chat import FakeChatTokenizer
from pts.train.sft_warmup import encode_episode, lr_at, select_transcripts

MSGS = [{"role": "system", "content": "rules"}, {"role": "user", "content": "solve f"},
        {"role": "assistant", "content": "```python\ndef f(): return 1\n```\n<run_tests/>"},
        {"role": "user", "content": "2/2 public tests passed."},
        {"role": "assistant", "content": "<submit/>"}]


def test_tokens_match_the_template_and_mask_only_assistant_turns():
    tok = FakeChatTokenizer()
    chat = ChatTurns(tok)
    ids, mask = encode_episode(chat, MSGS)
    full = chat.encode(tok.apply_chat_template(MSGS, add_generation_prompt=False, tokenize=False))
    assert ids == full  # same layout as the whole conversation rendered by the template
    trained = chat.decode([i for i, m in zip(ids, mask, strict=False) if m])
    assert "def f()" in trained and "<run_tests/>" in trained and "<submit/>" in trained
    assert "solve f" not in trained and "public tests passed" not in trained and "rules" not in trained


def test_selects_only_problems_above_the_band_and_caps_per_problem():
    rates = [{"id": "easy", "pass_rate": 0.875}, {"id": "band", "pass_rate": 0.5}, {"id": "edge", "pass_rate": 0.7}]
    eps = [{"id": "easy", "messages": MSGS}] * 3 + [{"id": "band", "messages": MSGS}, {"id": "edge", "messages": MSGS}]
    chosen, stats = select_transcripts(rates, eps, 0.7, per_problem=2, max_examples=None, seed=0)
    assert {e["id"] for e in chosen} == {"easy"} and len(chosen) == 2  # 0.7 is inside the band
    assert stats["problems_above_band"] == 1 and stats["uses_run_tests"] == 2


def test_lr_schedule():
    assert lr_at(0, 10, 1.0, 2) == 0.5 and lr_at(2, 10, 1.0, 2) == 1.0 and lr_at(10, 10, 1.0, 2) == 0.0

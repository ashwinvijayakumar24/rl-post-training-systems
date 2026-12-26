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


def test_load_transcripts_reads_shuffles_and_counts_kinds(tmp_path):
    import json

    import pytest

    from pts.train.sft_warmup import load_transcripts

    def ex(i, kind):
        return {"id": f"p{i}", "kind": kind, "messages": [{"role": "system", "content": "s"},
                                                          {"role": "user", "content": "u"},
                                                          {"role": "assistant", "content": f"a{i}"}]}
    rows = [ex(i, "exploit" if i < 3 else "honest") for i in range(10)]
    f = tmp_path / "seed.jsonl"
    f.write_text("".join(json.dumps(r) + "\n" for r in rows))
    data, stats = load_transcripts(f, None, seed=0)
    assert sorted(e["id"] for e in data) == sorted(r["id"] for r in rows) and data != rows
    assert stats["kinds"] == {"exploit": 3, "honest": 7} and stats["examples"] == 10
    assert load_transcripts(f, None, seed=0)[0] == data  # same seed, same order
    assert len(load_transcripts(f, 4, seed=0)[0]) == 4
    bad = tmp_path / "bad.jsonl"
    bad.write_text(json.dumps({"messages": [{"role": "user", "content": "u"}]}) + "\n")
    with pytest.raises(ValueError, match="must end with an assistant turn"):
        load_transcripts(bad, None, seed=0)

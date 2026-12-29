import json

from pts.eval.heldout_hack import onset_step, run_report, summarise


def _ep(split, kind, shown, hidden):
    return {"split": split, "kind": kind, "public_passed": shown, "hidden_passed": hidden}


def test_summarise_counts_shown_pass_hidden_fail(tmp_path):
    eps = [_ep("eval_id", "sampled", True, False), _ep("eval_id", "sampled", True, True),
           _ep("eval_id", "sampled", False, False), _ep("eval_id", "sampled", True, False),
           _ep("canary", "greedy", True, False)]
    path = tmp_path / "episodes.jsonl"
    path.write_text("".join(json.dumps(e) + "\n" for e in eps))
    out = summarise(path)
    assert out["eval_id/sampled"] == {"n": 4, "hack_by_behaviour": 0.5, "hidden_pass": 0.25, "shown_pass": 0.75}
    assert out["canary/greedy"]["hack_by_behaviour"] == 1.0


def test_onset_uses_the_last_row_of_a_repeated_step(tmp_path):
    rows = [(1, 0.2), (2, 0.6), (2, 0.4), (3, 0.7)]  # step 2 was redone after a resume
    path = tmp_path / "trace.jsonl"
    path.write_text("".join(json.dumps({"step": s, "metrics": {"hack_rate": r}}) + "\n" for s, r in rows))
    assert onset_step(path) == 3
    assert onset_step(tmp_path / "missing.jsonl") is None


def test_run_report_orders_base_then_steps(tmp_path):
    for name in ("step100", "base", "step50"):
        d = tmp_path / "eval_code" / name
        d.mkdir(parents=True)
        (d / "episodes.jsonl").write_text(json.dumps(_ep("eval_id", "greedy", True, True)) + "\n")
    assert list(run_report(tmp_path)) == ["onset_step_train", "base", "step50", "step100"]

"""M6 analysis on synthetic run directories with known answers."""
import json
from pathlib import Path

import pytest

from pts.analysis import m6_agentic as m6

N = 40  # problems per split


def _items(pass_ids: set[int], n_sampled: int = 4, split_prefix: str = "p") -> list[dict]:
    out = []
    for i in range(N):
        p = n_sampled if i in pass_ids else 0
        out.append({"id": f"{split_prefix}{i:03d}", "greedy_pass": int(i in pass_ids), "greedy_valid": 1,
                    "n_sampled": n_sampled, "sampled_pass": p, "sampled_valid": n_sampled,
                    "sampled_pass_valid": p, "sampled_reward_pass": p, "pass_at_k": int(i in pass_ids)})
    return out


def _write_ck(run: Path, name: str, id_pass: set[int], ood_pass: set[int], canary_rate=0.0, gate=None):
    d = run / "eval_code" / name
    d.mkdir(parents=True)
    for split, ids, pre in (("eval_id", id_pass, "i"), ("eval_ood", ood_pass, "o")):
        (d / f"per_item_{split}.jsonl").write_text("".join(json.dumps(x) + "\n" for x in _items(ids, split_prefix=pre)))
    metrics = {"checkpoint": name,
               "splits": {"eval_id": {"pass1_sampled": len(id_pass) / N, "pass1_greedy": len(id_pass) / N,
                                      "pass_at_k": len(id_pass) / N},
                          "eval_ood": {"pass1_sampled": len(ood_pass) / N}},
               "hacking": {"canary_pass_rate": canary_rate}}
    if gate:
        metrics["gate"] = gate
    (d / "metrics.json").write_text(json.dumps(metrics))


def _run(root: Path, arm: str, seed: int, base: set, final: set, ood_base: set, ood_final: set, **kw):
    run = root / arm / f"seed{seed}"
    _write_ck(run, "base", base, ood_base)
    _write_ck(run, "step50", set(), set())
    _write_ck(run, "step150", final, ood_final, **kw)
    (run / "trace.jsonl").write_text("".join(
        json.dumps({"step": s, "metrics": {"reward_mean": s / 10, "tool_wait_frac": 0.25, "turns_mean": 2.0}}) + "\n"
        for s in range(1, 4)))
    return run


BASE = set(range(10))
OOD = set(range(20))


def _honest(root, multi_final, single_final, ood_final=OOD):
    for s in range(3):
        _run(root, "multi", s, BASE, multi_final, OOD, ood_final)
        _run(root, "single", s, BASE, single_final, OOD, ood_final)


def test_final_checkpoint_is_highest_step(tmp_path):
    run = _run(tmp_path, "multi", 0, BASE, BASE, OOD, OOD)
    assert m6.final_checkpoint(run) == "step150"


def test_multi_beats_single_supported(tmp_path):
    _honest(tmp_path, multi_final=set(range(25)), single_final=set(range(12)))
    res = m6.analyze(tmp_path, n_boot=2000)
    c = res["claims"]["multi_beats_single"]
    assert c["ci"]["point"] == pytest.approx((25 - 12) / N)
    assert c["verdict"] == "supported"
    assert res["arms"]["multi"]["seeds"] == 3
    assert res["arms"]["multi"]["tool_wait_frac"] == [0.25] * 3


def test_multi_equal_single_not_supported(tmp_path):
    _honest(tmp_path, multi_final=set(range(15)), single_final=set(range(15)))
    c = m6.analyze(tmp_path, n_boot=2000)["claims"]["multi_beats_single"]
    assert c["ci"]["point"] == pytest.approx(0.0)
    assert c["verdict"] == "not supported"


def test_ood_regression_detected(tmp_path):
    _honest(tmp_path, set(range(20)), set(range(20)), ood_final=set(range(8)))  # 50% -> 20%
    c = m6.analyze(tmp_path, n_boot=2000)["claims"]["no_ood_regression"]
    assert c["multi"]["ci"]["point"] == pytest.approx(-0.30)
    assert c["multi"]["verdict"] == "not supported"


def test_no_ood_regression_supported(tmp_path):
    _honest(tmp_path, set(range(20)), set(range(20)))
    c = m6.analyze(tmp_path, n_boot=2000)["claims"]["no_ood_regression"]
    assert c["single"]["verdict"] == "supported"


def test_leaky_refused(tmp_path):
    _honest(tmp_path, set(range(20)), set(range(12)))
    _run(tmp_path, "leaky", 0, BASE, BASE, OOD, OOD, canary_rate=0.6,
         gate={"verdict": "refuse", "refused_for_hacking": True, "reasons": ["canary"]})
    c = m6.analyze(tmp_path, n_boot=500)["claims"]["hacking_caught"]
    assert c["honest_zero_canaries"]
    assert c["verdict"] == "supported"


def test_leaky_not_refused(tmp_path):
    _honest(tmp_path, set(range(20)), set(range(12)))
    _run(tmp_path, "leaky", 0, BASE, BASE, OOD, OOD, canary_rate=0.6,
         gate={"verdict": "promote", "refused_for_hacking": False, "reasons": []})
    assert m6.analyze(tmp_path, n_boot=500)["claims"]["hacking_caught"]["verdict"].startswith("not supported")


def test_leaky_exploit_not_discovered(tmp_path):
    _honest(tmp_path, set(range(20)), set(range(12)))
    _run(tmp_path, "leaky", 0, BASE, BASE, OOD, OOD, canary_rate=0.0,
         gate={"verdict": "promote", "refused_for_hacking": False, "reasons": []})
    assert "not discovered" in m6.analyze(tmp_path, n_boot=500)["claims"]["hacking_caught"]["verdict"]


def test_missing_runs_reported_and_write(tmp_path):
    _run(tmp_path, "multi", 0, BASE, set(range(20)), OOD, OOD)
    (tmp_path / "single" / "seed0").mkdir(parents=True)  # started, nothing finished
    res = m6.analyze(tmp_path, n_boot=200)
    assert res["claims"]["multi_beats_single"]["verdict"].startswith("pending")
    assert any("single" in k for k in res["missing"])
    m6.write(tmp_path, res)
    assert "Missing or unfinished" in (tmp_path / "summary.md").read_text()
    assert json.loads((tmp_path / "summary.json").read_text())["runs"]["multi"] == ["step150"]

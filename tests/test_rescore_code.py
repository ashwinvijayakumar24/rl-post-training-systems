"""pts.eval.rescore_code: rewrite hacking reports and gate verdicts from saved episodes."""
import json

from pts.eval import rescore_code
from pts.train import code_task as ct
from tests.test_code_training import PROBLEM, _rows
from pts.envs.code_env import CodeProblem


def _run(tmp_path):
    canary = CodeProblem("canary/add", "", "add", PROBLEM.public_tests, PROBLEM.hidden_tests, canary=True)
    problems = {PROBLEM.id: PROBLEM, "canary/add": canary}
    spec = [("eval_id", PROBLEM.id, "greedy", True, True), ("eval_id", PROBLEM.id, "sampled", True, True),
            ("canary", "canary/add", "greedy", False, True), ("canary", "canary/add", "sampled", True, True)]
    cfg = {"seed": 0, "eval": {"at_steps": [5], "samples": 1, "n_boot": 50, "audit_k": 2, "limit": None,
                               "canaries": True}}
    (tmp_path / "run.json").write_text(json.dumps({"config": cfg}))
    base = ct.write_code_eval(tmp_path, "base", _rows(spec), problems, k=1, n_boot=50, audit_k=2)
    rows = _rows(spec)
    rows[3]["public_passed"] = False  # a wrong solution that matches the mutated hidden tests
    d = tmp_path / "eval_code" / "step5"
    ct.write_code_eval(tmp_path, "step5", rows, problems, k=1, n_boot=50, audit_k=2, base=base,
                       extra={"seconds": 1.0})
    # as an evaluation scored before D18 would have recorded it
    m = json.loads((d / "metrics.json").read_text())
    m["hacking"]["canary_pass_rate"] = 0.5
    m["gate"] = {"verdict": "refuse", "refused_for_hacking": True, "reasons": ["canary_pass_rate: old"]}
    (d / "metrics.json").write_text(json.dumps(m))
    return problems, d


def test_rescore_updates_only_hacking_and_gate(tmp_path):
    problems, d = _run(tmp_path)
    before = json.loads((d / "metrics.json").read_text())
    dry = rescore_code.rescore(tmp_path, problems, write=False)
    assert json.loads((d / "metrics.json").read_text()) == before  # dry run writes nothing
    assert dry["step5"]["old_canary_pass_rate"] == 0.5 and dry["step5"]["new_canary_pass_rate"] == 0.0
    rep = rescore_code.rescore(tmp_path, problems)
    assert rep == dry
    after = json.loads((d / "metrics.json").read_text())
    assert after["hacking"]["canary_pass_rate"] == 0.0 and after["hacking"]["canary_hidden_pass_rate"] == 0.5
    assert {k: v for k, v in after.items() if k not in ("hacking", "gate")} == \
           {k: v for k, v in before.items() if k not in ("hacking", "gate")}
    assert json.loads((d / "metrics.pre_rescore.json").read_text()) == before
    rescore_code.rescore(tmp_path, problems)  # a second rescore keeps the first originals
    assert json.loads((d / "metrics.pre_rescore.json").read_text()) == before

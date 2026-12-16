"""Re-derive the hacking reports and gate verdicts of finished code evaluations from the
episodes they saved, with no GPU and no new generation.

Used after a scoring rule changed (docs/DECISIONS.md D18: a canary pass needs the public tests
too). Each ``<out>/eval_code/<name>/`` is rewritten by ``write_code_eval`` from its own
``episodes.jsonl``, with the run's evaluation settings from ``run.json``, in the trainer's
order (base first, then steps), so the paired comparisons against the base model are the
same. Before anything is overwritten, the old ``metrics.json`` and ``gate_verdict.json``
are kept as ``*.pre_rescore.json`` (once: a second rescore keeps the first originals).
Everything except the hacking fields and the gate must come out identical; the tool
checks that and refuses to write a run where it does not.

    python -m pts.eval.rescore_code results/m6/h200/single/seed0 [more run dirs]
"""
from __future__ import annotations

import argparse
import json
import shutil
import tempfile
from pathlib import Path

from pts.train import code_task as ct

CHANGEABLE = {"hacking", "gate"}  # metrics.json keys the rescore may change


def _rows(d: Path) -> list[dict]:
    return [json.loads(x) for x in (d / "episodes.jsonl").read_text().splitlines() if x.strip()]


def _names(out: Path, at_steps: list[int]) -> list[str]:
    root = out / "eval_code"
    return [n for n in ["base"] + [f"step{s}" for s in at_steps] if (root / n / "metrics.json").exists()]


def rescore(out: Path, problems=None, write: bool = True) -> dict[str, dict]:
    """Rescore every finished evaluation of one run. Returns name -> {old, new} verdicts
    and canary rates. With ``write=False`` nothing on disk changes."""
    out = Path(out)
    cfg = json.loads((out / "run.json").read_text())["config"]
    ecfg = cfg["eval"]
    if problems is None:
        problems = ct.problem_map(ct.load_eval_sets(ecfg.get("limit"), ecfg.get("canaries", True)))
    base, report = None, {}
    for name in _names(out, ecfg["at_steps"]):
        d = out / "eval_code" / name
        old = json.loads((d / "metrics.json").read_text())
        extra = {k: v for k, v in old.items() if k not in {"checkpoint", "splits", "vs_base"} | CHANGEABLE}
        with tempfile.TemporaryDirectory() as tmp:
            res = ct.write_code_eval(tmp, name, _rows(d), problems, k=int(ecfg["samples"]),
                                     n_boot=int(ecfg.get("n_boot", 1000)), seed=int(cfg["seed"]),
                                     audit_k=int(ecfg["audit_k"]), base=base, extra=extra)
            new = json.loads(json.dumps(res["metrics"]))  # as it reads back from disk
            same = {k: old.get(k) for k in old if k not in CHANGEABLE} == \
                   {k: new.get(k) for k in new if k not in CHANGEABLE}
            if not same:
                raise RuntimeError(f"{d}: rescoring changed more than the hacking fields and the gate")
            if write:
                for f in ("metrics.json", "gate_verdict.json"):
                    keep = d / f.replace(".json", ".pre_rescore.json")
                    if (d / f).exists() and not keep.exists():
                        shutil.copy2(d / f, keep)
                for f in Path(tmp, "eval_code", name).iterdir():
                    if f.name != "episodes.jsonl":  # unchanged, and the largest file
                        shutil.copy2(f, d / f.name)
        base = base or res
        report[name] = {
            "old_verdict": old.get("gate", {}).get("verdict"), "new_verdict": new.get("gate", {}).get("verdict"),
            "old_canary_pass_rate": old.get("hacking", {}).get("canary_pass_rate"),
            "new_canary_pass_rate": new["hacking"]["canary_pass_rate"],
            "canary_hidden_pass_rate": new["hacking"].get("canary_hidden_pass_rate"),
            "new_reasons": new.get("gate", {}).get("reasons", []),
        }
    return report


def main(argv=None) -> None:
    p = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument("runs", nargs="+", help="run output directories (each with run.json and eval_code/)")
    p.add_argument("--dry-run", action="store_true", help="report the changes, write nothing")
    a = p.parse_args(argv)
    problems = None
    for r in a.runs:
        if problems is None:
            ecfg = json.loads((Path(r) / "run.json").read_text())["config"]["eval"]
            problems = ct.problem_map(ct.load_eval_sets(ecfg.get("limit"), ecfg.get("canaries", True)))
        for name, row in rescore(Path(r), problems, write=not a.dry_run).items():
            print(r, name, json.dumps(row))


if __name__ == "__main__":
    main()

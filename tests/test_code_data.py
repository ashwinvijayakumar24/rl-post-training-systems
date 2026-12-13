"""The frozen code dataset (``data/code``) loads cleanly into the coding environment.

Built by ``python -m pts.data build-code``. Skipped if the dataset has not been built.
"""
import json

import pytest

from pts.data import load_split
from pts.envs.code_env import CodeProblem
from pts.paths import DATA
from pts.sandbox.grading import TestCase

CODE = DATA / "code"
SPLITS = ["train", "eval_id", "eval_ood"]

pytestmark = pytest.mark.skipif(not (CODE / "manifest.json").exists(),
                                reason="data/code not built (python -m pts.data build-code)")


@pytest.fixture(scope="module")
def splits():
    return {s: load_split("code", s) for s in SPLITS}


def test_manifest_row_counts(splits):
    manifest = json.loads((CODE / "manifest.json").read_text())
    for s in SPLITS:
        assert manifest["files"][s]["rows"] == len(splits[s]) > 0
    for key in ("train_source", "eval_id_source", "eval_ood_source"):
        assert manifest[key]["revision"]


def test_checksum_is_enforced(tmp_path, monkeypatch):
    # load_split must refuse a file that no longer matches its manifest checksum.
    d = tmp_path / "code"
    d.mkdir()
    (d / "manifest.json").write_text((CODE / "manifest.json").read_text())
    (d / "eval_ood.jsonl").write_text((CODE / "eval_ood.jsonl").read_text() + "\n")
    monkeypatch.setattr("pts.data.DATA", tmp_path)
    with pytest.raises(RuntimeError, match="checksum"):
        load_split("code", "eval_ood")


@pytest.mark.parametrize("split", SPLITS)
def test_rows_parse_into_code_problems(splits, split):
    ids = set()
    for row in splits[split]:
        p = CodeProblem.from_dict(row)
        assert p.id not in ids
        ids.add(p.id)
        assert p.statement and p.entry_point.isidentifier() and not p.canary
        assert 1 <= len(p.public_tests) <= 2 and len(p.hidden_tests) >= 2
        assert set(row["public_tests"]).isdisjoint(row["hidden_tests"])
        for src in row["public_tests"] + row["hidden_tests"]:
            t = TestCase.from_assert(src)
            assert t.call.startswith(p.entry_point + "(")
        assert row["reference_solution"].strip()


def test_train_and_eval_id_are_disjoint(splits):
    train_ids = {r["id"] for r in splits["train"]}
    eval_ids = {r["id"] for r in splits["eval_id"]}
    assert train_ids.isdisjoint(eval_ids)
    norm = lambda s: " ".join(s.lower().split())  # noqa: E731
    assert {norm(r["statement"]) for r in splits["train"]}.isdisjoint(
        norm(r["statement"]) for r in splits["eval_id"])

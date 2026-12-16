import json

from pts.analysis import report


def _s(p, claims):
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text(json.dumps({"claims": claims}))


def test_collect_and_flatten(tmp_path):
    _s(tmp_path / "m2_sync" / "summary.json",
       {"E1-c": {"verdict": "not supported", "statement": "10x", "evidence": "3.0x", "source": "x.json"}})
    _s(tmp_path / "m6" / "h100" / "summary.json", {
        "multi_beats_single": {"verdict": "supported", "ci": {"point": 0.1, "lo": 0.02, "hi": 0.2}},
        "no_ood_regression": {"multi": {"verdict": "pending"}, "single": {"verdict": "supported"}},
        "hacking_caught": {"verdict": "exploit not discovered by the model"}})
    rows = report.collect(tmp_path)
    by = {r["claim"]: r for r in rows}
    assert by["E1-c"]["status"] == "not earned" and by["E1-c"]["source"] == "x.json"
    assert by["multi_beats_single"]["status"] == "earned"
    assert by["multi_beats_single"]["evidence"] == "+0.100 [+0.020, +0.200]"
    assert by["no_ood_regression/multi"]["status"] == "pending"
    assert by["no_ood_regression/single"]["status"] == "earned"
    assert by["hacking_caught"]["status"] == "partial"
    text = report.write(rows, tmp_path / "CLAIMS.md")
    assert "Earned 2, not earned 1, partial 1, pending 1" in text


def test_claim_repeated_by_a_later_milestone_is_listed_once(tmp_path):
    claim = {"E1-c": {"verdict": "not supported", "evidence": "3.0x", "source": "m2/summary.json"}}
    _s(tmp_path / "m2_sync" / "summary.json", claim)
    _s(tmp_path / "m4" / "h200" / "summary.json", claim)
    rows = report.collect(tmp_path)
    assert [r["milestone"] for r in rows] == ["m2_sync"]


def test_missing_results_dir(tmp_path):
    assert report.collect(tmp_path / "nope") == []

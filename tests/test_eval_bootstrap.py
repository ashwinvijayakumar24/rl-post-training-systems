import numpy as np
import pytest

from pts.eval.bootstrap import bootstrap_ci, paired_diff_ci, resample_weights


def accuracy(sums: np.ndarray) -> dict[str, np.ndarray]:
    """Columns: [n_correct, n_total]. Works on one row or a stack of resampled rows."""
    sums = np.atleast_2d(sums)
    with np.errstate(invalid="ignore", divide="ignore"):
        acc = sums[:, 0] / sums[:, 1]
    return {"acc": acc if acc.size > 1 else acc[0]}


def _items(p: float, n: int, seed: int) -> np.ndarray:
    rng = np.random.default_rng(seed)
    correct = (rng.random(n) < p).astype(float)
    return np.stack([correct, np.ones(n)], axis=1)


def test_resample_weights_rows_sum_to_n_and_are_seeded():
    w = resample_weights(50, 200, seed=1)
    assert w.shape == (200, 50)
    assert (w.sum(axis=1) == 50).all()
    assert np.array_equal(w, resample_weights(50, 200, seed=1))


def test_ci_contains_point_and_is_deterministic():
    m = _items(0.6, 500, seed=0)
    a = bootstrap_ci(m, accuracy, n_boot=500, seed=3)
    b = bootstrap_ci(m, accuracy, n_boot=500, seed=3)
    assert a == b
    ci = a["acc"]
    assert ci["lo"] <= ci["point"] <= ci["hi"]
    # binomial standard error at n=500, p=0.6 is ~0.022, so a 95% CI is ~0.086 wide
    assert 0.05 < ci["hi"] - ci["lo"] < 0.13


def test_cluster_ci_wider_than_row_ci_for_correlated_items():
    # 50 clusters of 10 identical items: really only 50 independent observations
    rng = np.random.default_rng(0)
    cluster_correct = (rng.random(50) < 0.5).astype(float)
    rows = np.repeat(np.stack([cluster_correct, np.ones(50)], axis=1), 10, axis=0)
    clusters = rows.reshape(50, 10, 2).sum(axis=1)
    row_ci = bootstrap_ci(rows, accuracy, n_boot=1000, seed=0)["acc"]
    cl_ci = bootstrap_ci(clusters, accuracy, n_boot=1000, seed=0)["acc"]
    assert row_ci["point"] == pytest.approx(cl_ci["point"])
    assert (cl_ci["hi"] - cl_ci["lo"]) > 2 * (row_ci["hi"] - row_ci["lo"])


def test_paired_diff_detects_a_real_improvement():
    base = _items(0.5, 400, seed=1)
    better = base.copy()
    flip = np.where(better[:, 0] == 0)[0][:60]  # 60 more correct answers, same items
    better[flip, 0] = 1
    d = paired_diff_ci(better, base, accuracy, n_boot=1000, seed=0)["acc"]
    assert d["point"] == pytest.approx(60 / 400)
    assert d["lo"] > 0

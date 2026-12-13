"""Cluster bootstrap confidence intervals.

Evaluation items are often correlated: several samples of the same prompt, or several
problems from the same source. Resampling single rows would treat them as independent
and make intervals too narrow. Instead we resample whole clusters with replacement and
recompute each metric from the resampled clusters' summed statistics. With one row per
item it is the ordinary bootstrap.

Every resample is a weight vector over clusters, so a metric's numerator and denominator
come from one matrix product over the per-cluster rows: `weights @ matrix`. All
resamples at once are a single matrix product, which keeps 10,000 resamples cheap.
Paired differences (two checkpoints scored on the same items) reuse the same weights,
so shared item-difficulty noise cancels.
"""
from __future__ import annotations

from collections.abc import Callable

import numpy as np

MetricFn = Callable[[np.ndarray], dict[str, np.ndarray]]


def resample_weights(n_clusters: int, n_boot: int, seed: int) -> np.ndarray:
    """(n_boot, n_clusters) counts: how many times each cluster appears per resample.

    Seeded with numpy's PCG64 so the same (n_clusters, n_boot, seed) always gives the
    same resamples. Two systems evaluated on the same items with the same seed therefore
    see identical resamples, which makes paired differences meaningful.
    """
    rng = np.random.default_rng(seed)
    idx = rng.integers(0, n_clusters, size=(n_boot, n_clusters))
    w = np.zeros((n_boot, n_clusters))
    np.add.at(w, (np.repeat(np.arange(n_boot), n_clusters), idx.ravel()), 1)
    return w


def bootstrap_ci(
    matrix: np.ndarray,
    metric_fn: MetricFn,
    *,
    n_boot: int = 1000,
    seed: int = 0,
    alpha: float = 0.05,
    weights: np.ndarray | None = None,
) -> dict[str, dict[str, float]]:
    """Percentile CIs for every metric in `metric_fn`, resampling rows of `matrix`.

    `matrix` is (n_clusters, K): one row of summed statistics per cluster. Pass
    a matrix with one row per item to get the naive row bootstrap instead.
    Returns {metric: {"point", "lo", "hi"}}. Resamples where a metric is undefined
    (zero denominator) are dropped from that metric's percentiles.
    """
    matrix = np.asarray(matrix, dtype=float)
    if weights is None:
        weights = resample_weights(matrix.shape[0], n_boot, seed)
    point = metric_fn(matrix.sum(axis=0))
    boot = metric_fn(weights @ matrix)
    out: dict[str, dict[str, float]] = {}
    for name, pt in point.items():
        vals = np.asarray(boot[name], dtype=float)
        vals = vals[~np.isnan(vals)]
        if vals.size == 0 or np.isnan(pt):
            lo = hi = float("nan")
        else:
            lo, hi = (float(x) for x in np.percentile(vals, [100 * alpha / 2, 100 * (1 - alpha / 2)]))
        out[name] = {"point": float(pt), "lo": lo, "hi": hi}
    return out


def paired_diff_ci(
    matrix_a: np.ndarray,
    matrix_b: np.ndarray,
    metric_fn: MetricFn,
    *,
    n_boot: int = 1000,
    seed: int = 0,
    alpha: float = 0.05,
) -> dict[str, dict[str, float]]:
    """CI on metric(A) - metric(B), with both systems scored on the same items.

    Rows of the two matrices must refer to the same items in the same order. Using the
    same resampled clusters for both systems cancels the shared item-difficulty noise,
    so this is tighter (and more honest) than comparing two independent CIs.
    """
    a = np.asarray(matrix_a, dtype=float)
    b = np.asarray(matrix_b, dtype=float)
    if a.shape != b.shape:
        raise ValueError("paired bootstrap needs matrices over the same items")
    w = resample_weights(a.shape[0], n_boot, seed)
    pa, pb = metric_fn(a.sum(axis=0)), metric_fn(b.sum(axis=0))
    ba, bb = metric_fn(w @ a), metric_fn(w @ b)
    out = {}
    for name in pa:
        d = np.asarray(ba[name]) - np.asarray(bb[name])
        d = d[~np.isnan(d)]
        lo, hi = (
            (float(x) for x in np.percentile(d, [100 * alpha / 2, 100 * (1 - alpha / 2)]))
            if d.size
            else (float("nan"), float("nan"))
        )
        out[name] = {"point": float(pa[name] - pb[name]), "lo": lo, "hi": hi}
    return out

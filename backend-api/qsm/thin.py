"""The one way a QSM's input cloud is thinned.

Every QSM path (Build QSM in the app, the per-tree batch QSM, the Python
client's Cloud.qsm and the tree_qsm recipe) thins to the same point budget the
same way, here, on the backend, after the input scans are merged. They used to
differ: the app kept every n-th row of each scan separately (so an aggregate of
N scans could reach N x the budget), the batch path voxel-thinned, the client
used every point and the recipe drew a seeded random subsample, so one tree
could give three different QSMs.

A seeded uniform subsample is used because it does not depend on point order
(a row stride can alias with a scanner raster or with concatenated scans) and
is reproducible exactly. On the Demol harvest trees it matched stride thinning
within its own seed-to-seed spread (total-volume bias -6.5% vs -6.7% at 60 000
points; per-tree difference 1.5% median), and 60 000 points was as accurate as
120 000 (bias -6.7% vs -5.3%, MAPE 7.1% vs 7.2%) at ~60% of the time
(research/qsm_benchmark, "Thinning method").
"""

from __future__ import annotations

import numpy as np

# The default QSM point budget, shared by every path. None = every point.
QSM_DEFAULT_MAX_POINTS = 60_000
QSM_THIN_METHOD = "random"


def thin_indices(n: int, max_points: int | None, seed: int = 0) -> np.ndarray:
    """Sorted indices of at most ``max_points`` of ``n`` points: a seeded uniform
    subsample without replacement, or all of them when ``max_points`` is None or
    not exceeded. Same draw as phytograph.recipes._thin."""
    if max_points is None or n <= max_points:
        return np.arange(n)
    if max_points < 1:
        raise ValueError(f"max_points must be >= 1 (got {max_points})")
    return np.sort(np.random.default_rng(seed).choice(n, size=int(max_points), replace=False))


def thin_points(points: np.ndarray, max_points: int | None, seed: int = 0) -> np.ndarray:
    """``points`` thinned by :func:`thin_indices`, keeping their original order."""
    return points[thin_indices(len(points), max_points, seed)]

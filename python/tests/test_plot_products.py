"""Phase 4 of the scripting plan: refining a tree segmentation, labeling
points, and the plot products the app writes. Against a real backend; calls
that take or return coordinates also run under a large world_shift."""
from __future__ import annotations

import numpy as np
import pytest

import phytograph as pg
from conftest import E2E_FIXTURES, LARGE_SHIFT, in_both_frames

VIEW1 = E2E_FIXTURES / "tree-view1.xyz"


def _segmented(backend, forest_plot, shift=None):
    c = backend.open(forest_plot, world_shift=shift)
    c.segment_ground(auto_class_threshold=True)
    c.dem(add_height_column=True)
    c.segment_trees(seeds=c.detect_stems())
    return c


def _counts(c, column="tree_instance"):
    t = np.rint(c.column(column)).astype(int)
    ids, n = np.unique(t[t > 0], return_counts=True)
    return dict(zip(ids.tolist(), n.tolist()))


def test_merge_trees_then_renumber(backend, forest_plot):
    with _segmented(backend, forest_plot) as c:
        before = _counts(c)
        assert len(before) == 3
        a, b, other = sorted(before)
        k = c.merge_trees([a, other])
        after = _counts(c)
        assert k == 2 and sorted(after) == [1, 2]                  # contiguous 1..K
        assert sorted(after.values()) == sorted([before[a] + before[other], before[b]])
        assert c.merge_trees([1]) == 2                              # fewer than two: renumber only


def _pieces(points, gap):
    """An independent count of the pieces the app's split finds: occupied
    voxels of edge `gap`, joined when they touch (26-connected)."""
    import scipy.sparse as sp
    from scipy.sparse.csgraph import connected_components
    from scipy.spatial import cKDTree
    v = np.unique(np.floor(points / gap).astype(np.int64), axis=0)
    pairs = cKDTree(v).query_pairs(np.sqrt(3) + 1e-9, output_type="ndarray")
    g = sp.coo_matrix((np.ones(len(pairs)), (pairs[:, 0], pairs[:, 1])), shape=(len(v),) * 2)
    return connected_components(g, directed=False)[0]


def test_split_tree_by_gaps(backend, forest_plot):
    """Two trees merged by hand come apart again at their gap: the app's
    Refine -> Split, written back through voxel strokes that touch only the
    tree being split. A tree that is itself in pieces at that gap splits into
    exactly as many trees as an independent count finds."""
    def run(c):
        c.segment_ground(auto_class_threshold=True)
        c.dem(add_height_column=True)
        c.segment_trees(seeds=c.detect_stems())
        before = sorted(_counts(c).values())
        c.merge_trees([2, 3])
        assert len(_counts(c)) == 2
        k = c.split_tree(2, max_gap=0.65)
        after = sorted(_counts(c).values())
        a = c.to_numpy(fields=["tree_instance"], colors=False)
        t1 = a["positions"][np.rint(a["tree_instance"]) == 1]
        n1 = _pieces(t1 - c.world_shift, 0.65)
        k_all = c.split_tree(1, max_gap=0.65)
        return k, after, before, n1, k_all

    (k0, after0, before0, n1, kall0), (k1, after1, _, _, kall1) = \
        in_both_frames(backend, forest_plot, run)
    assert k0 == 3 and after0 == before0                          # back where it started
    assert kall0 == 3 + (n1 - 1)                                  # tree 1 in n1 pieces
    assert (k1, after1, kall1) == (k0, after0, kall0)


def test_label_points_world_regions_pick_and_undo(backend):
    def run(c):
        p = c.positions
        mid = float(np.median(p[:, 2]))
        lo, hi = p.min(0) - 1, p.max(0) + 1
        res = c.label(2, box=(lo, [hi[0], hi[1], mid]), label="Lower half")
        assert "manual_class" in c.columns
        lab = c.column("manual_class")
        np.testing.assert_array_equal(lab == 2, p[:, 2] <= mid)
        # A sphere repaints only class 2 into 3 (the From-class gate).
        center = p[np.argmin(p[:, 2])]
        c.label(3, spheres=[(center, 0.05)], from_classes=[2])
        lab = c.column("manual_class")
        near = np.linalg.norm(p - center, axis=1) <= 0.05
        assert (lab[near] == 3).all() and (lab[~near & (p[:, 2] <= mid)] == 2).all()
        ext = c.label_extent("manual_class", 3)
        assert ext["count"] == int(near.sum())
        np.testing.assert_allclose(ext["min"], p[near].min(0), atol=1e-6)
        clusters = c.unlabeled_clusters()["clusters"]
        assert clusters and clusters[0]["center"][2] > mid
        picked = c.pick_segment(p[-1])
        assert picked["points"] > 0
        c.label(5, region=picked["region"])
        assert (c.column("manual_class") == 5).sum() == picked["points"]
        counts = c.label_counts()
        c.undo_labels(keep=1)                    # back to the first stroke only
        lab = c.column("manual_class")
        assert set(np.unique(lab).tolist()) <= {0, 2}
        return int((lab == 2).sum()), ext["count"], picked["points"], counts

    (n0, e0, k0, _), (n1, e1, k1, _) = in_both_frames(backend, VIEW1, run)
    assert (n0, e0, k0) == (n1, e1, k1)

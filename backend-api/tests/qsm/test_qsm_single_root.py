"""A QSM of one tree has exactly ONE root: one cylinder and one shoot with no
parent, the trunk base, from which every other cylinder and shoot descends.

The skeleton was always single-rooted (``extract_skeleton`` asserts it), but
when the ROOT NODE itself was a fork -- stems dividing within the first level
set above the lowest points, as a trunk cut right at its division or a
multi-stemmed shrub does -- Stage C's root segment was that one node and
emitted no cylinder. Every child segment's first cylinder then had no parent
cylinder to hang from, and Stage F made each a rank-0 shoot with no parent:
measured on two real western redbud scans, 2 and 4 roots (3 at a denser
thinning). A harness that rebuilds the tree as a plant growing from one base
stem refuses such a QSM.

These tests fail on the unfixed builder: the hand-built graph exactly, the
sampled V-shaped cloud through the whole pipeline.
"""

from __future__ import annotations

import numpy as np
import pytest

from qsm.continuation import choose_continuations, retag_ranks
from qsm.cylinders import fit_qsm_cylinders
from qsm.model import NO_PARENT, QSM
from qsm.radius import correct_radii
from qsm.segments import SegmentOptions, segments_to_qsm
from qsm.skeleton import SkeletonGraph, extract_skeleton
from qsm.validation.synthetic import (
    _Builder,
    headed_tree,
    sample_cloud,
    simple_tree,
    tricky_fork_tree,
)


def _pipeline(cloud: np.ndarray) -> QSM:
    """Stages B-F as `main._qsm_pipeline` runs them (default options)."""
    graph = extract_skeleton(cloud)
    qsm = segments_to_qsm(graph)
    qsm = fit_qsm_cylinders(qsm, cloud)
    qsm = choose_continuations(qsm)
    qsm = correct_radii(qsm)
    return retag_ranks(qsm)


def _assert_one_tree(qsm: QSM) -> None:
    """One root cylinder, one root shoot, and every cylinder reachable from the
    root through parent links (no orphan chains, no dangling ids)."""
    by_id = qsm.cylinder_by_id()
    roots = [c.cyl_id for c in qsm.cylinders if c.parent_id == NO_PARENT]
    assert len(roots) == 1, f"expected one root cylinder, got {len(roots)}: {roots}"
    root_shoots = [s.shoot_id for s in qsm.shoots if s.parent_shoot_id == NO_PARENT]
    assert len(root_shoots) == 1, f"expected one root shoot, got {root_shoots}"
    assert by_id[roots[0]].shoot_id == root_shoots[0]
    for c in qsm.cylinders:
        seen = set()
        cur = c.cyl_id
        while by_id[cur].parent_id != NO_PARENT:
            assert by_id[cur].parent_id in by_id, f"cylinder {cur} has a dangling parent"
            assert cur not in seen, f"cycle through cylinder {cur}"
            seen.add(cur)
            cur = by_id[cur].parent_id
        assert cur == roots[0]
    # Every non-root shoot hangs from a cylinder of its parent shoot.
    for s in qsm.shoots:
        if s.parent_shoot_id == NO_PARENT:
            continue
        assert by_id[s.parent_cyl_id].shoot_id == s.parent_shoot_id


# --------------------------------------------------------------------------
# Stage C on a hand-built skeleton whose root node is a fork
# --------------------------------------------------------------------------


def _forked_root_graph(n_stems: int = 2) -> SkeletonGraph:
    """Root node at the origin with ``n_stems`` chains leaving it directly: the
    skeleton of stems that divide in the first level set. Stem 0 is the longest
    (largest GrowthLength) so it is the continuation."""
    nodes = [np.zeros(3)]
    parent = [NO_PARENT]
    level = [0]
    for k in range(n_stems):
        az = 2.0 * np.pi * k / n_stems
        d = np.array([0.4 * np.cos(az), 0.4 * np.sin(az), 1.0])
        d /= np.linalg.norm(d)
        n_nodes = 30 if k == 0 else 20
        prev = 0
        for i in range(1, n_nodes + 1):
            nodes.append(d * 0.04 * i)
            parent.append(prev)
            level.append(i)
            prev = len(nodes) - 1
    K = len(nodes)
    return SkeletonGraph(
        nodes=np.asarray(nodes), parent=np.asarray(parent, dtype=np.int64),
        level=np.asarray(level, dtype=np.int64),
        point_count=np.full(K, 20, dtype=np.int64), root=0,
    )


@pytest.mark.parametrize("n_stems", [2, 4])
def test_a_forked_root_node_gives_one_root(n_stems):
    graph = _forked_root_graph(n_stems)
    assert graph.is_acyclic_single_root()
    qsm = segments_to_qsm(graph, SegmentOptions(min_branch_growth_length=0.0))
    _assert_one_tree(qsm)
    # The skeleton's whole length is kept: joining the stems adds no cylinder
    # and drops none (one cylinder per skeleton edge, as before).
    edge_len = sum(
        float(np.linalg.norm(graph.nodes[i] - graph.nodes[p]))
        for i, p in enumerate(graph.parent) if p >= 0
    )
    assert qsm.total_length == pytest.approx(edge_len)
    assert len(qsm.cylinders) == len(graph) - 1
    # The continuation (longest stem) is the trunk; every other stem is an
    # order-1 shoot attached to the trunk's base cylinder.
    root = next(c for c in qsm.cylinders if c.parent_id == NO_PARENT)
    trunk = qsm.shoot_by_id()[root.shoot_id]
    assert trunk.rank == 0
    others = [s for s in qsm.shoots if s.shoot_id != trunk.shoot_id]
    assert len(others) == n_stems - 1
    assert all(s.rank == 1 and s.parent_cyl_id == root.cyl_id for s in others)
    assert qsm.meta["basal_stems_joined"] == n_stems - 1


def test_a_forked_root_survives_the_colinearity_gate():
    """With the (off by default) colinearity gate on, a zero-length root segment
    has no direction, so the gate would end the 'axis' there and leave the trunk
    shoot with no cylinder. The root always continues."""
    qsm = segments_to_qsm(_forked_root_graph(3), SegmentOptions(
        min_branch_growth_length=0.0, continuation_min_colinear=0.9))
    _assert_one_tree(qsm)
    assert len(qsm.shoots_of_rank(0)) == 1


def test_an_unforked_root_is_unchanged():
    """A single trunk's root segment has its own cylinders: nothing is joined
    and the meta says so."""
    graph = _forked_root_graph(1)
    qsm = segments_to_qsm(graph, SegmentOptions(min_branch_growth_length=0.0))
    _assert_one_tree(qsm)
    assert qsm.meta["basal_stems_joined"] == 0


# --------------------------------------------------------------------------
# The whole pipeline on clouds
# --------------------------------------------------------------------------


def _basal_fork_tree(n_stems: int = 2) -> QSM:
    """``n_stems`` stems whose bases touch (3 cm radius, 3 cm off center) and
    which lean apart at 35 degrees, each with a side branch: a tree that divides
    at its base, or a multi-stemmed shrub. They separate within the first
    level set above the lowest points, so the skeleton's root node is a fork
    (checked: the unfixed builder gave ``n_stems`` roots here)."""
    b = _Builder()
    for k in range(n_stems):
        az = 2.0 * np.pi * k / n_stems
        d = [0.7 * np.cos(az), 0.7 * np.sin(az), 1.0]
        base = [0.03 * np.cos(az), 0.03 * np.sin(az), 0.0]
        stem = b.add_shoot(start=base, direction=d, length=1.4 - 0.1 * k,
                           radius_base=0.030, radius_tip=0.012, rank=0, n_seg=10)
        side = b.cyl_at_fraction(stem, 0.6)
        b.add_shoot(start=b.cylinders[side].end, direction=[-d[1], d[0], 0.6],
                    length=0.5, radius_base=0.012, radius_tip=0.006, rank=1, n_seg=5,
                    parent_shoot_id=stem.shoot_id, parent_cyl_id=side)
    return b.build(meta={"name": "basal_fork_tree"})


@pytest.mark.parametrize("n_stems", [2, 3])
def test_stems_diverging_at_the_base_give_one_root(n_stems):
    gt = _basal_fork_tree(n_stems)
    cloud = sample_cloud(gt, seed=11, points_per_m2=12000, noise_sigma=0.0006)
    qsm = _pipeline(cloud)
    _assert_one_tree(qsm)
    assert qsm.meta["basal_stems_joined"] == n_stems - 1
    # Every stem is still in the model: the reconstructed length is close to
    # the true length (no stem was dropped to get to one root).
    assert qsm.total_length == pytest.approx(gt.total_length, rel=0.15)


@pytest.mark.parametrize("make", [simple_tree, tricky_fork_tree, headed_tree],
                         ids=["simple", "tricky_fork", "headed"])
def test_the_fixture_trees_have_one_root(make):
    """The Layer-1 fixtures (one trunk each) are single-rooted, and nothing is
    reported as a joined basal stem on them."""
    cloud = sample_cloud(make(), seed=7, points_per_m2=12000, noise_sigma=0.0006)
    qsm = _pipeline(cloud)
    _assert_one_tree(qsm)
    assert qsm.meta["basal_stems_joined"] == 0


# --------------------------------------------------------------------------
# A thick trunk whose bark ring has gaps is ONE stem
# --------------------------------------------------------------------------


def _thick_trunk_with_gaps() -> tuple[QSM, np.ndarray]:
    """One clean trunk 0.13 m in radius (a real trunk's size, several bin
    widths across) with two laterals, its lowest 0.6 m seen through two
    occlusion gaps of 0.5 rad either side. Each level set across the base is
    then two arcs on opposite sides of the ring, farther apart than the
    same-level merge radius: before the fix each arc became its own node and
    chain, the root node a fork, and the arcs "basal stems" with no points of
    their own inside the one bark ring (3 of them here), the trunk base fitted
    off center at 0.099 m."""
    b = _Builder()
    trunk = b.add_shoot(start=[0, 0, 0], direction=[0, 0, 1], length=3.0,
                        radius_base=0.13, radius_tip=0.08, rank=0, n_seg=30)
    for frac, az in ((0.5, 0.3), (0.75, 2.5)):
        i = b.cyl_at_fraction(trunk, frac)
        b.add_shoot(start=b.cylinders[i].end, direction=[np.cos(az), np.sin(az), 0.8],
                    length=1.0, radius_base=0.04, radius_tip=0.015, rank=1, n_seg=10,
                    parent_shoot_id=trunk.shoot_id, parent_cyl_id=i)
    gt = b.build(meta={"name": "thick_trunk_with_gaps"})
    cloud = sample_cloud(gt, seed=3, points_per_m2=6000, noise_sigma=0.002)
    az = np.arctan2(cloud[:, 1], cloud[:, 0])
    in_gap = ((np.abs(np.angle(np.exp(1j * (az - np.pi / 2)))) < 0.5)
              | (np.abs(np.angle(np.exp(1j * (az + np.pi / 2)))) < 0.5))
    return gt, cloud[~((cloud[:, 2] < 0.6) & in_gap)]


def test_a_gappy_bark_ring_is_one_stem():
    gt, cloud = _thick_trunk_with_gaps()
    qsm = _pipeline(cloud)
    _assert_one_tree(qsm)
    assert qsm.meta["basal_stems_joined"] == 0
    # The trunk and its two laterals, nothing else: no arc chains as shoots.
    assert len(qsm.shoots) == len(gt.shoots) == 3
    # The trunk base is fitted to the whole ring, centered on it.
    root = next(c for c in qsm.cylinders if c.parent_id == NO_PARENT)
    assert root.radius == pytest.approx(0.13, rel=0.1)
    assert np.linalg.norm(root.start[:2]) < 0.2 * 0.13


def test_real_basal_stems_are_not_one_ring():
    """The other side of the same rule: stems that divide at the base each carry
    their own ring of points outside the others', and stay joined stems."""
    gt = _basal_fork_tree(3)
    cloud = sample_cloud(gt, seed=11, points_per_m2=12000, noise_sigma=0.0006)
    qsm = _pipeline(cloud)
    assert qsm.meta["basal_stems_joined"] == 2
    root = next(c for c in qsm.cylinders if c.parent_id == NO_PARENT)
    assert root.radius < 0.05, "the stems were fitted as one ring around all three"

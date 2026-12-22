"""Recipes against a live backend, on the forest-plot fixture of KNOWN geometry
(see test_tools.py): every assertion is a measured number or a refusal."""
from __future__ import annotations

import json

import numpy as np
import pytest

import phytograph as pg
from phytograph import recipes
from conftest import E2E_FIXTURES

FOREST = E2E_FIXTURES / "forest-plot.xyz"
STEMS = [(0.0, 0.0, 0.36, 12.0), (7.0, 1.0, 0.24, 10.0), (2.0, 7.5, 0.30, 11.0)]


def test_plot_trees_finds_the_three_stems_and_records_the_order(backend):
    with backend.open(FOREST) as c:
        n, rec = recipes.plot_trees(c)
        assert n == 3
        ops = [s.op for s in rec.steps]
        # ground, then heights, then seeds, then segmentation: the order is the point.
        assert ops == ["ground_and_heights.segment_ground", "ground_and_heights.dem",
                       "detect_stems", "segment_trees"]
        assert rec.steps[0].params["auto_class_threshold"] is True
        assert rec.steps[2].summary["seeds"] == 3
        d = rec.to_dict()
        assert json.loads(json.dumps(d)) == d
        assert d["phytograph_version"] == pg.__version__
        assert d["backend_version"] == pg.EXPECTED_BACKEND_VERSION


def test_plot_inventory_measures_each_stem(backend):
    with backend.open(FOREST) as c:
        inv, rec = recipes.plot_inventory(c)
        assert len(inv) == 3
        heights = sorted(t["height_m"] for t in inv.trees)
        assert heights == pytest.approx(sorted(h for *_, h in STEMS), abs=0.5)
        assert rec.steps[-1].op == "tree_inventory"
        assert rec.steps[-1].summary["trees"] == 3


def test_tree_qsm_on_one_extracted_stem(backend):
    with backend.open(FOREST) as c:
        recipes.plot_trees(c)
        trees = c.split("tree_instance")
        try:
            tree = max(trees.values(), key=len)              # the 12 m stem at (0, 0)
            n_before = len(tree)
            # The fixture is bare stems: no leaves to remove, and no ML model needed.
            q, rec = recipes.tree_qsm(tree, wood_method=None, max_points=5000)
            assert q.metrics["tree_height_m"] == pytest.approx(12.0, abs=0.75)
            assert q.metrics["trunk_diameter_mm"] / 1000 == pytest.approx(0.36, rel=0.15)
            assert _roots(q) == (1, 1)
            assert len(tree) == n_before, "the recipe must not modify its input"
            thin = next(s for s in rec.steps if s.op == "thin")
            assert thin.params["to"] == 5000 and thin.summary["points"] == 5000
        finally:
            for t in trees.values():
                t.close()


def test_tree_qsm_leaves_its_input_without_new_columns(backend):
    """Ground is segmented on a copy: the input gains no ground_class."""
    with backend.open(FOREST) as c:
        recipes.plot_trees(c)
        trees = c.split("tree_instance")
        try:
            fresh = backend.from_numpy(max(trees.values(), key=len).positions)
            with fresh:
                before = set(fresh.columns)
                assert "ground_class" not in before
                recipes.tree_qsm(fresh, wood_method=None, max_points=3000)
                assert set(fresh.columns) == before
        finally:
            for t in trees.values():
                t.close()


def _roots(q):
    """(cylinders with no parent, shoots with no parent) of a QSM."""
    return (sum(1 for c in q.cylinders if c["parent_id"] == -1),
            sum(1 for s in q.shoots if s["parent_shoot_id"] == -1))


def _tube(rng, start, direction, length, radius, per_m2=12000):
    """Points on the surface of a straight tube (a stem), metres."""
    d = np.asarray(direction, float)
    d /= np.linalg.norm(d)
    u = np.cross(d, [1.0, 0.0, 0.0] if abs(d[0]) < 0.9 else [0.0, 1.0, 0.0])
    u /= np.linalg.norm(u)
    v = np.cross(d, u)
    n = int(2 * np.pi * radius * length * per_m2)
    t = rng.uniform(0, length, n)[:, None]
    a = rng.uniform(0, 2 * np.pi, n)[:, None]
    return np.asarray(start, float) + t * d + radius * (np.cos(a) * u + np.sin(a) * v)


def test_tree_qsm_of_stems_dividing_at_the_base_has_one_root(backend):
    """Two stems whose bases touch and that lean apart at 35 degrees, plus a
    detached 0.3 m stick 0.6 m away. The unfixed builder gave one parentless
    'trunk' per stem; a harness rebuilding the tree from one base stem refuses
    that. Now: one root, the second stem an order-1 shoot on the trunk's base
    cylinder, and the stick left out -- both said, not silent."""
    rng = np.random.default_rng(3)
    pts = np.vstack([
        _tube(rng, [0.03, 0, 0], [0.7, 0, 1], 1.4, 0.03),
        _tube(rng, [-0.03, 0, 0], [-0.7, 0, 1], 1.3, 0.03),
        _tube(rng, [0.6, 0.6, 0.8], [0, 0, 1], 0.3, 0.01),
    ])
    with backend.from_numpy(pts) as c:
        q, rec = recipes.tree_qsm(c, remove_ground=False, wood_method=None)
    assert _roots(q) == (1, 1)
    assert q.raw["basal_stems_joined"] == 1
    assert q.raw["fragments_dropped"] == 1
    assert q.raw["largest_fragment_m"] == pytest.approx(0.3, abs=0.03)
    codes = {a["code"] for a in rec.advisories}
    assert {"qsm.basal_stems_joined", "qsm.fragments_dropped"} <= codes
    step = next(s for s in rec.steps if s.op == "qsm")
    assert step.summary["basal_stems_joined"] == 1 and step.summary["fragments_dropped"] == 1


def test_tree_qsm_says_where_the_trunk_meets_near_equal_stems(backend):
    """A 1 m trunk dividing into two equal stems leaning apart: no stem is the
    trunk's continuation by size, so the trunk ends at the fork, and the
    recipe says where rather than leaving a caller to find out from rank 0."""
    rng = np.random.default_rng(5)
    top = np.array([0.0, 0.0, 1.0])
    pts = np.vstack([
        _tube(rng, [0, 0, 0], [0, 0, 1], 1.0, 0.05),
        _tube(rng, top, [0.6, 0, 1], 1.0, 0.035),
        _tube(rng, top, [-0.6, 0, 1], 1.0, 0.035),
    ])
    with backend.from_numpy(pts) as c:
        q, rec = recipes.tree_qsm(c, remove_ground=False, wood_method=None)
    forks = q.raw["codominant_forks"]
    assert len(forks) == 1 and forks[0]["trunk"] == "ends" and forks[0]["arms"] == 2
    assert forks[0]["height_m"] == pytest.approx(1.0, abs=0.15)
    adv = [a for a in rec.advisories if a["code"] == "qsm.codominant_fork"]
    assert len(adv) == 1 and "trunk ends" in adv[0]["message"]
    step = next(s for s in rec.steps if s.op == "qsm")
    assert step.summary["codominant_forks"] == 1


def test_tree_qsm_is_reproducible_from_its_seed(backend):
    with backend.open(FOREST) as c:
        recipes.plot_trees(c)
        trees = c.split("tree_instance")
        try:
            tree = max(trees.values(), key=len)
            a, _ = recipes.tree_qsm(tree, wood_method=None, max_points=4000, remove_ground=False)
            b, _ = recipes.tree_qsm(tree, wood_method=None, max_points=4000, remove_ground=False)
            assert a.metrics == b.metrics
        finally:
            for t in trees.values():
                t.close()


def test_clean_refuses_an_absurd_flag_rate_and_leaves_the_cloud(backend):
    with backend.open(FOREST) as c:
        n = len(c)
        # A radius far below the spacing isolates every point: that is a wrong
        # parameter, not noise, and the recipe must say so rather than delete.
        with pytest.raises(recipes.RecipeError, match="flagged as noise"):
            recipes.clean(c, method="ror", radius=1e-4, nb_points=8)
        assert len(c) == n


def test_herbaceous_organs_refuses_a_cloud_the_size_of_a_forest(backend):
    with backend.open(FOREST) as c:
        with pytest.raises(recipes.RecipeError, match="source_units"):
            recipes.herbaceous_organs(c)


def test_register_pair_recovers_a_known_offset(backend):
    with backend.open(FOREST) as target, backend.open(FOREST) as moving:
        moving.translate(0.05, -0.03, 0.02)
        reg, rec = recipes.register_pair(moving, target, global_first=False)
        assert reg.matrix[:3, 3] == pytest.approx([-0.05, 0.03, -0.02], abs=0.01)
        assert rec.steps[-1].summary["rmse_fraction"] < recipes.REGISTRATION_RMSE_FRACTION
        d = np.abs(moving.positions.mean(0) - target.positions.mean(0))
        assert d.max() < 0.01


def test_tree_qsm_spells_out_cloud_qsm_keywords_with_the_same_defaults():
    import inspect
    from phytograph import Cloud
    # `max_points` is the same cap in both, but the recipe thins the tree itself
    # (seeded, so it can export exactly the fitted points) and forwards
    # max_points=None; its `seed` is Cloud.qsm's `thin_seed`. `also` (fusing
    # scans) is not a recipe keyword: the recipe cleans ONE cloud, so fuse the
    # scans with be.merge first.
    qsm = {k: p.default for k, p in inspect.signature(Cloud.qsm).parameters.items()
           if k not in ("self", "max_points", "thin_seed", "also")}
    assert inspect.signature(recipes.tree_qsm).parameters["max_points"].default == recipes.QSM_POINTS
    tq = inspect.signature(recipes.tree_qsm).parameters
    assert not any(p.kind is inspect.Parameter.VAR_KEYWORD for p in tq.values())
    assert {k: tq[k].default for k in qsm} == qsm
    with pytest.raises(TypeError):
        recipes.tree_qsm(None, fork_symetry=0.9)


TREE = E2E_FIXTURES / "noisy-tree.xyz"


def test_tree_qsm_writes_exactly_the_points_it_fitted_with_their_columns(backend, tmp_path):
    """`points_path` is the cloud handed to Cloud.qsm: thinned to max_points,
    every column carried through the thinning, in world coordinates."""
    with backend.open(TREE) as src:
        pts = src.positions
    label = (pts[:, 2] > np.median(pts[:, 2])).astype(np.int32) + 1
    shift = np.array([612000.0, 4270000.0, 85.0])           # a georeferenced frame
    with backend.from_numpy(pts + shift, columns={"label": label}) as tree:
        q, rec = recipes.tree_qsm(tree, remove_ground=False, wood_method=None,
                                  max_points=2000, points_path=tmp_path / "fitted.npz")
    with np.load(tmp_path / "fitted.npz") as z:
        assert z["xyz"].shape == (2000, 3) and z["xyz"].dtype == np.float64
        assert set(z["label"]) <= {1, 2} and len(z["label"]) == 2000
        fitted = z["xyz"]
    qsm_step = next(s for s in rec.steps if s.op == "qsm")
    assert qsm_step.summary["points_used"] == 2000
    export = next(s for s in rec.steps if s.op == "export_points")
    assert export.summary["points"] == 2000
    assert [s.op for s in rec.steps][-3:] == ["thin", "export_points", "qsm"]
    # Every fitted point is an input point (thinning picks, it never moves).
    src_rows = {tuple(r) for r in np.round(pts + shift, 4)}
    assert all(tuple(r) in src_rows for r in np.round(fitted, 4))
    # The cylinders are in the same frame as the points.
    ends = np.array([c["start"] for c in q.cylinders], dtype=float)
    assert np.all(ends >= fitted.min(0) - 0.5) and np.all(ends <= fitted.max(0) + 0.5)


def test_to_npz_is_byte_identical_for_the_same_points(backend, tmp_path):
    with backend.open(TREE) as c:
        a, b = c.to_npz(tmp_path / "a.npz"), c.to_npz(tmp_path / "b.npz")
        assert a.read_bytes() == b.read_bytes()
        with np.load(a) as z:
            assert list(z.files)[0] == "xyz"
            assert np.array_equal(z["xyz"], c.positions)


def test_tree_qsms_fits_every_stem_and_writes_each_trees_points(backend, tmp_path):
    with backend.open(FOREST) as c:
        qsms, rec = recipes.tree_qsms(c, wood_method=None, max_points=3000,
                                      points_dir=tmp_path)
    assert len(qsms) == 3
    heights = sorted(q.metrics["tree_height_m"] for q in qsms.values())
    assert heights == pytest.approx(sorted(h for *_, h in STEMS), abs=0.75)
    for tid, q in qsms.items():
        assert q.tree_id == tid
        with np.load(tmp_path / recipes.TREE_POINTS_NAME.format(tree_id=tid)) as z:
            used = next(s for s in rec.steps if s.op == f"tree_{tid}.qsm").summary["points_used"]
            assert len(z["xyz"]) == used == min(3000, len(z["xyz"]))
            assert set(np.unique(z["tree_instance"])) == {tid}
        assert _roots(q) == (1, 1)
    assert rec.steps[-1].op == "tree_qsms" and rec.steps[-1].summary["failed"] == {}
    # Each tree's advisories say which tree: the same advisory from two trees
    # stays two entries instead of merging into one.
    qsm_advisories = [a for a in rec.advisories if a["code"].startswith("qsm.")]
    assert all(a["step"].startswith("tree_") for a in qsm_advisories)
    per_tree = {(a["code"], a["step"]) for a in qsm_advisories}
    assert len(per_tree) == len(qsm_advisories)


def test_tree_qsms_refuses_a_tree_id_that_is_not_there(backend):
    with backend.open(FOREST) as c:
        with pytest.raises(recipes.RecipeError, match="not in tree_instance"):
            recipes.tree_qsms(c, tree_ids=[99], wood_method=None)


def test_the_twig_radius_advisory_fires_only_when_the_volume_rests_on_it():
    """qsm.twig_radius: silent when halving the twig radius moves the volume by
    10% or less, or when the backend does not report it; otherwise it names the
    twig radius used and the change at half and at double it."""
    assert recipes._twig_radius_advisory(4.23, -0.08, 0.20) is None
    assert recipes._twig_radius_advisory(4.23, None, None) is None
    msg = recipes._twig_radius_advisory(4.23, -0.20, 0.64)
    assert "(4.23 mm)" in msg
    assert "at half of it the total would be 20% lower, at double 64% higher" in msg
    assert "rTwig" in msg


def test_the_inferred_radius_advisory_weighs_the_wood_not_the_cylinders():
    """A large tree at the app's 60 000 points has mostly unmeasured crown twigs
    and a well-measured trunk holding most of the wood. Counted by cylinder it
    read "100% of cylinder radii ... come from the taper model" (a 26 m L1 tree
    whose trunk matched the scan's circles); by volume it is 15%, and nothing
    to flag. A tree whose wood really is mostly modeled still gets it, with the
    share by volume, by cylinder and per rank."""
    from phytograph.results import QSM

    def qsm(raw, cyls=()):
        return QSM(cylinders=list(cyls), shoots=[], metrics={}, raw=raw)

    by_rank = [{"rank": 0, "cylinders": 500, "volume_fraction": 0.86,
                "inferred_fraction": 0.28, "inferred_volume_fraction": 0.06},
               {"rank": 1, "cylinders": 600, "volume_fraction": 0.09,
                "inferred_fraction": 0.73, "inferred_volume_fraction": 0.56},
               {"rank": 2, "cylinders": 700, "volume_fraction": 0.04,
                "inferred_fraction": 0.92, "inferred_volume_fraction": 0.80},
               {"rank": 3, "cylinders": 74, "volume_fraction": 0.01,
                "inferred_fraction": 0.95, "inferred_volume_fraction": 0.90}]
    big = qsm({"radius_inferred_fraction": 0.81, "radius_inferred_volume_fraction": 0.145,
               "radius_inferred_by_rank": by_rank},
              [{"surf_cov": 0.3}] * 4)          # every cylinder under the old coverage test
    cnt, vol, ranks = recipes._inferred_radius(big)
    assert (cnt, vol) == (0.81, 0.145)
    assert ranks[0] == pytest.approx(0.06) and ranks[2] == pytest.approx(0.82, abs=1e-9)
    assert recipes._inferred_radius_advisory(cnt, vol, ranks) is None
    assert [recipes._RANK_KEYS[r] for r in ranks] == ["trunk", "rank1", "rank2plus"]

    small = qsm({"radius_inferred_fraction": 0.80, "radius_inferred_volume_fraction": 0.72,
                 "radius_inferred_by_rank": [dict(r, inferred_volume_fraction=0.7)
                                             for r in by_rank]})
    msg = recipes._inferred_radius_advisory(*recipes._inferred_radius(small))
    assert msg.startswith("72% of the wood's volume (80% of cylinders)")
    assert "trunk 70%" in msg and "rank 2+ 70%" in msg

    old = qsm({}, [{"surf_cov": 0.3}] * 3 + [{"surf_cov": 0.9}])   # a backend without flags
    cnt, vol, ranks = recipes._inferred_radius(old)
    assert (cnt, vol, ranks) == (0.75, None, {})
    assert "surface coverage under 0.7" in recipes._inferred_radius_advisory(cnt, vol, ranks)

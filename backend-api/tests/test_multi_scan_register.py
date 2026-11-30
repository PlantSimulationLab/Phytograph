"""The multi-scan endpoint: register a set of scans, validated by loop closure.

Why this endpoint exists rather than repeated pairwise calls: on a repetitive
planting a wrong pose fits its own pair BETTER than the correct one (measured on
a real vineyard, a row-shifted alignment scored inlier RMSE 0.3265 against the
truth's 0.3622). Only a graph with cycles can tell them apart.
"""

import math

import numpy as np
import pytest

import fine_registration
import main


def _rot_z(deg):
    th = math.radians(deg)
    c, s = math.cos(th), math.sin(th)
    M = np.eye(4)
    M[:2, :2] = [[c, -s], [s, c]]
    return M


def _rigid(deg, t):
    M = _rot_z(deg)
    M[:3, 3] = t
    return M


def _plant(center, n, rng, spread=0.45):
    return np.asarray(center) + rng.normal(0, spread, size=(n, 3))


def _scene(seed=4):
    """A planting with enough per-plant variation to be registrable."""
    rng = np.random.default_rng(seed)
    out = []
    for i in range(5):
        for j in range(4):
            h = 3.0 + rng.uniform(-0.8, 0.8)
            out.append(_plant((i * 4.0, j * 4.0, h), 500, rng,
                              spread=0.4 + rng.uniform(0, 0.2)))
    return np.vstack(out)


def _views(scene, poses, keep=0.75, seed=0):
    """One partial view per pose, each in ITS OWN frame.

    Building views by transforming a shared array would give every pair exact
    correspondences and hide the problem this endpoint solves.
    """
    rng = np.random.default_rng(seed)
    views = []
    for k, P in enumerate(poses):
        sub = scene[rng.random(len(scene)) < keep]
        inv = np.linalg.inv(P)
        views.append(sub @ inv[:3, :3].T + inv[:3, 3])
    return views


def _request(views, **kw):
    return main.MultiScanRegisterRequest(
        scan_points=[v.ravel().tolist() for v in views], **kw)


def test_registers_a_three_scan_set_onto_the_reference():
    poses = [np.eye(4), _rigid(12.0, [3.0, -2.0, 0.1]), _rigid(-9.0, [-4.0, 3.0, -0.2])]
    views = _views(_scene(), poses, seed=1)

    result = main._do_multi_scan_register(_request(views), progress=None)
    assert result["success"], result.get("error")
    assert result["reference"] == 0
    assert result["loops_checked"], "three scans form a triangle; it must be checked"

    for i in (1, 2):
        M = np.asarray(result["transformation_matrices"][str(i)],
                       dtype=np.float64).reshape(4, 4)
        moved = views[i] @ M[:3, :3].T + M[:3, 3]
        want = views[i] @ poses[i][:3, :3].T + poses[i][:3, 3]
        err = float(np.mean(np.linalg.norm(moved - want, axis=1)))
        assert err < 1.0, f"scan {i} landed {err:.2f} m from its true pose"


def test_two_scans_are_registered_but_reported_unvalidated():
    """With no cycle there is nothing to cross-check, and it must say so.

    A two-scan result is exactly as trustworthy as a pairwise one. Reporting it
    as validated would imply a check that did not happen.
    """
    poses = [np.eye(4), _rigid(10.0, [2.0, -1.0, 0.0])]
    views = _views(_scene(), poses, seed=2)

    result = main._do_multi_scan_register(_request(views), progress=None)
    assert result["success"], result.get("error")
    assert result["validated"] is False
    assert result["loops_checked"] is False
    assert result["loops"] == []
    assert "1" in result["transformation_matrices"]


def test_the_reference_scan_is_not_moved():
    poses = [np.eye(4), _rigid(8.0, [2.0, 1.0, 0.0]), _rigid(-6.0, [-3.0, 2.0, 0.0])]
    views = _views(_scene(), poses, seed=3)

    result = main._do_multi_scan_register(_request(views, reference=1), progress=None)
    assert result["success"], result.get("error")
    assert result["reference"] == 1
    assert np.allclose(
        np.asarray(result["transformation_matrices"]["1"]).reshape(4, 4), np.eye(4))


def test_rejects_a_set_too_small_to_register():
    one = [_scene()[:5000]]
    result = main._do_multi_scan_register(_request(one), progress=None)
    assert not result["success"]
    assert "at least 2" in result["error"]


def test_rejects_an_out_of_range_reference():
    poses = [np.eye(4), _rigid(5.0, [1.0, 0.0, 0.0])]
    views = _views(_scene(), poses, seed=6)
    result = main._do_multi_scan_register(_request(views, reference=7), progress=None)
    assert not result["success"]
    assert "reference" in result["error"]


def test_progress_is_monotonic_and_ends_at_one():
    """Mirrors the ICP worker's contract so the cancel pill behaves."""
    poses = [np.eye(4), _rigid(7.0, [2.0, -1.0, 0.0]), _rigid(-5.0, [-2.0, 2.0, 0.0])]
    views = _views(_scene(), poses, seed=8)

    seen = []
    main._do_multi_scan_register(_request(views),
                                 progress=lambda f, m=None: seen.append(f))
    assert seen, "worker emitted no progress"
    assert seen == sorted(seen), f"progress went backwards: {seen}"
    assert seen[-1] == pytest.approx(1.0)


def test_an_oversized_inline_payload_is_refused_not_processed():
    """Inline points past the limit must be REJECTED, not quietly decimated.

    A Python list of floats costs ~32 bytes per value against 8 for a numpy
    array, and pydantic copies `List[List[float]]` during validation. Sending
    three full scans that way was measured at a 45 GB physical footprint with
    36 GB swapped -- on a machine with 26 GB of swap.

    `max_points_per_scan` cannot prevent that: the cost is paid in the CALLER
    and in validation, before the worker sees the request. So the worker refuses
    and names the cheap alternative rather than accepting a payload that already
    hurt to build.
    """
    over = main._MULTI_MAX_INLINE_POINTS + 1000
    result = main._do_multi_scan_register(main.MultiScanRegisterRequest(
        scan_points=[[0.0] * (over * 3), [0.0] * 300, [0.0] * 300],
    ), progress=None)

    assert not result["success"]
    assert "past the" in result["error"]
    # The message has to say what to do instead, or it is just a wall.
    assert "session-backed" in result["error"]


def test_an_inline_payload_within_the_limit_is_accepted():
    """The guard must not block ordinary use.

    A cloud small enough to send inline is exactly the case inline exists for;
    rejecting it would push every caller to sessions for no reason.
    """
    poses = [np.eye(4), _rigid(9.0, [2.0, -1.0, 0.0]), _rigid(-7.0, [-2.0, 2.0, 0.0])]
    views = _views(_scene(), poses, seed=11)
    assert all(len(v) < main._MULTI_MAX_INLINE_POINTS for v in views)

    result = main._do_multi_scan_register(_request(views), progress=None)
    assert result["success"], result.get("error")


def _counting_searches(sabotage=None):
    """Patch the coarse search to count calls, optionally corrupting some.

    `sabotage(call_kwargs, index)` returning True makes that call's result a
    pose 6 m and 30 deg wrong -- the size of a real row-shifted answer.
    """
    import threading
    from unittest.mock import patch

    import raster_correlation

    real = raster_correlation.register_by_correlation
    calls = []

    lock = threading.Lock()

    def counting(*args, **kwargs):
        # Searches run concurrently, so the call's index is taken under a lock
        # at entry, not read back after the search returns.
        with lock:
            index = len(calls)
            calls.append(kwargs)
        result = real(*args, **kwargs)
        if sabotage is not None and sabotage(kwargs, index):
            result = dict(result)
            result["transformation"] = (_rigid(30.0, [6.0, 0.0, 0.0])
                                        @ np.asarray(result["transformation"]))
        return result

    return patch.object(raster_correlation, "register_by_correlation",
                        counting), calls


def _four_views():
    poses = [np.eye(4), _rigid(9.0, [2.0, -1.0, 0.0]), _rigid(-6.0, [-2.0, 2.0, 0.0]),
             _rigid(4.0, [1.0, 3.0, 0.0])]
    return poses, _views(_scene(), poses, seed=21)


def test_a_graph_that_closes_costs_one_search_per_edge():
    """The other matching settings are tried only when the default's graph
    fails loop closure. On every real set measured the default closes, so the
    common case is one search per edge -- a quarter of the old cost."""
    from loop_closure import scan_graph_edges

    poses, views = _four_views()
    patcher, calls = _counting_searches()
    with patcher:
        result = main._do_multi_scan_register(
            _request(views, refine_icp=False), progress=None)
    assert result["success"], result.get("error")
    assert result["loops_consistent"]
    assert len(calls) == len(scan_graph_edges(len(views)))
    assert all(c.get("cell") is None and c.get("mode") == "occupancy"
               for c in calls)
    assert result["variant"]["mode"] == "occupancy"


def test_a_graph_that_does_not_close_falls_back_to_every_setting():
    """Corrupt the default setting's answer on one edge: the loops break, so
    every other setting must be tried on every edge and the per-pair search
    must route around the bad one -- the old behavior, reached only when it
    is needed."""
    from loop_closure import _COARSE_VARIANTS, scan_graph_edges

    poses, views = _four_views()
    n_edges = len(scan_graph_edges(len(views)))
    patcher, calls = _counting_searches(
        sabotage=lambda kw, i: i == 0)       # first default-setting search
    with patcher:
        result = main._do_multi_scan_register(
            _request(views, refine_icp=False), progress=None)
    assert result["success"], result.get("error")
    assert len(calls) == n_edges * len(_COARSE_VARIANTS)
    # Only the retry looks deeper down the correlation surface: the apple
    # orchard's 001-015 peak ranked 17th, beyond the default shortlist, and a
    # set that closes first time must not pay for the deeper search.
    first, retry = calls[:n_edges], calls[n_edges:]
    assert all("refine_top_k" not in c for c in first)
    assert all(c.get("refine_top_k") == main._RETRY_REFINE_TOP_K for c in retry)
    assert main._RETRY_REFINE_TOP_K > 17
    assert result["variant"]["mode"] == "per-pair"
    assert result["loops_consistent"], result["loops"]
    for k, P in enumerate(poses[1:], start=1):
        M = np.asarray(result["transformation_matrices"][str(k)]).reshape(4, 4)
        assert np.linalg.norm(M[:2, 3] - P[:2, 3]) < 1.0


def test_the_fine_stage_keeps_the_near_field_and_equalizes_it_instead():
    """The near-field cut is gone, and must not come back.

    It existed because a terrestrial scan is ~93% near-field BY COUNT and the
    fine stage sampled by stride, so those returns decided the rotation even
    though a yaw error barely moves them -- an azimuth error invisible at the
    tripod and growing with range. Deleting everything inside 5 m fixed the
    symptom by throwing away the most accurate returns in the scan.

    The fine stage now voxelizes, which weights each surface by AREA rather
    than by return count, so the near field no longer outvotes anything and
    there is nothing to cut. This pins the property that matters: the working
    copy the refinement runs on still CONTAINS close-range geometry, and is no
    longer dominated by it.
    """
    rng = np.random.default_rng(3)
    near = rng.normal(0, 2.0, size=(20000, 3))
    far = np.column_stack([
        rng.uniform(-60, 60, 1500), rng.uniform(-60, 60, 1500),
        rng.uniform(0, 4, 1500)])
    cloud = np.vstack([near, far])

    assert not hasattr(main, "_drop_near_field"), (
        "the near-field cut is back; see fine_registration's module docstring "
        "for why voxelizing replaced it")

    kept, _voxel = fine_registration.working_copy(cloud, budget=4000)
    radius = np.linalg.norm(kept[:, :2] - np.median(cloud[:, :2], axis=0), axis=1)
    assert (radius < 5.0).sum() > 0, "close-range returns were dropped"
    near_share_before = float(np.mean(
        np.linalg.norm(cloud[:, :2] - np.median(cloud[:, :2], axis=0), axis=1) < 5.0))
    assert float(np.mean(radius < 5.0)) < near_share_before


def test_a_scan_unregisterable_against_the_reference_is_placed_through_a_neighbor():
    """The apple orchard's ScanPos015, as a controlled case.

    There, 015 against the reference landed 89 deg and 33 m out under EVERY
    coarse setting, while 015 against its neighbor 014 registered to 2 cm. A
    scan used to be placed through its direct pair with the reference only, so
    the best it could do was be withheld -- and when no loop closed, it was
    placed wrongly. Here the (reference, 3) pair is corrupted under every
    setting; scan 3 must still land correctly, reached through a neighbor whose
    pairs a closed loop vouches for.
    """
    from unittest.mock import patch

    import raster_correlation

    poses, views = _four_views()
    real = raster_correlation.register_by_correlation

    def which(cloud):
        first = np.asarray(getattr(cloud, "points", cloud))[0]
        return next(k for k, v in enumerate(views) if np.allclose(v[0], first))

    def corrupt_ref_to_3(target, source, **kwargs):
        result = real(target, source, **kwargs)
        if {which(target), which(source)} == {0, 3}:
            result = dict(result)
            result["transformation"] = (_rigid(30.0, [6.0, 0.0, 0.0])
                                        @ np.asarray(result["transformation"]))
        return result

    with patch.object(raster_correlation, "register_by_correlation",
                      corrupt_ref_to_3):
        result = main._do_multi_scan_register(
            _request(views, refine_icp=False), progress=None)

    assert result["success"], result.get("error")
    assert not result["loops_consistent"], "the corrupted pair must break loops"
    assert result["unresolved_scans"] == []
    path = result["placement_paths"]["3"]
    assert path[0] == 0 and path[-1] == 3 and len(path) == 3, path
    M = np.asarray(result["transformation_matrices"]["3"]).reshape(4, 4)
    assert np.linalg.norm(M[:2, 3] - poses[3][:2, 3]) < 1.0, (
        f"scan 3 placed {np.linalg.norm(M[:2, 3] - poses[3][:2, 3]):.2f} m out")


UTM = np.array([512_345.0, 4_271_234.0, 87.0])


def _shifted(P, offset):
    """A transform `P` re-expressed for clouds moved by `offset`."""
    out = P.copy()
    out[:3, 3] = P[:3, 3] + offset - P[:3, :3] @ offset
    return out


def test_a_georeferenced_set_registers_as_it_does_near_the_origin():
    """The same three scans, moved to UTM coordinates, must register to the same
    poses. A loop's closure error is the translation of its composed transform,
    so measured about a far origin a hair of yaw residual read as hundreds of
    metres: every loop failed and every scan but the reference was withheld."""
    poses = [np.eye(4), _rigid(12.0, [3.0, -2.0, 0.1]), _rigid(-9.0, [-4.0, 3.0, -0.2])]
    views = _views(_scene(), poses, seed=1)
    near = main._do_multi_scan_register(_request(views), progress=None)
    far = main._do_multi_scan_register(_request([v + UTM for v in views]), progress=None)
    assert near["success"] and far["success"], (near.get("error"), far.get("error"))
    assert far["loops_checked"]
    assert all(lp["closed"] for lp in far["loops"]), far["loops"]
    assert far["unresolved_scans"] == near["unresolved_scans"] == []
    for i in (1, 2):
        M = np.asarray(far["transformation_matrices"][str(i)], dtype=np.float64).reshape(4, 4)
        moved = (views[i] + UTM) @ M[:3, :3].T + M[:3, 3]
        want = (views[i] @ poses[i][:3, :3].T + poses[i][:3, 3]) + UTM
        err = float(np.mean(np.linalg.norm(moved - want, axis=1)))
        assert err < 1.0, f"scan {i} landed {err:.2f} m from its true pose"
        # And it puts the scan where the near-origin run does. (Compared by the
        # points, not the translation column: that column is where the pose
        # sends the coordinate origin, so a hair of rotation moves it metres.)
        M_near = np.asarray(near["transformation_matrices"][str(i)]).reshape(4, 4)
        near_moved = views[i] @ M_near[:3, :3].T + M_near[:3, 3] + UTM
        assert float(np.mean(np.linalg.norm(moved - near_moved, axis=1))) < 0.05


def test_converged_candidates_are_one_pose_wherever_the_origin_is():
    """`_best_by_icp` treats candidates that put the cloud in the same place as
    one answer. Comparing translation columns compared where each pose sends the
    COORDINATE ORIGIN, so at UTM coordinates converged candidates differing by a
    hair of rotation read as rivals and the pair was flagged ambiguous.

    Measured 30 km out (a local survey grid): far enough that the old test saw
    rivals (margin 1.2e-4), near enough that Open3D's ICP still runs. At a UTM
    northing it finds no correspondences at all, which is why both registration
    endpoints now work in a local frame."""
    from raster_correlation import _MIN_RIVAL_CANDIDATES, _best_by_icp
    poses = [np.eye(4), _rigid(12.0, [3.0, -2.0, 0.1])]
    tgt, src = _views(_scene(), poses, seed=5)
    rng = np.random.default_rng(0)
    for offset in (np.zeros(3), np.array([30_000.0, 24_000.0, 0.0])):
        cands = []
        for _ in range(_MIN_RIVAL_CANDIDATES):
            jitter = _rigid(rng.uniform(-0.3, 0.3), [*rng.uniform(-0.15, 0.15, 2), 0.0])
            cands.append(_shifted(poses[1] @ jitter, offset))
        _, rmse, M, margin = _best_by_icp(cands, tgt + offset, src + offset)
        assert rmse is not None
        assert margin == float("inf"), f"offset {offset.tolist()}: margin {margin}"


def test_a_cancelling_alias_is_settled_by_the_coarse_pose_margins():
    """The Kearney almond transect, end to end through the worker.

    Scan 5 (the reference) registers one plant spacing out against BOTH scans
    1 and 2 -- the same alias twice, so loop (1, 2, 5) closes and vouches for
    both wrong pairs -- while its pairs with 3 and 4 are right and close their
    own loop. Shortest-chain placement took the aliased direct pairs and put
    scans 0-2 out by the alias. The coarse stage's pose margin is what tells the
    two apart, so it must reach placement: here the aliased searches report a
    small margin and every other search a large one.
    """
    from unittest.mock import patch

    import raster_correlation

    poses = [np.eye(4), _rigid(4.0, [1.0, -1.0, 0.0]), _rigid(-3.0, [-1.0, 1.0, 0.0]),
             _rigid(6.0, [2.0, 1.0, 0.0]), _rigid(-5.0, [-2.0, -1.0, 0.0]),
             _rigid(2.0, [1.0, 2.0, 0.0])]
    views = _views(_scene(), poses, seed=33)
    real = raster_correlation.register_by_correlation
    alias = _rigid(0.0, [8.0, 0.0, 0.0])            # two plant spacings

    def which(cloud):
        first = np.asarray(getattr(cloud, "points", cloud))[0]
        return next(k for k, v in enumerate(views) if np.allclose(v[0], first))

    def aliased(target, source, **kwargs):
        result = dict(real(target, source, **kwargs))
        pair = (which(target), which(source))
        if pair in {(1, 5), (2, 5)}:
            result["transformation"] = np.asarray(result["transformation"]) @ alias
            result["pose_margin"] = 0.01
        elif pair == (0, 5):
            result["transformation"] = (np.asarray(result["transformation"])
                                        @ _rigid(0.0, [12.0, 0.0, 0.0]))
            result["pose_margin"] = 0.005
        else:
            result["pose_margin"] = 0.5
        return result

    with patch.object(raster_correlation, "register_by_correlation", aliased):
        result = main._do_multi_scan_register(
            _request(views, reference=5, refine_icp=False), progress=None)

    assert result["success"], result.get("error")
    assert result["unresolved_scans"] == []
    for k in range(5):
        expected = np.linalg.inv(poses[5]) @ poses[k]
        M = np.asarray(result["transformation_matrices"][str(k)]).reshape(4, 4)
        assert np.linalg.norm(M[:2, 3] - expected[:2, 3]) < 1.0, (
            f"scan {k} placed {np.linalg.norm(M[:2, 3] - expected[:2, 3]):.2f} m out "
            f"via {result['placement_paths'][str(k)]}")


def test_a_set_that_closes_pays_nothing_for_chords():
    """Chords between scans two apart rescue a transect, but they are added
    only after the star and ring fail their loops: a set that closes first
    time runs exactly one search per star-and-ring pair, as before."""
    from loop_closure import chord_edges, scan_graph_edges

    poses = [np.eye(4), _rigid(4.0, [1.0, -1.0, 0.0]), _rigid(-3.0, [-1.0, 1.0, 0.0]),
             _rigid(6.0, [2.0, 1.0, 0.0]), _rigid(-5.0, [-2.0, -1.0, 0.0]),
             _rigid(2.0, [1.0, 2.0, 0.0])]
    views = _views(_scene(), poses, seed=33)
    assert chord_edges(len(views), 0), "six scans must have chords to skip"
    patcher, calls = _counting_searches()
    with patcher:
        result = main._do_multi_scan_register(
            _request(views, refine_icp=False), progress=None)
    assert result["success"], result.get("error")
    assert result["loops_consistent"], result["loops"]
    assert len(calls) == len(scan_graph_edges(len(views)))

"""LAD gives the same result whether its beams are stored in Helios or streamed through it,
and whether its grid is inverted whole or in blocks.

The reference for moving LAD onto helios-core's streamed calls, which need memory for one
scan and the voxel grid instead of for every beam (issue #11). Each case is one kind of
request LAD supports, run both ways, comparing every field of the result.
"""
import os
from types import SimpleNamespace

import numpy as np
import pytest

import main
from tests import test_lad, test_lad_multireturn_correction as mrc, test_lad_reuse_triangulation as reuse
from tests.lad_streamed_cloud import differences, stored_lad, streamed_lad
from tests import test_lad_moving as moving

pytest.importorskip("pyhelios")
pytestmark = pytest.mark.skipif(
    not (os.path.isfile(test_lad._FIXTURE_XYZ) and os.path.isfile(test_lad._MULTI_XYZ)),
    reason="leafcube fixtures not present")

ORIGIN = [-5.0, 0.0, 0.5]
RASTER = dict(n_theta=2600, n_phi=5200, theta_min=0, theta_max=180, phi_min=0, phi_max=360)


def both_ways(monkeypatch, request, run=main._do_lad_computation, chunk_rows=997, **kwargs):
    """The request's result, after checking that inverting its grid in blocks and streaming
    its beams each give the same one."""
    with stored_lad(monkeypatch):
        stored = run(request.model_copy(deep=True), **kwargs)
        grid = request.grid
        if (stored["success"] and grid.column_offsets is None and grid.nx * grid.ny * grid.nz > 1
                and "PHYTOGRAPH_LAD_BLOCK_CELLS" not in os.environ):
            _assert_blocks_match(monkeypatch, stored,
                                 lambda: run(request.model_copy(deep=True), **kwargs))
    with streamed_lad(monkeypatch, chunk_rows) as calls:
        streamed = run(request.model_copy(deep=True), **kwargs)
    found = differences(stored, streamed)
    assert not found, f"{len(found)} differences, first: {found[:5]}"
    return stored, calls


def _assert_blocks_match(monkeypatch, whole, run):
    from pyhelios import LiDARCloud
    blocks = []
    real = LiDARCloud.calculateLeafAreaBlock
    with monkeypatch.context() as patch:
        patch.setenv("PHYTOGRAPH_LAD_BLOCK_CELLS", "3")
        patch.setattr(LiDARCloud, "calculateLeafAreaBlock",
                      lambda self, *a, **k: (blocks.append(1), real(self, *a, **k))[1])
        tiled = run()
    assert len(blocks) >= 3
    found = differences(whole, tiled)
    assert not found, f"in blocks: {len(found)} differences, first: {found[:5]}"


@pytest.fixture(scope="module")
def leafcube():
    rows = np.loadtxt(test_lad._FIXTURE_XYZ)
    return SimpleNamespace(xyz=rows[:, :3], is_miss=rows[:, 3], n=len(rows))


def _scan(cube, columns=None, rows=None, **over):
    rows = np.arange(cube.n) if rows is None else rows
    cols = {"is_miss": cube.is_miss, **(columns or {})}
    return main.HeliosScanEntry(**{
        "points": cube.xyz[rows].tolist(), "origin": ORIGIN, "return_type": "single",
        "scalar_columns": {k: np.asarray(v, float)[rows].tolist() for k, v in cols.items()},
        **RASTER, **over})


def _request(scans, grid=None, **over):
    return main.LADComputeRequest(**{
        "scans": scans, "lmax": 0.04, "max_aspect_ratio": 10, "min_voxel_hits": 1,
        "grid": main.HeliosGrid(**{"center": [0, 0, 0.5], "size": [1, 1, 1],
                                   "nx": 2, "ny": 2, "nz": 2, **(grid or {})}),
        **over})


def _assert_solved(result, calls, triangulated=True):
    assert result["success"] is True, result.get("error")
    assert sum(c["lad"] > 0 for c in result["cells"]) >= len(result["cells"]) / 2
    assert calls["triangulations"] == int(triangulated)
    assert calls["inversions"] >= 1 and calls["chunks"] >= 10


SUPPLIED = dict(gtheta=0.5, gtheta_override=True)


@pytest.mark.parametrize("over", [
    dict(gtheta_estimator="liad"), dict(gtheta_estimator="own_beam"), SUPPLIED,
    dict(gtheta_spec=main.GThetaOverrideSpec(spatial="profile", profile=[
        main.GThetaValueSpec(kind="constant", value=0.4),
        main.GThetaValueSpec(kind="constant", value=0.6)])),
], ids=["liad", "own-beam", "supplied", "profile"])
@pytest.mark.parametrize("timed", [False, True], ids=["untimed", "timed"])
def test_gtheta_sources(monkeypatch, leafcube, over, timed):
    cols = {"timestamp": np.arange(leafcube.n) * 1e-5} if timed else None
    result, calls = both_ways(monkeypatch, _request([_scan(leafcube, cols)], **over))
    _assert_solved(result, calls, triangulated="gtheta_estimator" in over)


@pytest.mark.parametrize("grid", [
    dict(rotation=30.0), dict(column_offsets=[0.0, 0.05, 0.1, 0.0]),
    dict(center=[-4.5, 0, 0.5], size=[2, 2, 1]),
], ids=["rotated", "terrain-following", "scanner-inside"])
def test_grids(monkeypatch, leafcube, grid):
    result, calls = both_ways(monkeypatch, _request([_scan(leafcube)], grid, **SUPPLIED))
    assert result["success"] is True and calls["chunks"] >= 10
    assert any(c["beam_count"] for c in result["cells"])


@pytest.mark.parametrize("over", [dict(gtheta_estimator="liad"), dict(gtheta_estimator="own_beam")],
                         ids=["liad", "own-beam"])
def test_several_scans_in_shuffled_order(monkeypatch, leafcube, over):
    """Neither the order of the points nor the number of scans is assumed. The two halves
    of the raster stand in for two scans."""
    order = np.random.default_rng(0).permutation(leafcube.n)
    times = {"timestamp": np.arange(leafcube.n) * 1e-5}
    halves = [_scan(leafcube, times, rows=order[order % 2 == k]) for k in (0, 1)]
    result, calls = both_ways(monkeypatch, _request(halves, **over))
    _assert_solved(result, calls)


def test_blocks(monkeypatch, leafcube):
    monkeypatch.setenv("PHYTOGRAPH_LAD_BLOCK_CELLS", "3")
    result, calls = both_ways(monkeypatch, _request([_scan(leafcube)]))
    _assert_solved(result, calls)
    assert calls["blocks"] >= 3


def test_wood_split(monkeypatch, leafcube):
    wood = np.where(np.random.default_rng(0).random(leafcube.n) < 0.4,
                    main.WOOD_CLASS_WOOD, main.WOOD_CLASS_LEAF)
    cols = {main.WOOD_CLASS_SLUG: np.where(leafcube.is_miss == 0, wood, 0)}
    result, calls = both_ways(monkeypatch, _request([_scan(leafcube, cols)]))
    _assert_solved(result, calls)
    assert result["has_wood_classification"] and result["total_wood_area"] > 0


@pytest.mark.parametrize("estimator", ["liad", "own_beam"])
def test_reused_triangulation(monkeypatch, estimator):
    request = reuse._request(2, 2, 2).model_copy(update={"gtheta_estimator": estimator})
    with monkeypatch.context() as patch:
        verts, idx, scan_ids, _ = reuse._capture_mesh(request, patch)
    result, calls = both_ways(monkeypatch, request, reuse_mesh=(verts, idx, scan_ids))
    _assert_solved(result, calls, triangulated=False)


# Timestamps that cannot group returns into pulses, each handled in its own way.

def test_rounded_timestamps_are_dropped_by_the_audit(monkeypatch, leafcube, tmp_path):
    n = leafcube.n
    path = tmp_path / "rounded.xyz"         # 20 pulses share each time; a file is audited
    np.savetxt(path, np.column_stack([leafcube.xyz, leafcube.is_miss, (np.arange(n) // 20) * 1e-3,
                                      np.zeros(n), np.ones(n)]), fmt="%.6f")
    scan = _scan(leafcube).model_copy(update=dict(
        points=None, scalar_columns=None, file_path=str(path), return_type="multi",
        ascii_format="x y z is_miss timestamp target_index target_count"))
    result, calls = both_ways(monkeypatch, _request([scan], **SUPPLIED))
    _assert_solved(result, calls, triangulated=False)
    assert any("share a timestamp" in w for w in result["warnings"]), result["warnings"]
    assert calls["inversions"] == 1         # dropped up front, so Helios never refused


@pytest.mark.parametrize("case", ["partly-missing", "refused-by-helios"])
def test_unusable_timestamps(monkeypatch, leafcube, case):
    n, i = leafcube.n, np.arange(leafcube.n)
    if case == "partly-missing":            # only late in the scan, past the first chunk
        cols = {"timestamp": np.where(i > 0.9 * n, np.nan, i * 1e-5)}
    else:                                   # plausible pairs whose returns point apart
        cols = {"timestamp": (i // 2) * 1e-5, "target_index": i % 2, "target_count": np.full(n, 2)}
    result, calls = both_ways(
        monkeypatch, _request([_scan(leafcube, cols, return_type="multi")], **SUPPLIED))
    _assert_solved(result, calls, triangulated=False)
    refused = case == "refused-by-helios"   # then inverted again, one beam per return
    assert calls["inversions"] == (2 if refused else 1)
    assert any(main._LAD_PER_RETURN_FALLBACK_TEXT in w for w in result["warnings"]) == refused


def test_refusals_match(monkeypatch, leafcube):
    no_misses = _scan(leafcube, rows=np.flatnonzero(leafcube.is_miss == 0))
    result, _ = both_ways(monkeypatch, _request([no_misses]))
    assert result["success"] is False and "miss" in result["error"]
    result, _ = both_ways(monkeypatch, _request([_scan(leafcube)], lmax=1e-6))
    assert result["success"] is False and "No triangles" in result["error"]


@pytest.mark.parametrize("case", ["whole", "numbered-from-1", "cropped", "cropped-inside", "shuffled"])
@pytest.mark.parametrize("over", [{}, SUPPLIED], ids=["triangulated", "supplied"])
def test_multireturn_session_with_backfilled_misses(monkeypatch, tmp_path, case, over):
    sid = f"streamed-{case}"
    sess = test_lad._build_multi_session(tmp_path, sid)
    try:
        if case == "numbered-from-1":       # as LAS and RIEGL number them
            sess.extras["target_index"] = sess.extras["target_index"] + 1
        elif case == "shuffled":
            order = np.random.default_rng(0).permutation(len(sess.positions))
            sess.positions, sess.timestamps = sess.positions[order], sess.timestamps[order]
            sess.extras = {k: v[order] for k, v in sess.extras.items()}
        filled = test_lad._backfill_session(sid)
        assert filled["backfilled"] > 0, filled
        if case.startswith("cropped"):
            half = 0.5 if case == "cropped" else 0.3
            sess.deleted = np.any(np.abs(sess.positions - [0, 0, 0.5]) > half, axis=1)
            assert sess.deleted.any() and not sess.deleted.all()
        request = test_lad._multi_session_request(sid)
        request = request.model_copy(update={
            **over, "grid": request.grid.model_copy(update=dict(nx=2, ny=2, nz=2))})
        # Small chunks: a crop leaves few beams, and pulses must straddle many boundaries.
        result, calls = both_ways(monkeypatch, request, chunk_rows=199)
        _assert_solved(result, calls, triangulated=not over)
        assert result["return_mode"] == "multi"
    finally:
        with main._cloud_session_lock:
            main._cloud_sessions.pop(sid, None)


def test_moving_scan(monkeypatch):
    cls = next(c for c in vars(moving).values()
               if isinstance(c, type) and hasattr(c, "_generate_moving_scan"))
    scene = cls()
    xyz, cols = scene._generate_moving_scan()
    scan = main.HeliosScanEntry(
        points=np.asarray(xyz).tolist(), scalar_columns=cols, origin=scene.P0,
        trajectory=moving._identity_trajectory(0.0, 1.0, scene.P0, scene.P1), return_type="single",
        n_theta=scene.NTHETA, n_phi=scene.NPHI, theta_min=0, theta_max=180, phi_min=0, phi_max=360)
    # The platform flies along y = 0. A grid with a voxel face there puts beams exactly ON
    # the face, and Helios counts such a beam in the blocks on both sides of it but in one
    # voxel of the whole grid. Off the face the two agree.
    center = np.add(scene.GRID_CENTER, [0, 0.007, 0]).tolist()
    grid = dict(center=center, size=scene.GRID_SIZE)
    result, calls = both_ways(monkeypatch, _request([scan], grid, gtheta=0.5))
    _assert_solved(result, calls, triangulated=False)


@pytest.mark.parametrize("blocks", [None, "9"], ids=["whole-grid", "blocks"])
def test_multireturn_correction(monkeypatch, blocks):
    """Its three extra inversions ride the same walk of the beams, block by block too."""
    if blocks:
        monkeypatch.setenv("PHYTOGRAPH_LAD_BLOCK_CELLS", blocks)
    xyz, cols, window = mrc._scan(100)
    result, calls = both_ways(monkeypatch, mrc._request(xyz, cols, window, multi=True),
                              run=main._do_lad_with_multireturn_correction)
    assert result["multireturn_correction"]["applied"], result["multireturn_correction"]
    _assert_solved(result, calls, triangulated=False)
    assert bool(calls["blocks"]) == bool(blocks)


def test_the_comparison_notices_small_changes():
    a = {"cells": [{"lad": 2.0, "beam_count": 5, "ci": float("nan")}], "warnings": ["x"]}
    b = {"cells": [{"lad": 2.0, "beam_count": 5, "ci": float("nan")}], "warnings": ["x"]}
    assert differences(a, b) == []
    for change in (dict(lad=2.0001), dict(beam_count=6), dict(ci=None), dict(ci=0.0)):
        assert len(differences(a, {**b, "cells": [{**b["cells"][0], **change}]})) == 1
    assert differences(a, {**b, "warnings": []}) and differences(a, {"cells": b["cells"]})

"""Phase 3 of the scripting plan: the LAD workflow end to end (trajectories,
backfilling misses, the leaf triangulation and its Lmax estimate, the grid
helpers, export). Against a real backend; every call that takes or returns a
coordinate is also run under a large world_shift."""
from __future__ import annotations

from pathlib import Path

import numpy as np
import pytest

import phytograph as pg
from phytograph.advisories import BackendWarning
from conftest import E2E_FIXTURES, in_both_frames

BACKFILL = E2E_FIXTURES / "lad-leafcube-backfill" / "leafcube_backfill.xyz"
BACKFILL_FMT = "x y z timestamp target_index target_count"
CUBE_ORIGIN = [-5.0, 0.0, 0.5]
CUBE_GRID = pg.Grid(center=[0, 0, 0.5], size=[1, 1, 1], n=[2, 2, 2])


def test_read_trajectory_and_move_it_with_its_cloud(backend):
    t = backend.read_trajectory(E2E_FIXTURES / "moving-scan" / "sample.sbet")
    assert len(t) == 5 and t.poses.shape == (5, 8)
    assert np.all(np.diff(t.poses[:, 0]) > 0)                 # time increases
    assert np.abs(t.poses[:, 1:3]).max() > 1e5                # projected to UTM meters
    np.testing.assert_allclose(np.linalg.norm(t.poses[:, 4:8], axis=1), 1.0, atol=1e-9)
    # A 90-degree turn about z: positions rotate, and every attitude turns with them.
    m = np.eye(4)
    m[:2, :2] = [[0, -1], [1, 0]]
    m[:3, 3] = [10.0, 0.0, 0.0]
    moved = t.transformed(m)
    np.testing.assert_allclose(moved.poses[:, 1], -t.poses[:, 2] + 10.0)
    np.testing.assert_allclose(moved.poses[:, 2], t.poses[:, 1])
    fwd = lambda q: np.array([1 - 2 * (q[1] ** 2 + q[2] ** 2),        # noqa: E731
                              2 * (q[0] * q[1] + q[3] * q[2]), 2 * (q[0] * q[2] - q[3] * q[1])])
    for q0, q1 in zip(t.poses[:, 4:8], moved.poses[:, 4:8]):
        np.testing.assert_allclose(fwd(q1), m[:3, :3] @ fwd(q0), atol=1e-9)
    wire = t._wire([100.0, 200.0, 0.0])
    assert wire["poses"][0]["x"] == pytest.approx(t.poses[0, 1] - 100.0)


def test_a_moving_platform_las_gives_its_scan_a_trajectory(backend):
    with backend.open(E2E_FIXTURES / "moving-scan" / "beam_origins.las") as c:
        scan = pg.Scan.from_cloud(c)
        assert scan.trajectory is not None and len(scan.trajectory) >= 2
        assert (scan.tilt_roll_deg, scan.tilt_pitch_deg) == (0.0, 0.0)


def test_backfill_restores_the_misses_and_lad_runs_on_them(backend):
    """The leaf cube with its sky/miss returns removed: backfill rebuilds them
    and LAD runs on them, as the app's backfill E2E checks (its largest voxel
    clears 1.4 m2/m3; true LAD is 2). The same scan at UTM world coordinates,
    stored under the automatic shift, gives the same answer: Helios computes in
    float32, so a frame bug here shows as off-raster returns, not a small error."""
    raw = np.loadtxt(BACKFILL)

    def run(offset):
        with backend.from_numpy(raw[:, :3] + offset, timestamp=raw[:, 3],
                                columns={"target_index": raw[:, 4].astype(np.int32),
                                         "target_count": raw[:, 5].astype(np.int32)}) as c:
            assert c.info()["row_count"] == len(c)               # no misses yet
            scan = pg.Scan(c, origin=(np.array(CUBE_ORIGIN) + offset).tolist(),
                           n_theta=800, n_phi=1600, return_type="multi")
            res = c.backfill_misses(scan)
            grid = pg.Grid(center=(np.array([0, 0, 0.5]) + offset).tolist(), size=[1, 1, 1],
                           n=[2, 2, 2])
            lad = backend.lad([scan], grid, lmax=0.04, max_aspect_ratio=10, min_voxel_hits=1)
            return res["miss_count"], lad.lad, c.world_shift

    m0, lad0, s0 = run(np.zeros(3))
    m1, lad1, s1 = run(np.array([612345.0, 4271234.0, 85.0]))
    # The second was shifted (to small stored coordinates), the first not.
    assert not s0.any() and np.abs(raw[:, :2] + [612345.0, 4271234.0] - s1[:2]).max() < 6000
    assert m0 == m1 > 30_000
    assert np.nanmax(lad0) > 1.4
    # The scanner-facing half (x < 0) is stable to a couple of percent in any
    # frame. The far half sits behind it, occluded from a scanner at x = -5, and
    # its values move with any change in rounding (even an unshifted 3 m offset),
    # so it says nothing about the frame.
    np.testing.assert_allclose(lad1[0], lad0[0], rtol=0.03)


CUBE = E2E_FIXTURES / "lad-leafcube" / "leafcube.xyz"


def _cube(backend, offset=np.zeros(3)):
    d = np.loadtxt(CUBE)
    c = backend.from_numpy(d[:, :3] + offset, columns={"is_miss": d[:, 3].astype(np.int32)})
    scan = pg.Scan(c, origin=(np.array(CUBE_ORIGIN) + offset).tolist(), n_theta=2600, n_phi=5200)
    grid = pg.Grid(center=(np.array([0, 0, 0.5]) + offset).tolist(), size=[1, 1, 1], n=[2, 2, 2])
    return c, scan, grid


def test_leaf_triangulation_estimates_lmax_and_filters(backend):
    c, scan, grid = _cube(backend)
    with c:
        tri = backend.leaf_triangulate([scan], grid)
        assert isinstance(tri, pg.LeafMesh) and len(tri.faces) > 10_000
        assert 0.01 < tri.estimate["lmax"] < 0.5 and tri.estimate["label"] in ("High", "Medium", "Low")
        assert set(np.unique(tri.triangle_scan_ids)) == {0}
        kept = tri.filtered()                         # at the estimate
        assert 0 < len(kept.faces) < len(tri.faces)
        a, b, cc = (kept.vertices[kept.faces[:, i]] for i in range(3))
        edges = np.stack([np.linalg.norm(b - a, axis=1), np.linalg.norm(cc - b, axis=1),
                          np.linalg.norm(cc - a, axis=1)])
        assert edges.max() <= tri.estimate["lmax"] + 1e-9
        assert len(tri.filtered(0.02).faces) < len(kept.faces)
        # The leaf cube's leaves are spherical: G near 0.5 toward the scanner.
        angles = tri.filtered(0.04, 10).leaf_angles()
        assert 0.35 < angles["gtheta"] < 0.65 and angles["beta"] is not None
        cells = tri.filtered(0.04, 10).leaf_angles(by_cell=True)
        assert cells and set(cells) <= set(range(8))
        sp = backend.check_spacing([scan], grid, lmax=tri.estimate["lmax"])
        assert sp["success"] and sp["median_spacing"] > 0 and sp["ratio"] > 0


def test_lad_reusing_a_mesh_agrees_with_triangulating_at_the_same_lmax(backend):
    """The app inverts the mesh it shows (reuse), filtered at the chosen cutoff.
    The backend's own fresh triangulation at that cutoff crops and bins at the
    grid boundary differently, so the two agree only to a few percent on this
    small cube (measured up to 5%): close, and both near the true LAD = 2."""
    c, scan, grid = _cube(backend)
    with c:
        fresh = backend.lad([scan], grid, lmax=0.04, max_aspect_ratio=10, min_voxel_hits=1)
        tri = backend.leaf_triangulate([scan], grid)
        reused = backend.lad([scan], grid, lmax=0.04, max_aspect_ratio=10, min_voxel_hits=1,
                             mesh=tri)
        np.testing.assert_allclose(reused.lad, fresh.lad, rtol=0.06)
        assert np.nanmean(reused.lad) == pytest.approx(2.0, rel=0.2)
        # "auto" is the reuse of the mesh at its own estimate. On this cube the
        # estimate bridges (15x the point spacing), as the backend documents for
        # it, and the result says so instead of passing as a fine LAD.
        with pytest.warns(BackendWarning, match="bridging") as shown:
            auto = backend.lad([scan], grid, lmax="auto", max_aspect_ratio=10, min_voxel_hits=1)
        # Raised at this line, not inside the client.
        assert any(Path(w.filename).resolve() == Path(__file__).resolve() for w in shown
                   if "bridging" in str(w.message))
        at_est = backend.lad([scan], grid, lmax=tri.estimate["lmax"], max_aspect_ratio=10,
                             min_voxel_hits=1, mesh=tri)
        np.testing.assert_allclose(auto.lad, at_est.lad, rtol=1e-6)
        assert auto.raw["lmax_used"] == pytest.approx(tri.estimate["lmax"])
        assert any("bridging" in w for w in auto.warnings)
        assert not any("bridging" in w for w in fresh.warnings)
        with pytest.raises(ValueError, match="'auto'"):
            backend.lad([scan], grid, lmax="estimate")


def test_automatic_lmax_is_frame_independent(backend):
    """The whole auto path (triangulate, filter, reuse) at UTM world coordinates
    under the automatic shift gives the unshifted answer."""
    out = []
    for offset in (np.zeros(3), np.array([612345.0, 4271234.0, 85.0])):
        c, scan, grid = _cube(backend, offset)
        with c:
            out.append(backend.lad([scan], grid, lmax="auto", max_aspect_ratio=10,
                                   min_voxel_hits=1).lad)
    np.testing.assert_allclose(out[1], out[0], rtol=0.02)


# --- the profile and LAI: src/shared/ladLai.contract.json, which the backend's
# summary export (pytest) and the app's profile window (vitest) also assert ---

import json  # noqa: E402

from conftest import ROOT  # noqa: E402

LAI = json.loads((ROOT / "src" / "shared" / "ladLai.contract.json").read_text())


def _result(c) -> pg.LADResult:
    dx, dy, dz = c["cell_size"]
    cells = []
    for cell in c["cells"]:
        out = {"index": cell["index"], "lad": cell["lad"], "leaf_area": cell["leaf_area"],
               "center": [dx * (cell["i"] + .5), dy * (cell["j"] + .5), dz * (cell["k"] + .5)],
               "size": [dx, dy, dz]}
        for src, dst in (("solved", "lad_solved"), ("under_sampled", "under_sampled"),
                         ("lad_filled", "lad_filled"), ("wad", "wad"), ("wood_area", "wood_area")):
            if src in cell:
                out[dst] = cell[src]
        cells.append(out)
    raw = {"nx": c["nx"], "ny": c["ny"], "nz": c["nz"],
           "grid_size": [dx * c["nx"], dy * c["ny"], dz * c["nz"]],
           "bounds": [[0, 0, 0], [dx * c["nx"], dy * c["ny"], dz * c["nz"]]]}
    return pg.LADResult(lad=np.zeros((c["nx"], c["ny"], c["nz"])), total_leaf_area=None,
                        cells=cells, warnings=[], raw=raw)


@pytest.mark.parametrize("case", LAI["cases"], ids=[c["name"] for c in LAI["cases"]])
def test_profile_counts_lai_as_the_app_and_the_summary_do(case):
    p = _result(case).profile()
    e = case["expected"]
    assert p["ground_area"] == pytest.approx(e["ground_area"], abs=1e-9)
    assert p["leaf_area"] == pytest.approx(e["measured_leaf_area"], abs=1e-9)
    assert p["lai"] == pytest.approx(e["lai"], abs=1e-9)
    assert p["occluded_count"] == e["occluded_count"]
    if "filled_leaf_area" in e:
        assert p["filled_leaf_area"] == pytest.approx(e["filled_leaf_area"], abs=1e-9)
    if "wai" in e:
        assert p["wai"] == pytest.approx(e["wai"], abs=1e-9)
        assert p["pai"] == pytest.approx(e["pai"], abs=1e-9)
    else:
        assert "wai" not in p and "pai" not in p
    assert [lv["mean_lad"] for lv in p["levels"]] == pytest.approx(e["level_mean_lad"], abs=1e-9)


def test_fit_snap_export_and_the_summary_lai(backend, forest_plot, tmp_path):
    """Grid.fit around a plot, snapped to its DTM, LAD on it, and the exports:
    the summary's LAI is the profile's LAI."""
    c, scan, grid = _cube(backend)
    with c:
        fit = pg.Grid.fit([c], n=(4, 4, 2))
        p = c.positions
        assert np.all(np.asarray(fit.center) - np.asarray(fit.size) / 2 < p.min(0))
        assert np.all(np.asarray(fit.center) + np.asarray(fit.size) / 2 > p.max(0))
        res = backend.lad([scan], grid, lmax=0.04, max_aspect_ratio=10, min_voxel_hits=1)
        prof = res.profile()
        files = res.export(tmp_path / "csv")
        assert [f.name for f in files] == ["lad_voxels.csv"]
        assert sum(1 for _ in open(files[0])) == len(res.cells) + 1
        tif = res.export(tmp_path / "tif", format="tif", variables=["lad", "gtheta"])
        assert sorted(f.name for f in tif) == ["lad_gtheta.tif", "lad_lad.tif"]
        txt = res.export(tmp_path / "txt", format="txt")[0].read_text()
        lai_line = next(ln for ln in txt.splitlines() if ln.split()[:1] == ["LAI"])
        assert float(lai_line.split()[1]) == pytest.approx(prof["lai"], abs=5e-4)   # "LAI 2.123"
        with pytest.raises(ValueError, match="format"):
            res.export(tmp_path, format="asc")

    with backend.open(forest_plot) as plot:
        plot.segment_ground(auto_class_threshold=True)
        dtm = plot.dem(cell_size=0.5)
        g = pg.Grid.fit([plot], n=(4, 4, 3))
        snapped = backend.snap_grid(g, dtm)
        assert snapped.snapped and len(snapped.column_offsets) == 16
        # The plot slopes (z = 100 + 0.15 x - 0.08 y): offsets follow it.
        offs = np.asarray(snapped.column_offsets).reshape(4, 4)
        assert np.ptp(offs) > 0.5


def test_adjust_leaf_angles_matches_a_scanned_distribution(backend):
    """Leaves placed on a QSM, then turned to the leaf angles a scan measured in
    each voxel cell (the leaf cube's spherical leaves, with tree.xyz lowered
    into the same space): same leaves, new orientations, reproducible by seed."""
    with backend.open(E2E_FIXTURES / "tree.xyz") as t:
        t.translate(0.0, 0.0, -1.2)        # its crown (leafed at the tips) into the cube
        q = t.qsm(max_points=None)
    leaves = q.add_leaves(leaf_spacing=0.03, leaf_size_m=0.05)
    assert leaves.vertices[:, 2].min() > 0 and leaves.vertices[:, 2].max() < 1
    c, scan, grid = _cube(backend)
    with c:
        tri = backend.leaf_triangulate([scan], grid).filtered(0.04, 10)
        a = q.adjust_leaf_angles(leaves, tri, seed=1)
        b = q.adjust_leaf_angles(leaves, tri, seed=1)
    assert a.raw["leaf_count"] == leaves.raw["leaf_count"] > 0
    assert len(a.faces) == len(leaves.faces)
    np.testing.assert_array_equal(a.vertices, b.vertices)            # reproducible
    assert np.abs(a.vertices - leaves.vertices).max() > 1e-3         # leaves were turned
    with pytest.raises(ValueError, match="add_leaves"):
        q.adjust_leaf_angles(pg.Mesh(vertices=a.vertices, faces=a.faces), tri)


def test_automatic_lmax_on_a_large_run_is_the_same_answer(monkeypatch):
    """Past the size limit (lowered here) the backend builds the mesh inside the run. At
    world coordinates, so the frame it works in is checked too."""
    monkeypatch.setenv("PHYTOGRAPH_LAD_MESH_MAX_RETURNS", "100")
    with pg.Backend(source="dev") as large:
        c, scan, grid = _cube(large, np.array([612345.0, 4271234.0, 85.0]))
        with c:
            tri = large.leaf_triangulate([scan], grid)
            shown = large.lad([scan], grid, lmax="auto", max_aspect_ratio=10,
                              min_voxel_hits=1, mesh=tri)
            inside = large.lad([scan], grid, lmax="auto", max_aspect_ratio=10, min_voxel_hits=1)
    assert inside.raw["new_triangulation"]["lmax_estimated"]
    assert shown.raw["new_triangulation"] is None
    assert inside.raw["lmax_used"] == pytest.approx(shown.raw["lmax_used"], rel=1e-6)
    np.testing.assert_allclose(inside.lad, shown.lad, rtol=1e-6)

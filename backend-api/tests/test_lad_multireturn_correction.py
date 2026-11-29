"""Multi-return LAD bias correction (lad_multireturn.py, main._do_lad_with_multireturn_correction).

Unit tests pin the pieces that decide which pulses kappa is measured on (they must never
select by a pulse's own outcome) and the arithmetic. The end-to-end test scans a leaf box
above a ground plane with a finite-footprint beam from a scanner level with the box, so
its lower half is seen against the ground and its upper half against the sky, and checks
the correction against the same scene scanned with one exact ray per pulse: the target
the correction aims at.
"""
import math

import numpy as np
import pytest

import lad_multireturn as lmr
import main


# ---------------------------------------------------------------------------
# Pure pieces
# ---------------------------------------------------------------------------

def test_grid_slab_honors_rotation():
    # A 2 x 0.2 x 1 box rotated 90 degrees spans 0.2 in x: a ray along +x from x=-5
    # enters at 4.9 and leaves at 5.1, where the unrotated box would give 4 and 6.
    o = np.array([[-5.0, 0.0, 0.5]])
    d = np.array([[1.0, 0.0, 0.0]])
    tmin, tmax = lmr.grid_slab(o, d, [0, 0, 0.5], [2.0, 0.2, 1.0], rotation_deg=90.0)
    assert tmin[0] == pytest.approx(4.9) and tmax[0] == pytest.approx(5.1)
    tmin, tmax = lmr.grid_slab(o, d, [0, 0, 0.5], [2.0, 0.2, 1.0])
    assert tmin[0] == pytest.approx(4.0) and tmax[0] == pytest.approx(6.0)


def _plane_ground(z=0.0, half=20.0, cell=1.0, void=None):
    n = int(2 * half / cell)
    g = np.full(n * n, z, dtype=float)
    if void is not None:
        g[void] = np.nan
    return lmr.GroundModel.from_raster(g, n, n, cell, [-half, -half])


def test_ground_model_fills_voids_and_bounds_the_footprint():
    gm = _plane_ground(z=-1.0, void=slice(0, 200))     # first 5 rows void
    h, inside = gm.height(np.array([0.0, -19.5, 25.0]), np.array([0.0, -19.5, 0.0]))
    assert h[0] == -1.0 and h[1] == -1.0               # a void reads as the nearest ground
    assert inside.tolist() == [True, True, False]       # outside the raster is not ground
    o = np.array([0.0, 0.0, 1.0])
    d = np.array([[1, 0, -1], [1, 0, -0.05], [1, 0, 0.2]], dtype=float)
    d /= np.linalg.norm(d, axis=1, keepdims=True)
    t = gm.ray_hit(o, d)
    assert t[0] == pytest.approx(2 * math.sqrt(2))     # meets z=-1 at x=2
    assert np.isnan(t[1])                               # would meet it 40 m out: off the raster
    assert np.isnan(t[2])                               # rising ray never meets it


def test_ground_model_decodes_the_nodata_sentinel():
    # The renderer and the client send voids as -9999 (JSON has no NaN). A void left
    # at -9999 would be ground nobody's ray reaches; it must be filled like a NaN.
    n = 40
    z = np.zeros(n * n)
    z[: 5 * n] = -9999.0
    gm = lmr.GroundModel.from_raster(z, n, n, 1.0, [-20.0, -20.0], nodata=-9999.0)
    assert np.all(gm.z == 0.0)
    d = np.array([[0.0, -1.0, -1.0]]) / math.sqrt(2)
    assert gm.ray_hit(np.array([0.0, -17.0, 1.0]), d)[0] == pytest.approx(math.sqrt(2))


def test_first_return_rows_accepts_zero_and_one_based_numbering():
    miss = np.array([False, False, False, True])
    assert lmr.first_return_rows(np.array([1, 2, 1, 0]), miss).tolist() == [True, False, True, False]
    assert lmr.first_return_rows(np.array([0, 1, 0, 99]), miss).tolist() == [True, False, True, False]


def _pulse_rows():
    """Four pulses from the origin toward +x, falling 10 degrees; a voxel grid spans
    x 2-3. Pulse 0: leaf at x=2.5 then ground. Pulse 1: leaf only (the ground echo it
    should have had is missing). Pulse 2: a miss. Pulse 3 rises (sky behind)."""
    o = np.array([0.0, 0.0, 1.0])
    down = np.array([math.cos(math.radians(10)), 0.0, -math.sin(math.radians(10))])
    up = np.array([math.cos(math.radians(10)), 0.0, math.sin(math.radians(10))])
    tg = 1.0 / math.sin(math.radians(10))               # ground at z=0
    rows = [  # (point, timestamp, target_index, target_count, is_miss)
        (o + 2.6 * down, 0, 1, 2, 0), (o + tg * down, 0, 2, 2, 0),
        (o + 2.6 * down, 1, 1, 1, 0),
        (o + 1000 * down, 2, 0, 0, 1),
        (o + 2.6 * up, 3, 1, 1, 0),
    ]
    xyz = np.array([r[0] for r in rows])
    labels = ["timestamp", "target_index", "target_count", "is_miss"]
    vals = np.array([[r[1], r[2], r[3], r[4]] for r in rows], dtype=float)
    grid = {"center": [2.5, 0.0, 0.75], "size": [1.0, 2.0, 1.5]}
    return xyz, labels, vals, o, grid


def test_closure_is_geometry_never_the_pulses_own_outcome():
    # Pulses 0, 1 and 2 point the same way, so they are closed whatever they returned:
    # a ground echo (0), none (1), or nothing at all (2). Choosing by the echo would
    # select pulses by outcome and bias kappa.
    xyz, labels, vals, o, grid = _pulse_rows()
    sp = lmr.scan_pulses(xyz, labels, vals, o, grid, _plane_ground())
    assert sp.enters.tolist() == [True, True, True, True]
    assert sp.closed.tolist() == [True, True, True, False]


def test_filter_scan_subsets():
    xyz, labels, vals, o, grid = _pulse_rows()
    ground = _plane_ground()
    x, d, lab, v, multi, st = lmr.filter_scan("first", xyz, None, labels, vals, o, grid, ground)
    assert len(x) == 4 and not multi                    # pulse 0's ground echo dropped
    assert lab == ["timestamp", "is_miss"]              # read as single-return, not cropped
    x, d, lab, v, multi, st = lmr.filter_scan("closed_equal", xyz, None, labels, vals, o, grid, ground)
    assert len(x) == 4 and multi and lab == labels       # every row of pulses 0-2
    assert st.pulses_entering == 4 and st.pulses_closed == 3
    assert st.closed_with_return == 2 and st.closed_with_background == 1
    assert st.closed_at_cap_no_background == 0           # pulse 1 has 1 of a possible 2
    x, d, lab, v, multi, st = lmr.filter_scan("closed_first", xyz, None, labels, vals, o, grid, ground)
    assert len(x) == 3 and not multi


def test_subset_flags_mark_every_row_of_a_closed_pulse():
    # Helios reads the closed subset per row and refuses a pulse whose rows disagree, so
    # each row carries its pulse's value: pulses 0-2 point at the ground past the grid
    # (closed whatever they returned), pulse 3 rises toward the sky.
    xyz, labels, vals, o, grid = _pulse_rows()
    flag, st = lmr.subset_flags(xyz, labels, vals, o, grid, _plane_ground())
    assert flag.tolist() == [1.0, 1.0, 1.0, 1.0, 0.0]
    assert st.pulses_closed == 3 and st.closed_with_background == 1


def test_kappa_jackknife_blocks_are_meters():
    rng = np.random.default_rng(0)
    ax = np.arange(8) * 0.5 + 0.25                       # 0.5 m voxels over 4 x 4 x 4 m
    centers = np.stack(np.meshgrid(ax, ax, ax, indexing="ij"), -1).reshape(-1, 3)
    E = rng.uniform(0.5, 1.5, len(centers))
    F = 1.5 * E * rng.normal(1.0, 0.05, len(centers))
    k, hw, nb = lmr.kappa_jackknife(F, E, centers)
    assert k == pytest.approx(1.5, rel=0.02)
    assert nb == 64 and 0 < hw < 0.05                   # 4 x 4 x 4 one-meter blocks


def test_detection_floor_reads_the_weakest_background_echo():
    rng = np.random.default_rng(1)
    n = 4000
    o = np.array([0.0, 0.0, 1.5])
    x = rng.uniform(6, 9, 2 * n)
    xyz = np.column_stack([x, rng.uniform(-1, 1, 2 * n), np.zeros(2 * n)])
    clear_db = -5.0
    # behind-something ground echoes carry a share of a clear echo; the weakest 5% <= 0.002
    share = np.where(rng.random(n) < 0.05, 0.001, rng.uniform(0.05, 0.9, n))
    refl = np.r_[np.full(n, clear_db) + rng.normal(0, 0.3, n), clear_db + 10 * np.log10(share)]
    ti = np.r_[np.ones(n), np.full(n, 2)]
    tc = np.r_[np.ones(n), np.full(n, 2)]
    f = lmr.detection_floor(xyz, o, refl, ti, tc, _plane_ground())
    assert f is not None and 0.0005 < f["share_p5"] < 0.003


def _cells(values, size=0.5, unsolved=()):
    return [{"index": i, "center": [i * size, 0.0, 0.0], "size": [size] * 3, "lad": v,
             "beam_count": 100, "under_sampled": i in unsolved, "gtheta": 0.5,
             "leaf_area": v * size ** 3} for i, v in enumerate(values)]


def test_assemble_refuses_without_enough_ground_backed_voxels():
    main_cells = _cells([2.0, 2.0, 2.0])
    blk = lmr.assemble(main_cells, _cells([1.5] * 3), _cells([1.0, 0, 0]), _cells([1.6, 0, 0]),
                       lmr.SubsetStats(), None, False, [])
    assert not blk["applied"] and "ground" in blk["reason"]
    assert all(c["lad_corrected"] is None for c in main_cells)
    assert main_cells[0]["lad"] == 2.0                  # the run's own result is untouched


def test_assemble_applies_kappa_on_extinction_and_keeps_totals_apart():
    rng = np.random.default_rng(2)
    n = 40
    e = rng.uniform(0.5, 1.5, n)
    main_cells = _cells(list(2 * e), unsolved=(0,))     # G = 0.5, so LAD = 2 x extinction
    first = _cells(list(1.6 * e), unsolved=(1,))
    blk = lmr.assemble(main_cells, first, _cells(list(e)), _cells(list(1.6 * e)),
                       lmr.SubsetStats(), None, False, [])
    assert blk["applied"] and blk["kappa"] == pytest.approx(1.6)
    c = main_cells[5]
    assert c["lad_first"] == pytest.approx(1.6 * e[5] / 0.5)
    assert c["lad_corrected"] == pytest.approx(e[5] / 0.5)
    assert main_cells[1]["lad_corrected"] is None        # first returns could not resolve it
    assert blk["corrected_voxels"] == n - 2               # voxel 0 under-sampled, voxel 1 unresolved
    assert blk["leaf_area_unresolved_by_first_returns"] == pytest.approx(main_cells[1]["leaf_area"])
    assert any("detection floor could not be checked" in s for s in blk["notes"])


# ---------------------------------------------------------------------------
# End to end: Helios synthetic scan through the LAD endpoint's code path
# ---------------------------------------------------------------------------

ORIGIN = [-2.5, 0.0, 1.5]
GRID_CENTER, GRID_SIZE = [0.0, 0.0, 1.5], [1.0, 1.0, 1.0]
STEP = math.radians(0.1)


def _scene_triangles():
    rng = np.random.default_rng(7)
    w, n = 0.04, 1250                                    # LAD 2 of 4 cm squares
    c = np.column_stack([rng.uniform(-0.5, 0.5, n), rng.uniform(-0.5, 0.5, n),
                         rng.uniform(1.0, 2.0, n)])
    nrm = rng.normal(size=(n, 3)); nrm /= np.linalg.norm(nrm, axis=1, keepdims=True)
    u = np.cross(nrm, rng.normal(size=(n, 3))); u /= np.linalg.norm(u, axis=1, keepdims=True)
    v = np.cross(nrm, u)
    u, v = u * w / 2, v * w / 2
    q = np.stack([c - u - v, c + u - v, c + u + v, c - u + v], 1)
    leaves = np.concatenate([q[:, [0, 1, 2]], q[:, [0, 2, 3]]])
    h = 20.0
    ground = np.array([[[-h, -h, 0], [h, -h, 0], [h, h, 0]], [[-h, -h, 0], [h, h, 0], [-h, h, 0]]])
    return np.concatenate([leaves, ground])


def _window():
    lo = np.array(GRID_CENTER) - np.array(GRID_SIZE) / 2
    hi = lo + np.array(GRID_SIZE)
    corners = np.array([[x, y, z] for x in (lo[0], hi[0]) for y in (lo[1], hi[1])
                        for z in (lo[2], hi[2])]) - np.array(ORIGIN)
    zen = np.arccos(corners[:, 2] / np.linalg.norm(corners, axis=1))
    az = np.arctan2(corners[:, 0], corners[:, 1])        # Helios: azimuth 0 = +y, 90 deg = +x
    pad = 2 * STEP
    th = (zen.min() - pad, zen.max() + pad)
    ph = (az.min() - pad, az.max() + pad)
    return th, ph, int(round((th[1] - th[0]) / STEP)), int(round((ph[1] - ph[0]) / STEP))


def _scan(rays):
    pytest.importorskip("pyhelios")
    from pyhelios import Context, LiDARCloud
    from pyhelios.LiDARCloud import ReturnMode, SingleReturnSelection
    tris = _scene_triangles()
    th, ph, nt, nphi = _window()
    verts = tris.reshape(-1, 3).astype(np.float32)
    faces = np.arange(len(verts), dtype=np.int32).reshape(-1, 3)
    with Context() as ctx:
        ctx.addTrianglesFromArrays(verts, faces)
        with LiDARCloud() as cloud:
            cloud.disableMessages()
            sid = cloud.addScan(origin=ORIGIN, Ntheta=nt, theta_range=th, Nphi=nphi, phi_range=ph,
                                exit_diameter=0.007 if rays > 1 else 0.0,
                                beam_divergence=0.00035 if rays > 1 else 0.0)
            cloud.setScanRecordPartialMisses(sid, False)
            cloud.setScanReturnMode(sid, ReturnMode.SINGLE)
            cloud.setScanMaxReturns(sid, 3)
            cloud.setScanSingleReturnSelection(sid, SingleReturnSelection.FIRST)
            ctx.seedRandomGenerator(12345)
            if rays > 1:
                cloud.syntheticScan(ctx, rays_per_pulse=rays, pulse_distance_threshold=0.3,
                                    record_misses=True)
            else:
                cloud.syntheticScan(ctx, record_misses=True)
            xyz = np.asarray(cloud.getHitsXYZRGBArrays()[0], dtype=np.float64)
            cols = {c: list(map(float, cloud.getHitDataColumnArray(c)))
                    for c in ("timestamp", "target_index", "target_count", "is_miss")}
    return xyz, cols, (th, ph, nt, nphi)


def _request(xyz, cols, win, multi, dem=True, correct=True):
    th, ph, nt, nphi = win
    if not multi:
        cols = {"timestamp": cols["timestamp"], "is_miss": cols["is_miss"]}
    scan = main.HeliosScanEntry(
        points=xyz.tolist(), scalar_columns=cols, origin=ORIGIN, n_theta=nt, n_phi=nphi,
        theta_min=math.degrees(th[0]), theta_max=math.degrees(th[1]),
        phi_min=math.degrees(ph[0]), phi_max=math.degrees(ph[1]),
        return_type="multi" if multi else "single",
        beam_exit_diameter=0.007 if multi else 0.0, beam_divergence=0.35 if multi else 0.0)
    n = 40
    return main.LADComputeRequest(
        scans=[scan],
        grid=main.HeliosGrid(center=GRID_CENTER, size=GRID_SIZE, nx=4, ny=4, nz=4),
        gtheta_spec=main.GThetaOverrideSpec(
            spatial="constant", spec=main.GThetaValueSpec(kind="constant", value=0.5)),
        dem=(main.DemRaster(grid_z=[0.0] * (n * n), nx=n, ny=n, cell=1.0, origin=[-20.0, -20.0])
             if dem else None),
        multireturn_correction=correct)


@pytest.fixture(scope="module")
def scans():
    return _scan(100), _scan(1)


def _total(cells, key, ok):
    return sum((c[key] * float(np.prod(c["size"])) if key != "leaf_area" else c[key])
               for c in cells if c["index"] in ok)


def test_correction_brings_multireturn_lad_to_the_single_ray_estimate(scans):
    (xyz, cols, win), (sxyz, scols, swin) = scans
    res = main._do_lad_with_multireturn_correction(_request(xyz, cols, win, multi=True))
    assert res["success"], res.get("error")
    blk = res["multireturn_correction"]
    assert blk["applied"], blk.get("reason")
    sres = main._do_lad_computation(_request(sxyz, scols, swin, multi=False, correct=False))
    S = {c["index"]: c for c in sres["cells"] if not c["under_sampled"] and c["beam_count"]}
    ok = {c["index"] for c in res["cells"]
          if c.get("lad_corrected") is not None and not c["under_sampled"] and c["index"] in S}
    assert len(ok) >= 40
    sr = _total(sres["cells"], "leaf_area", ok)
    equal = _total(res["cells"], "leaf_area", ok)
    first = _total(res["cells"], "lad_first", ok)
    corrected = _total(res["cells"], "lad_corrected", ok)
    # Footprint dilation inflates first returns well past the single-ray estimate...
    assert first / sr > 1.25
    # ...and kappa, measured on ground-backed pulses only, takes most of it back out.
    assert blk["kappa"] > 1.2
    assert corrected / sr == pytest.approx(1.0, abs=0.10)
    # The sky-backed upper half is where equal weighting reads high; the correction
    # must land closer to the single-ray estimate there than equal weighting does.
    top = {i for i in ok if i // 16 >= 2}
    s_top = _total(sres["cells"], "leaf_area", top)
    e_top = _total(res["cells"], "leaf_area", top) / s_top - 1
    c_top = _total(res["cells"], "lad_corrected", top) / s_top - 1
    assert e_top > 0.10 and abs(c_top) < abs(e_top)
    # Diagnostics are reported, and the run's own result is left alone.
    assert 0 < blk["closed_pulse_share"] < 1 and blk["kappa_voxels"] >= lmr.MIN_KAPPA_VOXELS
    assert res["total_leaf_area"] == pytest.approx(
        sum(c["leaf_area"] for c in res["cells"] if not c["under_sampled"]))


def test_correction_refuses_without_a_dem(scans):
    (xyz, cols, win), _ = scans
    res = main._do_lad_with_multireturn_correction(_request(xyz, cols, win, multi=True, dem=False))
    assert res["success"]
    assert not res["multireturn_correction"]["applied"]
    assert "DEM" in res["multireturn_correction"]["reason"]
    assert all(c["lad_corrected"] is None for c in res["cells"])


def test_correction_refuses_single_return_data(scans):
    _, (sxyz, scols, swin) = scans
    res = main._do_lad_with_multireturn_correction(_request(sxyz, scols, swin, multi=False))
    assert res["success"]
    blk = res["multireturn_correction"]
    assert not blk["applied"] and "multi-return" in blk["reason"]


def test_kappa_jackknife_falls_back_to_voxels_in_a_small_grid():
    # A 0.5 m grid of 0.125 m voxels sits inside one 1 m block: blocks give no
    # interval, so each voxel is left out in turn instead of refusing with NaN.
    rng = np.random.default_rng(3)
    ax = np.arange(4) * 0.125 + 0.0625
    centers = np.stack(np.meshgrid(ax, ax, ax, indexing="ij"), -1).reshape(-1, 3)
    E = rng.uniform(0.5, 1.5, len(centers))
    F = 1.4 * E * rng.normal(1.0, 0.05, len(centers))
    k, hw, nb = lmr.kappa_jackknife(F, E, centers)
    assert nb == len(centers) and 0 < hw < 0.05


def test_correction_refuses_under_a_wood_split(scans):
    # With a split, `lad` is leaf-only while kappa covers every surface.
    (xyz, cols, win), _ = scans
    miss = np.asarray(cols["is_miss"]) != 0
    cols = dict(cols, wood_class=list(np.where(miss, 0, 2).astype(float)))
    res = main._do_lad_with_multireturn_correction(_request(xyz, cols, win, multi=True))
    assert res["success"]
    blk = res["multireturn_correction"]
    assert not blk["applied"] and "wood" in blk["reason"]


def test_single_pass_matches_the_three_separate_inversions(scans, monkeypatch):
    # The single pass (Helios channels) against the original three sub-runs it replaced,
    # kept behind PHYTOGRAPH_MRC_SUBRUNS. The closed equal-weighting channel sees the same
    # rows on the same rays, so kappa's denominator matches; the first-return channels follow
    # the farthest return's ray where a sub-run had only the first return, so they may differ
    # in boundary voxels by rounding.
    (xyz, cols, win), _ = scans
    one = main._do_lad_with_multireturn_correction(_request(xyz, cols, win, multi=True))
    monkeypatch.setenv("PHYTOGRAPH_MRC_SUBRUNS", "1")
    three = main._do_lad_with_multireturn_correction(_request(xyz, cols, win, multi=True))
    a, b = one["multireturn_correction"], three["multireturn_correction"]
    assert a["applied"] and b["applied"]
    assert a["kappa"] == pytest.approx(b["kappa"], rel=0.01)
    assert a["kappa_voxels"] == b["kappa_voxels"]
    assert a["closed_pulse_share"] == pytest.approx(b["closed_pulse_share"])
    assert a["total_leaf_area_corrected"] == pytest.approx(b["total_leaf_area_corrected"], rel=0.01)
    one_c = {c["index"]: c for c in one["cells"]}
    for c in three["cells"]:
        assert one_c[c["index"]]["lad"] == c["lad"]          # the run itself is the same
        x, y = one_c[c["index"]].get("lad_corrected"), c.get("lad_corrected")
        assert (x is None) == (y is None)
        if x is not None and y > 0.05:
            assert x == pytest.approx(y, rel=0.03), c["index"]


def test_a_voxel_gated_by_min_hits_is_not_a_measured_zero():
    # Helios gives a voxel entered by fewer than min_voxel_hits beams leaf area 0 and mean
    # path 0 without solving it. First returns enter fewer voxels than all returns, so
    # counting those as measured zeros put E in kappa's denominator with no F against it.
    rng = np.random.default_rng(4)
    n = 40
    e = rng.uniform(0.5, 1.5, n)
    fc = _cells(list(1.6 * e))
    for c in fc[:8]:
        c["lad"], c["mean_path_length"] = 0.0, 0.0          # gated: too few first returns
    for c in fc[8:]:
        c["mean_path_length"] = 0.4
    blk = lmr.assemble(_cells(list(2 * e)), _cells(list(1.6 * e)), _cells(list(e)), fc,
                       lmr.SubsetStats(), None, False, [])
    assert blk["kappa"] == pytest.approx(1.6)


def test_a_scan_emptied_by_the_grid_cull_contributes_nothing():
    # One far-off position in a multi-scan selection can lose every row to the cull; it must
    # add nothing rather than fail the whole run.
    labels = ["timestamp", "target_index", "target_count", "is_miss"]
    xyz, vals, grid = np.zeros((0, 3)), np.zeros((0, 4)), {"center": [0, 0, 1], "size": [1, 1, 1]}
    flag, st = lmr.subset_flags(xyz, labels, vals, [0, 0, 1], grid, _plane_ground())
    assert flag.shape == (0,) and st.pulses_entering == 0
    out = lmr.filter_scan("closed_equal", xyz, np.zeros((0, 3)), labels, vals, [0, 0, 1], grid, _plane_ground())
    assert out[0].shape == (0, 3) and out[5].pulses_closed == 0


def test_correction_applies_with_a_triangulated_g(scans):
    # The dialog's default path triangulates G. Kappa is solved at G = 1, so it is the same as
    # under a supplied G; only the corrected LAD, divided by each voxel's own G, differs.
    (xyz, cols, win), _ = scans
    supplied = _request(xyz, cols, win, multi=True)
    tri = supplied.model_copy(update={"gtheta_spec": None, "lmax": 0.06, "max_aspect_ratio": 10})
    a = main._do_lad_with_multireturn_correction(supplied)["multireturn_correction"]
    res = main._do_lad_with_multireturn_correction(tri)
    b = res["multireturn_correction"]
    assert res["gtheta_estimator"] != "supplied"
    assert b["applied"] and b["kappa"] == pytest.approx(a["kappa"], rel=1e-9)

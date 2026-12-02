"""lad(multireturn_correction=True) end to end: a multi-return scan of a leaf box above
the ground, the DEM from the backend's own DEM tool, and the correction's result fields.
The accuracy of the correction itself is pinned in backend-api/tests (against an exact
single-ray scan); this checks what the client hands back and what it refuses."""
from __future__ import annotations

import math

import numpy as np
import pytest

import phytograph as pg
from phytograph.advisories import BackendWarning

ORIGIN = [-2.5, 0.0, 1.5]
GRID = pg.Grid(center=[0.0, 0.0, 1.5], size=[1.0, 1.0, 1.0], n=[4, 4, 4])
STEP = math.radians(0.1)


def _scene():
    """Arrays of a finite-footprint multi-return scan: 4 cm leaves at LAD 2 in a 1 m box
    whose lower half is seen against a ground plane and upper half against the sky."""
    pytest.importorskip("pyhelios")
    from pyhelios import Context, LiDARCloud
    from pyhelios.LiDARCloud import ReturnMode, SingleReturnSelection
    rng = np.random.default_rng(7)
    w, n = 0.04, 1250
    c = np.column_stack([rng.uniform(-0.5, 0.5, n), rng.uniform(-0.5, 0.5, n), rng.uniform(1.0, 2.0, n)])
    nrm = rng.normal(size=(n, 3)); nrm /= np.linalg.norm(nrm, axis=1, keepdims=True)
    u = np.cross(nrm, rng.normal(size=(n, 3))); u /= np.linalg.norm(u, axis=1, keepdims=True)
    v = np.cross(nrm, u) * w / 2
    u = u * w / 2
    q = np.stack([c - u - v, c + u - v, c + u + v, c - u + v], 1)
    h = 20.0
    tris = np.concatenate([q[:, [0, 1, 2]], q[:, [0, 2, 3]],
                           [[[-h, -h, 0], [h, -h, 0], [h, h, 0]], [[-h, -h, 0], [h, h, 0], [-h, h, 0]]]])
    lo, hi = np.array([-0.5, -0.5, 1.0]), np.array([0.5, 0.5, 2.0])
    corners = np.array([[x, y, z] for x in (lo[0], hi[0]) for y in (lo[1], hi[1])
                        for z in (lo[2], hi[2])]) - np.array(ORIGIN)
    zen = np.arccos(corners[:, 2] / np.linalg.norm(corners, axis=1))
    az = np.arctan2(corners[:, 0], corners[:, 1])
    th = (zen.min() - 2 * STEP, zen.max() + 2 * STEP)
    ph = (az.min() - 2 * STEP, az.max() + 2 * STEP)
    nt, nphi = int(round((th[1] - th[0]) / STEP)), int(round((ph[1] - ph[0]) / STEP))
    verts = tris.reshape(-1, 3).astype(np.float32)
    with Context() as ctx:
        ctx.addTrianglesFromArrays(verts, np.arange(len(verts), dtype=np.int32).reshape(-1, 3))
        with LiDARCloud() as cloud:
            cloud.disableMessages()
            sid = cloud.addScan(origin=ORIGIN, Ntheta=nt, theta_range=th, Nphi=nphi, phi_range=ph,
                                exit_diameter=0.007, beam_divergence=0.00035)
            cloud.setScanRecordPartialMisses(sid, False)
            cloud.setScanReturnMode(sid, ReturnMode.SINGLE)
            cloud.setScanMaxReturns(sid, 3)
            cloud.setScanSingleReturnSelection(sid, SingleReturnSelection.FIRST)
            ctx.seedRandomGenerator(12345)
            cloud.syntheticScan(ctx, rays_per_pulse=100, pulse_distance_threshold=0.3, record_misses=True)
            xyz = np.asarray(cloud.getHitsXYZRGBArrays()[0], dtype=np.float64)
            cols = {k: np.asarray(cloud.getHitDataColumnArray(k))
                    for k in ("timestamp", "target_index", "target_count", "is_miss")}
    return xyz, cols, (th, ph, nt, nphi)


@pytest.fixture(scope="module")
def scene():
    return _scene()


def _cloud(backend, scene):
    xyz, cols, _ = scene
    return backend.from_numpy(xyz, timestamp=cols["timestamp"], columns={
        "target_index": cols["target_index"].astype(np.int32),
        "target_count": cols["target_count"].astype(np.int32),
        "is_miss": cols["is_miss"].astype(np.int32)}, world_shift=None)


def _scan(c, scene):
    th, ph, nt, nphi = scene[2]
    return pg.Scan(c, origin=ORIGIN, n_theta=nt, n_phi=nphi, return_type="multi",
                   theta=(math.degrees(th[0]), math.degrees(th[1])),
                   phi=(math.degrees(ph[0]), math.degrees(ph[1])),
                   beam_exit_diameter=0.007, beam_divergence=0.35)


def test_lad_corrects_the_multireturn_bias(backend, scene):
    with _cloud(backend, scene) as c:
        dem = c.dem(surface="dtm", cell_size=0.5)
        scan = _scan(c, scene)
        res = backend.lad([scan], GRID, gtheta_spec={"spatial": "constant",
                                                     "spec": {"kind": "constant", "value": 0.5}},
                          dem=dem, multireturn_correction=True)
        corr = res.correction
        assert corr is not None and corr["applied"], corr
        assert corr["kappa"] > 1.2 and corr["kappa_voxels"] >= 5
        # The corrected field is where first returns resolve the voxel, and the
        # equal-weighting result it sits beside is left as it was.
        assert res.lad_corrected is not None and res.lad_corrected.shape == res.lad.shape
        ok = np.isfinite(res.lad_corrected) & np.isfinite(res.lad)
        assert ok.sum() >= 40
        # Equal weighting reads this canopy high (the upper half has sky behind it);
        # the correction lowers it.
        assert corr["total_leaf_area_corrected"] < corr["total_leaf_area_uncorrected_same_voxels"]
        assert res.total_leaf_area == pytest.approx(
            sum(c_["leaf_area"] for c_ in res.cells if not c_.get("under_sampled")))
        assert all("lad_corrected" in c_ for c_ in res.cells)


def test_lad_refuses_the_correction_on_single_return_data(backend, scene):
    xyz, cols, win = scene
    with backend.from_numpy(xyz, timestamp=cols["timestamp"],
                            columns={"is_miss": cols["is_miss"].astype(np.int32)},
                            world_shift=None) as c:
        dem = c.dem(surface="dtm", cell_size=0.5)
        scan = _scan(c, scene)
        with pytest.warns(BackendWarning, match="Multi-return correction not applied"):
            res = backend.lad([scan], GRID, gtheta_spec={"spatial": "constant",
                                                         "spec": {"kind": "constant", "value": 0.5}},
                              dem=dem, multireturn_correction=True)
        assert res.correction is not None and not res.correction["applied"]
        assert "multi-return" in res.correction["reason"]
        assert res.lad_corrected is None
        assert any("Multi-return correction not applied" in w for w in res.warnings)


def test_lad_says_the_correction_needs_a_dem(backend, scene):
    with _cloud(backend, scene) as c:
        with pytest.raises(ValueError, match="needs dem"):
            backend.lad([_scan(c, scene)], GRID, multireturn_correction=True)
        dem = c.dem(surface="dtm", cell_size=0.5)
        with pytest.raises(ValueError, match="terrain_follow=True or multireturn_correction"):
            backend.lad([_scan(c, scene)], GRID, dem=dem)

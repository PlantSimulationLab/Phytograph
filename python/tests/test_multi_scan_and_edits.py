"""Phase 2 of the scripting plan: stitching, registering a set of scans,
resample/copy/split/delete with undo, scalar fields, normals status, preview
and explicit import options. Against a real backend; every call that takes or
returns a coordinate is also run under a large world_shift."""
from __future__ import annotations

import numpy as np
import pytest

import phytograph as pg
from conftest import E2E_FIXTURES, LARGE_SHIFT, in_both_frames

VIEW1 = E2E_FIXTURES / "tree-view1.xyz"
VIEW2 = E2E_FIXTURES / "tree-view2.xyz"


def _sorted(p):
    return p[np.lexsort(p.T[::-1])]


def test_merge_stitches_clouds_stored_under_different_shifts(backend):
    with backend.open(VIEW1) as a, backend.open(VIEW2) as b:
        want = _sorted(np.vstack([a.positions, b.positions]))
    with backend.open(VIEW1, world_shift=LARGE_SHIFT) as a, \
            backend.open(VIEW2, world_shift=[1.0, 2.0, 3.0]) as b:
        with backend.merge([a, b]) as m:
            assert len(m) == len(a) + len(b) == len(want)
            np.testing.assert_allclose(_sorted(m.positions), want, atol=1e-6)
    with backend.open(VIEW1) as a:
        with pytest.raises(ValueError, match="two or more"):
            backend.merge([a])
        with pytest.raises(ValueError, match="two or more"):
            backend.merge([a, a])


def test_register_scans_puts_moved_copies_back(backend, forest_plot):
    """Two copies of a plot moved by known rigid transforms are registered back
    onto the original, all three together."""
    def rot_z(deg, t):
        c, s = np.cos(np.radians(deg)), np.sin(np.radians(deg))
        m = np.eye(4)
        m[:2, :2] = [[c, -s], [s, c]]
        m[:3, 3] = t
        return m

    with backend.open(forest_plot) as ref:
        truth = ref.positions
        b, c = ref.copy(), ref.copy()
        with b, c:
            b.transform(rot_z(8.0, [1.5, -0.8, 0.1]))
            c.transform(rot_z(-6.0, [-1.0, 1.2, -0.05]))
            assert np.abs(b.positions - truth).max() > 0.5
            reg = backend.register_scans([ref, b, c], scene_type="natural",
                                         scene_type_confirmed=True)
            assert reg.reference == 0 and reg.unresolved == []
            assert set(reg.matrices) >= {1, 2}
            for moved in (b, c):
                err = np.linalg.norm(moved.positions - truth, axis=1)
                assert np.median(err) < 0.05, np.median(err)
    assert isinstance(reg, pg.MultiRegistration)


def test_resample_thins_and_is_committed(backend, forest_plot):
    with backend.open(forest_plot) as c:
        n = len(c)
        dry = c.resample(mode="random", fraction=0.25, dry_run=True)
        assert len(c) == n and dry["hits_after"] == pytest.approx(n * 0.25, abs=1)
        with c.copy() as d:
            d.resample(mode="voxel", voxel_size=0.5)
            assert 0 < len(d) < n / 4
        c.resample(mode="random", fraction=0.25, seed=3)
        assert len(c) == dry["hits_after"]
        c.undo_deletes()              # committed, as in the app: undo does not reach it
        assert len(c) == dry["hits_after"]
        with pytest.raises(ValueError, match="does not use"):
            c.resample(mode="voxel", fraction=0.5)
        with pytest.raises(TypeError):
            c.resample(fraction=0.5)          # mode is required, as in the backend


def test_copy_is_independent(backend, forest_plot):
    with backend.open(forest_plot) as c:
        n = len(c)
        with c.copy() as d:
            assert len(d) == n and set(d.columns) == set(c.columns)
            d.resample(mode="random", fraction=0.1)
            assert len(c) == n and len(d) < n


def test_split_off_keeps_both_halves(backend):
    def run(c):
        p = c.positions
        lo, hi = p.min(0) - 1, p.max(0) + 1
        mid = float(np.median(p[:, 2]))
        n = len(c)
        rest = c.split_off(box=(lo, [hi[0], hi[1], mid]))
        with rest:
            assert len(c) + len(rest) == n
            assert c.positions[:, 2].max() <= mid + 1e-9 < rest.positions[:, 2].min() + 1e-9
            return _sorted(c.positions), _sorted(rest.positions)

    (k0, r0), (k1, r1) = in_both_frames(backend, VIEW1, run)
    np.testing.assert_allclose(k1, k0, atol=1e-6)
    np.testing.assert_allclose(r1, r0, atol=1e-6)


def test_delete_regions_are_world_coordinates_and_undoable(backend):
    def run(c):
        p = c.positions
        center = p[len(p) // 2]
        n = len(c)
        c.delete(spheres=[(center, 0.1)])
        left = c.positions
        assert np.linalg.norm(left - center, axis=1).min() > 0.1 - 1e-9 and len(c) < n
        c.undo_deletes()
        assert len(c) == n
        x0, x1 = float(p[:, 0].min()), float(p[:, 0].max())
        y = float(np.median(p[:, 1]))
        c.delete(slab={"a": [x0 - 1, y], "b": [x1 + 1, y], "depth": 0.05})
        slab_left = c.positions
        assert np.abs(slab_left[:, 1] - y).min() > 0.025 - 1e-6
        c.undo_deletes()
        c.delete(box=(p.min(0) - 1, [p.max(0)[0] + 1, p.max(0)[1] + 1, float(np.median(p[:, 2]))]))
        return len(left), len(slab_left), len(c)

    plain, shifted = in_both_frames(backend, VIEW1, run)
    assert plain == shifted
    with backend.open(VIEW1) as c:
        with pytest.raises(ValueError, match="exactly one"):
            c.delete()


def test_scalar_fields_compute_rename_and_stats(backend, scalars_xyz):
    with backend.open(scalars_xyz, world_shift=LARGE_SHIFT) as c:
        slugs = {f["slug"] for f in c.fields()}
        assert {"x", "y", "z"} <= slugs
        z = c.positions[:, 2]
        st = c.stats("z")
        assert st["min"] == pytest.approx(z.min(), abs=1e-6)
        assert st["mean"] == pytest.approx(z.mean(), abs=1e-6)
        c.compute_field("double_z", "z * 2", label="Twice z")
        assert "double_z" in c.columns
        # Expressions see the STORED frame: with a shift, z * 2 is not 2 * world z.
        np.testing.assert_allclose(c.column("double_z"), 2 * (z - LARGE_SHIFT[2]), atol=1e-4)
        c.rename_field("double_z", "dz")
        assert "dz" in c.columns and "double_z" not in c.columns
        c.copy_field("dz", "dz2")
        c.delete_field("dz")
        assert "dz2" in c.columns and "dz" not in c.columns
        with backend.open(scalars_xyz) as d:
            col = next(k for k in d.columns if k not in ("x", "y", "z", "timestamp"))
            pooled = backend.stats([c, d], col)
            assert pooled["count"] == len(c) + len(d)
            both = np.concatenate([c.column(col), d.column(col)])
            assert pooled["mean"] == pytest.approx(float(both.mean()), rel=1e-6)
            # 0-1, as every intensity in the API is (stored as LAS 0-65535).
            assert d.stats("intensity")["max"] == pytest.approx(float(d.column("intensity").max()))
            assert 0.0 <= backend.stats([c, d], "intensity")["mean"] <= 1.0


def test_normals_status_goes_stale_after_an_edit(backend, forest_plot):
    with backend.open(forest_plot) as c:
        assert c.normals_status()["has_normals"] is False
        c.compute_normals()
        st = c.normals_status()
        assert st["has_normals"] and not st["stale"]
        c.resample(mode="random", fraction=0.5)
        assert c.normals_status()["stale"] is True


def test_preview_and_explicit_import_options(backend, scalars_xyz):
    pv = backend.preview(E2E_FIXTURES / "feet-mast.las")
    assert pv["detected_units"] and pv["units_certain"] is True
    assert backend.preview(scalars_xyz)["columns"]
    with pytest.raises(TypeError, match="ascii_format"):
        backend.open(scalars_xyz, acsii_format="x y z")


def test_scanner_origin_follows_the_cloud_and_feeds_a_scan(backend, tmp_path):
    """A PTX block's scanner position comes back in world coordinates, moves
    with a transform (as a registration moves it), and Scan.from_cloud reads
    the block's angular grid with it."""
    from conftest import write_ptx
    ptx = write_ptx(tmp_path / "one.ptx", [((10.0, 20.0, 1.5), None)])
    for shift in (None, LARGE_SHIFT):
        with backend.open(ptx, world_shift=shift) as c:
            np.testing.assert_allclose(c.scanner_origin, [10.0, 20.0, 1.5], atol=1e-6)
            scan = pg.Scan.from_cloud(c)
            assert (scan.n_theta, scan.n_phi) == (12, 16)
            np.testing.assert_allclose(scan.origin, [10.0, 20.0, 1.5], atol=1e-6)
            c.translate(1.0, -2.0, 0.5)
            np.testing.assert_allclose(c.scanner_origin, [11.0, 18.0, 2.0], atol=1e-6)
            np.testing.assert_allclose(pg.Scan.from_cloud(c).origin, [11.0, 18.0, 2.0], atol=1e-6)
            assert pg.Scan.from_cloud(c, return_type="multi").return_type == "multi"
    with backend.open(VIEW1) as bare:
        assert bare.scanner_origin is None
        with pytest.raises(ValueError, match="origin="):
            pg.Scan.from_cloud(bare)


def test_georeferenced_input_is_shifted_as_the_app_shifts_it(backend):
    """Coordinates past 10 km get the app's automatic shift (floor of the
    minimum x/y, z kept), one per site, and every value read back is still
    world. Without it, the Helios tools (LAD here) run in float32 at ~0.5 m
    and fail outright on a UTM leaf cube."""
    be = pg.Backend(source="dev")      # a fresh backend: the site shift is per Backend
    try:
        with be.open(E2E_FIXTURES / "utm-tree.xyz") as t:
            raw = np.loadtxt(E2E_FIXTURES / "utm-tree.xyz", comments="#", skiprows=1)[:, :3]
            assert t.world_shift[0] == np.floor(raw[:, 0].min())
            assert t.world_shift[1] == np.floor(raw[:, 1].min()) and t.world_shift[2] == 0
            np.testing.assert_allclose(_sorted(t.positions), _sorted(raw), atol=1e-3)
            site = t.world_shift.copy()

        d = np.loadtxt(E2E_FIXTURES / "lad-leafcube" / "leafcube.xyz")
        utm = site + np.array([120.0, -40.0, 85.0])     # the same site, a little away
        with be.from_numpy(d[:, :3] + utm, columns={"is_miss": d[:, 3].astype(np.int32)}) as c:
            np.testing.assert_array_equal(c.world_shift, site)    # shares the site's frame
            scan = pg.Scan(c, origin=(np.array([-5, 0, 0.5]) + utm).tolist(),
                           n_theta=2600, n_phi=5200)
            grid = pg.Grid(center=(np.array([0, 0, 0.5]) + utm).tolist(), size=[1, 1, 1],
                           n=[2, 2, 2])
            res = be.lad([scan], grid, lmax=0.04, max_aspect_ratio=10, min_voxel_hits=1)
            assert np.nanmean(res.lad) == pytest.approx(2.0, rel=0.2)
        with be.from_numpy(d[:, :3] + 5.0) as near:
            assert not near.world_shift.any()          # small coordinates stay unshifted
        with be.from_numpy(d[:, :3] + utm, world_shift=None) as kept:
            assert not kept.world_shift.any()          # None keeps them as they are
    finally:
        be.close()

"""Unit tests for the Helios triangulation plumbing in main.py.

These cover the pure XML/grid/bounds helpers and the request-shaping logic of
`_do_helios_computation` that decides per-scan resolution, angular bounds, and
the grid. To avoid requiring a compiled pyhelios in CI, the test that exercises
`_do_helios_computation` monkeypatches the pyhelios entry points and captures
the arguments passed to `_load_triangulation_scan` — asserting on what *would*
be fed to Helios, which is exactly the integration this change fixes.
"""

import os
import re
from collections import Counter

import numpy as np
import pytest

import main

# The committed sphere fixture mirrors the C++ lidar self-test's sphere.xml.
_SPHERE_DIR = os.path.abspath(
    os.path.join(os.path.dirname(__file__), "..", "..",
                 "tests", "e2e", "fixtures", "sphere-scan"))
_SPHERE_FMT = "row column x y z r g b reflectance"
_SPHERE_ORIGINS = [(-2, 0, 0.5), (0, -2, 0.5), (2, 0, 0.5), (0, 2, 0.5)]


# ---------------------------------------------------------------------------
# _file_xyz_bounds
# ---------------------------------------------------------------------------

class TestXyzColumnIndices:
    def test_defaults_to_first_three_columns(self):
        assert main._xyz_column_indices(None) == (0, 1, 2)
        assert main._xyz_column_indices("x y z") == (0, 1, 2)

    def test_locates_xyz_when_not_leading(self):
        # The sphere fixture's format: coords are columns 2-4.
        assert main._xyz_column_indices("row column x y z r g b reflectance") == (2, 3, 4)

    def test_falls_back_when_format_lacks_xyz(self):
        assert main._xyz_column_indices("a b c d") == (0, 1, 2)


class TestFileXyzBounds:
    def test_returns_count_and_bounds(self, tmp_path):
        f = tmp_path / "scan.xyz"
        f.write_text("0 0 0\n1 2 3\n-1 5 2\n")
        n, lo, hi = main._file_xyz_bounds(str(f))
        assert n == 3
        assert lo == [-1.0, 0.0, 0.0]
        assert hi == [1.0, 5.0, 3.0]

    def test_uses_ascii_format_to_locate_coords(self, tmp_path):
        # "row column x y z ..." → coords in columns 2-4, not 0-2.
        f = tmp_path / "scan.xyz"
        f.write_text(
            "0 0 -1.0 2.0 3.0 255 0 0 0.5\n"
            "1 0 4.0 -5.0 6.0 255 0 0 0.5\n")
        n, lo, hi = main._file_xyz_bounds(str(f), _SPHERE_FMT)
        assert n == 2
        assert lo == [-1.0, -5.0, 3.0]
        assert hi == [4.0, 2.0, 6.0]

    def test_skips_comments_and_short_lines(self, tmp_path):
        f = tmp_path / "scan.xyz"
        f.write_text("# header\n0 0 0\n\nbad line\n2 2 2 99\n")
        n, lo, hi = main._file_xyz_bounds(str(f))
        # Two valid coordinate lines (the 4-col one keeps its first 3 cols).
        assert n == 2
        assert lo == [0.0, 0.0, 0.0]
        assert hi == [2.0, 2.0, 2.0]

    def test_empty_file_returns_none_bounds(self, tmp_path):
        f = tmp_path / "scan.xyz"
        f.write_text("# only a comment\n")
        n, lo, hi = main._file_xyz_bounds(str(f))
        assert n == 0 and lo is None and hi is None


# ---------------------------------------------------------------------------
# _bin_points_to_cells
# ---------------------------------------------------------------------------

class TestBinPointsToCells:
    def test_single_cell_grid_bins_everything_to_zero(self):
        # The auto 1x1x1 grid: every in-bounds point lands in cell 0.
        pts = [[0, 0, 0], [0.4, -0.4, 0.4], [-0.49, 0.49, -0.49]]
        ids = main._bin_points_to_cells(pts, [0, 0, 0], [1, 1, 1], 1, 1, 1)
        assert ids.tolist() == [0, 0, 0]

    def test_row_major_index_ordering(self):
        # 2x2x2 grid centered at origin, size 2 → cells are unit cubes spanning
        # [-1,0] and [0,1] per axis. Index = i + nx*(j + ny*k).
        # Point in the (i=1,j=0,k=0) cell → 1; (0,1,0) → 2; (0,0,1) → 4.
        pts = [
            [-0.5, -0.5, -0.5],  # (0,0,0) -> 0
            [0.5, -0.5, -0.5],   # (1,0,0) -> 1
            [-0.5, 0.5, -0.5],   # (0,1,0) -> 2
            [-0.5, -0.5, 0.5],   # (0,0,1) -> 4
            [0.5, 0.5, 0.5],     # (1,1,1) -> 7
        ]
        ids = main._bin_points_to_cells(pts, [0, 0, 0], [2, 2, 2], 2, 2, 2)
        assert ids.tolist() == [0, 1, 2, 4, 7]

    def test_points_outside_grid_get_negative_one(self):
        pts = [[0, 0, 0], [100, 0, 0], [0, -100, 0]]
        ids = main._bin_points_to_cells(pts, [0, 0, 0], [1, 1, 1], 1, 1, 1)
        assert ids.tolist() == [0, -1, -1]

    def test_empty_input_returns_empty(self):
        ids = main._bin_points_to_cells([], [0, 0, 0], [1, 1, 1], 1, 1, 1)
        assert ids.tolist() == []


class TestBinPointsToCellsTerrain:
    """Offset-aware binning for terrain-snapped grids (the ball-pivot crop bug)."""

    def test_no_offsets_matches_regular_bin(self):
        from qsm.grid import bin_points_to_cells, bin_points_to_cells_terrain
        pts = [[-0.5, -0.5, -0.5], [0.5, 0.5, 0.5], [100, 0, 0]]
        a = bin_points_to_cells(pts, [0, 0, 0], [2, 2, 2], 2, 2, 2)
        b = bin_points_to_cells_terrain(pts, [0, 0, 0], [2, 2, 2], 2, 2, 2,
                                        column_offsets=None)
        assert a.tolist() == b.tolist()

    def test_lifted_column_excludes_ground_below_it(self):
        # A 1x1x1 grid, base cell z∈[-0.5,0.5], lifted by +2 → cell now z∈[1.5,2.5].
        from qsm.grid import bin_points_to_cells_terrain
        pts = [
            [0.0, 0.0, 0.0],   # ground — BELOW the lifted cell → outside
            [0.0, 0.0, 2.0],   # inside the lifted cell → cell 0
            [0.0, 0.0, 5.0],   # above → outside
        ]
        ids = bin_points_to_cells_terrain(pts, [0, 0, 0], [1, 1, 1], 1, 1, 1,
                                          column_offsets=[2.0])
        assert ids.tolist() == [-1, 0, -1]

    def test_per_column_offsets_unshift_independently(self):
        # 2x1x1 grid: cols i=0,1. size 2 in x → each column 1 wide; size 1 in z so
        # base cell z∈[-0.5,0.5]. Offsets [0, 2]: col0 cell z∈[-0.5,0.5], col1 z∈[1.5,2.5].
        from qsm.grid import bin_points_to_cells_terrain
        pts = [
            [-0.5, 0.0, 0.0],   # col 0, z in its cell → 0
            [0.5, 0.0, 2.0],    # col 1, z in its lifted cell → 1
            [0.5, 0.0, 0.0],    # col 1, z=0 is BELOW its lifted cell → -1
        ]
        ids = bin_points_to_cells_terrain(pts, [0, 0, 0], [2, 1, 1], 2, 1, 1,
                                          column_offsets=[0.0, 2.0])
        assert ids.tolist() == [0, 1, -1]

    def test_dropped_column_excluded(self):
        from qsm.grid import bin_points_to_cells_terrain
        pts = [[-0.5, 0.0, 0.0], [0.5, 0.0, 0.0]]
        ids = bin_points_to_cells_terrain(pts, [0, 0, 0], [2, 1, 1], 2, 1, 1,
                                          column_offsets=[0.0, 0.0],
                                          kept_columns=[True, False])
        assert ids.tolist() == [0, -1]

    def test_rotation_applies_to_a_flat_grid(self):
        # A row grid 20x2x3 m rotated 30 degrees, no column offsets. Points along
        # the rotated row are in it; points along the UNROTATED row are not. Only
        # snapped grids used to honor the rotation, so the triangulation crop
        # kept about 20% of this grid's points.
        import numpy as np
        from qsm.grid import bin_points_to_cells_terrain
        th = np.radians(30.0)
        along = np.linspace(-9.0, 9.0, 37)
        on_rotated = np.c_[along * np.cos(th), along * np.sin(th), np.zeros_like(along)]
        on_unrotated = np.c_[along, np.zeros_like(along), np.zeros_like(along)]
        far = np.abs(along) > 3.0   # near the center the two rows overlap
        for offsets in (None, []):
            ids = bin_points_to_cells_terrain(
                np.vstack([on_rotated, on_unrotated[far]]), [0, 0, 0], [20, 2, 3],
                4, 1, 1, column_offsets=offsets, rotation_deg=30.0)
            n = len(on_rotated)
            assert (ids[:n] >= 0).all()
            assert (ids[n:] == -1).all()
            # Cells follow the rotated row's own axis: 4 cells of 5 m along it.
            np.testing.assert_array_equal(
                ids[:n], np.clip(np.floor((along + 10.0) / 5.0), 0, 3).astype(int))

    def test_dropped_column_excluded_on_a_flat_grid(self):
        from qsm.grid import bin_points_to_cells_terrain
        pts = [[-0.5, 0.0, 0.0], [0.5, 0.0, 0.0]]
        ids = bin_points_to_cells_terrain(pts, [0, 0, 0], [2, 1, 1], 2, 1, 1,
                                          column_offsets=None,
                                          kept_columns=[True, False])
        assert ids.tolist() == [0, -1]


# ---------------------------------------------------------------------------
# _generate_helios_xml
# ---------------------------------------------------------------------------

def _scan_info(**overrides):
    base = {
        "filepath": "/tmp/a.xyz",
        "ascii_format": "x y z",
        "origin": [0.0, 0.0, 1.0],
        "n_theta": 100,
        "n_phi": 200,
        "theta_min": 10.0,
        "theta_max": 120.0,
        "phi_min": 0.0,
        "phi_max": 360.0,
    }
    base.update(overrides)
    return base


class TestGenerateHeliosXml:
    def test_per_scan_angles_and_size_are_written(self, tmp_path):
        scans = [
            _scan_info(origin=[0, 0, 1], n_theta=50, n_phi=60,
                       theta_min=5, theta_max=95, phi_min=10, phi_max=350),
            _scan_info(origin=[1, 1, 2], n_theta=70, n_phi=80,
                       theta_min=20, theta_max=160, phi_min=0, phi_max=180),
        ]
        path = main._generate_helios_xml(
            str(tmp_path), scans, grid_center=[0, 0, 0], grid_size=[10, 10, 10])
        xml = open(path).read()

        # Two distinct <scan> blocks, each with its own size + angular bounds.
        blocks = re.findall(r"<scan>.*?</scan>", xml, re.DOTALL)
        assert len(blocks) == 2
        assert "<size>50 60</size>" in blocks[0]
        assert "<thetaMin>5</thetaMin>" in blocks[0]
        assert "<phiMax>350</phiMax>" in blocks[0]
        assert "<size>70 80</size>" in blocks[1]
        assert "<thetaMax>160</thetaMax>" in blocks[1]
        assert "<phiMax>180</phiMax>" in blocks[1]

    def test_grid_subdivisions_default_to_single_cell(self, tmp_path):
        path = main._generate_helios_xml(
            str(tmp_path), [_scan_info()], grid_center=[1, 2, 3], grid_size=[4, 5, 6])
        xml = open(path).read()
        assert "<Nx>1</Nx>" in xml
        assert "<Ny>1</Ny>" in xml
        assert "<Nz>1</Nz>" in xml
        assert "<center>1 2 3</center>" in xml
        assert "<size>4 5 6</size>" in xml

    def test_grid_subdivisions_are_honored(self, tmp_path):
        path = main._generate_helios_xml(
            str(tmp_path), [_scan_info()], grid_center=[0, 0, 0],
            grid_size=[1, 1, 1], grid_nx=2, grid_ny=3, grid_nz=4)
        xml = open(path).read()
        assert "<Nx>2</Nx>" in xml
        assert "<Ny>3</Ny>" in xml
        assert "<Nz>4</Nz>" in xml

    def test_xml_name_lets_per_scan_configs_coexist(self, tmp_path):
        # Per-scan triangulation writes one config per scan into one temp dir.
        p0 = main._generate_helios_xml(
            str(tmp_path), [_scan_info()], [0, 0, 0], [1, 1, 1],
            xml_name="helios_config_0.xml")
        p1 = main._generate_helios_xml(
            str(tmp_path), [_scan_info()], [0, 0, 0], [1, 1, 1],
            xml_name="helios_config_1.xml")
        assert p0 != p1
        assert p0.endswith("helios_config_0.xml")
        assert p1.endswith("helios_config_1.xml")


# ---------------------------------------------------------------------------
# _do_helios_computation — request shaping (pyhelios stubbed)
# ---------------------------------------------------------------------------

class _FakeCloud:
    """Minimal stand-in: load the XML we generated, report zero triangles."""
    def __init__(self):
        pass

    def __enter__(self):
        return self

    def __exit__(self, *a):
        return False

    def disableMessages(self):
        pass

    def loadXML(self, path):
        pass

    def addScan(self, **kwargs):
        return 0

    def setMaxHitPoints(self, n): pass
    def reserveHitPoints(self, n):
        pass

    def addHitPointsBulk(self, scan_id, xyz, **kwargs):
        pass

    def addGrid(self, **kwargs):
        pass

    def triangulateHitPoints(self, lmax, aspect):
        pass

    def getTriangleCount(self):
        return 0  # short-circuits before needing a real Context

    def getTriangulationStats(self):
        return {"candidates": 0, "dropped_lmax": 0,
                "dropped_aspect": 0, "dropped_degenerate": 0}


@pytest.fixture
def captured_xml(monkeypatch):
    """Capture the args passed to _load_triangulation_scan (the one place a scan
    and the grid reach Helios, in RAM or via XML), and stub pyhelios so the
    computation runs without a compiled native lib."""
    captured = {}

    real = main._load_triangulation_scan

    # Per-scan triangulation calls this once per scan with a single-element
    # scans_info; accumulate them so single-scan tests still read [0] and the
    # grid (shared across calls) is captured from the last call.
    captured.setdefault("scans_info", [])

    def spy(cloud, tmpdir, scan_info, grid_center, grid_size,
            grid_nx=1, grid_ny=1, grid_nz=1, xml_name="helios_config.xml",
            grid_rotation_deg=0.0):
        # A copy: the caller drops `arrays` from its own dict once loaded.
        captured["scans_info"].append(dict(scan_info))
        captured["grid_center"] = grid_center
        captured["grid_size"] = grid_size
        captured["grid_nxyz"] = (grid_nx, grid_ny, grid_nz)
        captured["grid_rotation_deg"] = grid_rotation_deg
        return real(cloud, tmpdir, scan_info, grid_center, grid_size,
                    grid_nx, grid_ny, grid_nz, xml_name,
                    grid_rotation_deg=grid_rotation_deg)

    monkeypatch.setattr(main, "_load_triangulation_scan", spy)

    # Stub the pyhelios import inside _do_helios_computation.
    import sys
    import types
    fake = types.ModuleType("pyhelios")
    fake.LiDARCloud = _FakeCloud
    fake.Context = _FakeCloud
    monkeypatch.setitem(sys.modules, "pyhelios", fake)

    return captured


def _points_scan(points, origin, **extra):
    return main.HeliosScanEntry(points=points, origin=origin, **extra)


class TestDoHeliosComputationShaping:
    def test_per_scan_resolution_used_when_supplied(self, captured_xml):
        req = main.HeliosTriangulationRequest(scans=[
            _points_scan(
                [[0, 0, 0], [1, 1, 1], [2, 0, 1]],
                origin=[0, 0, 5],
                n_theta=33, n_phi=44,
                theta_min=15, theta_max=140, phi_min=5, phi_max=355,
            ),
        ])
        # The fake cloud reports zero triangles, so the run "fails"; this test
        # only cares about what geometry was fed to _load_triangulation_scan.
        main._do_helios_computation(req)
        si = captured_xml["scans_info"][0]
        # The supplied values are used verbatim — not the count-based guess.
        assert si["n_theta"] == 33 and si["n_phi"] == 44
        assert si["theta_min"] == 15 and si["theta_max"] == 140
        assert si["phi_min"] == 5 and si["phi_max"] == 355

    def test_resolution_falls_back_to_count_estimate(self, captured_xml):
        # No per-scan n_theta/n_phi → backend estimates from point count.
        pts = [[float(i), 0.0, 0.0] for i in range(400)]
        req = main.HeliosTriangulationRequest(scans=[_points_scan(pts, origin=[0, 0, 5])])
        main._do_helios_computation(req)
        si = captured_xml["scans_info"][0]
        assert si["n_theta"] >= 10 and si["n_phi"] >= 10
        # Falls back to request-level angles (defaults) when scan omits them.
        assert si["theta_min"] == req.theta_min
        assert si["phi_max"] == req.phi_max

    def test_no_grid_autocreates_single_cell_over_bbox_with_warning(self, captured_xml):
        pts = [[-1, -2, -3], [4, 5, 6]]
        req = main.HeliosTriangulationRequest(scans=[_points_scan(pts, origin=[0, 0, 5])])
        result = main._do_helios_computation(req)

        assert result["grid_warning"] is True
        assert "bounding box" in result["grid_message"]
        assert captured_xml["grid_nxyz"] == (1, 1, 1)
        # Center is the midpoint of the bbox; size encloses the full extent.
        cx, cy, cz = captured_xml["grid_center"]
        sx, sy, sz = captured_xml["grid_size"]
        assert cx == pytest.approx(1.5) and cy == pytest.approx(1.5) and cz == pytest.approx(1.5)
        assert sx >= 5.0 and sy >= 7.0 and sz >= 9.0  # padded extents

    def test_explicit_grid_is_used_verbatim(self, captured_xml):
        pts = [[0, 0, 0], [1, 1, 1]]
        req = main.HeliosTriangulationRequest(
            scans=[_points_scan(pts, origin=[0, 0, 5])],
            grid=main.HeliosGrid(center=[10, 20, 30], size=[2, 3, 4], nx=2, ny=2, nz=3),
        )
        result = main._do_helios_computation(req)

        assert result["grid_warning"] is False
        assert captured_xml["grid_center"] == [10, 20, 30]
        assert captured_xml["grid_size"] == [2, 3, 4]
        assert captured_xml["grid_nxyz"] == (2, 2, 3)
        assert captured_xml["grid_rotation_deg"] == 0.0  # default when absent

    def test_rotated_flat_grid_crops_to_the_rotated_box(self, captured_xml):
        # The pre-crop decides which points Helios ever sees. Along a 30-degree
        # row, a point inside the rotated grid must survive and a point inside
        # only the unrotated box must not.
        import numpy as np
        th = np.radians(30.0)
        inside = [8 * np.cos(th), 8 * np.sin(th), 1.0]
        outside = [8.0, 0.0, 1.0]
        req = main.HeliosTriangulationRequest(
            scans=[_points_scan([inside, outside], origin=[0, 0, 5])],
            grid=main.HeliosGrid(center=[0, 0, 1], size=[20, 2, 3], rotation=30.0),
        )
        main._do_helios_computation(req)
        xyz = np.asarray(captured_xml["scans_info"][0]["arrays"]["xyz"])
        np.testing.assert_allclose(xyz, [inside], atol=1e-9)

    def test_grid_rotation_is_passed_through(self, captured_xml):
        # Regression: HeliosGrid.rotation was dropped by the model, so a rotated
        # UI grid cropped its axis-aligned extent and leaked points past the
        # rotated walls. The rotation must reach _load_triangulation_scan.
        pts = [[0, 0, 0], [1, 1, 1]]
        req = main.HeliosTriangulationRequest(
            scans=[_points_scan(pts, origin=[0, 0, 5])],
            grid=main.HeliosGrid(center=[0, 0, 0], size=[4, 4, 3], rotation=61.0),
        )
        main._do_helios_computation(req)
        assert captured_xml["grid_rotation_deg"] == 61.0


class TestHeliosSnappedGridDropsOutOfGrid:
    """A snapped grid triangulates within the FLAT envelope (Helios <grid> can't
    undulate), so the result holds ground UNDER the lifted columns. The backend
    must bin against `bin_grid` (the snapped grid) and DROP the out-of-voxel
    triangles, so the returned mesh is only in-grid."""

    @pytest.fixture
    def stub_triangles(self, monkeypatch):
        """Stub pyhelios so the cloud emits fixed triangles, exercising the binning
        + drop after triangulation (the real path past getTriangleCount() > 0)."""
        import sys, types
        import numpy as np

        # Two triangles: one near z=0 (GROUND, under a lifted cell), one near z=2
        # (inside a cell lifted by +2). Each is a small triangle (T*9 flat floats).
        tris = np.array([
            # ground triangle (z≈0)
            [0.4, 0.4, 0.0, 0.6, 0.4, 0.0, 0.5, 0.6, 0.0],
            # lifted-cell triangle (z≈2)
            [0.4, 0.4, 2.0, 0.6, 0.4, 2.0, 0.5, 0.6, 2.0],
        ], dtype=np.float64)

        class _Cloud:
            def __enter__(self): return self
            def __exit__(self, *a): return False
            def disableMessages(self): pass
            def loadXML(self, p): pass
            def addScan(self, **k): return 0
            def setMaxHitPoints(self, n): pass
            def reserveHitPoints(self, n): pass
            def addHitPointsBulk(self, sid, xyz, **k): pass
            def addGrid(self, **k): pass
            def triangulateHitPoints(self, l, a): pass
            def getTriangleCount(self): return tris.shape[0]
            def getTriangulationStats(self):
                return {"candidates": tris.shape[0], "dropped_lmax": 0,
                        "dropped_aspect": 0, "dropped_degenerate": 0}
            def getTriangleVerticesAll(self):
                return tris.reshape(-1).copy(), None

        fake = types.ModuleType("pyhelios")
        fake.LiDARCloud = _Cloud
        fake.Context = _Cloud
        monkeypatch.setitem(sys.modules, "pyhelios", fake)

    def test_rotated_flat_grid_keeps_triangles_inside_the_rotated_box(self, monkeypatch):
        # One triangle 8 m along a 30-degree row (inside the rotated grid, outside
        # its unrotated box) and one 8 m along +x (the reverse). Binning against
        # the unrotated box kept the wrong one.
        import sys, types
        import numpy as np
        th = np.radians(30.0)
        a = np.array([8 * np.cos(th), 8 * np.sin(th), 1.0])
        b = np.array([8.0, 0.0, 1.0])
        tri = np.array([[-0.1, -0.1, 0.0], [0.1, -0.1, 0.0], [0.0, 0.1, 0.0]])
        tris = np.vstack([(tri + a).reshape(-1), (tri + b).reshape(-1)])

        class _Cloud:
            def __enter__(self): return self
            def __exit__(self, *a): return False
            def disableMessages(self): pass
            def loadXML(self, p): pass
            def addScan(self, **k): return 0
            def setMaxHitPoints(self, n): pass
            def reserveHitPoints(self, n): pass
            def addHitPointsBulk(self, sid, xyz, **k): pass
            def addGrid(self, **k): pass
            def triangulateHitPoints(self, l, a): pass
            def getTriangleCount(self): return tris.shape[0]
            def getTriangulationStats(self):
                return {"candidates": tris.shape[0], "dropped_lmax": 0,
                        "dropped_aspect": 0, "dropped_degenerate": 0}
            def getTriangleVerticesAll(self):
                return tris.reshape(-1).copy(), None

        fake = types.ModuleType("pyhelios")
        fake.LiDARCloud = _Cloud
        fake.Context = _Cloud
        monkeypatch.setitem(sys.modules, "pyhelios", fake)
        req = main.HeliosTriangulationRequest(
            scans=[_points_scan([a.tolist()], origin=[0, 0, 5])],
            grid=main.HeliosGrid(center=[0, 0, 1], size=[20, 2, 3], rotation=30.0),
            lmax=1e9, max_aspect_ratio=1e9,
        )
        result = main._do_helios_computation(req)
        assert result["success"] is True, result.get("error")
        assert result["num_triangles"] == 1
        verts = np.asarray(result["vertices"])
        kept = np.asarray(result["triangles"])[0]
        np.testing.assert_allclose(verts[kept].mean(axis=0), (tri + a).mean(axis=0), atol=1e-6)

    def test_ground_under_lifted_column_is_dropped(self, stub_triangles):
        import numpy as np
        # 1x1x1 grid: base cell z∈[-0.5,0.5], lifted by +2 → cell z∈[1.5,2.5].
        # `grid` = flat envelope (covers z 0..2.5); `bin_grid` = snapped grid.
        env = main.HeliosGrid(center=[0.5, 0.5, 1.0], size=[2.0, 2.0, 3.0], nx=1, ny=1, nz=1)
        snap = main.HeliosGrid(center=[0.5, 0.5, 0.0], size=[2.0, 2.0, 1.0],
                               nx=1, ny=1, nz=1, column_offsets=[2.0])
        req = main.HeliosTriangulationRequest(
            scans=[_points_scan([[0, 0, 0]], origin=[0, 0, 5])],
            grid=env, bin_grid=snap, lmax=1e9, max_aspect_ratio=1e9,
        )
        result = main._do_helios_computation(req)
        assert result["success"] is True, result.get("error")
        # Only the lifted-cell triangle survives; the ground triangle is dropped.
        assert result["num_triangles"] == 1
        cids = np.asarray(result["triangle_cell_ids"])
        assert cids.tolist() == [0]   # the one survivor is in cell 0
        # The surviving triangle is the z≈2 one (centroid z ~ 2.0).
        verts = np.asarray(result["vertices"])
        tri = np.asarray(result["triangles"])[0]
        assert abs(verts[tri].mean(axis=0)[2] - 2.0) < 1e-6


# ---------------------------------------------------------------------------
# End-to-end reproduction of the C++ lidar self-test, against real pyhelios.
# ---------------------------------------------------------------------------

@pytest.mark.skipif(
    not all(os.path.isfile(os.path.join(_SPHERE_DIR, f"sphere_scan{i}.xyz"))
            for i in range(4)),
    reason="sphere fixture data not present")
class TestSphereReproduction:
    """Mirror the C++ 'LiDAR Single Voxel Sphere Test', which loads four
    100x200 scans of a unit sphere and triangulates to ~383 primitives. We feed
    the same data through the real triangulation path (no pyhelios stub) and
    expect the same count via the auto-fit single-cell grid."""

    def _request(self, grid=None):
        scans = [
            main.HeliosScanEntry(
                file_path=os.path.join(_SPHERE_DIR, f"sphere_scan{i}.xyz"),
                ascii_format=_SPHERE_FMT, origin=list(o),
                n_theta=100, n_phi=200,
                theta_min=0, theta_max=180, phi_min=0, phi_max=360)
            for i, o in enumerate(_SPHERE_ORIGINS)
        ]
        return main.HeliosTriangulationRequest(
            scans=scans, lmax=0.5, max_aspect_ratio=5, grid=grid)

    def test_autogrid_reproduces_cpp_triangle_count(self):
        pytest.importorskip("pyhelios")
        result = main._do_helios_computation(self._request())
        assert result["success"] is True, result.get("error")
        assert result["grid_warning"] is True
        # C++ reference: 383 primitives. Allow a small band for platform variance.
        assert 340 <= result["num_triangles"] <= 430

    def test_triangle_scan_ids_cover_all_four_scans(self):
        pytest.importorskip("pyhelios")
        result = main._do_helios_computation(self._request())
        ids = result["triangle_scan_ids"]
        # One id per triangle, aligned with the triangle list.
        assert len(ids) == len(result["triangles"]) == result["num_triangles"]
        # Every id refers to a real scan, and all four scans contribute
        # (per-scan triangulation tags each triangle with its origin scan).
        assert all(0 <= i < 4 for i in ids)
        assert set(ids) == {0, 1, 2, 3}

    def test_triangle_cell_ids_align_and_route_to_grid(self):
        pytest.importorskip("pyhelios")
        # A 2x2x2 grid spanning the sphere: triangle centroids should spread
        # across more than one cell, and every id must be a valid cell index
        # (0..7) or -1, aligned 1:1 with the triangle list.
        grid = main.HeliosGrid(center=[0, 0, 0.5], size=[3, 3, 3], nx=2, ny=2, nz=2)
        result = main._do_helios_computation(self._request(grid=grid))
        assert result["success"] is True, result.get("error")
        cell_ids = result["triangle_cell_ids"]
        assert len(cell_ids) == result["num_triangles"]
        assert all(i == -1 or 0 <= i < 8 for i in cell_ids)
        # The sphere is not confined to a single octant — multiple cells get hits.
        assert len({i for i in cell_ids if i >= 0}) > 1

    def test_small_grid_crops_points_before_triangulating(self):
        """A grid covering only part of the sphere must confine the mesh to the
        grid AND not waste work triangulating the out-of-grid footprint. Points
        are cropped to the voxel volume BEFORE Helios runs, so (a) every returned
        vertex lies inside the grid box and (b) `candidate_count` equals the
        returned triangle count — the out-of-grid points produced no candidates at
        all. Before the pre-crop, Helios triangulated the whole sphere and the
        out-of-grid triangles inflated `candidate_count` above `num_triangles`,
        only to be dropped afterward by a per-triangle centroid test."""
        pytest.importorskip("pyhelios")
        # Half-sphere grid: x in [0,1.2], spanning the +x hemisphere only. The
        # -x hemisphere's points must be cropped away before triangulation.
        cx, hx = 0.6, 0.6
        grid = main.HeliosGrid(center=[cx, 0.0, 0.5], size=[2 * hx, 2.4, 2.4],
                               nx=1, ny=1, nz=1)
        result = main._do_helios_computation(self._request(grid=grid))
        assert result["success"] is True, result.get("error")
        assert result["num_triangles"] > 0

        verts = np.asarray(result["vertices"], dtype=float)
        tris = np.asarray(result["triangles"], dtype=int)
        used = verts[tris.reshape(-1)]
        # (a) Confinement: every vertex of every returned triangle is inside the
        # grid box (a tiny epsilon absorbs the 5-dp dedup rounding). No triangle
        # straddles the voxel wall — the whole point of cropping points, not
        # centroids.
        eps = 1e-3
        assert used[:, 0].min() >= cx - hx - eps, used[:, 0].min()
        assert used[:, 0].max() <= cx + hx + eps, used[:, 0].max()

        # (b) No wasted candidates: the returned set is small (well under the
        # payload cap), so candidate_count reflects exactly the in-grid triangles.
        # Equality proves the out-of-grid points were never triangulated.
        assert result["candidate_count"] == result["num_triangles"], (
            result["candidate_count"], result["num_triangles"])

    def test_frontend_filter_reproduces_cpp_kept_set(self):
        """The interactive front-end filter (lib/heliosFilter.ts) must reproduce
        the C++ triangulateHitPoints output. The backend no longer sends
        per-triangle metrics — the front-end recomputes max-edge / aspect from the
        returned geometry (computeHeliosMetrics) and applies the keep rule. We
        mirror that here: run unfiltered (every candidate), recompute the metrics
        from the returned vertices, apply the keep rule at lmax=0.1 / aspect=5,
        and require the same triangle set as a direct C++ run at those values."""
        pytest.importorskip("pyhelios")
        lmax, aspect = 0.1, 5.0

        base = self._request()
        full = main._do_helios_computation(
            base.model_copy(update={"lmax": 1.0e9, "max_aspect_ratio": 1.0e9}))
        filtered = main._do_helios_computation(
            base.model_copy(update={"lmax": lmax, "max_aspect_ratio": aspect}))
        assert full["success"] and filtered["success"]

        def canon(verts, tris):
            """Multiset of triangles as sorted, rounded vertex-coordinate tuples,
            so two runs with different vertex dedup/order compare equal."""
            c = Counter()
            for a, b, cc in tris:
                tri = tuple(sorted(
                    tuple(round(verts[i][k], 4) for k in range(3)) for i in (a, b, cc)))
                c[tri] += 1
            return c

        def edge(verts, i, j):
            return sum((verts[i][k] - verts[j][k]) ** 2 for k in range(3)) ** 0.5

        # Recompute metrics from geometry (as computeHeliosMetrics does) and apply
        # the keep rule: KEEP iff maxEdge <= lmax && maxEdge/minEdge <= aspect.
        fv, ft = full["vertices"], full["triangles"]
        py_kept = Counter()
        for a, b, cc in ft:
            e = [edge(fv, a, b), edge(fv, b, cc), edge(fv, a, cc)]
            mx, mn = max(e), min(e)
            asp = mx / mn if mn > 0 else 1e9
            if mx <= lmax and asp <= aspect:
                tri = tuple(sorted(
                    tuple(round(fv[i][k], 4) for k in range(3)) for i in (a, b, cc)))
                py_kept[tri] += 1

        cpp_kept = canon(filtered["vertices"], filtered["triangles"])

        # Equivalence modulo the 5-dp vertex dedup + float32/float64 differences,
        # which can flip a vanishing number of triangles right at the Lmax boundary.
        tol = max(8, round(0.02 * full["num_triangles"]))
        sym_diff = sum((py_kept - cpp_kept).values()) + sum((cpp_kept - py_kept).values())
        assert sym_diff <= tol, (
            f"front-end filter diverged from C++ on {sym_diff} triangles "
            f"(py kept {sum(py_kept.values())}, C++ kept {filtered['num_triangles']})")
        assert abs(sum(py_kept.values()) - filtered["num_triangles"]) <= tol

        # The filter genuinely dropped triangles at this Lmax (exercises the logic).
        kept = sum(py_kept.values())
        assert full["num_triangles"] - kept > 0
        assert kept > 0


# ---------------------------------------------------------------------------
# Triangulation filter diagnostics (the candidate / dropped breakdown)
# ---------------------------------------------------------------------------

class TestTriangulationZeroMessage:
    """Pure-function: the 0-triangle explanation derived from the breakdown."""

    def test_no_candidates_blames_data(self):
        diag = {"candidates": 0, "kept": 0, "dropped_lmax": 0,
                "dropped_aspect": 0, "dropped_degenerate": 0}
        msg = main._triangulation_zero_message(diag, 0.05, 4.0)
        assert "no candidate triangles" in msg

    def test_all_dropped_by_lmax_blames_lmax(self):
        diag = {"candidates": 244, "kept": 0, "dropped_lmax": 244,
                "dropped_aspect": 0, "dropped_degenerate": 0}
        msg = main._triangulation_zero_message(diag, 0.01, 4.0)
        assert "Lmax" in msg and "0.01" in msg
        assert "244" in msg

    def test_mostly_aspect_blames_aspect(self):
        diag = {"candidates": 100, "kept": 0, "dropped_lmax": 10,
                "dropped_aspect": 90, "dropped_degenerate": 0}
        msg = main._triangulation_zero_message(diag, 0.5, 4.0)
        assert "aspect" in msg.lower() and "4" in msg


class TestTriangulationQualityWarning:
    """Pure-function: warn when a mesh formed but almost nothing was filtered."""

    def test_warns_when_under_one_percent_filtered(self):
        diag = {"candidates": 1000, "kept": 995, "dropped_lmax": 3,
                "dropped_aspect": 2, "dropped_degenerate": 0}
        warn = main._triangulation_quality_warning(diag)
        assert warn is not None and "bridge" in warn

    def test_no_warning_when_healthy_fraction_filtered(self):
        diag = {"candidates": 1000, "kept": 500, "dropped_lmax": 400,
                "dropped_aspect": 100, "dropped_degenerate": 0}
        assert main._triangulation_quality_warning(diag) is None

    def test_no_warning_when_nothing_kept(self):
        # A genuine zero is handled by the zero-message path, not this one.
        diag = {"candidates": 100, "kept": 0, "dropped_lmax": 100,
                "dropped_aspect": 0, "dropped_degenerate": 0}
        assert main._triangulation_quality_warning(diag) is None


class TestDiagnosticsEndToEnd(TestSphereReproduction):
    """Real pyhelios: the breakdown must reconcile and drive the right verdict."""

    def test_success_diagnostics_reconcile(self):
        pytest.importorskip("pyhelios")
        result = main._do_helios_computation(self._request())
        assert result["success"] is True, result.get("error")
        d = result["diagnostics"]
        # candidates == kept + every drop bucket (single-reason attribution).
        assert d["candidates"] == (
            d["kept"] + d["dropped_lmax"] + d["dropped_aspect"]
            + d["dropped_degenerate"])
        assert d["kept"] == result["num_triangles"]
        assert d["candidates"] > 0

    def test_too_small_lmax_reports_failure_with_lmax_blame(self):
        pytest.importorskip("pyhelios")
        # The coarse sphere scans (~mm-cm spacing) at Lmax=0.001 m (1 mm) leave
        # every candidate over-length: 0 triangles, all dropped by Lmax.
        req = self._request()
        req.lmax = 0.001
        result = main._do_helios_computation(req)
        assert result["success"] is False
        assert result["num_triangles"] == 0
        d = result["diagnostics"]
        assert d["candidates"] > 0          # data DID form candidates...
        assert d["kept"] == 0               # ...but none survived...
        assert d["dropped_lmax"] > 0        # ...because of Lmax.
        assert d["candidates"] == (
            d["kept"] + d["dropped_lmax"] + d["dropped_aspect"]
            + d["dropped_degenerate"])
        assert "Lmax" in result["error"]


class TestTriangulationStaleSession:
    """A stale `session_id` must fail, not silently triangulate the source file.

    The session branch here gates on `session_id in _cloud_sessions`, so before
    this fix a stale id simply fell through to the `elif scan_entry.file_path`
    branch and meshed the pre-edit file — an unedited cloud reported as success.
    The explicit stale-session error existed but only fired when NO file_path was
    sent, which is precisely the case the renderer never produced.
    """

    def test_stale_session_with_file_path_errors(self, tmp_path):
        f = tmp_path / "scan.xyz"
        f.write_text("0.1 0.1 0.5\n-0.1 0.0 0.6\n0.2 -0.1 0.4\n")
        req = main.HeliosTriangulationRequest(scans=[
            main.HeliosScanEntry(session_id="gone-after-restart",
                                 file_path=str(f), ascii_format="x y z",
                                 origin=[0, 0, 5]),
        ])
        res = main._do_helios_computation(req)
        assert res["success"] is False
        assert "gone-after-restart" in res["error"]
        assert "Re-import" in res["error"]

    def test_riproject_directory_source_errors_on_the_session(self, tmp_path):
        # The .riproject case: source path is a DIRECTORY (provenance only), so
        # the old fall-through produced a misleading file-level failure.
        proj = tmp_path / "2018-02-23.002.riproject"
        proj.mkdir()
        req = main.HeliosTriangulationRequest(scans=[
            main.HeliosScanEntry(session_id="gone-after-restart",
                                 file_path=str(proj), origin=[0, 0, 5]),
        ])
        res = main._do_helios_computation(req)
        assert res["success"] is False
        assert "Scan file not found" not in res["error"]
        assert "gone-after-restart" in res["error"]

    def test_file_backed_scan_with_no_session_is_unaffected(self, tmp_path, captured_xml):
        # Control: no session_id at all → the file source is still legitimate.
        f = tmp_path / "scan.xyz"
        f.write_text("0.1 0.1 0.5\n-0.1 0.0 0.6\n0.2 -0.1 0.4\n")
        req = main.HeliosTriangulationRequest(scans=[
            main.HeliosScanEntry(file_path=str(f), ascii_format="x y z",
                                 origin=[0, 0, 5]),
        ])
        main._do_helios_computation(req)
        assert captured_xml["scans_info"][0]["filepath"] == str(f)
        # An ASCII file stays with Helios's own loader, never the in-RAM path.
        assert captured_xml["scans_info"][0]["arrays"] is None


# ---------------------------------------------------------------------------
# In-RAM ingest: no text file between the points and Helios.
# ---------------------------------------------------------------------------

def _wavy_scan(n=120, origin=(0.0, 0.0, 1.5)):
    """A wavy surface 5-7 m out, sampled on an n x n angular grid."""
    th = np.radians(np.linspace(60, 120, n))
    ph = np.radians(np.linspace(0, 90, n))
    T, P = np.meshgrid(th, ph, indexing="ij")
    r = 6 + np.sin(T * 9) * np.cos(P * 7)
    d = np.stack([np.sin(T) * np.sin(P), np.sin(T) * np.cos(P), np.cos(T)], -1)
    return (np.asarray(origin) + r[..., None] * d).reshape(-1, 3), d.reshape(-1, 3)


class TestInMemoryIngest:
    def test_inline_points_never_touch_a_text_file(self, captured_xml, monkeypatch):
        def no_text(*a, **k):
            raise AssertionError("inline points were written to a text file")
        monkeypatch.setattr(np, "savetxt", no_text)
        monkeypatch.setattr(main, "_read_file_all_columns", no_text)
        pts = [[0.0, 0.0, 0.0], [1.0, 1.0, 1.0], [2.0, 0.0, 1.0], [9.0, 9.0, 9.0]]
        req = main.HeliosTriangulationRequest(
            scans=[_points_scan(pts, origin=[0, 0, 5])],
            grid=main.HeliosGrid(center=[1, 0.5, 0.5], size=[3, 3, 3]),
        )
        main._do_helios_computation(req)
        si = captured_xml["scans_info"][0]
        assert si["filepath"] is None
        # The grid crop ran on the arrays: the point at (9,9,9) is outside.
        assert si["arrays"]["xyz"].tolist() == pts[:3]

    def test_grid_crop_keeps_data_columns_aligned(self, captured_xml, monkeypatch):
        """The multi-return columns ride along with xyz through the crop — a
        row-shifted target_index would make Helios read later returns as first."""
        xyz = np.array([[0.0, 0.0, 0.0], [9.0, 9.0, 9.0], [1.0, 1.0, 1.0],
                        [8.0, 8.0, 8.0], [2.0, 0.0, 1.0]])
        cols = {"target_index": np.array([0.0, 1.0, 0.0, 1.0, 0.0]),
                "target_count": np.array([2.0, 2.0, 1.0, 2.0, 1.0]),
                "timestamp": np.array([10.0, 10.0, 11.0, 12.0, 13.0])}
        monkeypatch.setattr(main, "_resolve_scan_session", lambda e, what: object())
        monkeypatch.setattr(main, "_session_hit_positions_for_triangulation",
                            lambda sid, frame_origin=None: xyz.copy())
        monkeypatch.setattr(main, "_session_multireturn_columns_for_triangulation",
                            lambda sid: cols)
        req = main.HeliosTriangulationRequest(
            scans=[main.HeliosScanEntry(session_id="s", origin=[0, 0, 5])],
            grid=main.HeliosGrid(center=[1, 0.5, 0.5], size=[3, 3, 3]),
        )
        main._do_helios_computation(req)
        a = captured_xml["scans_info"][0]["arrays"]
        assert a["labels"] == ["target_index", "target_count", "timestamp"]
        assert a["xyz"].tolist() == xyz[[0, 2, 4]].tolist()
        assert a["vals"].tolist() == [[0.0, 2.0, 10.0], [0.0, 1.0, 11.0], [0.0, 1.0, 13.0]]

    def test_scan_angles_reach_addscan_in_radians(self):
        """The XML took degrees; addScan takes radians."""
        calls = {}

        class _Recorder:
            def addScan(self, **kwargs):
                calls["scan"] = kwargs
                return 0
            def setMaxHitPoints(self, n): pass
            def reserveHitPoints(self, n): pass
            def addHitPointsBulk(self, sid, xyz, **kwargs): calls["hits"] = kwargs
            def addGrid(self, **kwargs): calls["grid"] = kwargs

        main._load_triangulation_scan(
            _Recorder(), "", {
                "arrays": {"xyz": np.zeros((2, 3)), "labels": [], "vals": None},
                "origin": [1, 2, 3], "n_theta": 33, "n_phi": 44,
                "theta_min": 30, "theta_max": 120, "phi_min": 0, "phi_max": 180},
            [0, 0, 0], [1, 1, 1], 2, 3, 4, grid_rotation_deg=61.0)
        assert calls["scan"]["theta_range"] == pytest.approx((np.pi / 6, 2 * np.pi / 3))
        assert calls["scan"]["phi_range"] == pytest.approx((0.0, np.pi))
        assert (calls["scan"]["Ntheta"], calls["scan"]["Nphi"]) == (33, 44)
        # None: Helios derives each direction from the origin, as its loader does.
        assert calls["hits"]["dir_spherical"] is None
        assert calls["grid"]["ndiv"] == [2, 3, 4]
        assert calls["grid"]["rotation"] == 61.0

    @pytest.mark.parametrize("grid", [
        None,
        dict(center=[4.0, 4.0, 1.5], size=[3.0, 3.0, 4.0], n=(2, 2, 2), rot=30.0),
    ])
    @pytest.mark.parametrize("multi", [False, True])
    def test_matches_the_text_file_path_it_replaced(self, tmp_path, grid, multi):
        """Same points through Helios's ASCII loader and through the bulk FFI
        give the same mesh: same candidates, same triangle count, same
        triangles. Covers the derived hit directions, a rotated multi-cell
        grid (addGrid takes degrees), and the multi-return first-return
        filter. The mesh does not depend on the scan's angular range, so that
        is pinned separately above."""
        pytest.importorskip("pyhelios")
        from pyhelios import LiDARCloud
        origin = [0.0, 0.0, 1.5]
        xyz, d = _wavy_scan()
        labels, vals = [], None
        if multi:
            n = xyz.shape[0]
            second = np.arange(n) % 3 == 0
            ts = 345678901.0 + np.arange(n) * 1e-5
            xyz = np.vstack([xyz, xyz[second] + 0.5 * d[second]])
            labels = ["target_index", "target_count", "timestamp"]
            vals = np.column_stack([
                np.r_[np.zeros(n), np.ones(second.sum())],
                np.r_[np.where(second, 2.0, 1.0), np.full(second.sum(), 2.0)],
                np.r_[ts, ts[second]]])
        if grid is None:
            lo, hi = xyz.min(0), xyz.max(0)
            g = (((lo + hi) / 2).tolist(), ((hi - lo) * 1.1).tolist(), 1, 1, 1)
            rot = 0.0
        else:
            g = (grid["center"], grid["size"], *grid["n"])
            rot = grid["rot"]
        base = dict(origin=origin, n_theta=120, n_phi=120,
                    theta_min=60, theta_max=120, phi_min=0, phi_max=90)

        def run(scan_info):
            cloud = LiDARCloud()
            cloud.disableMessages()
            main._load_triangulation_scan(cloud, str(tmp_path), scan_info, *g,
                                          grid_rotation_deg=rot)
            cloud.triangulateHitPoints(0.5, 5.0)
            flat, _ = cloud.getTriangleVerticesAll()
            return (cloud.isMultiReturnData(), cloud.getTriangulationStats()["candidates"],
                    np.asarray(flat, dtype=np.float64).reshape(-1, 9))

        text_file = tmp_path / "scan.txt"
        np.savetxt(text_file, xyz if vals is None else np.column_stack([xyz, vals]),
                   fmt="%.10g")
        text = run({**base, "filepath": str(text_file), "arrays": None,
                    "ascii_format": " ".join(["x", "y", "z"] + labels)})
        ram = run({**base, "filepath": None, "ascii_format": "",
                   "arrays": {"xyz": xyz, "labels": labels, "vals": vals}})

        assert ram[0] is multi and text[0] is multi
        assert ram[1] == text[1] > 1000
        assert ram[2].shape == text[2].shape and ram[2].shape[0] > 1000
        # Triangle for triangle, in order. The ASCII loader reads coordinates
        # as float32 and the bulk path keeps float64, so a handful of
        # near-cocircular quads take the other diagonal; everything else is
        # the same triangle, and the surface area agrees.
        same = np.all(np.abs(ram[2] - text[2]) < 2e-5, axis=1)
        assert same.mean() > 0.999

        def area(t):
            a, b, c = t[:, 0:3], t[:, 3:6], t[:, 6:9]
            return 0.5 * np.linalg.norm(np.cross(b - a, c - a), axis=1).sum()
        assert area(ram[2]) == pytest.approx(area(text[2]), rel=1e-5)


class TestWorldShiftedTriangulation:
    """A georeferenced cloud must triangulate exactly like the same cloud near
    the origin. Helios stores hits and vertices as float32, which at a UTM
    northing (~4.2e6 m) resolves only 0.5 m, so geometry handed over in world
    coordinates was snapped onto a lattice coarser than the sphere itself. The
    triangulation now runs in a local frame and adds the offset back in float64.
    """

    SHIFT = np.array([512_345.0, 4_271_234.0, 87.0])

    def _rows(self, i):
        return np.loadtxt(os.path.join(_SPHERE_DIR, f"sphere_scan{i}.xyz"))

    def _inline_request(self, shift):
        scans = []
        for i, o in enumerate(_SPHERE_ORIGINS):
            xyz = self._rows(i)[:, 2:5] + shift
            scans.append(main.HeliosScanEntry(
                points=xyz.tolist(), origin=list(np.asarray(o) + shift),
                n_theta=100, n_phi=200,
                theta_min=0, theta_max=180, phi_min=0, phi_max=360))
        return main.HeliosTriangulationRequest(scans=scans, lmax=0.5, max_aspect_ratio=5)

    def _file_request(self, shift, tmp_path, grid=None):
        scans = []
        for i, o in enumerate(_SPHERE_ORIGINS):
            rows = self._rows(i)
            rows[:, 2:5] += shift
            f = tmp_path / f"shifted{i}.xyz"
            np.savetxt(f, rows, fmt="%.6f")
            scans.append(main.HeliosScanEntry(
                file_path=str(f), ascii_format=_SPHERE_FMT,
                origin=list(np.asarray(o) + shift),
                n_theta=100, n_phi=200,
                theta_min=0, theta_max=180, phi_min=0, phi_max=360))
        return main.HeliosTriangulationRequest(
            scans=scans, lmax=0.5, max_aspect_ratio=5, grid=grid)

    def _assert_same_mesh(self, near, far):
        assert near["success"] is True, near.get("error")
        assert far["success"] is True, far.get("error")
        assert far["num_triangles"] == near["num_triangles"]
        assert far["surface_area"] == pytest.approx(near["surface_area"], rel=1e-4)
        # Same vertices, once the shift is taken back off (float64 throughout).
        a = np.sort(np.asarray(near["vertices"]), axis=0)
        b = np.sort(np.asarray(far["vertices"]) - self.SHIFT, axis=0)
        np.testing.assert_allclose(b, a, atol=1e-4)

    def test_inline_points_at_utm_magnitude(self):
        pytest.importorskip("pyhelios")
        self._assert_same_mesh(
            main._do_helios_computation(self._inline_request(np.zeros(3))),
            main._do_helios_computation(self._inline_request(self.SHIFT)))

    def test_ascii_file_at_utm_magnitude(self, tmp_path):
        pytest.importorskip("pyhelios")
        (tmp_path / "near").mkdir()
        (tmp_path / "far").mkdir()
        self._assert_same_mesh(
            main._do_helios_computation(self._file_request(np.zeros(3), tmp_path / "near")),
            main._do_helios_computation(self._file_request(self.SHIFT, tmp_path / "far")))

    def test_ascii_file_with_grid_at_utm_magnitude(self, tmp_path):
        pytest.importorskip("pyhelios")
        (tmp_path / "near").mkdir()
        (tmp_path / "far").mkdir()
        near_grid = main.HeliosGrid(center=[0, 0, 0.5], size=[3, 3, 3], nx=2, ny=2, nz=2)
        far_grid = main.HeliosGrid(center=list(np.array([0, 0, 0.5]) + self.SHIFT),
                                   size=[3, 3, 3], nx=2, ny=2, nz=2)
        near = main._do_helios_computation(self._file_request(np.zeros(3), tmp_path / "near", near_grid))
        far = main._do_helios_computation(self._file_request(self.SHIFT, tmp_path / "far", far_grid))
        self._assert_same_mesh(near, far)
        assert list(far["triangle_cell_ids"]) == list(near["triangle_cell_ids"])

    def test_local_origin_is_zero_for_small_coordinates(self):
        assert not np.any(main._helios_local_origin([12.5, -40.0, 3.0]))
        np.testing.assert_array_equal(
            main._helios_local_origin([512_345.7, 4_271_234.2, 87.9]),
            [512_345.0, 4_271_234.0, 87.0])

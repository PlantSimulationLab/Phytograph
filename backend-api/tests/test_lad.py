"""Tests for the leaf area density (LAD) endpoint plumbing in main.py.

Two layers:
- Request-shaping / validation tests that stub pyhelios, so they run without a
  compiled native lib (grid-required, multi-return column validation).
- An end-to-end test against real pyhelios using a committed point-cloud fixture
  (a synthetic scan of the LAI=2 spherical leaf cube), adapted from the C++
  lidar self-test's "Single/Eight Voxel Isotropic Patches" cases. The C++ test
  asserts LAD within 2% and G(theta) within 5% of analytic truth; we loosen to
  ~12% because triangulating a discrete point cloud is noisier than the C++
  pure-synthetic G(theta), and the fixture uses a reduced angular resolution.
"""

import math
import os

import numpy as np
import pytest
from typing import Optional

import main

_FIXTURE_DIR = os.path.join(os.path.dirname(__file__), "fixtures", "lad-leafcube")
_FIXTURE_XYZ = os.path.join(_FIXTURE_DIR, "leafcube.xyz")
_FIXTURE_ORIGIN = [-5.0, 0.0, 0.5]

# Multi-return (full-waveform) fixture: same leaf cube, scanned with several rays
# per pulse, so most pulses produce multiple returns. Columns:
# x y z timestamp target_index target_count.
_MULTI_DIR = os.path.join(os.path.dirname(__file__), "fixtures", "lad-leafcube-multi")
_MULTI_XYZ = os.path.join(_MULTI_DIR, "leafcube_multi.xyz")
_MULTI_FORMAT = "x y z timestamp target_index target_count"


# ---------------------------------------------------------------------------
# Request-shaping / validation (pyhelios stubbed)
# ---------------------------------------------------------------------------

class _FakeCloud:
    """Records the call sequence; reports a couple of trivial cells so the
    handler returns success without a real native lib."""
    instances = []

    def __init__(self):
        self.calls = []
        self.gridcells = 1
        _FakeCloud.instances.append(self)

    def disableMessages(self):
        pass

    def loadXML(self, path):
        self.calls.append(("loadXML", path))

    def addScan(self, **kwargs):
        self.calls.append(("addScan", kwargs))
        return len([c for c in self.calls if c[0] == "addScan"]) - 1

    def addScanMoving(self, **kwargs):
        self.calls.append(("addScanMoving", kwargs))
        return self.addScan(**kwargs)

    def addHitPointsWithData(self, scanID, xyz, dirs, labels, vals):
        self.calls.append(("addHitPointsWithData", scanID, len(xyz), tuple(labels or [])))

    # The native bulk path the backend ingests through (helios-core v1.3.86).
    # Recorded in the same tuple shape as addHitPointsWithData above.
    def addHitPointsBulk(self, scanID, xyz, dir_spherical=None, labels=None, values=None):
        self.calls.append(("addHitPointsBulk", scanID, len(xyz), tuple(labels or [])))

    def setMaxHitPoints(self, max_hits):
        pass

    def reserveHitPoints(self, hit_count):
        self.calls.append(("reserveHitPoints", int(hit_count)))

    _triangulation_sink = None

    def setTriangulationSink(self, callback):
        self._triangulation_sink = callback

    # Keyword name mirrors the real LiDARCloud.addGrid EXACTLY (PyHelios master
    # calls it column_z_offsets; the Phytograph Helios branch it came from used
    # column_offsets). A stub that keeps the old spelling would swallow the
    # rename and keep passing while the shipped call raises TypeError.
    def addGrid(self, center, size, ndiv, rotation=0.0, column_z_offsets=None):
        column_offsets = column_z_offsets
        self.calls.append(("addGrid", tuple(center), tuple(size), tuple(ndiv), rotation,
                           tuple(column_offsets) if column_offsets is not None else None))
        # Mimic Helios's k-major (for k: for j: for i) cell ordering so the result
        # loop's `i % (nx*ny)` column mapping and the dropped-column filter can be
        # exercised against a multi-cell grid.
        self.gridcells = int(ndiv[0]) * int(ndiv[1]) * int(ndiv[2])
        self._ndiv = (int(ndiv[0]), int(ndiv[1]), int(ndiv[2]))
        self._column_offsets = list(column_offsets) if column_offsets is not None else None

    def triangulateHitPoints(self, lmax, aspect):
        self.calls.append(("triangulate", lmax, aspect))
        # A streaming sink receives the triangles and the cloud keeps none,
        # exactly as the native triangulation does.
        if self._triangulation_sink is not None:
            self._triangulation_sink(0, np.zeros((100, 9), np.float32), np.zeros((100, 2), np.int32))
            self._streamed = True

    # The streamed calls, recorded under the names of the stored ones they replace: what a
    # test checks (columns sent, G(theta) used, order of the steps) is the same for both.
    def triangulateHitPointsStreamed(self, sources, lmax, aspect):
        for source in sources:
            if source.count:
                source.read(0, source.count)
        self.triangulateHitPoints(lmax, aspect)

    def beginLeafArea(self, min_hits, element_width, Gtheta=None, ijk_min=None, ijk_max=None):
        self._inversion = (min_hits, element_width, Gtheta)

    def addLeafAreaChunk(self, scanID, xyz, labels=None, values=None):
        self.addHitPointsBulk(scanID, xyz, labels=labels, values=values)

    def endLeafAreaScan(self, scanID):
        pass

    def finishLeafArea(self):
        self.calculateLeafArea(None, *self._inversion)

    def cancelLeafArea(self):
        self.calls.append(("cancelLeafArea",))

    def getTriangleCount(self):
        return 0 if getattr(self, "_streamed", False) else 100

    def gapfillMisses(self):
        self.calls.append(("gapfill",))
        # Simulate Helios tagging synthesized misses with gapfillMisses_code=1.0
        # on top of the original hits (code 0.0). Two recovered misses here.
        self._gapfill_codes = [0.0, 0.0, 1.0, 1.0]

    def getHitDataAll(self, label):
        if label == "gapfillMisses_code":
            return getattr(self, "_gapfill_codes", [])
        return []

    # What getCroppedReturnStats() reports after the inversion. A test sets the
    # class attribute; None means "nothing inferred" (all zeros).
    cropped_stats = None

    def calculateLeafArea(self, ctx, min_hits, element_width=None, Gtheta=None):
        # Uncertainty is always on now: _do_lad_computation passes element_width.
        # Gtheta is supplied only on the moving-platform (beam-based) path.
        self.calls.append(("calculateLeafArea", min_hits, element_width, Gtheta))

    def getCroppedReturnStats(self):
        zeros = {"beams_with_hidden_returns": 0, "hidden_before": 0, "hidden_after": 0,
                 "hidden_ambiguous": 0, "beams_ambiguous": 0, "standins_ignored": 0}
        return dict(zeros, **(_FakeCloud.cropped_stats or {}))

    def getGridCellCount(self):
        return self.gridcells

    def getCellCenter(self, i):
        # Single-cell default keeps the legacy stub behavior. For a multi-cell grid
        # (terrain tests) reconstruct the unrotated lattice center + per-column
        # offset, mirroring the real LiDARcloud::addGrid arithmetic, so tests can
        # assert the reported z tracks the DEM.
        ndiv = getattr(self, "_ndiv", (1, 1, 1))
        nx, ny, nz = ndiv
        if nx * ny * nz <= 1:
            return main_vec(0.0, 0.0, 0.5)
        k = i // (nx * ny)
        rem = i % (nx * ny)
        j = rem // nx
        ii = rem % nx
        # grid center [0,0,*], size [nx,ny,nz] => unit cells; lattice z origin at 0.
        z = 0.5 + k * 1.0
        off = (self._column_offsets[rem] if getattr(self, "_column_offsets", None) else 0.0)
        return main_vec(-0.5 * nx + ii + 0.5, -0.5 * ny + j + 0.5, z + off)

    # The production code reads UNROTATED lattice centers (helios-core >= v1.3.84 bakes
    # the azimuthal rotation into getCellCenter(); the binning here inverse-rotates the
    # POINTS instead). This stub only ever models the un-rotated lattice, so the two
    # accessors coincide — the alias keeps the fake in step with the real API surface.
    def getCellCenterUnrotated(self, i):
        return self.getCellCenter(i)

    def getCellSize(self, i):
        return main_vec(1.0, 1.0, 1.0)

    def getCellLeafArea(self, i):
        return 2.0

    def getCellLeafAreaDensity(self, i):
        return 2.0

    def getCellGtheta(self, i):
        return 0.5

    # --- Pimont (2018) uncertainty getters (stubbed) ---
    def getCellLADVariance(self, i):
        return 0.04          # std 0.2

    def getCellBeamCount(self, i):
        return 1000

    def getCellRelativeDensityIndex(self, i):
        return 0.6

    def getCellMeanPathLength(self, i):
        return 0.8

    def getCellLeafAreaConfidenceInterval(self, i, conf):
        return (True, 1.8, 2.2)

    def getGroupLADConfidenceInterval(self, indices, conf):
        return (True, 2.0, 1.9, 2.1)


class _FakeSource:
    def __init__(self, count, labels, read):
        self.count, self.labels, self.read = count, labels, read


class _FakeContext:
    def __enter__(self):
        return self

    def __exit__(self, *a):
        return False


class _Vec:
    def __init__(self, x, y, z):
        self.x, self.y, self.z = x, y, z


def main_vec(x, y, z):
    return _Vec(x, y, z)


@pytest.fixture
def stub_pyhelios(monkeypatch):
    """Stub the pyhelios import inside _do_lad_computation."""
    import sys
    import types
    _FakeCloud.instances = []
    _FakeCloud.cropped_stats = None
    fake = types.ModuleType("pyhelios")
    fake.LiDARCloud = _FakeCloud
    fake.Context = _FakeContext
    fake.ScanReturnSource = _FakeSource
    monkeypatch.setitem(sys.modules, "pyhelios", fake)
    return _FakeCloud


def _single_return_request(tmp_path, **grid_over):
    # Carries an explicit is_miss column (one flagged miss) so the cloud has the
    # transmitted-beam population calculateLeafArea() now requires — no gapfill
    # needed, so this still exercises the single-return (no-gapfill) sequence.
    f = tmp_path / "scan.xyz"
    f.write_text("0.1 0.1 0.5 0\n-0.1 0.0 0.6 0\n0.2 -0.1 0.4 0\n9.0 9.0 9.0 1\n")
    grid = main.HeliosGrid(center=[0, 0, 0.5], size=[1, 1, 1], **(
        {"nx": 1, "ny": 1, "nz": 1} | grid_over))
    scan = main.HeliosScanEntry(file_path=str(f), ascii_format="x y z is_miss",
                                origin=[0, 0, 5], return_type="single")
    return main.LADComputeRequest(scans=[scan], grid=grid, lmax=0.1,
                                  max_aspect_ratio=4.0, min_voxel_hits=1)


class TestLADRequestShaping:
    def test_single_return_runs_the_expected_sequence(self, tmp_path, stub_pyhelios):
        result = main._do_lad_computation(_single_return_request(tmp_path))
        assert result["success"] is True
        assert result["return_mode"] == "single"
        assert result["is_multi_return"] is False
        assert len(result["cells"]) == 1
        cell = result["cells"][0]
        assert cell["lad"] == pytest.approx(2.0)
        assert cell["gtheta"] == pytest.approx(0.5)

        cloud = stub_pyhelios.instances[-1]
        names = [c[0] for c in cloud.calls]
        # Single-return must NOT gapfill, and must triangulate before LAD.
        assert "gapfill" not in names
        assert names.index("triangulate") < names.index("calculateLeafArea")

    def test_grid_is_required(self, tmp_path, stub_pyhelios):
        # A request with grid=None is rejected by Pydantic, but a direct call
        # with the field cleared exercises the guard in _do_lad_computation.
        req = _single_return_request(tmp_path)
        object.__setattr__(req, "grid", None)
        result = main._do_lad_computation(req)
        assert result["success"] is False
        assert "grid is required" in result["error"].lower() or "voxel grid" in result["error"].lower()

    def test_multi_return_without_columns_falls_back_then_fails_no_misses(self, tmp_path, stub_pyhelios):
        # Multi-return claimed but the file is plain XYZ: it falls back to single
        # (warning), but plain XYZ also carries no misses, so the inversion can't
        # run — the backend reports the clear no-misses error.
        f = tmp_path / "scan.xyz"
        f.write_text("0.1 0.1 0.5\n0.0 0.0 0.6\n")
        scan = main.HeliosScanEntry(
            file_path=str(f), ascii_format="x y z",  # lacks timestamp/target_*
            origin=[0, 0, 5], return_type="multi")
        req = main.LADComputeRequest(
            scans=[scan],
            grid=main.HeliosGrid(center=[0, 0, 0.5], size=[1, 1, 1], nx=1, ny=1, nz=1),
            lmax=0.1, max_aspect_ratio=4.0, min_voxel_hits=1)
        result = main._do_lad_computation(req)

        assert result["success"] is False
        assert "miss" in result["error"].lower()
        # The multi-return fallback warning is still surfaced alongside the error.
        assert any("multi-return" in w for w in result["warnings"])
        cloud = stub_pyhelios.instances[-1]
        assert "gapfill" not in [c[0] for c in cloud.calls]
        assert "calculateLeafArea" not in [c[0] for c in cloud.calls]

    def test_multi_return_with_timestamp_but_no_misses_now_errors(self, tmp_path, stub_pyhelios):
        # LAD no longer gapfills silently. A multi-return scan that carries a
        # timestamp but no miss points must be backfilled FIRST (the explicit
        # Backfill Misses step); fed straight to LAD it errors actionably.
        f = tmp_path / "scan.xyz"
        f.write_text("0.1 0.1 0.5 1.0 0 1\n0.0 0.0 0.6 1.0 0 1\n")
        fmt = "x y z timestamp target_index target_count"
        scan = main.HeliosScanEntry(
            file_path=str(f), ascii_format=fmt, origin=[0, 0, 5], return_type="multi")
        req = main.LADComputeRequest(
            scans=[scan],
            grid=main.HeliosGrid(center=[0, 0, 0.5], size=[1, 1, 1], nx=1, ny=1, nz=1),
            lmax=0.1, max_aspect_ratio=4.0, min_voxel_hits=1)
        result = main._do_lad_computation(req)

        assert result["success"] is False
        assert "miss" in result["error"].lower()
        assert "backfill" in result["error"].lower()
        cloud = stub_pyhelios.instances[-1]
        names = [c[0] for c in cloud.calls]
        # No silent gapfill, and the inversion is never attempted.
        assert "gapfill" not in names
        assert "calculateLeafArea" not in names

    def test_single_return_with_timestamp_but_no_misses_now_errors(self, tmp_path, stub_pyhelios):
        # Same contract for single-return: a timestamp alone is not misses. LAD
        # directs the user to Backfill Misses rather than recovering them inline.
        f = tmp_path / "scan.xyz"
        f.write_text("0.1 0.1 0.5 1.0\n0.0 0.0 0.6 2.0\n0.2 -0.1 0.4 3.0\n")
        scan = main.HeliosScanEntry(
            file_path=str(f), ascii_format="x y z timestamp",
            origin=[0, 0, 5], return_type="single")
        req = main.LADComputeRequest(
            scans=[scan],
            grid=main.HeliosGrid(center=[0, 0, 0.5], size=[1, 1, 1], nx=1, ny=1, nz=1),
            lmax=0.1, max_aspect_ratio=4.0, min_voxel_hits=1)
        result = main._do_lad_computation(req)

        assert result["success"] is False
        assert "miss" in result["error"].lower()
        assert "backfill" in result["error"].lower()
        cloud = stub_pyhelios.instances[-1]
        assert "gapfill" not in [c[0] for c in cloud.calls]
        assert "calculateLeafArea" not in [c[0] for c in cloud.calls]

    def test_no_misses_no_timestamp_fails_clearly(self, tmp_path, stub_pyhelios):
        # Neither miss points nor a timestamp: can't account for transmitted beams,
        # so the inversion has no valid denominator. calculateLeafArea() fail-fasts
        # on this upstream; the backend detects it first and returns a clear,
        # actionable error (no gapfill, no calculateLeafArea call).
        f = tmp_path / "scan.xyz"
        f.write_text("0.1 0.1 0.5\n0.0 0.0 0.6\n0.2 -0.1 0.4\n")
        scan = main.HeliosScanEntry(
            file_path=str(f), ascii_format="x y z",
            origin=[0, 0, 5], return_type="single")
        req = main.LADComputeRequest(
            scans=[scan],
            grid=main.HeliosGrid(center=[0, 0, 0.5], size=[1, 1, 1], nx=1, ny=1, nz=1),
            lmax=0.1, max_aspect_ratio=4.0, min_voxel_hits=1)
        result = main._do_lad_computation(req)

        assert result["success"] is False
        assert "miss" in result["error"].lower()
        cloud = stub_pyhelios.instances[-1]
        # Neither gapfill nor the inversion should have been attempted.
        assert "gapfill" not in [c[0] for c in cloud.calls]
        assert "calculateLeafArea" not in [c[0] for c in cloud.calls]

    def test_existing_misses_skip_gapfill(self, tmp_path, stub_pyhelios):
        # A scan that already carries miss points (is_miss=1) must NOT be
        # gapfilled — that would synthesize duplicates on top of real misses.
        f = tmp_path / "scan.xyz"
        # x y z timestamp is_miss — one row flagged as an existing miss.
        f.write_text("0.1 0.1 0.5 1.0 0\n0.0 0.0 0.6 2.0 0\n9.0 9.0 9.0 3.0 1\n")
        scan = main.HeliosScanEntry(
            file_path=str(f), ascii_format="x y z timestamp is_miss",
            origin=[0, 0, 5], return_type="single")
        req = main.LADComputeRequest(
            scans=[scan],
            grid=main.HeliosGrid(center=[0, 0, 0.5], size=[1, 1, 1], nx=1, ny=1, nz=1),
            lmax=0.1, max_aspect_ratio=4.0, min_voxel_hits=1)
        result = main._do_lad_computation(req)

        assert result["success"] is True
        cloud = stub_pyhelios.instances[-1]
        assert "gapfill" not in [c[0] for c in cloud.calls]
        assert result["had_miss_points"] is True
        # Not the "no misses / no timestamp" warning — misses ARE present.
        assert not any("likely to be inaccurate" in w for w in result["warnings"])

    def test_ambiguous_cropped_returns_warn(self, tmp_path, stub_pyhelios):
        # The inversion reports returns it could not place (removed from BETWEEN
        # two surviving returns, i.e. inside the grid). That is a bias the user
        # must hear about; the tally rides the result too.
        stub_pyhelios.cropped_stats = {
            "beams_with_hidden_returns": 5, "hidden_before": 1, "hidden_after": 7,
            "hidden_ambiguous": 3, "beams_ambiguous": 2, "standins_ignored": 0}
        result = main._do_lad_computation(_single_return_request(tmp_path))

        assert result["success"] is True
        assert result["cropped_returns"] == {
            "beams_with_hidden_returns": 5, "hidden_before": 1, "hidden_after": 7,
            "hidden_ambiguous": 3, "beams_ambiguous": 2, "standins_ignored": 0}
        amb = [w for w in result["warnings"] if "cannot be placed" in w]
        assert len(amb) == 1
        assert "2 pulses" in amb[0] and "3 returns" in amb[0]
        # One message per inversion: the ambiguity warning supersedes the
        # "recovered beyond the grid" note.
        assert not any("counted them as transmitted" in w for w in result["warnings"])

    def test_beyond_grid_recovery_is_reported(self, tmp_path, stub_pyhelios):
        # A cloud cropped to the grid: returns placed beyond it were counted as
        # transmitted. Reported so the user knows the inversion relied on the
        # count, but not as a problem.
        stub_pyhelios.cropped_stats = {"beams_with_hidden_returns": 4, "hidden_after": 9}
        result = main._do_lad_computation(_single_return_request(tmp_path))

        assert result["success"] is True
        note = [w for w in result["warnings"] if "counted them as transmitted" in w]
        assert len(note) == 1
        assert "4 pulses" in note[0] and "9 of those" in note[0]
        assert not any("cannot be placed" in w for w in result["warnings"])

    def test_complete_pulses_say_nothing(self, tmp_path, stub_pyhelios):
        result = main._do_lad_computation(_single_return_request(tmp_path))
        assert result["success"] is True
        assert result["cropped_returns"]["beams_with_hidden_returns"] == 0
        assert not any("transmitted" in w or "cannot be placed" in w
                       for w in result["warnings"])

    def test_native_lib_without_tally_still_inverts(self, tmp_path, stub_pyhelios, monkeypatch):
        # An older bundle has no getCroppedReturnStats: the inversion runs and the
        # field is None rather than the request failing.
        monkeypatch.delattr(_FakeCloud, "getCroppedReturnStats")
        result = main._do_lad_computation(_single_return_request(tmp_path))
        assert result["success"] is True
        assert result["cropped_returns"] is None

    @staticmethod
    def _session_with_deletions(session_id, deleted_rows):
        # Three hits inside the 1 m grid box at (0,0,0.5), one hit outside it,
        # and one sky miss. `deleted_rows` picks which rows are deleted.
        positions = np.array([
            [0.1, 0.1, 0.5], [-0.1, 0.0, 0.6], [0.2, -0.1, 0.4],   # inside grid
            [2.0, 2.0, 2.0],                                       # outside grid
            [9.0, 9.0, 9.0],                                       # miss
        ], dtype=np.float64)
        deleted = np.zeros(len(positions), dtype=bool)
        deleted[list(deleted_rows)] = True
        sess = main.CloudSession(
            session_id=session_id, source_path="/nonexistent.xyz", ascii_format="x y z is_miss",
            column_plan=None, positions=positions, colors=None, intensity=None,
            extras={"is_miss": np.array([0, 0, 0, 0, 1], dtype=np.float32)},
            extra_dims_meta=[{"slug": "is_miss", "label": "is_miss"}],
            deleted=deleted, deleted_history=[], octree_cache_id=None, created_at=0.0)
        with main._cloud_session_lock:
            main._cloud_sessions[session_id] = sess
        return sess

    def _session_request(self, session_id):
        scan = main.HeliosScanEntry(session_id=session_id, origin=[0, 0, 5], return_type="single")
        return main.LADComputeRequest(
            scans=[scan],
            grid=main.HeliosGrid(center=[0, 0, 0.5], size=[1, 1, 1], nx=1, ny=1, nz=1),
            lmax=0.1, max_aspect_ratio=4.0, min_voxel_hits=1)

    def test_deleted_points_inside_grid_warn(self, stub_pyhelios):
        # One hit deleted INSIDE the grid box (plus one outside, which is fine).
        # The inference can only place removed returns before or beyond the
        # grid, so this deletion biases the voxels around it — say so, with the
        # count of the offending points only.
        self._session_with_deletions("lad-del-in", deleted_rows=[1, 3])
        try:
            result = main._do_lad_computation(self._session_request("lad-del-in"))
        finally:
            main._cloud_sessions.pop("lad-del-in", None)
        assert result["success"] is True, result.get("error")
        w = [x for x in result["warnings"] if "deleted points inside the voxel grid" in x]
        assert len(w) == 1
        assert "1 deleted" in w[0]

    def test_session_arrays_are_gathered_outside_the_global_lock(self, stub_pyhelios, monkeypatch):
        """The per-return gather, directions and label columns once ran
        inside `_cloud_session_lock`, stalling every request on every cloud for
        a large scan. They now run on a snapshot with the lock released."""
        seen = []

        class Watched(main._LadScanReader):
            def _chunks(self):
                seen.append(main._cloud_session_lock.locked())
                return super()._chunks()

        monkeypatch.setattr(main, "_LadScanReader", Watched)
        self._session_with_deletions("lad-lock", deleted_rows=[3])
        try:
            result = main._do_lad_computation(self._session_request("lad-lock"))
        finally:
            main._cloud_sessions.pop("lad-lock", None)
        assert result["success"] is True, result.get("error")
        assert seen == [False]

    def test_deleted_points_outside_grid_do_not_warn(self, stub_pyhelios):
        # Cropping to the grid is the case the inference handles exactly.
        self._session_with_deletions("lad-del-out", deleted_rows=[3])
        try:
            result = main._do_lad_computation(self._session_request("lad-del-out"))
        finally:
            main._cloud_sessions.pop("lad-del-out", None)
        assert result["success"] is True, result.get("error")
        assert not any("deleted points inside the voxel grid" in x for x in result["warnings"])

    def test_deleted_points_inside_rotated_grid_use_the_rotated_box(self, stub_pyhelios):
        # A point at (0.6, 0, 0.5) is outside an axis-aligned 1 m box but inside
        # the same box rotated 45 degrees (its x-extent reaches 0.707).
        positions = np.array([[0.1, 0.1, 0.5], [0.6, 0.0, 0.5], [9.0, 9.0, 9.0]])
        sess = main.CloudSession(
            session_id="lad-del-rot", source_path="/nonexistent.xyz", ascii_format="x y z is_miss",
            column_plan=None, positions=positions, colors=None, intensity=None,
            extras={"is_miss": np.array([0, 0, 1], dtype=np.float32)},
            extra_dims_meta=[{"slug": "is_miss", "label": "is_miss"}],
            deleted=np.array([False, True, False]), deleted_history=[],
            octree_cache_id=None, created_at=0.0)
        axis = main.HeliosGrid(center=[0, 0, 0.5], size=[1, 1, 1], nx=1, ny=1, nz=1)
        rot = main.HeliosGrid(center=[0, 0, 0.5], size=[1, 1, 1], nx=1, ny=1, nz=1, rotation=45.0)
        assert main._count_deleted_inside_grid(sess, axis) == 0
        assert main._count_deleted_inside_grid(sess, rot) == 1

    def test_stale_session_never_falls_back_to_file(self, tmp_path, stub_pyhelios):
        # A stale session id (backend restarted since import) must FAIL, even
        # though the scan also carries a source file. The file predates every
        # edit and every import-wizard choice (column roles, dropped columns,
        # global shift), so inverting it would report a confident LAD for a
        # cloud the user never saw — silently wrong, which is worse than an
        # error. The old behavior was to fall back with a warning.
        f = tmp_path / "scan.xyz"
        f.write_text("0.1 0.1 0.5 0\n-0.1 0.0 0.6 0\n0.2 -0.1 0.4 0\n9.0 9.0 9.0 1\n")
        scan = main.HeliosScanEntry(
            session_id="does-not-exist", file_path=str(f),
            ascii_format="x y z is_miss",
            origin=[0, 0, 5], return_type="single")
        req = main.LADComputeRequest(
            scans=[scan],
            grid=main.HeliosGrid(center=[0, 0, 0.5], size=[1, 1, 1], nx=1, ny=1, nz=1),
            lmax=0.1, max_aspect_ratio=4.0, min_voxel_hits=1)
        result = main._do_lad_computation(req)

        assert result["success"] is False
        err = result.get("error") or ""
        # Names the real cause and the real remedy — not "Scan file not found".
        assert "does-not-exist" in err
        assert "Re-import" in err

    def test_stale_session_may_read_file_with_explicit_opt_in(self, tmp_path, stub_pyhelios):
        # The escape hatch (`allow_file_source`) exists for files that are NOT
        # live clouds — unit tests driving the loaders, external files. The app
        # never sets it; without it the entry above fails.
        f = tmp_path / "scan.xyz"
        f.write_text("0.1 0.1 0.5 0\n-0.1 0.0 0.6 0\n0.2 -0.1 0.4 0\n9.0 9.0 9.0 1\n")
        scan = main.HeliosScanEntry(
            session_id="does-not-exist", file_path=str(f),
            ascii_format="x y z is_miss", allow_file_source=True,
            origin=[0, 0, 5], return_type="single")
        req = main.LADComputeRequest(
            scans=[scan],
            grid=main.HeliosGrid(center=[0, 0, 0.5], size=[1, 1, 1], nx=1, ny=1, nz=1),
            lmax=0.1, max_aspect_ratio=4.0, min_voxel_hits=1)
        result = main._do_lad_computation(req)

        assert result["success"] is True, result.get("error")

    def test_stale_session_without_file_errors_actionably(self, tmp_path, stub_pyhelios):
        # No fallback available: a clear, actionable error rather than a bare 404.
        scan = main.HeliosScanEntry(
            session_id="does-not-exist", origin=[0, 0, 5], return_type="single")
        req = main.LADComputeRequest(
            scans=[scan],
            grid=main.HeliosGrid(center=[0, 0, 0.5], size=[1, 1, 1], nx=1, ny=1, nz=1),
            lmax=0.1, max_aspect_ratio=4.0, min_voxel_hits=1)
        result = main._do_lad_computation(req)

        assert result["success"] is False
        assert "session not found" in result["error"].lower()
        assert "re-import" in result["error"].lower()


# ---------------------------------------------------------------------------
# Per-cell hit counting (pure numpy, no pyhelios)
# ---------------------------------------------------------------------------

class TestCountPointsPerCell:
    def test_bins_points_into_uniform_grid(self):
        # 2x1x1 grid spanning x in [-1,1], cells centered at -0.5 and +0.5.
        import numpy as np
        scan_xyz = [np.array([[-0.5, 0, 0], [-0.6, 0, 0], [0.5, 0, 0]], dtype=np.float64)]
        centers = [main_vec(-0.5, 0, 0), main_vec(0.5, 0, 0)]
        sizes = [main_vec(1, 1, 1), main_vec(1, 1, 1)]
        counts = main._count_points_per_cell(scan_xyz, centers, sizes)
        assert counts[0] == 2   # the two negative-x points
        assert counts[1] == 1   # the one positive-x point


# ---------------------------------------------------------------------------
# Pimont (2018) uncertainty wiring (stubbed pyhelios — deterministic shaping)
# ---------------------------------------------------------------------------

class TestLADUncertaintyShaping:
    def test_element_width_threaded_and_group_ci_returned(self, tmp_path, stub_pyhelios):
        req = _single_return_request(tmp_path)
        object.__setattr__(req, "element_width", 0.05)
        result = main._do_lad_computation(req)
        assert result["success"] is True

        # element_width reaches calculateLeafArea (now a 3-arg call) and is echoed.
        cloud = stub_pyhelios.instances[-1]
        la_call = next(c for c in cloud.calls if c[0] == "calculateLeafArea")
        assert la_call[2] == pytest.approx(0.05)
        assert result["element_width"] == pytest.approx(0.05)
        assert result["confidence_level"] == pytest.approx(0.95)

        # Per-cell uncertainty surfaced: variance 0.04 -> std 0.2; CI carried.
        cell = result["cells"][0]
        assert cell["lad_variance"] == pytest.approx(0.04)
        assert cell["lad_std"] == pytest.approx(0.2)
        assert cell["beam_count"] == 1000
        assert cell["relative_density_index"] == pytest.approx(0.6)
        assert cell["ci_valid"] is True
        assert cell["leaf_area_ci_lower"] == pytest.approx(1.8)
        assert cell["leaf_area_ci_upper"] == pytest.approx(2.2)

        # Group-scale CI: valid, with mean inside the bounds.
        assert result["group_ci_valid"] is True
        assert result["group_lad_ci_lower"] <= result["group_lad_mean"] <= result["group_lad_ci_upper"]

    def test_min_voxel_hits_none_floors_to_five_and_warns(self, tmp_path, stub_pyhelios):
        req = _single_return_request(tmp_path)
        object.__setattr__(req, "min_voxel_hits", None)
        result = main._do_lad_computation(req)
        assert result["success"] is True
        cloud = stub_pyhelios.instances[-1]
        la_call = next(c for c in cloud.calls if c[0] == "calculateLeafArea")
        assert la_call[1] == 5  # floored
        assert any("defaulted to 5" in w for w in result["warnings"])

    def test_response_model_serializes_without_nan(self, tmp_path, stub_pyhelios):
        # The success dict must round-trip through the Pydantic response model
        # (sentinels already mapped to None/JSON-safe values).
        result = main._do_lad_computation(_single_return_request(tmp_path))
        model = main.LADComputeResponse(**result)
        dumped = model.model_dump()
        assert dumped["element_width"] == pytest.approx(0.05)
        assert dumped["cells"][0]["lad_std"] == pytest.approx(0.2)


# ---------------------------------------------------------------------------
# End-to-end against real pyhelios + the committed leaf-cube fixture.
# ---------------------------------------------------------------------------

@pytest.mark.skipif(not os.path.isfile(_FIXTURE_XYZ),
                    reason="lad-leafcube fixture not present")
# ---------------------------------------------------------------------------
# Occlusion screening (Soma, Pimont & Dupuy 2021) + the fill
# ---------------------------------------------------------------------------

class TestOcclusionScreening:
    """Total probed path length (beam_count * mean_path_length) decides whether a
    voxel was adequately sampled. The stub reports 1000 beams x 0.8 m = 800 m."""

    def test_threshold_defaults_to_100x_voxel_side(self, tmp_path, stub_pyhelios):
        """The literature rule, not a fixed 30 m. A constant is not portable:
        total path length scales with voxel size and scan density."""
        result = main._do_lad_computation(_single_return_request(tmp_path))
        assert result["success"] is True
        # 1x1x1 m cell -> mean side 1.0 -> 100 m.
        assert result["occlusion_threshold_m"] == pytest.approx(100.0)
        # 800 m of probe length clears it.
        assert result["under_sampled_count"] == 0
        assert result["cells"][0]["under_sampled"] is False
        assert result["cells"][0]["path_length_total"] == pytest.approx(800.0)

    def test_threshold_scales_with_the_grid(self):
        """A 2x2x2 split of the same 1 m box gives 0.5 m cells -> a 50 m threshold,
        and 8x8x8 gives 0.125 m cells -> 12.5 m.

        Driven on the REAL path deliberately: the stub cloud hardcodes a 1 m
        getCellSize, so it is structurally incapable of exercising the scaling that
        is the whole point of a grid-derived default.
        """
        pytest.importorskip("pyhelios")
        for n, expected in ((2, 50.0), (8, 12.5)):
            result = main._do_lad_computation(self._leafcube_request(nx=n, ny=n, nz=n))
            assert result["success"] is True, result.get("error")
            assert result["occlusion_threshold_m"] == pytest.approx(expected), \
                f"nx={n} should resolve to {expected} m"

    @staticmethod
    def _leafcube_request(**grid_over):
        scan = main.HeliosScanEntry(
            file_path=_FIXTURE_XYZ, ascii_format="x y z is_miss",
            origin=_FIXTURE_ORIGIN,
            n_theta=2600, n_phi=5200, theta_min=0, theta_max=180,
            phi_min=0, phi_max=360, return_type="single")
        grid = main.HeliosGrid(center=[0, 0, 0.5], size=[1, 1, 1],
                               **({"nx": 1, "ny": 1, "nz": 1} | grid_over))
        return main.LADComputeRequest(scans=[scan], grid=grid, lmax=0.04,
                                      max_aspect_ratio=10, min_voxel_hits=1)

    def test_real_path_flags_the_under_probed_voxels(self):
        """On real output the flagged voxels are the badly-biased ones.

        The leafcube's truth is LAD 2.0. Its single side-scan probes every voxel
        fairly evenly (measured total path length 44-65 m at 0.125 m voxels), so the
        DEFAULT threshold correctly flags nothing there — asserting on the default
        would be a rubber stamp. An explicit 55 m splits that real distribution, and
        the flagged half must be the more biased one.
        """
        pytest.importorskip("pyhelios")
        import statistics
        req = self._leafcube_request(nx=8, ny=8, nz=8)
        object.__setattr__(req, "occlusion_threshold_m", 55.0)
        result = main._do_lad_computation(req)
        assert result["success"] is True, result.get("error")
        flagged, kept = [], []
        for c in result["cells"]:
            if c["lad"] <= 0:
                continue
            (flagged if c["under_sampled"] else kept).append(abs(c["lad"] - 2.0) / 2.0)
        assert flagged and kept, "the fixture must produce both populations"
        assert 0 < result["under_sampled_count"] < len(result["cells"])
        assert statistics.median(flagged) > statistics.median(kept), (
            f"flagged median err {statistics.median(flagged):.2f} should exceed "
            f"kept {statistics.median(kept):.2f}")
        # Per-layer counts cover every level and sum to the total.
        assert len(result["occluded_by_layer"]) == 8
        assert sum(result["occluded_by_layer"]) == result["under_sampled_count"]

    def test_real_path_kriging_fill_flags_and_separates_leaf_area(self):
        """The fill runs, marks what it touched, and never folds an interpolation
        into the measured total."""
        pytest.importorskip("pyhelios")
        req = self._leafcube_request(nx=8, ny=8, nz=8)
        object.__setattr__(req, "occlusion_threshold_m", 55.0)
        object.__setattr__(req, "fill_occluded", True)
        result = main._do_lad_computation(req)
        assert result["success"] is True, result.get("error")
        assert result["fill_method_used"] == "kriging"
        assert result["filled_count"] == result["under_sampled_count"] > 0
        filled = [c for c in result["cells"] if c["lad_filled"]]
        assert len(filled) == result["filled_count"]
        # Every filled voxel carries a finite, non-negative density.
        assert all(c["lad"] >= 0 and c["lad"] == c["lad"] for c in filled)
        # The interpolated area is reported apart from the measured total.
        assert result["filled_leaf_area"] > 0
        measured = sum(c["leaf_area"] for c in result["cells"]
                       if not c["under_sampled"])
        assert result["total_leaf_area"] == pytest.approx(measured, rel=1e-6)

    def test_explicit_threshold_is_used_verbatim(self, tmp_path, stub_pyhelios):
        """Typing the published 30 m must reproduce the paper exactly."""
        req = _single_return_request(tmp_path)
        object.__setattr__(req, "occlusion_threshold_m", 30.0)
        result = main._do_lad_computation(req)
        assert result["occlusion_threshold_m"] == pytest.approx(30.0)
        assert result["under_sampled_count"] == 0        # 800 m still clears it

    def test_voxel_below_the_threshold_is_flagged_and_excluded(self, tmp_path, stub_pyhelios):
        """The core behavior: an under-probed voxel is an ABSENCE of measurement,
        so it must not contribute leaf area to the total."""
        req = _single_return_request(tmp_path)
        object.__setattr__(req, "occlusion_threshold_m", 1000.0)   # above 800 m
        result = main._do_lad_computation(req)
        cell = result["cells"][0]
        assert cell["under_sampled"] is True
        assert result["under_sampled_count"] == 1
        assert result["occluded_by_layer"] == [1]
        # Excluded from the leaf-area total (it would otherwise add its 2.0 m^2).
        assert result["total_leaf_area"] == pytest.approx(0.0)
        # ...and from the group CI, whose premise is adequate sampling.
        assert result["group_ci_valid"] is False

    def test_min_voxel_hits_gated_voxel_is_under_sampled_not_a_measured_zero(
            self, tmp_path, stub_pyhelios):
        """REGRESSION for a real, long-lived defect.

        A voxel failing the min_voxel_hits gate is written by Helios as a hard
        leaf_area = 0 (NOT NaN), so it came back lad = 0.0 with lad_solved True — a
        CONFIDENT MEASURED ZERO. Every exporter's NoData rule, the occlusion counts
        and the summary's LAI therefore counted beam-starved voxels as real zeros,
        which is exactly the low bias lad_solved was introduced to prevent.

        Here the stub reports 1000 beams while min_voxel_hits is 5000, so the voxel
        is beam-starved and must be flagged even though its path length is large.
        """
        req = _single_return_request(tmp_path)
        object.__setattr__(req, "min_voxel_hits", 5000)
        result = main._do_lad_computation(req)
        cell = result["cells"][0]
        assert cell["beam_count"] == 1000            # fewer than min_voxel_hits
        assert cell["under_sampled"] is True, "beam-starved voxel must not read as measured"
        assert result["under_sampled_count"] == 1
        assert result["total_leaf_area"] == pytest.approx(0.0)

    def test_empty_air_outside_the_scan_is_not_occlusion(self):
        """REGRESSION: a voxel NO beam entered is outside the scan, not occluded.

        Grids are routinely drawn with headroom and margin around the canopy. Those
        cells are empty air the scanner never swept: they have beam_count 0 and hence
        zero probed path, which a naive `path < threshold` test flags as occluded.
        Doing so drowns the occlusion figure in geometry — measured on a 3 m box
        around the 1 m leafcube, 148 of 216 voxels flagged, of which only 4 were real
        occlusion and 144 were untouched margin.

        Such a voxel must keep its honest lad = 0 (nothing was intercepted along a
        path of zero length), which is what it reported before screening existed.
        """
        pytest.importorskip("pyhelios")
        # A 3 m box around the 1 m cube: mostly empty air the scan never reaches.
        scan = main.HeliosScanEntry(
            file_path=_FIXTURE_XYZ, ascii_format="x y z is_miss",
            origin=_FIXTURE_ORIGIN,
            n_theta=2600, n_phi=5200, theta_min=0, theta_max=180,
            phi_min=0, phi_max=360, return_type="single")
        result = main._do_lad_computation(main.LADComputeRequest(
            scans=[scan],
            grid=main.HeliosGrid(center=[0, 0, 0.5], size=[3, 3, 3],
                                 nx=6, ny=6, nz=6),
            lmax=0.04, max_aspect_ratio=10, min_voxel_hits=1))
        assert result["success"] is True, result.get("error")

        zero_beam = [c for c in result["cells"] if (c["beam_count"] or 0) == 0]
        assert zero_beam, "this grid must contain voxels no beam reached"
        # None of them may be called occluded, whatever the threshold.
        assert not any(c["under_sampled"] for c in zero_beam), (
            f"{sum(c['under_sampled'] for c in zero_beam)} untouched voxels were "
            "misreported as occluded")
        # And the headline figure stays interpretable rather than swamped by margin.
        assert result["under_sampled_count"] < len(result["cells"]) / 2

    def test_threshold_zero_disables_screening(self, tmp_path, stub_pyhelios):
        """0 means "screen nothing" — an explicit opt-out. It must not be confused
        with "unset" (which resolves the grid-derived default) nor flag every voxel."""
        req = _single_return_request(tmp_path)
        object.__setattr__(req, "occlusion_threshold_m", 0.0)
        result = main._do_lad_computation(req)
        assert result["occlusion_threshold_m"] == pytest.approx(0.0)
        assert result["under_sampled_count"] == 0
        assert result["cells"][0]["under_sampled"] is False

    def test_fill_is_off_by_default(self, tmp_path, stub_pyhelios):
        req = _single_return_request(tmp_path)
        object.__setattr__(req, "occlusion_threshold_m", 1000.0)
        result = main._do_lad_computation(req)
        assert result["filled_count"] == 0
        assert result["fill_method_used"] is None
        assert result["cells"][0]["lad_filled"] is False

    def test_fill_marks_voxels_and_keeps_them_out_of_the_measured_total(
            self, tmp_path, stub_pyhelios):
        """A filled voxel is an interpolation: flagged, and reported in
        filled_leaf_area rather than folded into total_leaf_area."""
        req = _single_return_request(tmp_path, nx=2, ny=2, nz=2)
        # Every voxel is identical in the stub, so flag them all and check the
        # bookkeeping: with no donors nothing can be filled.
        object.__setattr__(req, "occlusion_threshold_m", 1e9)
        object.__setattr__(req, "fill_occluded", True)
        result = main._do_lad_computation(req)
        assert result["under_sampled_count"] == 8
        assert result["filled_count"] == 0            # no donors => invent nothing
        assert result["fill_method_used"] == "none"
        assert result["total_leaf_area"] == pytest.approx(0.0)
        assert result["filled_leaf_area"] == pytest.approx(0.0)

    def test_occlusion_warning_is_reported(self, tmp_path, stub_pyhelios):
        req = _single_return_request(tmp_path)
        object.__setattr__(req, "occlusion_threshold_m", 1000.0)
        result = main._do_lad_computation(req)
        assert any("reported as occluded" in w for w in result["warnings"])

    def test_response_model_accepts_the_new_fields(self, tmp_path, stub_pyhelios):
        req = _single_return_request(tmp_path)
        object.__setattr__(req, "occlusion_threshold_m", 1000.0)
        result = main._do_lad_computation(req)
        model = main.LADComputeResponse(**result)     # must not raise
        assert model.under_sampled_count == 1
        assert model.cells[0].under_sampled is True
        assert model.cells[0].path_length_total == pytest.approx(800.0)


class TestPrescribedGthetaPerCellBranches:
    """`_prescribed_gtheta_per_cell` on fabricated scans (no pyhelios): the multi-return
    and moving-platform branches, which the end-to-end fixtures do not reach."""

    NDIV = (2, 1, 2)

    def _cells(self):
        # k-major, as Helios orders them: index = (k * ny + j) * nx + i.
        centers, sizes = [], []
        for k in range(2):
            for i in range(2):
                centers.append(_Vec(0.5 + i, 0.0, 0.5 + k))
                sizes.append(_Vec(1.0, 2.0, 1.0))
        return centers, sizes

    def _beams(self, n=3000, seed=2):
        rng = np.random.default_rng(seed)
        origin = np.array([-3.0, 0.2, 0.1])
        tgt = np.column_stack([rng.uniform(0, 2, n), rng.uniform(-1, 1, n), rng.uniform(0, 2, n)])
        u = (tgt - origin) / np.linalg.norm(tgt - origin, axis=1)[:, None]
        near = tgt                                              # a return inside the grid
        far = origin + ((4.0 - origin[0]) / u[:, 0])[:, None] * u  # one on a wall at x = 4
        return origin, near, far

    def _run(self, scans):
        import lad_gtheta
        centers, sizes = self._cells()
        g, levels, path = main._prescribed_gtheta_per_cell(
            scans, [lad_gtheta.dewit_table("planophile")], centers, sizes, 0.0, None, self.NDIV)
        return np.asarray(g), path

    def test_a_multi_return_pulse_is_marched_once_to_its_farthest_return(self):
        """Pulses with a return in the grid and one on a wall behind it give exactly the
        G of the wall returns alone: one line per pulse, to its last return."""
        origin, near, far = self._beams()
        n = len(near)
        ts = np.arange(n, dtype=float)
        rows = np.vstack([near, far])
        vals = np.column_stack([np.r_[ts, ts]])
        multi = {"origin": origin, "xyz": rows, "labels": ["timestamp"], "vals": vals,
                 "multi": True}
        single = {"origin": origin, "xyz": far, "labels": [], "vals": None, "multi": False}
        g_multi, p_multi = self._run([multi])
        g_single, p_single = self._run([single])
        np.testing.assert_allclose(p_multi, p_single, rtol=1e-12)
        np.testing.assert_allclose(g_multi, g_single, rtol=1e-12)
        # Marching every row instead would have counted the near segments twice.
        g_rows, _ = self._run([{**multi, "multi": False}])
        assert np.abs(g_rows - g_single).max() > 1e-4

    def test_per_row_origins_match_a_static_origin(self):
        """A moving scan's rows carry `origin_x/y/z`; set to the static origin, they
        must reproduce the static result."""
        origin, near, far = self._beams()
        static = {"origin": origin, "xyz": far, "labels": [], "vals": None, "multi": False}
        moving = {"origin": np.zeros(3), "xyz": far,
                  "labels": ["origin_x", "origin_y", "origin_z"],
                  "vals": np.tile(origin, (len(far), 1)), "multi": False}
        g_s, p_s = self._run([static])
        g_m, p_m = self._run([moving])
        np.testing.assert_allclose(p_m, p_s, rtol=1e-12)
        np.testing.assert_allclose(g_m, g_s, rtol=1e-12)

    def test_the_beam_cap_subsamples_without_starving_a_voxel(self, monkeypatch):
        """Capped far below the beam count, every voxel is still crossed and its G
        stays close to the uncapped one."""
        origin, near, far = self._beams(n=20000)
        scan = {"origin": origin, "xyz": far, "labels": [], "vals": None, "multi": False}
        g_all, _ = self._run([scan])
        monkeypatch.setattr(main, "_PRESCRIBED_G_MAX_BEAMS", 500)
        g_cap, p_cap = self._run([scan])
        assert np.all(p_cap > 0)
        np.testing.assert_allclose(g_cap, g_all, atol=5e-3)


class TestLeafCubeLAD:
    """Adapts the C++ 'LiDAR Single/Eight Voxel Isotropic Patches' tests. The
    fixture is a synthetic scan of the LAI=2 spherical leaf cube; the 1x1x1 m
    voxel at (0,0,0.5) has true LAD=2.0 m^2/m^3 and G(theta)=0.5."""

    def _request(self, nx=1, ny=1, nz=1):
        scan = main.HeliosScanEntry(
            file_path=_FIXTURE_XYZ, ascii_format="x y z is_miss",
            origin=_FIXTURE_ORIGIN,
            n_theta=2600, n_phi=5200, theta_min=0, theta_max=180,
            phi_min=0, phi_max=360, return_type="single")
        return main.LADComputeRequest(
            scans=[scan],
            grid=main.HeliosGrid(center=[0, 0, 0.5], size=[1, 1, 1], nx=nx, ny=ny, nz=nz),
            lmax=0.04, max_aspect_ratio=10, min_voxel_hits=1)

    def test_single_voxel_lad_near_two(self):
        pytest.importorskip("pyhelios")
        result = main._do_lad_computation(self._request())
        assert result["success"] is True, result.get("error")
        assert len(result["cells"]) == 1
        cell = result["cells"][0]
        # True LAD=2.0; point-cloud triangulation recovers it within ~12%.
        assert cell["lad"] == pytest.approx(2.0, rel=0.12)
        # Spherical leaf distribution → G(theta)=0.5, within ~12%.
        assert cell["gtheta"] == pytest.approx(0.5, rel=0.12)
        assert cell["hit_count"] > 0
        assert result["return_mode"] == "single"

    def test_uncertainty_reported_with_element_width(self):
        pytest.importorskip("pyhelios")
        result = main._do_lad_computation(self._request())
        assert result["success"] is True, result.get("error")
        # Uncertainty is on by default (element_width defaults to 0.05).
        assert result["element_width"] == pytest.approx(0.05)
        assert result["confidence_level"] == pytest.approx(0.95)
        cell = result["cells"][0]
        # A solved voxel reports a non-negative std and a real beam count.
        assert cell["lad_std"] is not None and cell["lad_std"] >= 0
        assert cell["beam_count"] is not None and cell["beam_count"] >= 0
        # Group-scale CI brackets its own mean when valid.
        if result["group_ci_valid"]:
            assert (result["group_lad_ci_lower"] <= result["group_lad_mean"]
                    <= result["group_lad_ci_upper"])

    def test_eight_voxel_rmse_against_truth(self):
        pytest.importorskip("pyhelios")
        result = main._do_lad_computation(self._request(nx=2, ny=2, nz=2))
        assert result["success"] is True, result.get("error")
        cells = result["cells"]
        assert len(cells) == 8
        # Every cell's LAD should be near 2.0 (the cube is uniform). The C++
        # synthetic test asserts RMSE < 0.06; point-cloud input is noisier, so
        # allow RMSE < 0.5 across the eight cells.
        rmse = math.sqrt(sum((c["lad"] - 2.0) ** 2 for c in cells) / len(cells))
        assert rmse < 0.5, f"per-cell LAD RMSE too high: {rmse}"

    # --- Direct G(theta) override (the third triangulation source) ------------

    def _request_spec(self, spec, nx=1, ny=1, nz=1):
        req = self._request(nx=nx, ny=ny, nz=nz)
        req.gtheta_spec = spec
        return req

    def test_constant_dewit_spherical_matches_triangulation(self):
        """A constant spherical-de-Wit override should reproduce the triangulated
        spherical result (G ~ 0.5, LAD ~ 2.0) — it routes through the scalar path
        and exercises NO triangulation."""
        pytest.importorskip("pyhelios")
        spec = main.GThetaOverrideSpec(
            spatial="constant",
            spec=main.GThetaValueSpec(kind="dewit", dewit="spherical"))
        result = main._do_lad_computation(self._request_spec(spec))
        assert result["success"] is True, result.get("error")
        # Constant mode does not produce a per-z profile.
        assert result.get("gtheta_profile") is None
        cell = result["cells"][0]
        assert cell["gtheta"] == pytest.approx(0.5, abs=1e-2)
        # The supplied-G(theta) beam path recovers the true LAD=2.0 too.
        assert cell["lad"] == pytest.approx(2.0, rel=0.15)

    def test_constant_value_override_sets_cell_gtheta(self):
        pytest.importorskip("pyhelios")
        spec = main.GThetaOverrideSpec(
            spatial="constant",
            spec=main.GThetaValueSpec(kind="constant", value=0.42))
        result = main._do_lad_computation(self._request_spec(spec))
        assert result["success"] is True, result.get("error")
        # Every solved cell gets exactly the supplied constant.
        assert result["cells"][0]["gtheta"] == pytest.approx(0.42, abs=1e-4)

    def test_profile_override_varies_gtheta_by_zlevel(self):
        """A vertical-profile override with a different constant per z-level must
        produce a z-varying gtheta_profile AND z-varying per-cell G(theta)."""
        pytest.importorskip("pyhelios")
        nz = 2
        spec = main.GThetaOverrideSpec(
            spatial="profile",
            profile=[
                main.GThetaValueSpec(kind="constant", value=0.30),  # lowest band
                main.GThetaValueSpec(kind="constant", value=0.70),  # upper band
            ])
        result = main._do_lad_computation(self._request_spec(spec, nz=nz))
        assert result["success"] is True, result.get("error")
        assert result["gtheta_profile"] == pytest.approx([0.30, 0.70], abs=1e-4)
        # Cells are k-major: index i -> z-level i // (nx*ny). With nx=ny=1, the
        # first cell is the lowest band, the second the upper band.
        cells = sorted(result["cells"], key=lambda c: c["center"][2])
        assert len(cells) == nz
        assert cells[0]["gtheta"] == pytest.approx(0.30, abs=1e-4)
        assert cells[1]["gtheta"] == pytest.approx(0.70, abs=1e-4)

    _SIDE_ORIGIN = (-3.0, -1.1, 0.0)

    def _side_scan(self, tmp_path, name, wall):
        """A fabricated single-return scan from (-3, -1.1, 0) of the grid x 0..2,
        y -1..1, z 0..2: a 2 x 1 x 2 grid whose layers the beams cross at very
        different zeniths (the bottom one near 90, the top one near 65). A beam
        that crosses the grid is intercepted somewhere along its chord with
        probability 0.35; otherwise it goes on as a miss 1 km out, or, with
        `wall`, every other one ends on a wall at x = 4, beyond the grid."""
        rng = np.random.default_rng(11)
        origin = np.array(self._SIDE_ORIGIN)
        zen = np.radians(np.linspace(55.0, 92.0, 120))
        az = np.radians(np.linspace(0.0, 40.0, 120))
        Z, A = np.meshgrid(zen, az, indexing="ij")
        u = np.column_stack([(np.sin(Z) * np.cos(A)).ravel(), (np.sin(Z) * np.sin(A)).ravel(),
                             np.cos(Z).ravel()])
        lo, hi = np.array([0.0, -1.0, 0.0]), np.array([2.0, 1.0, 2.0])
        with np.errstate(divide="ignore"):
            t1, t2 = (lo - origin) / u, (hi - origin) / u
        t_in = np.maximum(np.minimum(t1, t2).max(axis=1), 0)
        t_out = np.maximum(t1, t2).min(axis=1)
        crosses = t_out > t_in
        hit = crosses & (rng.random(len(u)) < 0.35)
        t_hit = t_in + rng.random(len(u)) * (t_out - t_in)
        rows = []
        n_wall = 0
        for i in range(len(u)):
            if hit[i]:
                rows.append([*(origin + t_hit[i] * u[i]), 0])
            elif wall and crosses[i] and (n_wall := n_wall + 1) % 2 == 0:
                rows.append([*(origin + ((4.0 - origin[0]) / u[i, 0]) * u[i]), 0])
            else:
                rows.append([*(origin + 1000.0 * u[i]), 1])
        path = tmp_path / f"{name}.xyz"
        np.savetxt(path, np.asarray(rows), fmt="%.6f %.6f %.6f %d")
        return main.HeliosScanEntry(
            file_path=str(path), ascii_format="x y z is_miss", origin=origin.tolist(),
            n_theta=120, n_phi=120, theta_min=55.0, theta_max=92.0,
            phi_min=0.0, phi_max=40.0, return_type="single")

    def test_prescribed_gtheta_is_per_voxel_and_ignores_the_background(self, tmp_path):
        """A prescribed distribution's G is each voxel's own: the mean of G over the
        beams that cross it, weighted by their path there, misses included.

        This reverses an earlier rule that pooled every HIT's zenith into one G for
        the whole grid (and excluded misses as "beams that met no leaf"). That rule
        made G depend on what lay behind the canopy: a beam that crossed the grid
        and struck a wall counted, the same beam going to the sky did not. On the
        benchmark's planophile box it moved the total from -0.5% (nothing behind)
        to -8.8% (ground behind). And one G for every voxel was wrong per layer
        (-8% to +10% on that box), since the beams cross each layer at a
        different angle.

        Planophile, deliberately: spherical G is 0.5 at every zenith, so a
        spherical fixture cannot see any of this.
        """
        pytest.importorskip("pyhelios")
        import lad_gtheta
        grid = main.HeliosGrid(center=[1.0, 0.0, 1.0], size=[2.0, 2.0, 2.0], nx=2, ny=1, nz=2)
        spec = main.GThetaOverrideSpec(
            spatial="constant", spec=main.GThetaValueSpec(kind="dewit", dewit="planophile"))
        got = {}
        for wall in (False, True):
            req = main.LADComputeRequest(
                scans=[self._side_scan(tmp_path, f"side_{wall}", wall)], grid=grid,
                lmax=0.04, max_aspect_ratio=10, min_voxel_hits=1, gtheta_spec=spec)
            res = main._do_lad_computation(req)
            assert res["success"] is True, res.get("error")
            assert len(res["cells"]) == 4
            got[wall] = {tuple(np.round(c["center"], 3)): c["gtheta"] for c in res["cells"]}
        # 1. The wall beyond the grid changes nothing.
        for k, g in got[False].items():
            assert got[True][k] == pytest.approx(g, abs=1e-6), (
                f"voxel {k}: G {got[True][k]} with a wall behind vs {g} without")
        # 2. Each voxel's G is its own: near G at the zenith from the scanner to
        #    its center (an independent geometric estimate), and the layers differ.
        table = lad_gtheta.dewit_table("planophile")
        for (x, y, z), g in got[False].items():
            d = np.array([x, y, z]) - np.array(self._SIDE_ORIGIN)
            zc = math.degrees(math.acos(abs(d[2]) / np.linalg.norm(d)))
            u = np.array([[math.sin(math.radians(zc)), 0.0, math.cos(math.radians(zc))]])
            lo_b, f = lad_gtheta._zenith_position(u)
            g_center = table[lo_b[0]] * (1 - f[0]) + table[lo_b[0] + 1] * f[0]
            assert g == pytest.approx(g_center, abs=0.02), (
                f"voxel {(x, y, z)}: G {g} vs {g_center} toward its center")
        bottom = [g for (x, y, z), g in got[False].items() if z < 1.0]
        top = [g for (x, y, z), g in got[False].items() if z > 1.0]
        assert min(top) - max(bottom) > 0.04, (bottom, top)

    def test_prescribed_gtheta_profile_echoes_each_levels_mean(self, tmp_path):
        """A profile of distributions: each level's voxels use their own spec, and
        `gtheta_profile` reports each level's path-weighted mean G."""
        pytest.importorskip("pyhelios")
        grid = main.HeliosGrid(center=[1.0, 0.0, 1.0], size=[2.0, 2.0, 2.0], nx=2, ny=1, nz=2)
        spec = main.GThetaOverrideSpec(spatial="profile", profile=[
            main.GThetaValueSpec(kind="dewit", dewit="planophile"),
            main.GThetaValueSpec(kind="constant", value=0.42)])
        req = main.LADComputeRequest(
            scans=[self._side_scan(tmp_path, "side_prof", False)], grid=grid,
            lmax=0.04, max_aspect_ratio=10, min_voxel_hits=1, gtheta_spec=spec)
        res = main._do_lad_computation(req)
        assert res["success"] is True, res.get("error")
        prof = res["gtheta_profile"]
        assert len(prof) == 2 and prof[1] == pytest.approx(0.42, abs=1e-9)
        cells = res["cells"]
        bottom = [c["gtheta"] for c in cells if c["center"][2] < 1.0]
        top = [c["gtheta"] for c in cells if c["center"][2] > 1.0]
        assert all(g == pytest.approx(0.42, abs=1e-6) for g in top)
        # Planophile under near-horizontal beams: G below spherical's 0.5. The near
        # and far voxels are crossed at different angles, so they differ (one G per
        # level would make them equal), and the level mean lies between them.
        assert max(bottom) < 0.5
        assert abs(bottom[0] - bottom[1]) > 0.004, bottom
        assert min(bottom) - 1e-9 <= prof[0] <= max(bottom) + 1e-9

    def test_profile_length_mismatch_errors(self):
        pytest.importorskip("pyhelios")
        spec = main.GThetaOverrideSpec(
            spatial="profile",
            profile=[main.GThetaValueSpec(kind="constant", value=0.5)])  # 1 != nz=3
        # The mismatch is caught and surfaced as a failed result (not a raw raise).
        result = main._do_lad_computation(self._request_spec(spec, nz=3))
        assert result["success"] is False
        assert "profile" in result["error"].lower()
        assert "3" in result["error"]


# ---------------------------------------------------------------------------
# Faithful port of the C++ "LiDAR Eight Voxel Isotropic Patches Test"
# (plugins/lidar/tests/selfTest.cpp), driven through our backend's
# _do_lad_computation instead of calling calculateLeafArea() on a syntheticScan
# cloud directly. This is the authoritative 2x2x2 oracle: the exact per-cell LAD
# is computed from the leaf-cube primitive areas, and we assert our backend path
# recovers it. We test BOTH the well-conditioned multi-return case (misses are
# recorded, so hits+misses share one raster) and the single-return case (Helios
# synthesizes the miss raster from Ntheta/Nphi), which is the regime the
# real-data sphere case fell over in.
# ---------------------------------------------------------------------------

_GEOM_XML = "plugins/lidar/xml/leaf_cube_LAI2_lw0_01_spherical.xml"
_HELIOS_CORE = os.path.abspath(os.path.join(
    os.path.dirname(__file__), "..", "..", "pyhelios", "helios-core"))


@pytest.mark.skipif(
    not os.path.isfile(os.path.join(_HELIOS_CORE, _GEOM_XML)),
    reason="leaf-cube geometry not present (helios-core submodule)")
class TestEightVoxelIsotropicPatches:
    """Mirror the C++ Eight Voxel Isotropic Patches test on a 2x2x2 grid, but feed
    the scan through the backend's inline-points path. Generates a fresh dense
    synthetic scan at test time (like the C++ test's syntheticScan) and asserts
    per-cell LAD against the exact primitive-derived truth."""

    # Resolution reduced from 10000x12000: the single-return path now records
    # misses (calculateLeafArea fail-fasts without them), which adds the missed-ray
    # population to the cloud. A coarser raster keeps the test fast; we relax the
    # correctness bounds accordingly and lean on the pyhelios/helios C++ tests for
    # exact-accuracy verification of the inversion itself.
    NTHETA, NPHI = 4000, 4800
    ORIGIN = [-5.0, 0.0, 0.5]
    GRID_CENTER = [0.0, 0.0, 0.5]
    GRID_SIZE = [1.0, 1.0, 1.0]

    def _exact_per_cell_lad(self, ctx, uuids, cloud):
        """Exact LAD per voxel = (primitive area assigned to that voxel) / voxel
        volume, binning each primitive by its first vertex like the C++ test."""
        gs = cloud.getCellSize(0)
        vol = gs.x * gs.y * gs.z
        lad_ex = [0.0] * 8
        for uuid in uuids:
            v = ctx.getPrimitiveVertices(uuid)[0]
            i = 1 if v.x > 0.0 else 0
            j = 1 if v.y > 0.0 else 0
            k = 1 if v.z > 0.5 else 0
            lad_ex[k * 4 + j * 2 + i] += ctx.getPrimitiveArea(uuid) / vol
        return lad_ex

    def _generate_scan(self, multi_return):
        """Return (points (N,3), scalar_columns|None, exact_lad[8]) for a fresh
        dense synthetic scan, generated from helios-core's working directory."""
        pytest.importorskip("pyhelios")
        import math
        from pyhelios import LiDARCloud, Context

        cwd = os.getcwd()
        os.chdir(_HELIOS_CORE)
        try:
            cloud = LiDARCloud()
            cloud.disableMessages()
            cloud.addScan(
                origin=self.ORIGIN, Ntheta=self.NTHETA, theta_range=(0.0, math.pi),
                Nphi=self.NPHI, phi_range=(0.0, 2 * math.pi),
                exit_diameter=(0.01 if multi_return else 0.0),
                beam_divergence=(0.0003 if multi_return else 0.0))
            cloud.addGrid(center=self.GRID_CENTER, size=self.GRID_SIZE, ndiv=[2, 2, 2])
            with Context() as ctx:
                # Seed the Context RNG so the multi-return scan is reproducible.
                # syntheticScan's beam-divergence / finite-aperture sub-ray sampling
                # draws from the Context RNG (LiDAR.cpp context->randu/randn), which
                # the Context otherwise seeds from wall-clock — making per-cell LAD
                # scatter run-to-run and the RMSE bound below an intermittent flake.
                # A fixed seed makes the scan deterministic; syntheticScan does not
                # reseed the Context, so this holds for the whole call.
                ctx.seedRandomGenerator(20240607)
                uuids = ctx.loadXML(_GEOM_XML, True)
                exact = self._exact_per_cell_lad(ctx, uuids, cloud)
                # Both paths record misses: calculateLeafArea() fail-fasts on a
                # cloud with no miss points (the transmission denominator). Helios
                # tags every hit with is_miss (0.0 return / 1.0 miss); forward it so
                # the backend sees has_misses=True and the inversion runs.
                if multi_return:
                    cloud.syntheticScan(ctx, rays_per_pulse=10,
                                        pulse_distance_threshold=0.02,
                                        record_misses=True)
                else:
                    cloud.syntheticScan(ctx, record_misses=True)
                positions, _ = cloud.getHitsXYZRGB()
                if multi_return:
                    cols = {c: cloud.getHitDataAll(c)
                            for c in ("timestamp", "target_index",
                                      "target_count", "is_miss")}
                else:
                    cols = {"is_miss": cloud.getHitDataAll("is_miss")}
        finally:
            os.chdir(cwd)

        xyz = np.array([[p.x, p.y, p.z] for p in positions], dtype=np.float64)
        return xyz, cols, exact

    def _run(self, xyz, cols, return_type, rotation=0.0):
        scan = main.HeliosScanEntry(
            points=xyz.tolist(),
            scalar_columns=cols,
            origin=self.ORIGIN, n_theta=self.NTHETA, n_phi=self.NPHI,
            theta_min=0, theta_max=180, phi_min=0, phi_max=360,
            return_type=return_type)
        req = main.LADComputeRequest(
            scans=[scan],
            grid=main.HeliosGrid(center=self.GRID_CENTER, size=self.GRID_SIZE,
                                 nx=2, ny=2, nz=2, rotation=rotation),
            lmax=0.04, max_aspect_ratio=10, min_voxel_hits=1)
        return main._do_lad_computation(req)

    def _rmse(self, cells, exact):
        # Map each result cell to the exact value by its (i,j,k) octant.
        per = []
        for c in cells:
            cx, cy, cz = c["center"]
            i = 1 if cx > 0.0 else 0
            j = 1 if cy > 0.0 else 0
            k = 1 if cz > 0.5 else 0
            per.append((c["lad"] - exact[k * 4 + j * 2 + i]) ** 2)
        return math.sqrt(sum(per) / len(per))

    def test_multireturn_recovers_exact_per_cell_lad(self):
        """Multi-return (misses recorded → consistent raster) must recover the
        exact per-cell LAD across all eight voxels."""
        xyz, cols, exact = self._generate_scan(multi_return=True)
        result = self._run(xyz, cols, "multi")
        assert result["success"] is True, result.get("error")
        assert result["return_mode"] == "multi"
        cells = result["cells"]
        assert len(cells) == 8
        # No cell may be a degenerate zero — every voxel of the uniform cube has
        # leaf area. (The sphere bug manifested as a whole layer pinned near 0.)
        # This is the deterministic regression guard; the RMSE bound below is
        # looser because the multi-return finite-beam scan samples randomly
        # (observed RMSE ~0.12-0.14 across runs, so 0.4 leaves tail headroom).
        assert all(c["lad"] > 0.5 for c in cells), \
            f"degenerate cell(s): {[round(c['lad'], 3) for c in cells]}"
        rmse = self._rmse(cells, exact)
        assert rmse < 0.4, f"per-cell LAD RMSE too high: {rmse} (exact {exact})"

    def test_singlereturn_recovers_per_cell_lad(self):
        """Single-return with recorded misses: every voxel of the uniform cube must
        recover a non-degenerate LAD across all eight cells — including the upper
        layer (the regime the real-data sphere case failed in, one z-layer pinned
        near zero). Coarser raster than the C++ test, so the RMSE bound is loose;
        the pyhelios/helios C++ tests verify exact-accuracy of the inversion."""
        xyz, cols, exact = self._generate_scan(multi_return=False)
        result = self._run(xyz, cols, "single")
        assert result["success"] is True, result.get("error")
        assert result["return_mode"] == "single"
        cells = result["cells"]
        assert len(cells) == 8
        assert all(c["lad"] > 0.5 for c in cells), \
            f"degenerate cell(s): {[round(c['lad'], 3) for c in cells]}"
        rmse = self._rmse(cells, exact)
        assert rmse < 0.5, f"per-cell LAD RMSE too high: {rmse} (exact {exact})"

    def test_rotated_grid_returns_unrotated_centers_and_echoes_rotation(self):
        """A rotated grid must (a) echo grid_rotation in the response, and (b) still
        return AXIS-ALIGNED cell centers — Helios stores the azimuthal rotation
        per-cell and does NOT bake it into getCellCenter. This is the invariant the
        renderer relies on: it rotates the centers about the grid center itself
        (Helios's own visualizer does the same). If Helios ever started returning
        pre-rotated centers, the renderer would double-rotate — this guards that."""
        xyz, cols, _ = self._generate_scan(multi_return=False)
        ROT = 37.0
        result = self._run(xyz, cols, "single", rotation=ROT)
        assert result["success"] is True, result.get("error")
        assert result["grid_rotation"] == pytest.approx(ROT)

        cells = result["cells"]
        assert len(cells) == 8
        # Every cell center is on the AXIS-ALIGNED 2x2x2 lattice about the grid
        # center: |x-gc| == |y-gc| == 0.25. A pre-rotated center would land off this
        # lattice (e.g. x-offset != +/-0.25). z is never rotated.
        gx, gy, _gz = self.GRID_CENTER
        for c in cells:
            cx, cy, _cz = c["center"]
            assert abs(abs(cx - gx) - 0.25) < 1e-3, f"x not on axis-aligned lattice: {cx}"
            assert abs(abs(cy - gy) - 0.25) < 1e-3, f"y not on axis-aligned lattice: {cy}"

        # And the rotation genuinely changed the physics: the per-cell LAD with a
        # 37deg grid differs from the unrotated grid (the beams cross different
        # rotated voxels), so this isn't a silently-ignored parameter.
        unrot = self._run(xyz, cols, "single", rotation=0.0)
        rot_lads = sorted(round(c["lad"], 4) for c in cells)
        unrot_lads = sorted(round(c["lad"], 4) for c in unrot["cells"])
        assert rot_lads != unrot_lads, "rotation did not affect the inversion"


# ---------------------------------------------------------------------------
# Multi-return (full-waveform) LAD against real pyhelios.
#
# These exercise the multi-return algorithm end to end: the per-pulse
# timestamp/target_index/target_count columns are present, so the backend detects
# multi-return, runs gapfillMisses(), and the equal-weighting inversion. Until
# the PyHelios fix for the loadXML stack-buffer overflow (commit "LiDAR: fix
# non-deterministic crash loading multi-return ASCII clouds"), this path crashed
# ~7/12 runs; the repeated-run test is the regression guard for that.
# ---------------------------------------------------------------------------

@pytest.mark.skipif(not os.path.isfile(_MULTI_XYZ),
                    reason="lad-leafcube-multi fixture not present")
class TestLeafCubeMultiReturnLAD:
    """The multi-return fixture is a full-waveform scan of the same LAI=2 leaf
    cube; the 1x1x1 m voxel still has true LAD=2.0 m^2/m^3 and G(theta)=0.5."""

    def _file_request(self):
        """Multi-return fed from a file path (the file-import path)."""
        scan = main.HeliosScanEntry(
            file_path=_MULTI_XYZ, ascii_format=_MULTI_FORMAT, origin=_FIXTURE_ORIGIN,
            n_theta=800, n_phi=1600, theta_min=0, theta_max=180,
            phi_min=0, phi_max=360, return_type="multi")
        return main.LADComputeRequest(
            scans=[scan],
            grid=main.HeliosGrid(center=[0, 0, 0.5], size=[1, 1, 1], nx=1, ny=1, nz=1),
            lmax=0.04, max_aspect_ratio=10, min_voxel_hits=1)

    def _synthetic_request(self):
        """Multi-return fed as inline points + scalar_columns (the synthetic /
        in-memory cloud path — no file, no session)."""
        d = np.loadtxt(_MULTI_XYZ)
        scan = main.HeliosScanEntry(
            points=d[:, :3].tolist(),
            scalar_columns={
                "timestamp": d[:, 3].tolist(),
                "target_index": d[:, 4].tolist(),
                "target_count": d[:, 5].tolist(),
            },
            origin=_FIXTURE_ORIGIN,
            n_theta=800, n_phi=1600, theta_min=0, theta_max=180,
            phi_min=0, phi_max=360, return_type="multi")
        return main.LADComputeRequest(
            scans=[scan],
            grid=main.HeliosGrid(center=[0, 0, 0.5], size=[1, 1, 1], nx=1, ny=1, nz=1),
            lmax=0.04, max_aspect_ratio=10, min_voxel_hits=1)

    def test_file_path_multireturn_without_misses_now_errors(self):
        # The multi-return fixture carries timestamp/target_* but NO recorded
        # misses. LAD no longer gapfills silently, and the file_path path has no
        # Backfill Misses step (that's session-only), so it must hard-fail with the
        # actionable no-misses error rather than auto-recovering.
        pytest.importorskip("pyhelios")
        result = main._do_lad_computation(self._file_request())
        assert result["success"] is False
        assert "miss" in result["error"].lower()

    def test_synthetic_scalar_columns_without_misses_now_errors(self):
        # Same contract for the inline-points (synthetic) path: timestamp present,
        # misses absent → hard-fail. A synthetic cloud must record misses at
        # generation time to be LAD-ready.
        pytest.importorskip("pyhelios")
        result = main._do_lad_computation(self._synthetic_request())
        assert result["success"] is False
        assert "miss" in result["error"].lower()


@pytest.mark.skipif(not os.path.isfile(_MULTI_XYZ),
                    reason="multi-return leafcube fixture not present")
def _build_multi_session(tmp_path, session_id: str):
    """Import the multi-return fixture through the column plan and register it
    as a live CloudSession (the way create_cloud_session does), returning it.
    The caller pops it from `main._cloud_sessions` when done."""
    import laspy  # noqa: F401  (session create needs it)

    resp = main._preview_ascii(_MULTI_XYZ, _MULTI_FORMAT, 20)
    entries = [
        main.ColumnPlanEntry(
            index=c.index, role=c.detected_role,
            slug=(c.suggested_slug if c.detected_role == "extra" else None),
            label=(c.suggested_label if c.detected_role == "extra" else None),
            categorical=False,
        )
        for c in resp.columns
    ]
    plan = main.ColumnPlan(columns=entries, rgb_is_255=False)

    las_path, _, source_extra_dims, _, _ = main._source_to_las(
        main._Path(_MULTI_XYZ), _MULTI_FORMAT, tmp_path, plan)
    _r = main._read_las_into_arrays(las_path)
    # The per-pulse columns survived the round-trip under canonical slugs.
    # `timestamp` is the exception: it rides the dedicated float64 field, not
    # the float32 extras, because a float32 cast has a 62 ms step at full GPS
    # week-seconds — enough to collapse the pulse grouping these tests rely on.
    assert {"target_index", "target_count"} <= set(_r.extras), sorted(_r.extras)
    assert _r.timestamps is not None, "timestamp was not carried"

    sess = main.CloudSession(
        session_id=session_id,
        source_path=_MULTI_XYZ,
        ascii_format=_MULTI_FORMAT,
        column_plan=plan,
        positions=_r.positions, colors=_r.colors, intensity=_r.intensity,
        extras=_r.extras, extra_dims_meta=_r.extra_dims_meta,
        timestamps=_r.timestamps,
        deleted=np.zeros(len(_r.positions), dtype=bool),
        deleted_history=[],
        octree_cache_id=None,
        created_at=0.0,
    )
    with main._cloud_session_lock:
        main._cloud_sessions[session_id] = sess
    return sess


_MULTI_RASTER = dict(origin=_FIXTURE_ORIGIN, n_theta=800, n_phi=1600,
                     theta_min=0, theta_max=180, phi_min=0, phi_max=360)


def _backfill_session(session_id: str, raster: "Optional[dict]" = None) -> dict:
    """Run the explicit Backfill Misses step on a live session (the fixture
    carries a timestamp but no recorded misses, and LAD no longer gapfills
    silently). The endpoint streams PHP1 markers + a JSON tail; drain it to
    the result dict. `raster` overrides the scan's angular raster (defaults to
    the multi-return fixture's)."""
    import asyncio

    from tests.binframe import decode_streamed_json

    resp = main.backfill_cloud_misses(
        session_id,
        main.BackfillMissesRequest(**(raster or _MULTI_RASTER)),
        http_request=None)

    async def _collect():
        return b"".join([c if isinstance(c, (bytes, bytearray)) else c.encode()
                         async for c in resp.body_iterator])
    # Use the canonical decoder, not a local re-implementation. The one that
    # lived here skipped markers only while they were CONTIGUOUS from the start,
    # so a whitespace keepalive landing BETWEEN two markers — which the stream
    # emits once a backfill runs long enough — ended the skip early and left
    # `PHP1...` in the buffer, failing as a bare "Expecting value: line 1
    # column 1". That made these tests flaky in proportion to machine load.
    return decode_streamed_json(asyncio.run(_collect()))


def _drop_rows(sess, drop_mask):
    """Physically remove rows from a session, as if the imported file never
    held them — an EXTERNAL crop. Distinct from `sess.deleted`, which keeps the
    coordinates and which the LAD reader restores for rows outside the grid."""
    keep = ~np.asarray(drop_mask, dtype=bool)
    sess.positions = sess.positions[keep]
    if sess.colors is not None:
        sess.colors = sess.colors[keep]
    if sess.intensity is not None:
        sess.intensity = sess.intensity[keep]
    sess.extras = {k: v[keep] for k, v in sess.extras.items()}
    if sess.timestamps is not None:
        sess.timestamps = sess.timestamps[keep]
    if getattr(sess, "beam_origins", None) is not None:
        sess.beam_origins = sess.beam_origins[keep]
    sess.deleted = np.zeros(int(keep.sum()), dtype=bool)
    return int((~keep).sum())


def _multi_session_request(session_id: str):
    scan = main.HeliosScanEntry(
        session_id=session_id, origin=_FIXTURE_ORIGIN,
        n_theta=800, n_phi=1600, theta_min=0, theta_max=180,
        phi_min=0, phi_max=360, return_type="multi")
    return main.LADComputeRequest(
        scans=[scan],
        grid=main.HeliosGrid(center=[0, 0, 0.5], size=[1, 1, 1], nx=1, ny=1, nz=1),
        lmax=0.04, max_aspect_ratio=10, min_voxel_hits=1)



@pytest.mark.skipif(not os.path.isfile(_MULTI_XYZ),
                    reason="multi-return leafcube fixture not present")
class TestReturnsWithNoTime:
    """One blank GPS time used to make the whole scan untimed while `target_count`
    still said each pulse's other returns were missing: LAD 2.24 read 0.71, with only
    a message saying the crop had not biased it."""

    @pytest.fixture(params=[0, 1], ids=["numbered-from-0", "numbered-from-1"])
    def scan(self, request, tmp_path):
        pytest.importorskip("pyhelios")
        sess = _build_multi_session(tmp_path, "untimed")
        _backfill_session("untimed")
        if request.param:
            sess.extras["target_index"] = np.asarray(sess.extras["target_index"]) + 1
        yield sess
        main._cloud_sessions.pop("untimed", None)

    @pytest.mark.parametrize("stream", ["1", "0"])
    @pytest.mark.parametrize("missing", [1, 1000])
    def test_a_few_missing_times_barely_move_the_result(self, scan, monkeypatch, missing, stream):
        monkeypatch.setenv("PHYTOGRAPH_LAD_STREAM", stream)
        whole = main._do_lad_computation(_multi_session_request("untimed"))
        assert not [w for w in whole["warnings"] if "with no time" in w]
        times = np.array(scan.timestamps)
        times[np.random.default_rng(0).choice(len(times), missing, False)] = np.nan
        scan.timestamps = times
        index_before = np.array(scan.extras["target_index"])
        r = main._do_lad_computation(_multi_session_request("untimed"))
        assert r["success"] is True, r.get("error")
        assert r["return_mode"] == "multi"
        assert r["cells"][0]["lad"] == pytest.approx(
            whole["cells"][0]["lad"], rel=0.005 if missing == 1 else 0.08)
        note, = [w for w in r["warnings"] if "with no time" in w]
        assert f"{missing:,} of {len(times):,}" in note
        assert ("less certain" in note) == (missing == 1000)
        # The cloud itself is read, never changed.
        np.testing.assert_array_equal(scan.extras["target_index"], index_before)
        assert int(np.isnan(scan.timestamps).sum()) == missing


class TestMultiReturnImportColumnMapping:
    """Regression guard for the import-wizard losing the per-pulse multi-return
    columns.

    The wizard previews a header-less ASCII scan, assigns each column a role +
    suggested slug, and ships that as the session's column plan. The per-pulse
    columns (timestamp/target_index/target_count) must be pinned to their
    canonical slugs — not a positional 'col_N' — or the LAD path can't find them
    in the session, silently writes them as zeros, and the full-waveform
    inversion runs on degenerate data (recovering LAD ~0.11 instead of ~2.0).
    This is exactly what failed in the UI (session) path while the file_path /
    inline-points paths happened to dodge it.
    """

    def test_preview_pins_canonical_multireturn_slugs(self):
        # The Helios <ASCII_format> hint the XML-import path passes through.
        resp = main._preview_ascii(_MULTI_XYZ, _MULTI_FORMAT, 20)
        by_index = {c.index: c for c in resp.columns}
        # x/y/z keep their reserved roles.
        assert by_index[0].detected_role == "x"
        assert by_index[1].detected_role == "y"
        assert by_index[2].detected_role == "z"
        # The three per-pulse columns are reported under their dedicated role
        # tokens (which pre-select the wizard's first-class Timestamp / Target
        # Index / Target Count dropdown roles) and pinned to their CANONICAL
        # slugs, not a positional fallback like 'col_4'.
        assert by_index[3].detected_role == "timestamp"
        assert by_index[4].detected_role == "target_index"
        assert by_index[5].detected_role == "target_count"
        assert by_index[3].suggested_slug == "timestamp"
        assert by_index[4].suggested_slug == "target_index"
        assert by_index[5].suggested_slug == "target_count"

    def test_wizard_column_plan_round_trips_multireturn_slugs(self):
        """A column plan built from the preview's suggestions (what the wizard
        ships when the user accepts the defaults) must materialize the three
        per-pulse columns as extra dims under their canonical slugs."""
        resp = main._preview_ascii(_MULTI_XYZ, _MULTI_FORMAT, 20)
        # Mirror the renderer's buildColumnPlan: each column keeps its detected
        # role, and an 'extra' carries the preview's suggested slug/label.
        entries = []
        for c in resp.columns:
            entries.append(main.ColumnPlanEntry(
                index=c.index,
                role=c.detected_role,
                slug=(c.suggested_slug if c.detected_role == "extra" else None),
                label=(c.suggested_label if c.detected_role == "extra" else None),
                categorical=False,
            ))
        plan = main.ColumnPlan(columns=entries, rgb_is_255=False)
        _, extra_dims = main._plan_columns_from_column_plan(plan)
        slugs = {e["slug"] for e in extra_dims}
        assert {"timestamp", "target_index", "target_count"} <= slugs, slugs

    def test_duplicate_singleton_role_is_rejected(self):
        """The backend backstop: a column plan that assigns the same singleton
        role to two columns (which would silently orphan the second under a
        deduped slug no algorithm reads) is refused at model validation, so a
        malformed plan from an older/other client can't slip through. The wizard
        already prevents this in the UI."""
        from pydantic import ValidationError

        def entry(i, role, **kw):
            return main.ColumnPlanEntry(index=i, role=role, **kw)

        # Two Timestamp columns -> rejected, with a message naming the role.
        with pytest.raises(ValidationError, match="timestamp"):
            main.ColumnPlan(columns=[
                entry(0, "x"), entry(1, "y"), entry(2, "z"),
                entry(3, "timestamp"), entry(4, "timestamp"),
            ])

        # r (0-1) and r255 (0-255) are the same channel -> also a collision.
        with pytest.raises(ValidationError):
            main.ColumnPlan(columns=[entry(0, "r"), entry(1, "r255")])

    def test_distinct_singleton_and_repeated_scalar_roles_are_allowed(self):
        """The validator only rejects a REPEATED singleton. A full plan of
        distinct singletons, and any number of 'extra'/'skip' columns, validate
        fine — so it never blocks a legitimate multi-return import."""
        def entry(i, role, **kw):
            return main.ColumnPlanEntry(index=i, role=role, **kw)

        # All singletons distinct -> allowed.
        main.ColumnPlan(columns=[
            entry(0, "x"), entry(1, "y"), entry(2, "z"),
            entry(3, "timestamp"), entry(4, "target_index"),
            entry(5, "target_count"), entry(6, "is_miss"),
            entry(7, "origin_x"), entry(8, "origin_y"), entry(9, "origin_z"),
        ])
        # Repeated non-singletons -> allowed (many distinct scalars, many skips).
        main.ColumnPlan(columns=[
            entry(0, "extra", slug="a", label="A"),
            entry(1, "extra", slug="b", label="B"),
            entry(2, "skip"), entry(3, "skip"),
        ])

    def test_session_path_recovers_multireturn_lad(self, tmp_path):
        """End-to-end through the SESSION feed (the real UI path): import the
        fixture via the column plan, build a session, run the explicit Backfill
        Misses step (the fixture carries a timestamp but no recorded misses, and
        LAD no longer gapfills silently), then run LAD with session_id. Must run
        the multi-return algorithm and recover LAD ~2.0 — not the ~0.11 the
        zeroed-column regression produced."""
        pytest.importorskip("pyhelios")
        sess = _build_multi_session(tmp_path, "testmr01")
        try:
            bf = _backfill_session("testmr01")
            assert bf["has_misses"] is True
            assert bf["backfilled"] > 0
            assert sess.backfilled_misses is not None
            # The timestamp gapfill stamps every synthesized miss with its own
            # reconstructed pulse time, and the buffer carries them: Helios
            # groups beams by timestamp, so misses without their own would all
            # be ONE transmitted beam.
            ts = sess.backfilled_misses.get("timestamp")
            assert ts is not None and ts.shape[0] == bf["backfilled"]
            assert len(np.unique(ts)) > 0.99 * ts.shape[0], "miss timestamps collide"
            result = main._do_lad_computation(_multi_session_request("testmr01"))
        finally:
            main._cloud_sessions.pop("testmr01", None)

        assert result["success"] is True, result.get("error")
        assert result["return_mode"] == "multi"
        assert result["cells"][0]["lad"] == pytest.approx(2.0, rel=0.15)

    def test_externally_cropped_file_recovers_lad_from_target_count(self, tmp_path):
        """The user's case: a file cropped to the voxel grid BEFORE import, so
        the removed returns were never in the session (an in-app deletion is a
        different case: the reader restores it). Every return of a mixed pulse
        (one inside the grid, others beyond it) that lies OUTSIDE the grid is
        removed; target_index/target_count survive. The inversion must recover
        the removed beyond-grid returns from the count and reproduce the
        uncropped LAD, and the result must say it did so. Without the inference
        the surviving in-grid return would be the whole beam (pinned by the
        helios self-test)."""
        pytest.importorskip("pyhelios")
        import collections

        sess = _build_multi_session(tmp_path, "testmr02")

        def _req():
            # Pin G(theta): the triangulated estimate moves slightly with the
            # deleted points, and this test is about the transmission counts.
            req = _multi_session_request("testmr02")
            req.gtheta = 0.5
            req.gtheta_override = True
            return req

        try:
            _backfill_session("testmr02")
            baseline = main._do_lad_computation(_req())
            assert baseline["success"] is True, baseline.get("error")
            assert baseline["cropped_returns"]["hidden_after"] == 0

            # Remove the outside-grid returns of every pulse that also has an
            # inside-grid return. Pulses with no inside return keep everything, so
            # the fired-beam population is unchanged and only the per-beam counts
            # are cropped — the inference's exact case.
            pos = sess.positions
            inside = ((np.abs(pos[:, 0]) <= 0.5) & (np.abs(pos[:, 1]) <= 0.5)
                      & (pos[:, 2] >= 0.0) & (pos[:, 2] <= 1.0))
            has_inside = collections.defaultdict(bool)
            for t, ins in zip(sess.timestamps, inside):
                has_inside[t] |= bool(ins)
            mixed = np.array([has_inside[t] for t in sess.timestamps])
            n_deleted = _drop_rows(sess, (~inside) & mixed)
            assert n_deleted > 100, n_deleted

            cropped = main._do_lad_computation(_req())

            # Negative control: the same crop with the per-pulse columns gone,
            # so nothing can be inferred and the surviving in-grid return is
            # the whole beam.
            sess.extras.pop("target_index")
            sess.extras.pop("target_count")
            legacy = main._do_lad_computation(_req())
        finally:
            main._cloud_sessions.pop("testmr02", None)

        assert cropped["success"] is True, cropped.get("error")
        st = cropped["cropped_returns"]
        assert st["hidden_after"] == n_deleted
        assert st["hidden_ambiguous"] == 0
        assert st["beams_with_hidden_returns"] > 0
        # Not bit-exact: the fixture's returns are energy-weighted centroids of a
        # diverging beam's sub-rays, so a pulse's returns are not collinear and
        # deleting the farthest one moves the beam direction Helios traces by up
        # to the divergence. That is a property of the fixture, not of the
        # inference (which the helios self-test pins exactly); 1% against the
        # ~15% the crop costs without the inference is the signal here.
        assert cropped["cells"][0]["lad"] == pytest.approx(
            baseline["cells"][0]["lad"], rel=1e-2)
        assert legacy["success"] is True, legacy.get("error")
        assert legacy["cropped_returns"]["beams_with_hidden_returns"] == 0
        # Without the inference the crop moves the answer by ~15%. The DIRECTION
        # is not asserted: this fixture records its partial misses as far
        # returns, so cropping them leaves the voxel almost fully intercepted
        # (P ~ 0.1), where Helios's inversion clamps a > 5 to (1-P)/(dr*G) and
        # the result comes out LOW rather than high. A real cropped scan keeps
        # its sky misses and never reaches that regime; the helios self-test
        # pins the physical direction on a two-pulse case.
        rel = abs(legacy["cells"][0]["lad"] - baseline["cells"][0]["lad"]) / baseline["cells"][0]["lad"]
        assert rel > 0.05, (legacy["cells"][0]["lad"], baseline["cells"][0]["lad"])
        # The result says what happened, and does NOT claim the crop was inside
        # the grid.
        assert any("counted them as transmitted" in w for w in cropped["warnings"])
        assert not any("deleted points inside the voxel grid" in w for w in cropped["warnings"])
        assert not any("cannot be placed" in w for w in cropped["warnings"])


    @staticmethod
    def _pinned_request(session_id):
        # Pin G(theta): this class is about the transmission counts.
        req = _multi_session_request(session_id)
        req.gtheta = 0.5
        req.gtheta_override = True
        return req

    @staticmethod
    def _outside_grid(sess):
        pos = sess.positions
        return ~((np.abs(pos[:, 0]) <= 0.5) & (np.abs(pos[:, 1]) <= 0.5)
                 & (pos[:, 2] >= 0.0) & (pos[:, 2] <= 1.0))

    def test_backfill_then_crop_to_grid_leaves_lad_unchanged(self, tmp_path):
        """Scenario 1, in full: backfill the whole scan, then delete EVERYTHING
        outside the voxel grid (the crop a per-tree LAD starts with), then run
        LAD. A deletion keeps the point's coordinates, and the reader feeds the
        deleted hits outside the grid back to the inversion, so the beam
        population is identical: pulses that crossed the grid and returned
        only beyond it (the transmission signal) are not lost. Before the
        restore this read 16% high with 411 fewer beams."""
        pytest.importorskip("pyhelios")
        sess = _build_multi_session(tmp_path, "testmr03")
        try:
            _backfill_session("testmr03")
            baseline = main._do_lad_computation(self._pinned_request("testmr03"))
            sess.deleted = self._outside_grid(sess)
            assert sess.deleted.sum() > 2000
            cropped = main._do_lad_computation(self._pinned_request("testmr03"))
        finally:
            main._cloud_sessions.pop("testmr03", None)

        assert baseline["success"] and cropped["success"], cropped.get("error")
        b, c = baseline["cells"][0], cropped["cells"][0]
        # 1e-5, not 1e-6: the inversion is float32 and not bit-reproducible
        # (six runs on one unchanged session spread 4.8e-7, and a full-file run
        # reached 1.2e-6). The bias this pins is 16%, and beam_count is exact.
        assert c["lad"] == pytest.approx(b["lad"], rel=1e-5)
        assert c["beam_count"] == b["beam_count"]
        # Nothing was inferred from target_count: the returns were never missing.
        assert cropped["cropped_returns"]["hidden_after"] == 0
        assert cropped["warnings"] == []

    def test_crop_then_backfill_matches_the_uncropped_scan(self, tmp_path):
        """Scenario 2: import an already-cropped cloud (every return outside the
        grid gone before the session existed — the rows are removed, not marked
        deleted), backfill it, run LAD. The gapfill synthesizes a miss for
        every pulse that lost all its returns, restoring the transmitted beams;
        the target_count inference covers the pulses that kept an in-grid
        return. Holds because this scene has nothing between scanner and grid
        — see the occluder test for the case where it does not."""
        pytest.importorskip("pyhelios")
        _build_multi_session(tmp_path, "testmr04r")
        try:
            _backfill_session("testmr04r")
            baseline = main._do_lad_computation(self._pinned_request("testmr04r"))
        finally:
            main._cloud_sessions.pop("testmr04r", None)

        sess = _build_multi_session(tmp_path, "testmr04")
        try:
            _drop_rows(sess, self._outside_grid(sess))
            bf = _backfill_session("testmr04")
            cropped = main._do_lad_computation(self._pinned_request("testmr04"))
        finally:
            main._cloud_sessions.pop("testmr04", None)

        assert cropped["success"], cropped.get("error")
        assert bf["backfilled"] > 100_000  # the cropped raster is mostly gaps now
        b, c = baseline["cells"][0], cropped["cells"][0]
        assert c["lad"] == pytest.approx(b["lad"], rel=1e-2)
        assert c["beam_count"] == b["beam_count"]
        assert cropped["cropped_returns"]["hidden_after"] > 0

    def test_rebackfill_after_crop_does_not_double_count(self, tmp_path):
        """Backfill, crop to the grid, then follow the crop-time toast and run
        Backfill AGAIN. The second gapfill synthesizes a miss for every pulse
        the crop deleted; the LAD reader restores those pulses' real returns
        too. A miss on a restored hit's pulse time is that pulse and is
        dropped, so nothing is counted twice."""
        pytest.importorskip("pyhelios")
        sess = _build_multi_session(tmp_path, "testmr05")
        try:
            _backfill_session("testmr05")
            baseline = main._do_lad_computation(self._pinned_request("testmr05"))
            sess.deleted = self._outside_grid(sess)
            bf2 = _backfill_session("testmr05")
            again = main._do_lad_computation(self._pinned_request("testmr05"))
        finally:
            main._cloud_sessions.pop("testmr05", None)

        assert again["success"], again.get("error")
        assert bf2["backfilled"] > 100_000
        b, a = baseline["cells"][0], again["cells"][0]
        assert a["lad"] == pytest.approx(b["lad"], rel=1e-2)
        assert a["beam_count"] == b["beam_count"]

    @staticmethod
    def _crop_to_grid(client, session_id):
        """The crop tool's commit: delete everything outside the grid box."""
        res = client.post(f"/api/cloud/session/{session_id}/delete_region",
                          json={"region": {"kind": "box", "min": [-0.5, -0.5, 0.0],
                                           "max": [0.5, 0.5, 1.0], "invert": True}})
        assert res.status_code == 200, res.text
        return res.json()

    def test_crop_survives_the_background_octree_refresh(self, client, tmp_path, monkeypatch):
        """The running app, not just the mask: applying a crop queues a
        background display refresh (`refreshCloudOctree` -> bake with
        compact=false) a few seconds later. That refresh used to compact the
        session, dropping every deleted row, so the restore had nothing left
        to read and LAD jumped 16% high with 411 fewer beams."""
        pytest.importorskip("pyhelios")
        from tests.binframe import decode_streamed_json
        monkeypatch.setenv("PHYTOGRAPH_OCTREE_CACHE_ROOT", str(tmp_path / "octrees"))
        sess = _build_multi_session(tmp_path, "testmr06")
        try:
            _backfill_session("testmr06")
            baseline = main._do_lad_computation(self._pinned_request("testmr06"))
            crop = self._crop_to_grid(client, "testmr06")
            assert crop["deleted_count"] > 2000
            n_rows = len(sess.positions)

            res = client.post("/api/cloud/session/testmr06/bake?compact=false")
            assert res.status_code == 200, res.text
            refreshed = decode_streamed_json(res.content)
            refreshed_lad = main._do_lad_computation(self._pinned_request("testmr06"))
        finally:
            main._cloud_sessions.pop("testmr06", None)

        assert baseline["success"] and refreshed_lad["success"], refreshed_lad.get("error")
        b, r = baseline["cells"][0], refreshed_lad["cells"][0]
        assert r["lad"] == pytest.approx(b["lad"], rel=1e-5)  # noise floor: see the test above
        assert r["beam_count"] == b["beam_count"]
        assert refreshed_lad["warnings"] == []

        # The session kept every row under the mask...
        assert len(sess.positions) == n_rows
        assert int(sess.deleted.sum()) == crop["deleted_count"]
        # ...while the display caught up: the octree holds the survivors, and
        # the renderer is told to retire its whole delete stack and pending count.
        assert refreshed["baked"] is True
        assert refreshed["point_count"] == crop["remaining_count"]
        assert refreshed["deleted_history_len"] == 0
        assert refreshed["pending_deleted_count"] == 0

    def test_apply_deletions_warns_that_lad_is_biased(self, client, tmp_path, monkeypatch):
        """An explicit bake ("Apply deletions") still removes the rows, and then
        nothing can restore them. The result must say so, rather than dropping
        the stale-miss warning on the grounds that no deletion is left inside
        the grid (which read as "this crop did not bias the result")."""
        pytest.importorskip("pyhelios")
        from tests.binframe import decode_streamed_json
        monkeypatch.setenv("PHYTOGRAPH_OCTREE_CACHE_ROOT", str(tmp_path / "octrees"))
        sess = _build_multi_session(tmp_path, "testmr07")
        try:
            _backfill_session("testmr07")
            baseline = main._do_lad_computation(self._pinned_request("testmr07"))
            crop = self._crop_to_grid(client, "testmr07")
            res = client.post("/api/cloud/session/testmr07/bake")
            assert res.status_code == 200, res.text
            baked = decode_streamed_json(res.content)
            baked_lad = main._do_lad_computation(self._pinned_request("testmr07"))
        finally:
            main._cloud_sessions.pop("testmr07", None)

        assert baked["point_count"] == crop["remaining_count"]
        assert len(sess.positions) == crop["remaining_count"]
        assert baked_lad["success"], baked_lad.get("error")
        # The bias is real (so the warning is not crying wolf)...
        assert baked_lad["cells"][0]["beam_count"] < baseline["cells"][0]["beam_count"]
        # ...and reported, with the stale-miss warning left standing.
        warnings = baked_lad["warnings"]
        assert any("points the inversion cannot restore" in w for w in warnings), warnings
        assert any("computed before a later crop" in w for w in warnings), warnings
        assert not any("did not bias" in w for w in warnings), warnings
        assert sess.unrestorable_hit_count == crop["deleted_count"]

    def test_backfilling_a_copy_of_a_cropped_cloud_recovers_the_lost_pulses(
            self, client, tmp_path, monkeypatch):
        """A split, extract or duplicate copies only the parent's SURVIVORS, so
        the child starts with nothing deleted and the restore that makes a crop
        harmless has nothing to read. The child counts those hits as lost (LAD
        warns while they are). Backfill Misses on the child gap-fills against
        its own hits, which re-creates the lost pulses as misses: LAD then
        matches the uncropped cloud and the warning is gone. (The same holds
        after Apply deletions: 2.8613 before the re-run, 2.4723 after, against
        2.4676 uncropped.)"""
        pytest.importorskip("pyhelios")
        monkeypatch.setenv("PHYTOGRAPH_OCTREE_CACHE_ROOT", str(tmp_path / "octrees"))
        _build_multi_session(tmp_path, "testmr08")
        child_id = None
        try:
            _backfill_session("testmr08")
            baseline = main._do_lad_computation(self._pinned_request("testmr08"))
            crop = self._crop_to_grid(client, "testmr08")
            res = client.post("/api/cloud/session/testmr08/duplicate")
            assert res.status_code == 200, res.text
            child_id = res.json()["duplicate"]["session_id"]
            child = main._get_cloud_session(child_id)
            assert len(child.positions) == crop["remaining_count"]
            assert not child.deleted.any()
            assert child.unrestorable_hit_count == crop["deleted_count"]
            # The child gets its own misses, as a user would compute them for it.
            _backfill_session(child_id)
            child_lad = main._do_lad_computation(self._pinned_request(child_id))
        finally:
            main._cloud_sessions.pop("testmr08", None)
            if child_id is not None:
                main._cloud_sessions.pop(child_id, None)

        assert child.unrestorable_hit_count == 0
        assert child_lad["success"], child_lad.get("error")
        b, c = baseline["cells"][0], child_lad["cells"][0]
        # 1%, as for the other inferred crops: target_count places the partly
        # removed pulses, whose returns are not collinear in this fixture.
        assert c["lad"] == pytest.approx(b["lad"], rel=1e-2)
        assert c["beam_count"] == b["beam_count"]
        assert not any("cannot restore" in w for w in child_lad["warnings"]), child_lad["warnings"]

    def test_a_transform_keeps_the_stale_miss_warning(self, tmp_path, monkeypatch):
        """A transform moves a backfilled buffer's positions and origins but not
        its beam directions, and flags it stale. Nothing is deleted, so the
        crop logic (every deletion restored -> the buffer is current) used to
        clear that flag and LAD reported nothing. Identity matrix: the geometry
        is unchanged, so only the flag is under test."""
        pytest.importorskip("pyhelios")
        monkeypatch.setenv("PHYTOGRAPH_OCTREE_CACHE_ROOT", str(tmp_path / "octrees"))
        sess = _build_multi_session(tmp_path, "testmr09")
        try:
            _backfill_session("testmr09")
            before = main._do_lad_computation(self._pinned_request("testmr09"))
            main.session_transform("testmr09", main.SessionTransformRequest(
                matrix=[1.0, 0, 0, 0, 0, 1.0, 0, 0, 0, 0, 1.0, 0, 0, 0, 0, 1.0],
                octree_mode="pose"))
            assert sess.backfilled_misses_moved is True
            moved = main._do_lad_computation(self._pinned_request("testmr09"))
            _backfill_session("testmr09")
            refreshed = main._do_lad_computation(self._pinned_request("testmr09"))
        finally:
            main._cloud_sessions.pop("testmr09", None)

        assert before["success"] and moved["success"], moved.get("error")
        assert not any("moved or rotated" in w for w in before["warnings"]), before["warnings"]
        assert any("moved or rotated" in w for w in moved["warnings"]), moved["warnings"]
        # Backfill Misses recomputes the buffer, which clears it.
        assert sess.backfilled_misses_moved is False
        assert not any("moved or rotated" in w for w in refreshed["warnings"]), refreshed["warnings"]


class TestLADCropWithOccluder:
    """A scene with something BETWEEN the scanner and the grid, built as a
    regular timestamped raster so Backfill Misses can reconstruct it.

    Beams are a 41 x 41 raster of zenith x azimuth about +x from (-5, 0, 0.5)
    toward a 1 m voxel at (0, 0, 0.5). Inside the voxel's solid angle half the
    beams hit a leaf at x = 0 (inside the voxel); of the rest, the upper half
    hit an occluding plate at x = -2 (BEFORE the voxel) and the lower half hit
    nothing. Downward beams hit the ground at z = -1 beyond and below the
    voxel; upward ones hit nothing.

    - Reference: every return present, backfilled, inverted.
    - In-app crop: the occluder and ground returns deleted — LAD unchanged,
      the reader restores them.
    - Pre-cropped import: the occluder returns were never there, so the
      gapfill synthesizes a MISS for each occluded pulse and the inversion
      counts a blocked beam as transmitted. LAD reads low. This is the
      scenario-2 limitation and cannot be repaired from the cropped file.
    """

    ORIGIN = [-5.0, 0.0, 0.5]
    N_THETA = 41
    N_PHI = 41
    THETA = (80.0, 100.0)  # zenith, degrees
    PHI = (70.0, 110.0)    # azimuth, degrees; 90 is +x

    @classmethod
    def _rows(cls):
        """(xyz, timestamp, kind) per return; kind in {leaf, occluder, ground}."""
        o = np.array(cls.ORIGIN)
        rows = []
        thetas = np.linspace(*cls.THETA, cls.N_THETA)
        phis = np.linspace(*cls.PHI, cls.N_PHI)
        for col, phi in enumerate(phis):
            for row, theta in enumerate(thetas):
                t = float(col * cls.N_THETA + row)
                th, ph = math.radians(theta), math.radians(phi)
                d = np.array([math.sin(th) * math.sin(ph), math.sin(th) * math.cos(ph), math.cos(th)])
                in_solid_angle = abs(phi - 90.0) <= 5.0 and abs(theta - 90.0) <= 5.0
                if in_solid_angle:
                    if (row + col) % 2 == 0:
                        rows.append((o + d * (5.0 / d[0]), t, "leaf"))      # x = 0, inside
                    elif theta < 90.0:
                        rows.append((o + d * (3.0 / d[0]), t, "occluder"))  # x = -2, before
                    # else: nothing returned — a sky miss
                elif theta > 96.0:
                    rows.append((o + d * (-1.5 / d[2]), t, "ground"))      # z = -1, beyond/below
        return rows

    @classmethod
    def _session(cls, sid, kinds):
        rows = [r for r in cls._rows() if r[2] in kinds]
        pos = np.array([r[0] for r in rows], dtype=np.float64)
        ts = np.array([r[1] for r in rows], dtype=np.float64)
        sess = main.CloudSession(
            session_id=sid, source_path="/synthetic.xyz", ascii_format="x y z timestamp",
            column_plan=None, positions=pos, colors=None, intensity=None,
            extras={}, extra_dims_meta=[], timestamps=ts,
            deleted=np.zeros(len(pos), dtype=bool), deleted_history=[],
            octree_cache_id=None, created_at=0.0)
        with main._cloud_session_lock:
            main._cloud_sessions[sid] = sess
        return sess, np.array([r[2] for r in rows])

    @classmethod
    def _raster(cls):
        return dict(origin=cls.ORIGIN, n_theta=cls.N_THETA, n_phi=cls.N_PHI,
                    theta_min=cls.THETA[0], theta_max=cls.THETA[1],
                    phi_min=cls.PHI[0], phi_max=cls.PHI[1])

    @classmethod
    def _request(cls, sid):
        scan = main.HeliosScanEntry(
            session_id=sid, origin=cls.ORIGIN, n_theta=cls.N_THETA, n_phi=cls.N_PHI,
            theta_min=cls.THETA[0], theta_max=cls.THETA[1],
            phi_min=cls.PHI[0], phi_max=cls.PHI[1], return_type="single")
        req = main.LADComputeRequest(
            scans=[scan],
            grid=main.HeliosGrid(center=[0, 0, 0.5], size=[1, 1, 1], nx=1, ny=1, nz=1),
            lmax=0.1, max_aspect_ratio=4.0, min_voxel_hits=1)
        req.gtheta = 0.5
        req.gtheta_override = True
        return req

    def _run(self, sid, kinds, delete_kinds=()):
        sess, kind = self._session(sid, kinds)
        try:
            bf = _backfill_session(sid, self._raster())
            assert bf.get("error") is None, bf
            sess.deleted = np.isin(kind, list(delete_kinds))
            res = main._do_lad_computation(self._request(sid))
        finally:
            main._cloud_sessions.pop(sid, None)
        assert res["success"], res.get("error")
        return res["cells"][0], bf["backfilled"]

    def test_in_app_crop_is_exact_and_pre_cropped_import_reads_low(self):
        pytest.importorskip("pyhelios")
        ref, bf_ref = self._run("occ-ref", {"leaf", "occluder", "ground"})
        crop, _ = self._run("occ-crop", {"leaf", "occluder", "ground"},
                            delete_kinds=("occluder", "ground"))
        pre, bf_pre = self._run("occ-pre", {"leaf"})

        assert ref["lad"] > 0
        # In-app crop: the deleted returns are restored for the inversion.
        assert crop["lad"] == pytest.approx(ref["lad"], rel=1e-6)
        assert crop["beam_count"] == ref["beam_count"]
        # Pre-cropped import: the occluded pulses came back as misses (more
        # were synthesized) and now count as transmitted, so LAD is low.
        assert bf_pre > bf_ref
        assert pre["lad"] < 0.8 * ref["lad"], (pre["lad"], ref["lad"])


class TestSingleReturnMissImportColumnMapping:
    """Regression guard for the import-wizard dropping the `is_miss` column.

    A single-return scan carries no timestamp, so LAD can't recover misses by
    gapfilling — it relies on the explicit `is_miss` column the scan ships
    (0.0 return / 1.0 sky-miss). `_tokenize_ascii_format` only keeps tokens it
    recognizes as known roles; `is_miss` was absent from `_XYZ_KNOWN_ROLES`, so
    an `<ASCII_format>x y z is_miss</ASCII_format>` hint dropped the 4th token to
    'skip'. The column never reached the session, the cloud arrived at Helios
    with zero misses, and `calculateLeafArea` fail-fast refused it with
    "no sky/miss points". This is exactly what failed in the UI (session) path.
    """

    _FORMAT = "x y z is_miss"

    def test_preview_pins_canonical_miss_slug(self):
        # The Helios <ASCII_format> hint the XML-import path passes through.
        resp = main._preview_ascii(_FIXTURE_XYZ, self._FORMAT, 20)
        by_index = {c.index: c for c in resp.columns}
        assert by_index[0].detected_role == "x"
        assert by_index[1].detected_role == "y"
        assert by_index[2].detected_role == "z"
        # The miss flag reports the dedicated 'is_miss' role token (pre-selects
        # the wizard's 'Miss Flag' option) pinned to the canonical slug — not a
        # positional fallback like 'col_4' and not dropped to 'skip'.
        assert by_index[3].detected_role == "is_miss"
        assert by_index[3].suggested_slug == "is_miss"

    def test_wizard_column_plan_round_trips_miss_slug(self):
        """A column plan built from the preview's suggestions (what the wizard
        ships when the user accepts the defaults) must materialize the miss
        column as an extra dim under the canonical `is_miss` slug."""
        resp = main._preview_ascii(_FIXTURE_XYZ, self._FORMAT, 20)
        entries = [
            main.ColumnPlanEntry(
                index=c.index, role=c.detected_role,
                slug=(c.suggested_slug if c.detected_role == "extra" else None),
                label=(c.suggested_label if c.detected_role == "extra" else None),
                categorical=False,
            )
            for c in resp.columns
        ]
        plan = main.ColumnPlan(columns=entries, rgb_is_255=False)
        _, extra_dims = main._plan_columns_from_column_plan(plan)
        slugs = {e["slug"] for e in extra_dims}
        assert "is_miss" in slugs, slugs

    def test_session_path_has_misses_and_computes_lad(self, tmp_path):
        """End-to-end through the SESSION feed (the real UI path): import the
        single-return fixture via the column plan, build a session, then run LAD
        with session_id. The session must carry the `is_miss` column with real
        misses, and the inversion must recover LAD ~2.0 — not fail with
        "no sky/miss points"."""
        pytest.importorskip("pyhelios")
        import laspy  # noqa: F401  (session create needs it)

        resp = main._preview_ascii(_FIXTURE_XYZ, self._FORMAT, 20)
        entries = [
            main.ColumnPlanEntry(
                index=c.index, role=c.detected_role,
                slug=(c.suggested_slug if c.detected_role == "extra" else None),
                label=(c.suggested_label if c.detected_role == "extra" else None),
                categorical=False,
            )
            for c in resp.columns
        ]
        plan = main.ColumnPlan(columns=entries, rgb_is_255=False)

        las_path, _, _, _, _ = main._source_to_las(
            main._Path(_FIXTURE_XYZ), self._FORMAT, tmp_path, plan)
        _r = main._read_las_into_arrays(las_path)
        positions, colors, intensity = _r.positions, _r.colors, _r.intensity
        extras, extra_dims_meta = _r.extras, _r.extra_dims_meta
        # The miss flag survived the round-trip under its canonical slug, and the
        # fixture genuinely carries sky misses (is_miss == 1 for some rows).
        assert "is_miss" in extras, sorted(extras)
        assert bool(np.any(extras["is_miss"] != 0)), "fixture lost its misses"

        sess = main.CloudSession(
            session_id="testsr01",
            source_path=_FIXTURE_XYZ,
            ascii_format=self._FORMAT,
            column_plan=plan,
            positions=positions, colors=colors, intensity=intensity,
            extras=extras, extra_dims_meta=extra_dims_meta,
            deleted=np.zeros(len(positions), dtype=bool),
            deleted_history=[],
            octree_cache_id=None,
            created_at=0.0,
        )
        with main._cloud_session_lock:
            main._cloud_sessions["testsr01"] = sess
        try:
            scan = main.HeliosScanEntry(
                session_id="testsr01", origin=_FIXTURE_ORIGIN,
                n_theta=2600, n_phi=5200, theta_min=0, theta_max=180,
                phi_min=0, phi_max=360, return_type="single")
            req = main.LADComputeRequest(
                scans=[scan],
                grid=main.HeliosGrid(center=[0, 0, 0.5], size=[1, 1, 1], nx=1, ny=1, nz=1),
                lmax=0.04, max_aspect_ratio=10, min_voxel_hits=1)
            result = main._do_lad_computation(req)
        finally:
            main._cloud_sessions.pop("testsr01", None)

        assert result["success"] is True, result.get("error")
        assert result["return_mode"] == "single"
        assert result["cells"][0]["lad"] == pytest.approx(2.0, rel=0.25)


class TestLADGridRotation:
    """The LAD voxel grid must honor the grid box's azimuthal rotation, so the
    result grid aligns with the (rotated) grid mesh the user laid out — the same
    fix the triangulation crop already carries."""

    def test_grid_rotation_is_forwarded_to_addGrid_in_degrees(self, tmp_path, stub_pyhelios):
        # Helios's LiDARcloud::addGrid takes DEGREES (it converts *pi/180 internally),
        # despite the PyHelios docstring saying radians. The backend must pass the
        # request's grid.rotation through unchanged, not pre-converted to radians.
        req = _single_return_request(tmp_path, rotation=30.0)
        result = main._do_lad_computation(req)
        assert result["success"] is True

        cloud = stub_pyhelios.instances[-1]
        add_grid = next(c for c in cloud.calls if c[0] == "addGrid")
        # tuple: ("addGrid", center, size, ndiv, rotation)
        assert add_grid[4] == pytest.approx(30.0)
        # And the response carries it so the renderer can orient the voxel cubes.
        assert result["grid_rotation"] == pytest.approx(30.0)

    def test_zero_rotation_is_the_default(self, tmp_path, stub_pyhelios):
        result = main._do_lad_computation(_single_return_request(tmp_path))
        assert result["grid_rotation"] == pytest.approx(0.0)
        cloud = stub_pyhelios.instances[-1]
        add_grid = next(c for c in cloud.calls if c[0] == "addGrid")
        assert add_grid[4] == pytest.approx(0.0)


class TestCountPointsPerCellRotation:
    """`_count_points_per_cell` populates the per-voxel hit_count for the UI. With
    a rotated grid it must bin points in the ROTATED cell frame, matching Helios's
    convention (inverse-rotate about the grid center by -rotation about +z)."""

    @staticmethod
    def _axis_aligned_cells(center, size, nx, ny, nz):
        """Reproduce Helios's getCellCenter output: the UNROTATED (axis-aligned)
        lattice centers. Helios stores the azimuthal rotation per-cell but does NOT
        bake it into the center, so getCellCenter always returns these — which is
        exactly why _count_points_per_cell must un-rotate the POINTS, not the cells."""
        cx, cy, cz = center
        sx, sy, sz = size
        centers, sizes = [], []
        for k in range(nz):
            z = -0.5 * sz + (k + 0.5) * (sz / nz)
            for j in range(ny):
                y = -0.5 * sy + (j + 0.5) * (sy / ny)
                for i in range(nx):
                    x = -0.5 * sx + (i + 0.5) * (sx / nx)
                    centers.append(_Vec(cx + x, cy + y, cz + z))
                    sizes.append(_Vec(sx / nx, sy / ny, sz / nz))
        return centers, sizes

    def test_rotated_grid_bins_points_into_the_correct_cell(self):
        # A 2x1x1 grid centered at origin, rotated 90deg about +z. Helios's cell
        # centers stay UNROTATED at x=-0.5 (cell 0) and x=+0.5 (cell 1). A WORLD
        # point on the +y axis falls in the cell that — after the grid's +90deg
        # rotation — occupies +y, i.e. the cell whose unrotated center is at +x
        # (cell 1). The function un-rotates the point by -90deg: (0,+0.4)->(+0.4,0)
        # which lands in cell 1; (0,-0.4)->(-0.4,0) lands in cell 0.
        center, size = [0.0, 0.0, 0.5], [2.0, 1.0, 1.0]
        centers, sizes = self._axis_aligned_cells(center, size, 2, 1, 1)
        assert centers[0].x == pytest.approx(-0.5, abs=1e-6)
        assert centers[1].x == pytest.approx(0.5, abs=1e-6)

        pts = np.array([[0.0, 0.4, 0.5], [0.0, -0.4, 0.5]], dtype=np.float64)
        counts = main._count_points_per_cell([pts], centers, sizes,
                                             grid_rotation_rad=math.radians(90.0))
        assert counts[1] == 1   # world (0,+0.4) -> rotated cell 1
        assert counts[0] == 1   # world (0,-0.4) -> rotated cell 0

        # Control: with NO rotation, those same world points lie on the y-axis
        # boundary between the two x-cells, not cleanly inside either x-half — so a
        # rotated-aware result that differs from the unrotated one proves rotation
        # actually changed the binning (guards against a no-op).
        counts_norot = main._count_points_per_cell([pts], centers, sizes,
                                                   grid_rotation_rad=0.0)
        assert not np.array_equal(counts, counts_norot)

    def test_unrotated_grid_unchanged(self):
        # Rotation 0 must behave exactly as before (regression guard).
        center, size = [0.0, 0.0, 0.5], [2.0, 1.0, 1.0]
        centers, sizes = self._axis_aligned_cells(center, size, 2, 1, 1)
        pts = np.array([[0.4, 0.0, 0.5], [-0.4, 0.0, 0.5]], dtype=np.float64)
        counts = main._count_points_per_cell([pts], centers, sizes, grid_rotation_rad=0.0)
        assert counts[1] == 1   # (+0.4, 0) -> cell 1 (x=+0.5)
        assert counts[0] == 1   # (-0.4, 0) -> cell 0 (x=-0.5)


# ---------------------------------------------------------------------------
# Terrain-following voxel grids (DEM-sampled per-column z offsets)
# ---------------------------------------------------------------------------

def _flat_dem(nx, ny, cell, origin, z):
    """A fully-valid DEM raster at a constant elevation."""
    return main.DemRaster(grid_z=[float(z)] * (nx * ny), nx=nx, ny=ny,
                          cell=cell, origin=list(origin))


class TestSampleDemColumns:
    """Pure-function tests for _sample_dem_columns (no pyhelios needed)."""

    def test_flat_dem_offsets_lift_grid_bottom_to_surface_plus_clearance(self):
        # 2x2x4 grid, size 2x2x4 (unit cells), centered so its bottom is at z=0.
        # Grid center z = 2.0 (bottom = 0.0). DEM at z=10 everywhere.
        # safety_fraction 0.5, cell height = size.z/nz = 4/4 = 1 -> clearance 0.5.
        # Each column's bottom should land at 10 + 0.5 = 10.5, so the offset added
        # to the regular lattice (whose bottom is at grid_bottom=0) is 10.5.
        offs, kept, dropped = main._sample_dem_columns(
            grid_center=[0.0, 0.0, 2.0], grid_size=[2.0, 2.0, 4.0],
            grid_nx=2, grid_ny=2, grid_nz=4, grid_rotation_rad=0.0,
            dem=_flat_dem(4, 4, 1.0, [-2.0, -2.0], 10.0), safety_fraction=0.5)
        assert dropped == 0
        assert kept.all()
        assert len(offs) == 4
        for o in offs:
            assert o == pytest.approx(10.5)

    def test_sloped_dem_gives_per_column_offsets(self):
        # DEM elevation increases with x: cell (di) has z = di. With a 2x2x2 grid
        # spanning the DEM, the +x columns should get a larger offset than -x.
        nx_d, ny_d = 4, 4
        grid_z = []
        for j in range(ny_d):
            for i in range(nx_d):
                grid_z.append(float(i))  # z rises with x
        dem = main.DemRaster(grid_z=grid_z, nx=nx_d, ny=ny_d, cell=1.0,
                             origin=[-2.0, -2.0])
        offs, kept, dropped = main._sample_dem_columns(
            grid_center=[0.0, 0.0, 1.0], grid_size=[2.0, 2.0, 2.0],
            grid_nx=2, grid_ny=2, grid_nz=2, grid_rotation_rad=0.0,
            dem=dem, safety_fraction=0.0)
        assert dropped == 0 and kept.all()
        # columns: [j*nx+i]; i=0 are -x, i=1 are +x. +x columns sample a higher DEM.
        assert offs[1] > offs[0]   # (i=1,j=0) > (i=0,j=0)
        assert offs[3] > offs[2]   # (i=1,j=1) > (i=0,j=1)

    def test_void_cell_inherits_nearest_valid(self):
        # One void (NaN) cell in the middle of an otherwise-flat DEM; the column
        # over it must inherit a finite neighbor, not be dropped.
        nan = float("nan")
        grid_z = [5.0] * 9
        grid_z[4] = nan  # center cell void
        dem = main.DemRaster(grid_z=grid_z, nx=3, ny=3, cell=1.0, origin=[-1.5, -1.5])
        offs, kept, dropped = main._sample_dem_columns(
            grid_center=[0.0, 0.0, 1.0], grid_size=[1.0, 1.0, 2.0],
            grid_nx=1, grid_ny=1, grid_nz=2, grid_rotation_rad=0.0,
            dem=dem, safety_fraction=0.0)
        # Single column samples the (void) center cell -> inherits 5.0, kept.
        assert dropped == 0
        assert kept.all()
        assert offs[0] == pytest.approx(5.0)  # grid bottom at 0 -> offset == dem_z

    def test_columns_outside_footprint_are_dropped(self):
        # Grid larger than the DEM: outer columns fall outside the raster footprint.
        # 4x4 grid over a 10-unit span -> column centers at +-3.75, +-1.25. A DEM
        # footprint of [-2, 2] catches the +-1.25 columns and drops the +-3.75 ones.
        dem = _flat_dem(4, 4, 1.0, [-2.0, -2.0], 3.0)  # footprint x,y in [-2, 2]
        offs, kept, dropped = main._sample_dem_columns(
            grid_center=[0.0, 0.0, 1.0], grid_size=[10.0, 10.0, 2.0],
            grid_nx=4, grid_ny=4, grid_nz=1, grid_rotation_rad=0.0,
            dem=dem, safety_fraction=0.0)
        assert dropped > 0
        assert not kept.all()
        assert kept.any()  # the central columns over the DEM survive
        # Exactly the inner 2x2 block of columns (|center| = 1.25) survives.
        assert kept.sum() == 4


class TestCullToGridTerrainOffsets:
    """Regression for the terrain-following cull bug: a snapped grid lifts voxel
    columns OUT of the base box's z-slab, so _cull_to_grid must widen its z-extent
    by the column-offset range or it drops the beams feeding the lifted (uphill)
    voxels — which then come back empty/hidden. (Reproduced on UpslopeTest.xml: the
    uphill i=5..7 columns, offset ~0.7-1.0 m on a 0.8 m-tall grid, returned LAD~0.)"""

    def _setup(self):
        import numpy as np
        # Base grid box: center z=0, size z=0.8 -> base z-slab [-0.4, 0.4].
        grid_center = [0.0, 0.0, 0.0]
        grid_size = [3.0, 3.0, 0.8]
        origin = np.array([0.0, 0.0, 1.0])  # a tripod ~1 m up
        # A return up in the lifted (uphill) canopy at z~0.9 — ABOVE the base box,
        # INSIDE the snapped grid once a ~1.0 m column offset lifts the voxels there.
        pts = np.array([[0.5, 0.5, 0.9]])
        return origin, grid_center, grid_size, pts

    def test_uphill_beam_culled_without_offsets(self):
        # Without offsets the cull uses the base z-slab [-0.4, 0.4]; the origin
        # (z=1) -> point (z=0.9) segment never dips into it, so the beam is dropped.
        origin, gc, gs, pts = self._setup()
        keep = main._cull_to_grid(pts, origin, gc, gs)
        assert not keep.any(), "expected the base-box cull to drop the uphill beam"

    def test_uphill_beam_kept_with_offsets(self):
        # With the column offsets, the cull z-slab stretches up to cover the lifted
        # voxels (max offset ~1.0 -> top face ~1.4), so the same beam is now kept.
        origin, gc, gs, pts = self._setup()
        offsets = [0.05, 0.5, 0.9, 1.0]  # nx*ny for a 2x2 footprint; max lifts to ~1.4
        keep = main._cull_to_grid(pts, origin, gc, gs, column_offsets=offsets)
        assert keep.all(), "column offsets must widen the cull to keep uphill beams"

    def test_offsets_none_is_unchanged(self):
        # The non-terrain path must be byte-for-byte identical (no z widening).
        origin, gc, gs, pts = self._setup()
        a = main._cull_to_grid(pts, origin, gc, gs)
        b = main._cull_to_grid(pts, origin, gc, gs, column_offsets=None)
        assert list(a) == list(b)


class TestCullToGridRotation:
    """A rotated grid's beam cull must test the ROTATED box. Testing the
    unrotated one dropped hits inside the grid while keeping the beams that
    crossed those voxels, so those voxels inverted toward zero LAD."""

    def _row(self):
        import numpy as np
        # A 20x2x3 m row grid rotated 30 degrees; scanner standing beside the row.
        gc, gs, rot = [0.0, 0.0, 1.0], [20.0, 2.0, 3.0], 30.0
        rng = np.random.default_rng(7)
        local = rng.uniform(-0.5, 0.5, size=(4000, 3)) * np.array(gs)
        th = np.radians(rot)
        pts = np.c_[local[:, 0] * np.cos(th) - local[:, 1] * np.sin(th),
                    local[:, 0] * np.sin(th) + local[:, 1] * np.cos(th),
                    local[:, 2] + gc[2]]
        origin = np.array([0.0, -5.0, 1.5])
        return pts, origin, gc, gs, rot

    def test_every_hit_inside_the_rotated_grid_is_kept(self):
        pts, origin, gc, gs, rot = self._row()
        keep = main._cull_to_grid(pts, origin, gc, gs, rotation_deg=rot)
        assert keep.all()
        # The unrotated box really does miss many of them, so the rotation is
        # what keeps them (a sanity check that this test can fail).
        assert not main._cull_to_grid(pts, origin, gc, gs).all()

    def test_a_beam_that_never_crosses_the_rotated_grid_is_culled(self):
        import numpy as np
        _pts, origin, gc, gs, rot = self._row()
        # Along y = -5 from the scanner: below the rotated row at every x.
        far = np.array([[8.0, -5.0, 1.5]])
        assert not main._cull_to_grid(far, origin, gc, gs, rotation_deg=rot).any()

    def test_per_beam_origins_rotate_too(self):
        import numpy as np
        pts, origin, gc, gs, rot = self._row()
        per_beam = np.repeat(origin[None, :], len(pts), axis=0)
        np.testing.assert_array_equal(
            main._cull_to_grid(pts, per_beam, gc, gs, rotation_deg=rot),
            main._cull_to_grid(pts, origin, gc, gs, rotation_deg=rot))


class TestLADTerrainFollow:
    """Request-path tests with pyhelios stubbed."""

    def _terrain_request(self, tmp_path, dem, nx=2, ny=2, nz=2, **over):
        f = tmp_path / "scan.xyz"
        f.write_text("0.1 0.1 0.5 0\n-0.1 0.0 0.6 0\n0.2 -0.1 0.4 0\n9.0 9.0 9.0 1\n")
        grid = main.HeliosGrid(center=[0, 0, 1.0], size=[2, 2, 2], nx=nx, ny=ny, nz=nz)
        scan = main.HeliosScanEntry(file_path=str(f), ascii_format="x y z is_miss",
                                    origin=[0, 0, 5], return_type="single")
        return main.LADComputeRequest(
            scans=[scan], grid=grid, lmax=0.1, max_aspect_ratio=4.0, min_voxel_hits=1,
            terrain_follow=True, dem=dem, **over)

    def test_offsets_passed_to_addgrid(self, tmp_path, stub_pyhelios):
        dem = _flat_dem(4, 4, 1.0, [-2.0, -2.0], 10.0)
        # safety_fraction 0.5 + cell height (size.z/nz = 2/2 = 1) -> clearance 0.5,
        # so each column's offset is dem(10) + 0.5 - grid_bottom(0) = 10.5.
        result = main._do_lad_computation(
            self._terrain_request(tmp_path, dem, safety_fraction=0.5))
        assert result["success"] is True
        assert result["terrain_follow"] is True
        assert result["dropped_columns"] == 0
        cloud = stub_pyhelios.instances[-1]
        addgrid = [c for c in cloud.calls if c[0] == "addGrid"][-1]
        column_offsets = addgrid[5]
        assert column_offsets is not None
        assert len(column_offsets) == 4   # nx*ny
        # flat DEM at 10, clearance 0.5*(2/2)=0.5, grid bottom 0 -> offset 10.5
        for o in column_offsets:
            assert o == pytest.approx(10.5)
        # Reported cell centers track the lifted columns (bottom layer z ~ 11.0).
        zmin = min(c["center"][2] for c in result["cells"])
        assert zmin == pytest.approx(11.0, abs=1e-6)  # 0.5 (cell mid) + 10.5 offset

    def test_terrain_follow_requires_dem(self, tmp_path, stub_pyhelios):
        req = self._terrain_request(tmp_path, _flat_dem(4, 4, 1.0, [-2.0, -2.0], 1.0))
        object.__setattr__(req, "dem", None)
        result = main._do_lad_computation(req)
        assert result["success"] is False
        assert "dem" in result["error"].lower()

    def test_dropped_columns_excluded_and_reported(self, tmp_path, stub_pyhelios):
        # The grid is center=[0,0,1], size=[2,2,2], 2x2 columns: each column footprint
        # is 1x1 m, so the +x columns span x in [0,1] and the -x columns x in [-1,0].
        # A DEM covering only x in [-2,0] (and all y) leaves the +x columns' ENTIRE
        # footprint outside it, so they drop. A column is kept if ANY part of its
        # footprint overlaps the DEM (the whole-cell-clears-ground rule samples the
        # footprint, not just the center).
        dem = main.DemRaster(grid_z=[4.0] * (4 * 4), nx=4, ny=4, cell=1.0,
                             origin=[-2.0, -2.0])  # footprint x,y in [-2, 2]
        # Shrink to the -x half: only x in [-2, 0].
        dem = main.DemRaster(grid_z=[4.0] * (2 * 4), nx=2, ny=4, cell=1.0,
                             origin=[-2.0, -2.0])  # x in [-2, 0], y in [-2, 2]
        req = self._terrain_request(tmp_path, dem, nx=2, ny=2, nz=1)
        result = main._do_lad_computation(req)
        # The 2 +x columns (footprint x in [0,1]) lie outside the DEM and drop;
        # the 2 -x columns (x in [-1,0]) overlap it and are kept.
        assert result["dropped_columns"] == 2
        assert len(result["cells"]) == 2
        assert any("dropped" in w.lower() for w in result.get("warnings", []))

    def test_all_columns_dropped_errors(self, tmp_path, stub_pyhelios):
        # DEM far away from the grid -> every column outside footprint.
        dem = _flat_dem(2, 2, 1.0, [1000.0, 1000.0], 4.0)
        result = main._do_lad_computation(self._terrain_request(tmp_path, dem))
        assert result["success"] is False
        assert "outside the dem" in result["error"].lower()


class TestCountPointsTerrain:
    """_count_points_per_cell must bin correctly when columns are z-shifted."""

    def test_terrain_offsets_restore_regular_binning(self):
        # 1x1x2 grid, one column lifted by +10. A point at z = 10.5 (world) sits in
        # the LOWER terrain cell (whose world z-range is [10, 11]); without terrain
        # awareness it would bin against an unshifted [0,2] lattice and miss.
        nx, ny, nz = 1, 1, 2
        col_off = [10.0]
        # cells (unrotated lattice z 0.5/1.5) + offset 10 -> world centers 10.5/11.5
        centers = [main_vec(0.0, 0.0, 0.5 + 10.0), main_vec(0.0, 0.0, 1.5 + 10.0)]
        sizes = [main_vec(1.0, 1.0, 1.0), main_vec(1.0, 1.0, 1.0)]
        pts = np.array([[0.0, 0.0, 10.4], [0.0, 0.0, 11.6]], dtype=np.float64)
        counts = main._count_points_per_cell(
            [pts], centers, sizes, grid_rotation_rad=0.0,
            column_z_offsets=col_off, ndiv=(nx, ny, nz))
        assert counts[0] == 1   # 10.4 -> lower terrain cell [10,11]
        assert counts[1] == 1   # 11.6 -> upper terrain cell [11,12]


class TestLADGthetaOverride:
    """A static scan can skip triangulation and invert with a supplied G(theta)."""

    def _static_request(self, tmp_path, **over):
        f = tmp_path / "scan.xyz"
        f.write_text("0.1 0.1 0.5 0\n-0.1 0.0 0.6 0\n0.2 -0.1 0.4 0\n9.0 9.0 9.0 1\n")
        grid = main.HeliosGrid(center=[0, 0, 0.5], size=[1, 1, 1], nx=1, ny=1, nz=1)
        scan = main.HeliosScanEntry(file_path=str(f), ascii_format="x y z is_miss",
                                    origin=[0, 0, 5], return_type="single")
        return main.LADComputeRequest(scans=[scan], grid=grid, lmax=0.1,
                                      max_aspect_ratio=4.0, min_voxel_hits=1, **over)

    def test_override_skips_triangulation_and_passes_gtheta(self, tmp_path, stub_pyhelios):
        req = self._static_request(tmp_path, gtheta_override=True, gtheta=0.5)
        result = main._do_lad_computation(req)
        assert result["success"] is True
        cloud = stub_pyhelios.instances[-1]
        names = [c[0] for c in cloud.calls]
        # The override path must NOT triangulate...
        assert "triangulate" not in names
        # ...and must pass the supplied G(theta) to calculateLeafArea.
        cla = [c for c in cloud.calls if c[0] == "calculateLeafArea"][-1]
        assert cla[3] == pytest.approx(0.5)   # (name, min_hits, element_width, Gtheta)

    def test_static_without_override_still_triangulates(self, tmp_path, stub_pyhelios):
        req = self._static_request(tmp_path)
        req.gtheta_estimator = "own_beam"
        result = main._do_lad_computation(req)
        assert result["success"] is True
        cloud = stub_pyhelios.instances[-1]
        names = [c[0] for c in cloud.calls]
        assert "triangulate" in names
        cla = [c for c in cloud.calls if c[0] == "calculateLeafArea"][-1]
        assert cla[3] is None   # Helios's own triangulated G(theta): nothing supplied

    def test_static_default_triangulates_and_supplies_the_liad_g(self, tmp_path, stub_pyhelios):
        result = main._do_lad_computation(self._static_request(tmp_path))
        assert result["success"] is True and result["gtheta_estimator"] == "liad"
        cloud = stub_pyhelios.instances[-1]
        assert "triangulate" in [c[0] for c in cloud.calls]
        cla = [c for c in cloud.calls if c[0] == "calculateLeafArea"][-1]
        assert isinstance(cla[3], list) and all(0 < g <= 1 for g in cla[3])
        assert not any("gtheta_estimator" in w for w in result["warnings"])

    def test_override_defaults_gtheta_to_half_with_warning(self, tmp_path, stub_pyhelios):
        # Override on but no gtheta supplied -> default 0.5 + a warning.
        req = self._static_request(tmp_path, gtheta_override=True)
        result = main._do_lad_computation(req)
        assert result["success"] is True
        cloud = stub_pyhelios.instances[-1]
        cla = [c for c in cloud.calls if c[0] == "calculateLeafArea"][-1]
        assert cla[3] == pytest.approx(0.5)
        assert any("g(theta)" in w.lower() for w in result.get("warnings", []))

    def test_override_rejects_reused_mesh(self, tmp_path, stub_pyhelios):
        # A reused triangulation is incompatible with a G(theta) override.
        req = self._static_request(tmp_path, gtheta_override=True, gtheta=0.5)
        fake_mesh = (np.zeros((3, 3), np.float32),
                     np.array([[0, 1, 2]], np.int64),
                     np.array([0], np.int32))
        result = main._do_lad_computation(req, reuse_mesh=fake_mesh)
        assert result["success"] is False
        assert "override" in result["error"].lower() or "g(theta)" in result["error"].lower()


class TestSnapGridEndpoint:
    """POST /api/lad/snap-grid runs _sample_dem_columns (single source of truth)."""

    def test_snap_returns_offsets_tracking_slope(self):
        # DEM elevation rises with x; the snapped columns' offsets must rise too.
        nx_d, ny_d = 4, 4
        grid_z = [float(i) for j in range(ny_d) for i in range(nx_d)]
        dem = main.DemRaster(grid_z=grid_z, nx=nx_d, ny=ny_d, cell=1.0,
                             origin=[-2.0, -2.0])
        grid = main.HeliosGrid(center=[0, 0, 1.0], size=[2, 2, 2], nx=2, ny=2, nz=2)
        req = main.SnapGridRequest(grid=grid, dem=dem, safety_fraction=0.0)
        # Call the helper the endpoint wraps (avoids spinning up the ASGI app).
        import math as _m
        offsets, kept, dropped = main._sample_dem_columns(
            grid.center, grid.size, grid.nx, grid.ny, grid.nz,
            _m.radians(grid.rotation), dem, req.safety_fraction)
        assert dropped == 0 and kept.all()
        # +x columns sample a higher DEM than -x columns.
        assert offsets[1] > offsets[0]
        assert offsets[3] > offsets[2]


class TestLADAuthoritativeOffsets:
    """A snapped grid's column_offsets are used verbatim; the DEM is NOT re-sampled."""

    def _request(self, tmp_path, **grid_over):
        f = tmp_path / "scan.xyz"
        f.write_text("0.1 0.1 0.5 0\n-0.1 0.0 0.6 0\n0.2 -0.1 0.4 0\n9.0 9.0 9.0 1\n")
        grid = main.HeliosGrid(center=[0, 0, 1.0], size=[2, 2, 2], nx=2, ny=2, nz=1,
                               **grid_over)
        scan = main.HeliosScanEntry(file_path=str(f), ascii_format="x y z is_miss",
                                    origin=[0, 0, 5], return_type="single")
        return main.LADComputeRequest(scans=[scan], grid=grid, lmax=0.1,
                                      max_aspect_ratio=4.0, min_voxel_hits=1)

    def test_offsets_used_verbatim_without_resampling(self, tmp_path, stub_pyhelios, monkeypatch):
        # If _do_lad_computation re-sampled the DEM, this would blow up — proving
        # the authoritative path skips it entirely.
        def _boom(*a, **k):
            raise AssertionError("_sample_dem_columns must NOT run for an authoritative grid")
        monkeypatch.setattr(main, "_sample_dem_columns", _boom)

        offs = [1.0, 2.0, 3.0, 4.0]  # nx*ny = 4
        req = self._request(tmp_path, column_offsets=offs)
        result = main._do_lad_computation(req)
        assert result["success"] is True
        assert result["terrain_follow"] is True
        cloud = stub_pyhelios.instances[-1]
        addgrid = [c for c in cloud.calls if c[0] == "addGrid"][-1]
        assert list(addgrid[5]) == offs   # passed straight through to addGrid

    def test_kept_columns_drop_excludes_cells(self, tmp_path, stub_pyhelios):
        # Mark one column dropped; its cells must be excluded from the result.
        offs = [1.0, 2.0, 3.0, 4.0]
        kept = [True, False, True, True]   # column 1 dropped
        req = self._request(tmp_path, column_offsets=offs, kept_columns=kept)
        result = main._do_lad_computation(req)
        assert result["success"] is True
        # nz=1 so cells == columns; 3 kept of 4.
        assert len(result["cells"]) == 3
        assert result["dropped_columns"] == 1

    def test_wrong_length_offsets_error(self, tmp_path, stub_pyhelios):
        req = self._request(tmp_path, column_offsets=[1.0, 2.0])  # need 4
        result = main._do_lad_computation(req)
        assert result["success"] is False
        assert "column_offsets" in result["error"]

    def test_all_columns_dropped_errors(self, tmp_path, stub_pyhelios):
        req = self._request(tmp_path, column_offsets=[1.0, 2.0, 3.0, 4.0],
                            kept_columns=[False, False, False, False])
        result = main._do_lad_computation(req)
        assert result["success"] is False
        assert "no valid columns" in result["error"].lower()


def _leafcube_entry(sid, *, misses=True, timed=False, shift=None, label=None):
    """The single-return leaf cube as a session, stored under `shift`."""
    d = np.loadtxt(_FIXTURE_XYZ)
    d = d if misses else d[d[:, 3] == 0]
    move = np.zeros(3) if shift is None else np.asarray(shift, float)
    main._cloud_sessions[sid] = main.CloudSession(
        session_id=sid, source_path="", ascii_format=None, column_plan=None,
        positions=d[:, :3] - move, colors=None, intensity=None,
        extras={"is_miss": d[:, 3].astype(np.uint8)} if misses else {}, extra_dims_meta=[],
        timestamps=np.arange(len(d)) * 1e-5 if timed else None,
        deleted=np.zeros(len(d), bool), deleted_history=[], octree_cache_id=None,
        created_at=0.0, world_shift=None if shift is None else move)
    return main.HeliosScanEntry(
        session_id=sid, label=label or sid, origin=(np.array([-5.0, 0.0, 0.5]) - move).tolist(),
        n_theta=2600, n_phi=5200, theta_min=0, theta_max=180, phi_min=0, phi_max=360,
        return_type="single")


@pytest.fixture
def drop_sessions():
    before = set(main._cloud_sessions)
    yield
    for sid in set(main._cloud_sessions) - before:
        main._cloud_sessions.pop(sid)


def _two_scan_lad(a, b):
    return main._do_lad_computation(main.LADComputeRequest(
        scans=[a, b], grid=main.HeliosGrid(center=[0, 0, 0.5], size=[1, 1, 1], nx=1, ny=1, nz=1),
        lmax=0.04, max_aspect_ratio=10, min_voxel_hits=1, gtheta=0.5, gtheta_override=True))


@pytest.mark.parametrize("timed", [True, False])
def test_a_scan_without_misses_is_named_even_beside_one_that_has_them(drop_sessions, timed):
    """Its times silenced the warning, from when LAD recovered misses itself."""
    pytest.importorskip("pyhelios")
    r = _two_scan_lad(_leafcube_entry("has"), _leafcube_entry("lacks", misses=False, timed=timed))
    assert r["success"] is True, r.get("error")
    note, = [w for w in r["warnings"] if "no sky/miss points" in w]
    assert "'lacks'" in note
    assert ("Run Backfill Misses" in note) == timed
    both = _two_scan_lad(_leafcube_entry("has"), _leafcube_entry("has2", timed=timed))
    assert not [w for w in both["warnings"] if "no sky/miss points" in w]


@pytest.mark.parametrize("other", [[1.0, 0.0, 0.0], None])
def test_scans_under_different_global_shifts_are_refused(drop_sessions, other):
    """Two scans of one site imported separately; 1 m apart, LAD read 45% low."""
    pytest.importorskip("pyhelios")
    shift = np.array([2.0, 0.0, 0.0])
    a, b = _leafcube_entry("a", shift=shift), _leafcube_entry("b", shift=other)
    grid = main.HeliosGrid(center=[-2.0, 0, 0.5], size=[1, 1, 1], nx=1, ny=1, nz=1)
    lad = main._do_lad_computation(main.LADComputeRequest(
        scans=[a, b], grid=grid, lmax=0.04, min_voxel_hits=1, gtheta=0.5, gtheta_override=True))
    assert lad["success"] is False and "different global shifts" in lad["error"]
    tri = main._do_helios_computation(main.HeliosTriangulationRequest(
        scans=[a, b], grid=grid, lmax=0.04))
    assert tri["success"] is False and "different global shifts" in tri["error"]

    # The same shift on both, or a lone scan, is what it always was.
    c = _leafcube_entry("c", shift=shift)
    request = main.LADComputeRequest(scans=[a, c], grid=grid, lmax=0.04, min_voxel_hits=1,
                                     gtheta=0.5, gtheta_override=True)
    assert main._do_lad_computation(request)["success"] is True

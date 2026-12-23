"""Block-tiled leaf-area inversion (helios-core v1.3.86).

A voxel grid whose inversion scratch would not fit is inverted one block of the
lattice at a time, so the per-voxel accumulators are sized to the block. The
planner must tile the lattice exactly once, and a tiled inversion must give the
whole-grid result exactly, on both the triangulated and supplied-G(theta) paths.
"""
import os
import re

import numpy as np
import pytest

import main

_FIXTURE_DIR = os.path.join(os.path.dirname(__file__), "fixtures", "lad-leafcube")
_FIXTURE_XYZ = os.path.join(_FIXTURE_DIR, "leafcube.xyz")


@pytest.mark.parametrize("dims,max_cells", [
    ((5, 4, 3), 1), ((5, 4, 3), 7), ((5, 4, 3), 12), ((5, 4, 3), 1000),
    ((1, 1, 9), 4), ((7, 1, 2), 5), ((3, 3, 3), 9),
])
def test_blocks_tile_the_lattice_exactly_once(dims, max_cells):
    nx, ny, nz = dims
    seen = np.zeros(dims, dtype=np.int32)
    for lo, hi in main._lad_lattice_blocks(nx, ny, nz, max_cells):
        size = (hi[0] - lo[0] + 1) * (hi[1] - lo[1] + 1) * (hi[2] - lo[2] + 1)
        assert size <= max_cells
        seen[lo[0]:hi[0] + 1, lo[1]:hi[1] + 1, lo[2]:hi[2] + 1] += 1
    assert (seen == 1).all()


def test_blocks_keep_whole_columns_when_a_column_fits():
    for lo, hi in main._lad_lattice_blocks(6, 6, 4, 16):
        assert lo[2] == 0 and hi[2] == 3


def test_block_limit_follows_the_budget_and_is_pinnable(monkeypatch):
    monkeypatch.delenv("PHYTOGRAPH_LAD_BLOCK_CELLS", raising=False)
    monkeypatch.setattr(main.memory_budget, "budget_bytes", lambda: 4 * 2**20)
    limit = main._lad_block_cells_limit(10_000_000)
    assert limit is not None and 1 <= limit < 10_000_000
    monkeypatch.setenv("PHYTOGRAPH_LAD_BLOCK_CELLS", "3")
    assert main._lad_block_cells_limit(8) == 3


def test_scratch_estimate_follows_the_helios_structs():
    """The per-voxel figure is read off helios-core's structs, so a change to them must be
    seen here: it was 256 B against a real 4 kB, and fine grids were never split."""
    header = os.path.join(os.path.dirname(main.__file__), "..", "pyhelios", "helios-core",
                          "plugins", "lidar", "include", "LiDAR.h")
    if not os.path.isfile(header):
        pytest.skip("helios-core sources not present")
    with open(header, encoding="utf-8") as fh:
        text = fh.read()

    def constant(name):
        return int(re.search(rf"constexpr size_t {name} = (\d+);", text).group(1))

    samples = 4 * constant("DR_HISTOGRAM_THRESHOLD")
    histogram = 12 * constant("DR_HISTOGRAM_BINS")

    def fields(struct):
        body = re.sub(r"//.*", "", text[text.index(f"struct {struct} {{"):])
        members = body[:body.index("(")]                    # up to the first method
        return re.findall(r"^\s*(std::vector<\w+>|float|size_t) \w+", members, re.M)

    # Three vectors, a float (padded) and a count per accumulator; three doubles beside it.
    assert fields("PathLengthAccumulator") == [
        "std::vector<float>", "std::vector<uint32_t>", "std::vector<double>", "float", "size_t"]
    assert fields("TransmissionSums") == ["std::vector<double>"] * 3 + ["std::vector<PathLengthAccumulator>"]
    assert main._LAD_SCRATCH_BYTES_PER_CELL_THREAD == 24 + 88 + max(samples, histogram)


def test_a_fine_grid_is_split_on_a_laptop(monkeypatch):
    """100 x 100 x 50 voxels on 10 threads can need 20 GB. The old estimate said 1.2 GB."""
    monkeypatch.delenv("PHYTOGRAPH_LAD_BLOCK_CELLS", raising=False)
    monkeypatch.setattr(main.thread_cap, "cpu_count", lambda: 10)
    monkeypatch.setattr(main.memory_budget, "budget_bytes", lambda: 8 * 2**30)     # a 16 GB laptop
    limit = main._lad_block_cells_limit(500_000)
    assert limit is not None and main._lad_scratch_bytes(limit) <= 2 * 2**30
    assert main._lad_block_cells_limit(500_000, sum_sets=4) == pytest.approx(limit / 4, abs=1)
    assert main._lad_block_cells_limit(40 * 40 * 20) is None


def _request(gtheta=None, estimator="liad"):
    scan = main.HeliosScanEntry(
        file_path=_FIXTURE_XYZ, ascii_format="x y z is_miss", origin=[-5.0, 0.0, 0.5],
        n_theta=2600, n_phi=5200, theta_min=0, theta_max=180,
        phi_min=0, phi_max=360, return_type="single")
    # A static scan takes the supplied-G(theta) path only with the override set.
    extra = ({"gtheta_estimator": estimator} if gtheta is None
             else {"gtheta": gtheta, "gtheta_override": True})
    return main.LADComputeRequest(
        scans=[scan],
        grid=main.HeliosGrid(center=[0, 0, 0.5], size=[1, 1, 1], nx=2, ny=2, nz=2),
        lmax=0.04, max_aspect_ratio=10, min_voxel_hits=1, **extra)


def _cells(result):
    return {tuple(round(v, 6) for v in c["center"]): c for c in result["cells"]}


@pytest.mark.skipif(not os.path.isfile(_FIXTURE_XYZ), reason="lad-leafcube fixture not present")
@pytest.mark.parametrize("gtheta,estimator", [(None, "own_beam"), (None, "liad"), (0.5, None)],
                         ids=["triangulated-own-beam", "triangulated-liad", "supplied-gtheta"])
def test_tiled_inversion_gives_the_whole_grid_result(monkeypatch, gtheta, estimator):
    pytest.importorskip("pyhelios")
    from pyhelios import LiDARCloud

    monkeypatch.delenv("PHYTOGRAPH_LAD_BLOCK_CELLS", raising=False)
    whole = main._do_lad_computation(_request(gtheta, estimator))
    assert whole["success"] is True, whole.get("error")

    calls = []
    real = LiDARCloud.calculateLeafAreaBlock

    def spy(self, *args, **kwargs):
        calls.append(kwargs.get("Gtheta"))
        return real(self, *args, **kwargs)

    monkeypatch.setattr(LiDARCloud, "calculateLeafAreaBlock", spy)
    monkeypatch.setenv("PHYTOGRAPH_LAD_BLOCK_CELLS", "1")
    tiled = main._do_lad_computation(_request(gtheta, estimator))
    assert tiled["success"] is True, tiled.get("error")
    # Not vacuous: all eight voxels were inverted as single-voxel blocks.
    assert len(calls) == 8
    # ...and on the path this case names: Helios's own triangulated G passes none; the
    # LIAD estimate and a supplied G(theta) pass one.
    assert all((g is None) == (estimator == "own_beam") for g in calls), calls

    a, b = _cells(whole), _cells(tiled)
    assert a.keys() == b.keys() and len(a) == 8
    for key in a:
        for field in ("lad", "gtheta", "beam_count"):
            if field in a[key]:
                assert b[key][field] == a[key][field], (key, field, a[key][field], b[key][field])
    assert tiled.get("cropped_returns") == whole.get("cropped_returns")


@pytest.mark.skipif(not os.path.isfile(_FIXTURE_XYZ), reason="lad-leafcube fixture not present")
def test_an_oversized_terrain_grid_is_inverted_whole_with_a_warning(monkeypatch):
    """Terrain-following columns are not a lattice Helios can split, so say what it costs."""
    pytest.importorskip("pyhelios")
    monkeypatch.delenv("PHYTOGRAPH_LAD_BLOCK_CELLS", raising=False)
    request = _request(0.5)
    request.grid.column_offsets = [0.0, 0.01, 0.0, 0.01]

    def size_warnings():
        result = main._do_lad_computation(request)
        assert result["success"] is True, result.get("error")
        return [w for w in result["warnings"] if "cannot be inverted in parts" in w]

    assert size_warnings() == []
    monkeypatch.setattr(main.memory_budget, "budget_bytes", lambda: 1024)
    assert len(size_warnings()) == 1

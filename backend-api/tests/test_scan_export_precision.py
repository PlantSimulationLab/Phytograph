"""The Helios XML bundle must hold what the session holds.

The bundle is the default for exporting a scan, and its data files used to be
written by helios-core's `exportPointCloud`: 6 significant digits, from single-
precision coordinates. A GPS week-second then has no decimals left, so 5,000
distinct pulse times came out as one and LAD could not run on the re-import;
UTM points moved by up to 5 m; RGB was dropped without a word; and a scan
imported with a global shift was written in its local frame, with the shift
recorded nowhere. Every other export format already got all four right.
"""

import re
import time

import numpy as np
import pytest

import main

pytest.importorskip("pyhelios")

N = 500
_SHIFT = np.array([609000.0, 4264000.0, 0.0])
_LOCAL_ORIGIN = np.array([133.0, 799.0, 22.0])
_TIMES = 345678.0 + np.arange(N) / 300_000.0
_ID = 16_777_217 + np.arange(N)          # past float32's whole numbers


@pytest.fixture(params=[True, False], ids=["shifted", "unshifted"])
def scan(request):
    """A UTM scan with GPS times and color, stored with and without a shift."""
    rng = np.random.default_rng(1)
    world = _SHIFT + _LOCAL_ORIGIN + rng.uniform(-10.0, 10.0, (N, 3)).round(4)
    shift = _SHIFT if request.param else np.zeros(3)
    colors = rng.integers(0, 256, (N, 3)).astype(np.uint16) * 257
    sess = main.CloudSession(
        session_id="export_precision", source_path="<test>", ascii_format=None,
        column_plan=None, positions=world - shift, colors=colors, intensity=None,
        extras={"mydev": np.linspace(-1.0, 1.0, N).astype(np.float32),
                "pulse_id": _ID.astype(np.float64)},
        extra_dims_meta=[], deleted=np.zeros(N, dtype=bool), deleted_history=[],
        octree_cache_id=None, created_at=time.time(),
        world_shift=shift.copy() if request.param else None, timestamps=_TIMES.copy())
    main._cloud_sessions[sess.session_id] = sess
    yield {"world": world, "colors": colors // 257, "shift": shift,
           "origin": (_SHIFT + _LOCAL_ORIGIN - shift).tolist()}
    main._cloud_sessions.pop(sess.session_id, None)


def _export(tmp_path, scan, columns=None, grids=None, **entry):
    res = main._do_scan_export(main.ScanExportRequest(
        scans=[{"session_id": "export_precision", "origin": scan["origin"],
                "n_theta": 10, "n_phi": 10, "columns": columns, **entry}],
        base_name="b", write_xml=True, dest_dir=str(tmp_path), grids=grids))
    assert res["success"] is True, res.get("error")
    assert res["point_count"] == N
    xml = (tmp_path / "b.xml").read_text()
    lines = (tmp_path / "b.xyz").read_text().splitlines()
    header = lines[0].lstrip("# ").split()
    # The XML's column list and the file's own header must agree.
    assert re.search(r"<ASCII_format>(.*?)</ASCII_format>", xml).group(1).split() == header
    rows = np.array([[float(v) for v in ln.split()] for ln in lines[1:]])
    assert rows.shape == (N, len(header))
    return xml, header, rows


def test_coordinates_times_colors_and_ids_survive(tmp_path, scan):
    cols = ["x", "y", "z", "timestamp", "r", "g", "b", "mydev", "pulse_id"]
    xml, header, rows = _export(tmp_path, scan, columns=cols)
    assert header == ["x", "y", "z", "timestamp", "r255", "g255", "b255", "mydev", "pulse_id"]
    np.testing.assert_allclose(rows[:, :3], scan["world"], rtol=0, atol=1e-6)
    np.testing.assert_array_equal(rows[:, 3], _TIMES)
    np.testing.assert_array_equal(rows[:, 4:7], scan["colors"])
    np.testing.assert_array_equal(rows[:, 7].astype(np.float32),
                                  np.linspace(-1.0, 1.0, N).astype(np.float32))
    np.testing.assert_array_equal(rows[:, 8], _ID)
    origin = [float(v) for v in re.search(r"<origin>(.*?)</origin>", xml).group(1).split()]
    np.testing.assert_allclose(origin, _SHIFT + _LOCAL_ORIGIN, rtol=0, atol=1e-6)


def test_colors_are_written_without_a_column_list(tmp_path, scan):
    _xml, header, rows = _export(tmp_path, scan)
    at = header.index("r255")
    np.testing.assert_array_equal(rows[:, at:at + 3], scan["colors"])


def test_a_grid_is_written_in_the_same_world_frame(tmp_path, scan):
    local = np.asarray(scan["origin"])
    xml, _h, _r = _export(tmp_path, scan, grids=[main.ScanExportGrid(
        center=local.tolist(), size=[1.0, 2.0, 3.0], nx=1, ny=1, nz=1)])
    center = [float(v) for v in re.search(r"<center>(.*?)</center>", xml).group(1).split()]
    np.testing.assert_allclose(center, _SHIFT + _LOCAL_ORIGIN, rtol=0, atol=1e-6)


def test_a_spinning_scan_keeps_its_origin_and_trajectory(tmp_path, scan):
    _export(tmp_path, scan, scan_pattern="spinning_multibeam",
            beam_elevation_angles_deg=[5.0, -5.0], scan_azimuth_offset=30.0)
    traj = np.loadtxt(tmp_path / "b_traj.csv")
    assert traj.shape == (2, 8)
    np.testing.assert_allclose(traj[:, 1:4], [_SHIFT + _LOCAL_ORIGIN] * 2, rtol=0, atol=1e-6)
    np.testing.assert_allclose(traj[:, 4:], [[0, 0, np.sin(np.pi / 12), np.cos(np.pi / 12)]] * 2)

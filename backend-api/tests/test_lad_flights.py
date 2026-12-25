"""Leaf area from scans flown over the ground, against real Helios: several returns a pulse,
and no sky/miss points. A canopy of known leaf area is flown over; what passes through it
comes back from the ground, so nothing is missing.
"""
import time

import numpy as np
import pytest

import main

pytest.importorskip("pyhelios")

LAD, G, DEPTH = 0.8, 0.5, 4.0           # m2/m3, projection, canopy from z = 1 to 5
RASTER = dict(n_theta=1000, n_phi=1000, theta_min=90, theta_max=180, phi_min=0, phi_max=360)


def _flight(n=60_000, returns=1, down=True, seed=0):
    """One pass over the canopy at 40 m (or a look up through it from the ground). Returns
    positions, times, origins, return number and count. A pulse is `returns` thin rays, each
    stopped by its first leaf, which Beer's law puts at an exponential distance; those that
    reach the ground come back as one return."""
    rng = np.random.default_rng(seed)
    t = 1000.0 + np.arange(n) * 1e-5
    s = np.linspace(-15, 15, n)
    o = np.column_stack([s, 0.3 * np.sin(s), np.full(n, 40.0 if down else 0.0)])
    a = np.radians(rng.uniform(-20, 20, n))
    d = np.column_stack([0 * a, np.sin(a), (-1 if down else 1) * np.cos(a)])
    top = 5.0 if down else 1.0
    enter = (np.abs(top - o[:, 2])) / np.cos(a)
    path = np.sort(enter[:, None] + rng.exponential(1 / (LAD * G), (n, returns)), axis=1)
    inside = path < (enter + DEPTH / np.cos(a))[:, None]
    ranges = np.column_stack([np.where(inside, path, np.nan), np.full(n, np.nan)])
    if down:                                        # what is left reaches the ground
        rows, col = np.arange(n), inside.sum(1)
        free = col < returns
        ranges[rows[free], col[free]] = 40.0 / np.cos(a[free])
    ok = np.isfinite(ranges)
    pulse, index = np.nonzero(ok)
    xyz = o[pulse] + d[pulse] * ranges[ok][:, None]
    return dict(xyz=xyz, t=t[pulse], origins=o[pulse], index=index + 1.0,
                count=ok.sum(1)[pulse].astype(float), pose=(t, o))


def _run(monkeypatch, f, how="trajectory", stored=False, extra=None, multi=True, **over):
    if stored:
        monkeypatch.setenv("PHYTOGRAPH_LAD_STREAM", "0")
    columns = {"target_index": f["index"], "target_count": f["count"]} if multi else {}
    sess = main.CloudSession(
        session_id="flight", source_path="", ascii_format="", column_plan=None, positions=f["xyz"],
        colors=None, intensity=None, extras={**columns, **(extra or {})}, extra_dims_meta=[],
        timestamps=f["t"], beam_origins=f["origins"] if how == "origins" else None,
        deleted=np.zeros(len(f["t"]), bool), deleted_history=[], octree_cache_id=None,
        created_at=time.time())
    for k, v in over.items():
        setattr(sess, k, v)
    t, o = f["pose"]
    trajectory = None if how == "origins" else main.PoseStream(poses=[
        main.PoseSample(t=float(t[i]), x=float(o[i, 0]), y=float(o[i, 1]), z=float(o[i, 2]),
                        qx=0, qy=0, qz=0, qw=1) for i in range(0, len(t), 50)])
    with main._cloud_session_lock:
        main._cloud_sessions["flight"] = sess
    try:
        return main._do_lad_computation(main.LADComputeRequest(
            scans=[main.HeliosScanEntry(session_id="flight", label="Flight 1", origin=[0, 0, 40],
                                        trajectory=trajectory, **RASTER)],
            grid=main.HeliosGrid(center=[0, 0, 3], size=[16, 10, 4], nx=2, ny=2, nz=2),
            min_voxel_hits=5, gtheta=G, gtheta_override=True))
    finally:
        with main._cloud_session_lock:
            main._cloud_sessions.pop("flight", None)


def _lad(result):
    assert result["success"], result.get("error")
    return np.array([c["lad"] for c in result["cells"]])


@pytest.mark.parametrize("stored", [False, True], ids=["streamed", "stored"])
@pytest.mark.parametrize("how", ["trajectory", "origins"])
def test_a_flight_without_misses_gives_the_true_leaf_area(monkeypatch, how, stored):
    result = _run(monkeypatch, _flight(), how, stored, multi=False)
    np.testing.assert_allclose(_lad(result), LAD, rtol=0.05)
    assert [w for w in result["warnings"] if "'Flight 1' has no sky/miss points and looks down" in w]


@pytest.mark.parametrize("stored", [False, True], ids=["streamed", "stored"])
@pytest.mark.parametrize("how", ["trajectory", "origins"])
def test_several_returns_a_pulse(monkeypatch, how, stored):
    """Helios checks that returns sharing a time lie along one beam. It was told the scan stood
    still, and refused every such flight, blaming the timestamps."""
    f = _flight(returns=2)
    assert f["count"].max() == 2
    result = _run(monkeypatch, f, how, stored)
    assert result["is_multi_return"]
    np.testing.assert_allclose(_lad(result), LAD, rtol=0.05)


def test_a_flight_whose_misses_are_all_outside_the_grid(monkeypatch):
    """Helios refuses to invert without one. The one LAD adds then, as it does for a flight
    with none at all, crosses no voxel and changes nothing."""
    f = _flight(returns=2)
    without = _run(monkeypatch, f)
    up = {k: np.concatenate([f[k], v]) for k, v in dict(
        xyz=[[0, 0, 900.0]], t=[999.0], origins=[[-15, 0, 40.0]], index=[1.0], count=[1.0]).items()}
    recorded = _run(monkeypatch, {**up, "pose": f["pose"]},
                    extra={"is_miss": np.r_[np.zeros(len(f["t"])), 1.0]})
    np.testing.assert_array_equal(_lad(without), _lad(recorded))
    assert [c["hit_count"] for c in without["cells"]] == [c["hit_count"] for c in recorded["cells"]]


def test_lost_pulses_do_not_matter(monkeypatch):
    f = _flight()
    kept = np.random.default_rng(1).random(len(f["t"])) > 0.1
    some = {k: v if k == "pose" else v[kept] for k, v in f.items()}
    np.testing.assert_allclose(_lad(_run(monkeypatch, some, multi=False)),
                               _lad(_run(monkeypatch, f, multi=False)), rtol=0.03)


def test_a_moving_scan_that_looks_up_still_needs_misses(monkeypatch):
    result = _run(monkeypatch, _flight(down=False), multi=False)
    assert not result["success"] and result["cells"] == []
    assert result["error"].startswith("Scan 'Flight 1' is from a moving platform and has no sky/miss")
    assert "Run Backfill Misses on it first" in result["error"]


@pytest.mark.parametrize("how", ["trajectory", "origins"])
def test_misses_backfilled_on_a_flight_are_left_out(monkeypatch, how):
    """A saved project can hold them from before Backfill refused such scans, and nothing in
    the app removes them."""
    f = _flight()
    rng = np.random.default_rng(2)
    xyz = np.column_stack([rng.uniform(-8, 8, (20_000, 2)), np.full(20_000, -900.0)])
    invented = {"positions": xyz, "timestamp": 1000.0 + rng.random(20_000) * 0.5,
                "directions": main._directions_from_origin(xyz, [0, 0, 40])}
    result = _run(monkeypatch, f, how, multi=False, backfilled_misses=invented)
    np.testing.assert_array_equal(_lad(result), _lad(_run(monkeypatch, f, how, multi=False)))
    assert [w for w in result["warnings"] if "never fired" in w]

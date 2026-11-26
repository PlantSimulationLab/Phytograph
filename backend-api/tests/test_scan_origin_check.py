"""The scan-origin check: a scan whose multi-return pulses point back to somewhere other than
its declared origin is warned about in LAD and Backfill Misses (main._fit_pulse_origin,
main._origin_mismatch_warning). Real RIEGL "unregistered" exports were 2-18 m off-center while
their pulse lines met within 2 mm of one point."""
import numpy as np
import pytest

import main


def _pulses(origin, n=4000, seed=0, emission_jitter=0.0015, grid=0.00025, misses=500, singles=1000):
    """Synthetic scan arrays (xyz, labels, vals): two-return pulses fired from `origin` with a
    small per-pulse emission offset (a real beam does not leave from one point) and coordinates
    rounded to `grid`, plus single-return pulses and misses."""
    rng = np.random.default_rng(seed)
    o = np.asarray(origin, float)
    rows, lab = [], []
    t = 1000.0
    for kind, count in (("multi", n), ("single", singles), ("miss", misses)):
        for _ in range(count):
            az = rng.uniform(0, 2 * np.pi)
            el = rng.uniform(-0.6, 0.9)
            u = np.array([np.cos(el) * np.cos(az), np.cos(el) * np.sin(az), np.sin(el)])
            e = o + rng.normal(0, emission_jitter, 3)
            t += 3.5e-6
            if kind == "multi":
                r1 = rng.uniform(2, 8)
                for k, r in enumerate((r1, r1 + rng.uniform(1, 4))):
                    rows.append(e + r * u)
                    lab.append((t, k + 1, 2, 0))
            elif kind == "single":
                rows.append(e + rng.uniform(2, 20) * u)
                lab.append((t, 1, 1, 0))
            else:
                rows.append(o + 1000.0 * u)
                lab.append((t, 0, 0, 1))
    xyz = np.round(np.asarray(rows) / grid) * grid
    return xyz, ["timestamp", "target_index", "target_count", "is_miss"], np.asarray(lab, float)


TRUE = (1.0, 2.0, 1.5)


def test_fit_recovers_the_scanner_from_noisy_pulses():
    xyz, labels, vals = _pulses(TRUE)
    fit = main._fit_pulse_origin(xyz, labels, vals, TRUE)
    assert fit is not None and fit["n_lines"] == 4000
    assert np.linalg.norm(np.asarray(fit["point"]) - TRUE) < 0.003
    assert fit["median_miss_fit_m"] < 0.003


def test_no_warning_when_the_origin_is_right():
    xyz, labels, vals = _pulses(TRUE)
    fit = main._fit_pulse_origin(xyz, labels, vals, TRUE)
    assert main._origin_mismatch_warning(fit, TRUE, "Scan 'a'") is None


def test_no_warning_for_a_centimeter_slip():
    # 1 cm moves a beam direction by 2 mrad at 5 m: below the threshold, not worth a warning.
    xyz, labels, vals = _pulses(TRUE)
    declared = (TRUE[0] + 0.01, TRUE[1], TRUE[2])
    fit = main._fit_pulse_origin(xyz, labels, vals, declared)
    assert main._origin_mismatch_warning(fit, declared, "Scan 'a'") is None


def test_warning_names_the_fitted_point_when_the_origin_is_off():
    xyz, labels, vals = _pulses(TRUE)
    declared = (TRUE[0] - 2.0, TRUE[1] + 0.5, TRUE[2] - 1.0)   # an off-center export's frame
    fit = main._fit_pulse_origin(xyz, labels, vals, declared)
    msg = main._origin_mismatch_warning(fit, declared, "Scan 'a'")
    assert msg is not None
    import re
    pt = [float(v) for v in re.search(r"point back to \(([-\d.]+), ([-\d.]+), ([-\d.]+)\)", msg).groups()]
    assert np.linalg.norm(np.asarray(pt) - TRUE) < 0.005
    assert "2.29 m from the scan origin" in msg
    assert "set the scan position to that point" in msg


def test_nothing_to_check_without_multi_return_columns():
    xyz, labels, vals = _pulses(TRUE)
    keep = [i for i, l in enumerate(labels) if l != "target_count"]
    assert main._fit_pulse_origin(xyz, [labels[i] for i in keep], vals[:, keep], TRUE) is None
    assert main._fit_pulse_origin(xyz, labels, None, TRUE) is None


def test_nothing_to_check_when_the_lines_are_parallel():
    # Every pulse fired the same way (a degenerate scan): the lines have no meeting point.
    n = 400
    u = np.array([1.0, 0.0, 0.0])
    off = np.random.default_rng(1).normal(0, 0.5, (n, 3)) * [0, 1, 1]
    rows = np.concatenate([off + 3 * u, off + 6 * u])
    t = np.r_[np.arange(n), np.arange(n)] * 1e-5
    vals = np.column_stack([t, np.r_[np.ones(n), 2 * np.ones(n)], 2 * np.ones(2 * n), np.zeros(2 * n)])
    assert main._fit_pulse_origin(rows, ["timestamp", "target_index", "target_count", "is_miss"],
                                  vals, (0, 0, 0)) is None


# --- wiring: the warning reaches the LAD result and Backfill Misses -------------------------

from tests.test_lad import (_FIXTURE_ORIGIN, _MULTI_RASTER, _backfill_session,  # noqa: E402
                            _build_multi_session)


def _lad_request(session_id, origin):
    scan = main.HeliosScanEntry(
        session_id=session_id, origin=list(origin), n_theta=800, n_phi=1600,
        theta_min=0, theta_max=180, phi_min=0, phi_max=360, return_type="multi")
    return main.LADComputeRequest(
        scans=[scan], grid=main.HeliosGrid(center=[0, 0, 0.5], size=[1, 1, 1], nx=1, ny=1, nz=1),
        lmax=0.04, max_aspect_ratio=10, min_voxel_hits=1)


def test_lad_warns_about_an_off_center_origin_and_not_a_right_one(tmp_path):
    pytest.importorskip("pyhelios")
    _build_multi_session(tmp_path, "origin01")
    try:
        bf = _backfill_session("origin01")
        assert bf["has_misses"] is True
        assert not any("point back to" in w for w in bf.get("warnings") or [])
        right = main._do_lad_computation(_lad_request("origin01", _FIXTURE_ORIGIN))
        wrong_origin = (_FIXTURE_ORIGIN[0], _FIXTURE_ORIGIN[1] + 2.5, _FIXTURE_ORIGIN[2])
        wrong = main._do_lad_computation(_lad_request("origin01", wrong_origin))
    finally:
        main._cloud_sessions.pop("origin01", None)
    assert right["success"] is True, right.get("error")
    assert not any("point back to" in w for w in right.get("warnings") or [])
    hits = [w for w in wrong.get("warnings") or [] if "point back to" in w]
    assert len(hits) == 1, wrong.get("warnings") or wrong.get("error")
    assert "(-5.000, 0.000, 0.500)" in hits[0]


def test_backfill_warns_about_an_off_center_origin(tmp_path):
    pytest.importorskip("pyhelios")
    _build_multi_session(tmp_path, "origin02")
    try:
        raster = dict(_MULTI_RASTER)
        raster["origin"] = [_FIXTURE_ORIGIN[0], _FIXTURE_ORIGIN[1] + 2.5, _FIXTURE_ORIGIN[2]]
        bf = _backfill_session("origin02", raster)
    finally:
        main._cloud_sessions.pop("origin02", None)
    text = " ".join(bf.get("warnings") or []) + " " + (bf.get("error") or "")
    assert "point back to (-5.000, 0.000, 0.500)" in text, bf

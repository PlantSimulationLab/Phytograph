"""Backfill Misses for a rotating scanner on a moving platform (`rotating_gapfill`).

A single-beam head turns under a canopy of known leaf area while its platform drives along and
sways. Every pulse's fate is known: stopped by a leaf, passed through to the sky, stopped by
the ground, lost by the scanner, or blocked by the platform.
"""
import json
import time

import numpy as np
import pytest
from scipy.spatial.transform import Rotation

import main
import miss_store
import rotating_gapfill

LAD, G = 0.8, 0.5                       # canopy from z = 3 to 5 over ground at z = 0
SHADOW = (np.radians(60), np.radians(80))       # head angles the platform blocks, looking up


def _drive(turns=50.0, rate=50_000, seconds=8.0, sway=0.0, seed=0, lost=0.01, roll=0.0):
    """The scan. The platform pitches by `sway` degrees once a second, which tilts the head's
    axis, and rolls by `roll` about it every two seconds, which does not."""
    rng = np.random.default_rng(seed)
    n = int(rate * seconds)
    t = 5000.0 + np.arange(n) / rate
    s = t - t[0]
    o = np.column_stack([1.0 * s - 4, 0.2 * np.sin(s), 1.5 + 0.02 * np.sin(5 * s)])
    q = Rotation.from_euler("xyz", np.column_stack(
        [roll * np.sin(np.pi * s), sway * np.sin(2 * np.pi * s), 5 + 2 * np.sin(0.5 * s)]), degrees=True)
    angle = 2 * np.pi * turns * s
    lean = np.radians(3)                # beams lie on a cone, not quite a plane
    body = np.column_stack([np.full(n, np.sin(lean)), np.cos(lean) * np.cos(angle),
                            np.cos(lean) * np.sin(angle)])
    d = q.apply(body)
    up = d[:, 2] > 1e-3
    with np.errstate(divide="ignore"):
        ground = np.where(d[:, 2] < -1e-3, -o[:, 2] / d[:, 2], np.inf)
        enter, leave = (3 - o[:, 2]) / d[:, 2], (5 - o[:, 2]) / d[:, 2]
    leaf = enter + rng.exponential(1 / (LAD * G), n)
    r = np.where(up, np.where(leaf < leave, leaf, np.inf), ground)
    r[r > 60] = np.inf
    a = angle % (2 * np.pi)
    blocked = (a > SHADOW[0]) & (a < SHADOW[1])
    r[blocked] = np.inf
    lost = np.isfinite(r) & (d[:, 2] < 0) & (rng.random(n) < lost)
    r[lost] = np.inf
    return dict(t=t, o=o, q=q.as_quat(), d=d, r=r, hit=np.isfinite(r), blocked=blocked, lost=lost)


def _trajectory(f, step=100, until=np.inf):
    return main.PoseStream(poses=[
        main.PoseSample(t=float(f["t"][i]), **dict(zip(("x", "y", "z"), map(float, f["o"][i]))),
                        **dict(zip(("qx", "qy", "qz", "qw"), map(float, f["q"][i]))))
        for i in range(0, len(f["t"]), step) if f["t"][i] <= until])


@pytest.fixture(autouse=True)
def _tidy(tmp_path, monkeypatch):
    monkeypatch.setenv("PHYTOGRAPH_SESSION_SPILL_ROOT", str(tmp_path / "sessions"))
    monkeypatch.setattr(main, "_build_miss_octree", lambda *a, **k: None)
    yield
    with main._cloud_session_lock:
        main._cloud_sessions.pop("drive", None)


def _session(f, how, keep=None, **over):
    keep = f["hit"] if keep is None else keep
    sess = main.CloudSession(
        session_id="drive", source_path="", ascii_format="", column_plan=None,
        positions=(f["o"] + f["d"] * np.where(f["hit"], f["r"], 0)[:, None])[keep], colors=None,
        intensity=None, extras={}, extra_dims_meta=[], timestamps=f["t"][keep],
        beam_origins=f["o"][keep] if how == "origins" else None,
        deleted=np.zeros(int(keep.sum()), bool), deleted_history=[], octree_cache_id=None,
        created_at=time.time())
    for k, v in over.items():
        setattr(sess, k, v)
    with main._cloud_session_lock:
        main._cloud_sessions["drive"] = sess
    return sess


def _backfill(f, how, **trajectory):
    import asyncio
    response = main.backfill_cloud_misses("drive", main.BackfillMissesRequest(
        origin=[0, 0, 1.5],
        trajectory=_trajectory(f, **trajectory) if how == "trajectory" else None), None)

    async def _read():
        return b"".join([c if isinstance(c, bytes) else c.encode()
                         async for c in response.body_iterator])
    body = asyncio.run(_read())
    return json.loads(body[body.rindex(b'{"backfilled"'):])


def _lad(f, how, grid=None):
    result = main._do_lad_computation(main.LADComputeRequest(
        scans=[main.HeliosScanEntry(session_id="drive", label="Drive", origin=[0, 0, 1.5],
                                    trajectory=_trajectory(f) if how == "trajectory" else None,
                                    n_theta=1000, n_phi=1000, theta_min=0, theta_max=180,
                                    phi_min=0, phi_max=360)],
        grid=main.HeliosGrid(**(grid or dict(center=[0, 0, 4], size=[6, 6, 2],
                                             nx=2, ny=2, nz=1))),
        min_voxel_hits=5, gtheta=G, gtheta_override=True))
    return result


@pytest.mark.parametrize("on_disk", [False, True], ids=["memory", "disk"])
@pytest.mark.parametrize("how", ["trajectory", "origins"])
def test_the_pulses_that_passed_through_are_recovered(monkeypatch, how, on_disk):
    pytest.importorskip("pyhelios")
    if on_disk:
        monkeypatch.setattr(miss_store, "DISK_MIN_ROWS", 1)
    f = _drive()
    sess = _session(f, how)
    before = _lad(f, how)
    assert not before["success"] and "has no sky/miss points" in before["error"]
    result = _backfill(f, how)
    assert "error" not in result, result["error"]
    m = sess.backfilled_misses
    assert (m.store is not None) == on_disk and result["miss_count"] == len(m["positions"])

    # Each is a pulse that was fired and passed through, aimed the way it was aimed.
    at = np.rint((m["timestamp"] - f["t"][0]) * 50_000).astype(int)
    assert len(np.unique(at)) == len(at) and not f["hit"][at].any()
    d = m["positions"] - m["origins"]
    d /= np.linalg.norm(d, axis=1)[:, None]
    assert np.percentile(np.linalg.norm(d - f["d"][at], axis=1), 99) < np.radians(0.3)
    assert np.abs(m["origins"] - f["o"][at]).max() < 0.02
    np.testing.assert_allclose(m["directions"],
                               main._directions_from_origin(m["positions"], m["origins"]))
    # None of them was blocked, or lost on its way to ground within reach, and nearly none of
    # the others is missing.
    with np.errstate(divide="ignore"):
        to_ground = np.where(f["d"][:, 2] < 0, -f["o"][:, 2] / f["d"][:, 2], np.inf)
    near = to_ground < rotating_gapfill.GROUND_REACH_M - 1
    assert not f["blocked"][at].any() and not (f["lost"] & near)[at].any()
    passed = ~f["hit"] & ~f["blocked"] & ~f["lost"] & (f["d"][:, 2] > 0.1)
    assert np.isin(np.flatnonzero(passed), at).mean() > 0.9
    assert result["moving"]["in_shadow"] >= 0.95 * f["blocked"].sum()
    assert result["moving"]["at_ground"] == pytest.approx((f["lost"] & near).sum(), rel=0.05)
    assert result["warnings"][0].startswith("Experimental: ")

    after = _lad(f, how)
    assert after["success"], after.get("error")
    np.testing.assert_allclose([c["lad"] for c in after["cells"]], LAD, rtol=0.07)
    assert not [w for w in after["warnings"] if "left out" in w]


def test_one_canopy_on_a_drive_through_the_open():
    """Most head angles then return almost nothing over the whole scan, and beside the
    platform's shadow some are blocked in part. Leaving out the empty pulses of an angle whose
    leaf hits stay in the cloud read 27% high in one voxel."""
    pytest.importorskip("pyhelios")
    f = _drive()
    s = f["t"] - f["t"][0]
    f["r"][(np.abs(s - 4) > 0.5) & (f["d"][:, 2] > 0)] = np.inf
    f["hit"] = np.isfinite(f["r"])
    grid = dict(center=[0.1, 0, 4], size=[0.4, 4, 2], nx=1, ny=4, nz=1)

    passed = ~f["hit"] & ~f["blocked"] & (f["d"][:, 2] > 0)
    keep = f["hit"] | passed
    truth = _session(f, "origins", keep)
    truth.extras["is_miss"] = passed[keep].astype(np.uint8)
    truth.positions = np.where(passed[keep][:, None], (f["o"] + 1001 * f["d"])[keep],
                               truth.positions)
    expected = [c["lad"] for c in _lad(f, "origins", grid)["cells"]]

    _session(f, "origins")
    assert "error" not in _backfill(f, "origins")
    np.testing.assert_allclose([c["lad"] for c in _lad(f, "origins", grid)["cells"]], expected,
                               rtol=0.05)


def test_level_beams_under_the_canopy_are_not_taken_for_lost_ones():
    """At the edge of the scan some places were only seen from below: their lowest return is a
    leaf, not the ground."""
    ground = rotating_gapfill.Ground([0, 0], [10, 10])
    x, y = np.meshgrid(np.arange(-20, 30, 0.5), np.arange(-20, 30, 0.5))
    z = np.where((np.abs(x - 12) < 2) & (np.abs(y - 5) < 1.5), 1.2, 0.0)     # one such place
    ground.add(np.column_stack([x.ravel(), y.ravel(), z.ravel()]))
    ground.finish()
    o, a = np.tile([0.0, 5.0, 1.5], (3, 1)), np.radians([1.0, -2.0, -20.0])
    d = np.column_stack([np.cos(a), 0 * a, np.sin(a)])
    assert ground.is_met(o, d).tolist() == [False, False, True]


def _elsewhere(f, r, lost=0.0, seed=1):
    """The drive's beams with other ranges, `lost` of the returns dropped and no shadow."""
    gone = np.isfinite(r) & (np.random.default_rng(seed).random(len(r)) < lost)
    r = np.where(gone, np.inf, r)
    return {**f, "r": r, "hit": np.isfinite(r), "lost": gone,
            "blocked": np.zeros(len(r), bool)}


def test_pulses_lost_far_above_the_ground_are_not_taken_for_sky():
    """From 40 m up no beam meets the ground within reach. Every pulse lost on the way down came
    back as one that passed through, and leaf area fell by 7%."""
    pytest.importorskip("pyhelios")
    f = _drive()
    f["o"] = f["o"] + [0, 0, 38.5]
    z, dz = f["o"][:, 2], f["d"][:, 2]
    with np.errstate(divide="ignore", invalid="ignore"):
        ground = np.where(dz < -1e-3, -z / dz, np.inf)
        leaf = (5 - z) / dz + np.random.default_rng(2).exponential(1 / (LAD * G), len(z))
        r = np.where(dz < -1e-3, np.where(leaf < (3 - z) / dz, leaf, ground), np.inf)
        hill = 100 / np.abs(f["d"][:, 1])           # on either side, up to 70 m
    r = np.where((hill < r) & (np.abs(z + hill * dz - 35) < 35), hill, r)
    f = _elsewhere(f, r, lost=0.04)
    grid = dict(center=[0, 0, 4], size=[6, 20, 2], nx=1, ny=2, nz=1)
    sess = _session(f, "origins")
    direct = [c["lad"] for c in _lad(f, "origins", grid)["cells"]]
    assert "error" not in _backfill(f, "origins")
    m = sess.backfilled_misses
    d = (m["positions"] - m["origins"]) / 1001
    assert d[:, 2].min() > np.sin(np.radians(-10.01))
    np.testing.assert_allclose([c["lad"] for c in _lad(f, "origins", grid)["cells"]], direct,
                               rtol=0.01)


def test_open_sky_beside_a_hedge_is_not_taken_for_the_platform():
    """Most head angles see only sky. Left out as the platform's, they made the hedge's top read
    26% too dense."""
    pytest.importorskip("pyhelios")
    f = _drive()
    near, far = np.zeros(len(f["t"])), np.full(len(f["t"]), np.inf)
    with np.errstate(divide="ignore", invalid="ignore"):
        for axis, (a, b) in ((1, (2.0, 4.0)), (2, (0.0, 3.0))):
            u, v = ((k - f["o"][:, axis]) / f["d"][:, axis] for k in (a, b))
            near, far = np.maximum(near, np.minimum(u, v)), np.minimum(far, np.maximum(u, v))
        ground = np.where(f["d"][:, 2] < -1e-3, -f["o"][:, 2] / f["d"][:, 2], np.inf)
    leaf = near + np.random.default_rng(2).exponential(1 / (LAD * G), len(near))
    r = np.where((far > near) & (leaf < far), leaf, ground)
    f = _elsewhere(f, np.where(r > 60, np.inf, r))
    grid = dict(center=[0, 3, 2], size=[6, 2, 4], nx=1, ny=1, nz=2)
    truth = _session(f, "origins", np.ones(len(near), bool), extras={"is_miss": ~f["hit"]})
    truth.positions = np.where(f["hit"][:, None], truth.positions, f["o"] + 1001 * f["d"])
    expected = [c["lad"] for c in _lad(f, "origins", grid)["cells"]]
    _session(f, "origins")
    result = _backfill(f, "origins")
    assert result["moving"]["in_shadow"] == 0
    assert [w for w in result["warnings"] if "taken for open sky" in w]
    np.testing.assert_allclose([c["lad"] for c in _lad(f, "origins", grid)["cells"]], expected,
                               rtol=0.03)


@pytest.mark.parametrize("scan", [dict(turns=50, seconds=1.9), dict(turns=10, seconds=9),
                                  dict(roll=5)], ids=["short", "slow", "rolling"])
def test_the_platforms_shadow_is_found(scan):
    f = _drive(**scan)
    sess = _session(f, "trajectory")
    result = _backfill(f, "trajectory")
    at = np.rint((sess.backfilled_misses["timestamp"] - f["t"][0]) * 50_000).astype(int)
    assert f["blocked"][at].mean() < 0.001
    assert not [w for w in result["warnings"] if "without the platform's orientation" in w]


def test_without_orientation_the_user_is_told_what_cannot_be_seen():
    f = _drive(roll=5)
    _session(f, "origins")
    assert [w for w in _backfill(f, "origins")["warnings"]
            if "without the platform's orientation" in w and "read low" in w]


@pytest.mark.parametrize("removed", [0.0, 0.05, 0.1])
def test_a_scan_with_returns_removed(removed):
    f = _drive(seconds=4)
    keep = f["hit"] & (np.random.default_rng(3).random(len(f["t"])) >= removed)
    sess = _session(f, "origins", keep)
    result = _backfill(f, "origins")
    told = [w for w in result.get("warnings", []) if "import the complete scan" in w]
    if removed == 0.1:
        assert "Points were probably removed" in result["error"] and sess.backfilled_misses is None
    else:
        assert "error" not in result and bool(told) == (removed > 0)


def test_legs_in_view_are_not_mistaken_for_removed_points():
    """They take part of the returns at some angles; removing points takes some at all."""
    f = _drive(seconds=4)
    angle = np.degrees(2 * np.pi * 50 * (f["t"] - f["t"][0])) % 360
    legs = (np.abs(angle - 250) < 15) & (np.random.default_rng(4).random(len(angle)) < 0.6)
    _session(f, "origins", f["hit"] & ~legs)
    result = _backfill(f, "origins")
    assert "error" not in result and result["moving"]["ground_empty"] < 0.05


def test_nothing_is_recovered_beyond_the_trajectory():
    """There every pulse would take the last pose: up to 4.6 degrees off."""
    f = _drive()
    end = f["t"][0] + 7.75
    sess = _session(f, "trajectory")
    result = _backfill(f, "trajectory", until=end)
    assert result["miss_count"] > 0 and sess.backfilled_misses["timestamp"].max() <= end
    assert [w for w in result["warnings"] if "of the returns were recorded before the trajectory" in w]


def test_a_slow_head_needs_the_platforms_attitude():
    """Ten turns a second on a platform that sways: it tilts within one turn of the head."""
    f = _drive(turns=10, rate=20_000, seconds=12, sway=8)
    _session(f, "trajectory")
    good = _backfill(f, "trajectory")
    assert "error" not in good and good["moving"]["error_deg"] < 0.1
    sess = _session(f, "origins")
    bad = _backfill(f, "origins")
    assert "needs the platform's orientation" in bad["error"] and sess.backfilled_misses is None


def _pulses(f, keep=None):
    keep = f["hit"] if keep is None else keep
    t, d, r, o = (f[k][keep] for k in ("t", "d", "r", "o"))
    return rotating_gapfill.Scan(t, lambda a, b: (d[a:b], r[a:b], o[a:b]))


def test_the_emission_point_follows_the_head():
    """A scanner's optics move it as the head turns. Drawn straight across the sky it would be
    centimeters off."""
    f = _drive(sway=0)
    f["o"] = f["o"] + 0.2 * f["d"]
    scan = _pulses(f)
    found = rotating_gapfill.survey(scan)
    for t, _d, o in rotating_gapfill.recover(found):
        at = np.rint((t - f["t"][0]) * 50_000).astype(int)
        assert np.abs(o - f["o"][at]).max() < 0.02


def test_blocks_do_not_change_the_result(monkeypatch):
    f = _drive(seconds=4)
    whole = [np.concatenate(p) for p in zip(*rotating_gapfill.recover(
        rotating_gapfill.survey(_pulses(f))))]
    monkeypatch.setattr(rotating_gapfill, "BLOCK_PULSES", 30_011)
    parts = [np.concatenate(p) for p in zip(*rotating_gapfill.recover(
        rotating_gapfill.survey(_pulses(f))))]
    assert abs(len(whole[0]) - len(parts[0])) < 0.01 * len(whole[0])
    _t, a, b = np.intersect1d(np.round(whole[0], 7), np.round(parts[0], 7), return_indices=True)
    np.testing.assert_allclose(whole[1][a], parts[1][b], atol=1e-6)


def _reason(f, keep=None):
    with pytest.raises(rotating_gapfill.NotRecoverable) as exc:
        rotating_gapfill.survey(_pulses(f, keep))
    return str(exc.value)


def test_scans_it_cannot_recover_are_refused():
    f = _drive(seconds=4)
    rng = np.random.default_rng(3)
    assert "looks only down" in _reason(f, f["hit"] & (f["d"][:, 2] < -0.2))
    # Thinned before import: every second return gone, which would all be taken for sky.
    assert "Points were probably removed" in _reason(f, f["hit"] & (rng.random(len(f["t"])) < 0.5))
    rounded = {**f, "t": np.sort(f["t"] + rng.uniform(-1e-5, 1e-5, len(f["t"])))}
    assert "steady clock" in _reason(rounded)
    d = Rotation.random(len(f["t"]), random_state=1).apply([1.0, 0, 0])
    assert "steady speed" in _reason({**f, "d": d}) or "failed" in _reason({**f, "d": d})


def test_a_scanner_with_several_beams_is_refused():
    f = _drive(seconds=2)
    sess = _session(f, "origins")
    sess.timestamps = np.repeat(sess.timestamps[::4], 4)[:len(sess.timestamps)]
    result = _backfill(f, "origins")
    assert "several beams" in result["error"] and sess.backfilled_misses is None


def test_no_times_is_a_400():
    f = _drive(seconds=1)
    sess = _session(f, "origins")
    sess.timestamps = None
    with pytest.raises(main.HTTPException) as exc:
        _backfill(f, "origins")
    assert exc.value.status_code == 400 and "no per-pulse timestamp" in exc.value.detail


def test_file_order_does_not_matter():
    f = _drive(seconds=3)
    _session(f, "origins")
    a = _backfill(f, "origins")
    order = np.random.default_rng(0).permutation(int(f["hit"].sum()))
    sess = _session(f, "origins")
    sess.positions, sess.timestamps, sess.beam_origins = (
        sess.positions[order], sess.timestamps[order], sess.beam_origins[order])
    assert _backfill(f, "origins") == a


def test_a_canceled_run_leaves_nothing_behind(monkeypatch, tmp_path):
    monkeypatch.setattr(miss_store, "DISK_MIN_ROWS", 1)
    f = _drive(seconds=3)
    sess = _session(f, "origins")

    class Progress:
        storing = False

        def __call__(self, _fraction, message):
            self.storing |= message == "Storing misses"

        def should_cancel(self):
            return self.storing

    source = main._LadScanReader(main._session_scan_rows(main._lad_source_snapshot_locked(sess)))
    with pytest.raises(main.ScanCanceled):
        main._do_backfill_rotating(sess, main.BackfillMissesRequest(origin=[0, 0, 1.5]), source,
                                   progress=Progress())
    assert sess.backfilled_misses is None
    assert not list((tmp_path / "sessions").glob("*.store"))


def test_misses_recovered_by_rotation_are_not_used_as_a_stationary_scans():
    f = _drive(seconds=4)
    sess = _session(f, "trajectory")
    assert _backfill(f, "trajectory")["miss_count"] > 0
    result = _lad(f, "origins")         # the trajectory was taken off again
    assert not result["success"] and "miss" in result["error"]
    # And back on, they are used.
    assert _lad(f, "trajectory")["success"] and sess.backfilled_misses is not None

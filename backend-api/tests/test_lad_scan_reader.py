"""LAD reads each scan a chunk at a time into a store on disk (`main._LadScanReader`,
`lad_scan_store`). What it stores must be, bit for bit, what assembling the whole scan in
memory gives (`_session_to_lad_arrays`, the origin step, `_cull_to_grid`), whatever the
chunk size: LAD's results depend on row order, and a pulse column off by one row would
still look like a plausible scan.
"""
import types

import numpy as np
import pytest

import lad_multireturn as lmr
import lad_scan_store as store
import lad_stream
import main

ORIGIN = [0.3, -6.0, 1.2]
GRID = dict(grid_center=[0.0, 0.0, 1.0], grid_size=[3.0, 3.0, 2.0])
CHUNKS = [7, 199, None]


def _scan(n_pulses=700, seed=0, shuffled=False):
    """A multi-return scan as a session snapshot: 1-3 returns a pulse, some recorded misses."""
    rng = np.random.default_rng(seed)
    count = rng.integers(1, 4, n_pulses)
    pulse = np.repeat(np.arange(n_pulses), count)
    index = np.concatenate([np.arange(c) for c in count]) + 1
    d = rng.normal(size=(n_pulses, 3)) * [0.4, 0.3, 0.25] + [0, 1, 0]
    d /= np.linalg.norm(d, axis=1)[:, None]
    ranges = rng.uniform(2, 8, n_pulses)[pulse] + 1.3 * index
    miss = (count == 1) & (rng.random(n_pulses) < 0.2)
    ranges[miss[pulse]] = 1000.0
    order = rng.permutation(len(pulse)) if shuffled else np.arange(len(pulse))
    pulse = pulse[order]
    return types.SimpleNamespace(
        positions=(np.asarray(ORIGIN) + d[pulse] * ranges[order, None]),
        timestamps=400000.0 + pulse * 1.25e-5,
        extras={"target_index": index[order].astype(np.uint8),
                "target_count": count[pulse].astype(np.uint8),
                "is_miss": miss[pulse].astype(np.float32),
                "row_index": (pulse % 50).astype(np.int32),
                "column_index": (pulse // 50).astype(np.int32),
                "wood_class": rng.integers(0, 3, len(pulse)).astype(np.float32),
                "classification": rng.integers(1, 7, len(pulse)).astype(np.uint8)},
        deleted=rng.random(len(pulse)) < 0.15, beam_origins=None, backfilled_misses=None)


def _buffer(src, n=300, times="own", seed=1):
    rng = np.random.default_rng(seed)
    d = rng.normal(size=(n, 3)) * [0.4, 0.3, 0.3] + [0, 1, 0]
    xyz = np.asarray(ORIGIN) + 1000 * d / np.linalg.norm(d, axis=1)[:, None]
    out = {"positions": xyz, "directions": main._directions_from_origin(xyz, [9.0, 9.0, 9.0]),
           "row_index": rng.integers(0, 50, n), "column_index": rng.integers(0, 20, n)}
    if times != "none":
        # Between the pulses, some repeated, and some falling exactly on a hit's pulse.
        t = 400000.0 + (rng.integers(0, 600, n) + 0.5) * 1.25e-5
        t[::5] = src.timestamps[rng.integers(0, len(src.timestamps), len(t[::5]))]
        out["timestamp"] = t
    return out


def _poses(case, t0=399999.0):
    t1 = case.get("t1", 400001.0)
    return main.PoseStream(**{
        "poses": [dict(t=t, x=x, y=-6.0, z=1.2, qx=0, qy=0, qz=0, qw=1)
                  for t, x in ((t0, 0.0), (t1, 0.6))]})


CASES = {
    "timed": {},
    "shuffled": dict(shuffled=True),
    "restored": dict(restore=True),
    "misses": dict(buffer="own"),
    "misses-untimed": dict(buffer="none", shuffled=True),
    "misses-only-in-the-buffer": dict(buffer="own", drop=["is_miss"]),
    "no-times": dict(buffer="own", drop=["timestamp"]),
    "stripped": dict(rounded=True, strip=True, buffer="own"),
    "rounded-but-kept": dict(rounded=True),
    "single-return": dict(drop=["target_index", "target_count"]),
    "bare": dict(drop=["timestamp", "target_index", "target_count", "is_miss", "row_index",
                       "column_index", "wood_class"]),
    "named-wood-column": dict(wood=main.LADWoodSplit(
        slug="classification", wood_values=[5], leaf_values=[3, 4])),
    "wood-off": dict(wood=main.LADWoodSplit(slug=None)),
    "partly-timed": dict(nan_times=True),
    "shifted": dict(shift=[-3.1, 4000009.7, -2.3], buffer="own"),
    "trajectory": dict(trajectory=True, buffer="own", shift=[-3.0, -9.0, -2.0]),
    # Ends partway through the scan, so the share of times it covers is reported.
    "short-trajectory": dict(trajectory=True, t1=400000.004, buffer="own"),
    "beam-origins": dict(origins=True, shift=[-3.0, -9.0, -2.0]),
    "nothing-crosses": dict(grid_center=[0.0, -60.0, 1.0]),
    "no-rows": dict(delete_all=True),
}


def _build(case):
    src = _scan(shuffled=case.get("shuffled", False))
    for slug in case.get("drop", []):
        if slug == "timestamp":
            src.timestamps = None
        else:
            del src.extras[slug]
    if case.get("rounded"):
        src.timestamps = src.timestamps.astype(np.float32).astype(np.float64)
    if case.get("nan_times"):
        src.timestamps[::40] = np.nan
    if case.get("delete_all"):
        src.deleted[:] = True
    if case.get("origins"):
        src.beam_origins = np.asarray(ORIGIN) + np.random.default_rng(3).normal(
            size=src.positions.shape) * 0.1
    if case.get("buffer"):
        src.backfilled_misses = _buffer(_scan(), times=case["buffer"])
    restore = None
    if case.get("restore"):
        restore = src.deleted & (np.arange(len(src.deleted)) % 2 == 0)
    return src, restore


def _grid(case):
    center = np.asarray(case.get("grid_center", GRID["grid_center"]))
    return dict(grid_center=center - case.get("shift", [0, 0, 0]), grid_size=GRID["grid_size"])


def _whole(src, restore, case):
    """The scan assembled in memory, as LAD did before it read in chunks."""
    warnings = []
    shift = None if "shift" not in case else np.asarray(case["shift"])
    xyz, dirs, labels, vals, flags = main._session_to_lad_arrays(
        src, ORIGIN, restore_mask=restore, strip_rounded_timestamps=case.get("strip", False),
        wood_split=case.get("wood"))
    fit = main._fit_pulse_origin(xyz, labels, vals, ORIGIN)
    count, origin = len(xyz), ORIGIN
    if shift is not None:
        xyz = xyz - shift
    if case.get("origins"):
        origin = flags["beam_origins"] - shift
        dirs, labels, vals = main._attach_origins(xyz, labels, vals, origin)
    elif case.get("trajectory"):
        dirs, labels, vals, origin = main._apply_trajectory_origins(
            xyz, dirs, labels, vals, _poses(case), shift=shift, warnings=warnings)
    elif shift is not None:
        origin = np.asarray(ORIGIN) - shift
    keep = main._cull_to_grid(xyz, origin, **_grid(case))
    flags.pop("beam_origins")
    for k in ("misses_stale", "misses_moved"):
        flags.pop(k, None)                      # the caller sets these from the session
    return dict(xyz=xyz[keep], dirs=dirs[keep], labels=labels, flags=flags, fit=fit,
                vals=None if vals is None else vals[keep], count=count, warnings=warnings)


def _read(src, restore, case, root):
    warnings = []
    shift = None if "shift" not in case else np.asarray(case["shift"])
    reader = main._LadScanReader(
        main._session_scan_rows(src, restore), case.get("strip", False), case.get("wood"),
        src.backfilled_misses)
    fit = reader.fit_origin(ORIGIN)
    if reader.has_beam_origins:
        reader.use_beam_origins(ORIGIN, shift)
    elif case.get("trajectory"):
        reader.use_trajectory(_poses(case), shift, warnings)
    else:
        reader.use_scanner_position(ORIGIN, shift)
    beams = reader.write(root, lambda p, o: main._cull_to_grid(p, o, **_grid(case)), lambda: None)
    return beams, dict(xyz=beams.column("xyz"), dirs=beams.column("dirs"), labels=reader.labels,
                       vals=beams.values(reader.labels), flags=reader.flags, fit=fit,
                       count=reader.count, warnings=warnings)


@pytest.mark.parametrize("rows", CHUNKS)
@pytest.mark.parametrize("name", CASES)
def test_the_stored_scan_is_the_assembled_scan(name, rows, tmp_path, monkeypatch):
    if rows:
        monkeypatch.setattr(store, "CHUNK_ROWS", rows)
    case = CASES[name]
    src, restore = _build(case)
    want = _whole(src, restore, case)
    _beams, got = _read(src, restore, case, tmp_path / "scan")
    if name not in ("nothing-crosses", "no-rows"):
        assert 50 < len(want["xyz"]) < want["count"], "the grid must cut some beams and keep some"
    assert bool(want["warnings"]) == (name == "short-trajectory")
    for k in ("labels", "flags", "fit", "count", "warnings"):
        assert got[k] == want[k], k
    for k in ("xyz", "dirs"):
        assert got[k].dtype == want[k].dtype
        np.testing.assert_array_equal(got[k], want[k])
    assert (got["vals"] is None) == (want["vals"] is None)
    if want["vals"] is not None:
        np.testing.assert_array_equal(got["vals"][:], want["vals"])


def test_a_split_naming_a_missing_column_is_refused_before_reading(monkeypatch):
    monkeypatch.setattr(main._LadScanReader, "_chunks", lambda self: pytest.fail("read"))
    src = _scan()
    with pytest.raises(ValueError, match="'nope' is not on this scan"):
        main._LadScanReader(main._session_scan_rows(src),
                            wood_split=main.LADWoodSplit(slug="nope", wood_values=[1]))


# ---- recorded beam origins and backfilled misses ----------------------------------------

def _flight(times="own", deleted=None):
    """A scan fired from a moving platform that recorded each pulse's origin, backfilled."""
    src, _ = _build(dict(origins=True, buffer=times, shuffled=True))
    src.beam_origins = _platform(src.timestamps)
    if deleted is not None:
        src.deleted = deleted(src)
    return src


def _platform(t):
    s = (np.asarray(t) - 400000.0) / (700 * 1.25e-5)
    return np.column_stack([40 * s, -6 + 5 * s ** 2, 30 - 3 * s])


@pytest.mark.parametrize("shift", [None, np.array([-3.0, -9.0, 20.0])])
@pytest.mark.parametrize("rows", CHUNKS)
def test_backfilled_misses_do_not_displace_the_recorded_origins(rows, shift, tmp_path, monkeypatch):
    """A return keeps its own recorded origin, and a miss gets the platform's position at
    its pulse time. The scan used to drop every recorded origin once misses had joined."""
    if rows:
        monkeypatch.setattr(store, "CHUNK_ROWS", rows)
    # The second half of the flight's returns are deleted; its misses still flew it.
    src = _flight(deleted=lambda s: s.timestamps > np.median(s.timestamps))
    reader = main._LadScanReader(main._session_scan_rows(src), backfilled=src.backfilled_misses)
    assert reader.has_beam_origins
    assert reader.use_beam_origins([99.0, 99.0, 99.0], shift) == 0
    beams = reader.write(tmp_path / "scan", lambda p, o: np.ones(len(p), bool), lambda: None)
    got = beams.values(["origin_x", "origin_y", "origin_z", "timestamp"])[:]
    n = int(np.count_nonzero(~src.deleted))
    assert len(got) > n + 100
    back = np.zeros(3) if shift is None else shift
    np.testing.assert_allclose(got[:n, :3] + back, src.beam_origins[~src.deleted], rtol=0, atol=1e-9)
    want = _platform(got[n:, 3])
    np.testing.assert_allclose(got[n:, :3] + back, want, rtol=0, atol=1e-3)
    assert np.ptp(want[:, 0]) > 25, "the misses must span the flight"
    np.testing.assert_array_equal(
        beams.column("dirs")[:], main._directions_from_origin(beams.column("xyz")[:], got[:, :3]))


def test_misses_without_a_pulse_time_come_from_the_scanner_position(tmp_path):
    src = _flight(times="none")
    reader = main._LadScanReader(main._session_scan_rows(src), backfilled=src.backfilled_misses)
    assert reader.use_beam_origins(ORIGIN, None) == 300
    beams = reader.write(tmp_path / "scan", lambda p, o: np.ones(len(p), bool), lambda: None)
    got = beams.values(["origin_x", "origin_y", "origin_z"])[:]
    n = int(np.count_nonzero(~src.deleted))
    np.testing.assert_array_equal(got[:n], src.beam_origins[~src.deleted])
    np.testing.assert_array_equal(got[n:], np.tile(ORIGIN, (300, 1)))


def test_the_recorded_path_keeps_both_ends_of_a_flight_line(monkeypatch):
    """Two lines, two minutes apart: thinned to one point a slot, the end of the first was
    drawn on its way to the second, meters from where its pulses were fired."""
    monkeypatch.setattr(store, "CHUNK_ROWS", 77)
    t = np.r_[np.linspace(0, 1, 500), np.linspace(120, 121, 500)]
    o = np.column_stack([np.r_[50 * t[:500], 900 - 50 * t[500:]], np.where(t < 60, 0, 80), 0 * t + 30])
    order = np.random.default_rng(0).permutation(1000)
    rows = store.ScanRows(o[order], {"timestamp": t[order]}, None, o[order])
    pt, po = main._recorded_origin_path(rows, max_knots=100)
    for k in range(3):
        np.testing.assert_allclose(np.interp(t, pt, po[:, k]), o[:, k], atol=1e-9)


def test_the_recorded_path_is_thinned_and_skips_unusable_rows():
    src = _flight()
    src.timestamps[::7] = np.nan
    src.beam_origins[::11] = np.nan
    rows = main._session_scan_rows(src)
    t, o = main._recorded_origin_path(rows, max_knots=64)
    assert 50 < len(t) <= 64 and (np.diff(t) > 0).all()
    np.testing.assert_allclose(o, _platform(t))
    src.timestamps[:] = np.nan
    assert main._recorded_origin_path(main._session_scan_rows(src)) is None


# ---- whole-scan facts found in chunks --------------------------------------------------

@pytest.mark.parametrize("rows", [7, 199, 10**6])
@pytest.mark.parametrize("limit", [10**7, 400])
def test_audit_samples_the_rows_a_whole_array_audit_would(rows, limit, monkeypatch):
    src = _scan(n_pulses=2000)
    src.timestamps[::31] = np.nan
    src.extras["target_count"] = src.extras["target_count"].astype(np.float64)
    src.extras["target_count"][1500] = 9.0      # the scan's maximum, outside any sample block
    keep = ~src.deleted
    keep[1500], src.extras["is_miss"][1500] = True, 0
    src.deleted = ~keep
    monkeypatch.setattr(main, "_PULSE_AUDIT_MAX_POINTS", limit)
    monkeypatch.setattr(store, "CHUNK_ROWS", rows)
    want = main._audit_pulse_columns(
        src.timestamps[keep], src.extras["target_count"][keep],
        src.extras["target_index"][keep], src.extras["is_miss"][keep])
    assert want["max_target_count"] == 9
    assert want["checked"] <= limit
    assert main._audit_scan_rows(main._session_scan_rows(src)) == want


@pytest.mark.parametrize("rows", [7, 199])
def test_origin_fit_does_not_depend_on_the_chunks(rows, monkeypatch):
    src = _scan(shuffled=True)
    whole = main._fit_rows_origin(main._session_scan_rows(src), ORIGIN)
    assert whole["n_lines"] > 100 and np.allclose(whole["point"], ORIGIN, atol=1e-6)
    monkeypatch.setattr(store, "CHUNK_ROWS", rows)
    assert main._fit_rows_origin(main._session_scan_rows(src), ORIGIN) == whole
    monkeypatch.setattr(main, "_ORIGIN_CHECK_MAX_LINES", 60)
    assert main._fit_rows_origin(main._session_scan_rows(src), ORIGIN)["n_lines"] == 60


@pytest.mark.parametrize("rows", [1, 7, 199, 10**6])
@pytest.mark.parametrize("kind", ["shuffled", "sorted", "untimed-rows", "one-row"])
def test_pulse_chunks_keep_pulses_whole_and_rows_in_order(kind, rows):
    t = np.random.default_rng(0).integers(0, 300, 1 if kind == "one-row" else 1000).astype(float)
    if kind == "sorted":
        t.sort()
    if kind == "untimed-rows":
        t[::50] = np.nan
    parts = list(store.pulse_chunks(t, rows=rows))
    np.testing.assert_array_equal(np.concatenate(parts), np.argsort(t, kind="stable"))
    for a, b in zip(parts, parts[1:]):
        assert not np.isnan(t[a]).any() and t[a].max() < np.nanmin(np.r_[t[b], np.inf])


def test_times_found_in_is_isin():
    rng = np.random.default_rng(0)
    a, b = rng.integers(0, 50, 200).astype(float), rng.integers(20, 90, 300).astype(float)
    a[3], b[5] = np.nan, np.nan
    np.testing.assert_array_equal(store.times_found_in(a, np.array_split(b, 7)), np.isin(a, b))
    assert store.times_found_in(np.empty(0), [b]).shape == (0,)
    assert not store.times_found_in(a, []).any()


@pytest.mark.parametrize("rows", [7, 199])
def test_correction_flags_and_floor_do_not_depend_on_the_chunks(rows):
    src = _scan(n_pulses=20000, shuffled=True)
    labels = ["timestamp", "target_index", "target_count", "is_miss"]
    vals = np.column_stack([src.timestamps, *(src.extras[c] for c in labels[1:])]).astype(float)
    # One pulse alone reaches the scan's return cap: a chunk without it must still know.
    vals[vals[:, 0] == vals[0, 0], 2] = 5
    ground = lmr.GroundModel(z=np.zeros((60, 60)), x0=-30.0, y0=-30.0, cell=1.0)
    grid = {"center": GRID["grid_center"], "size": GRID["grid_size"]}
    want, want_stats = lmr.subset_flags(src.positions, labels, vals, ORIGIN, grid, ground)
    got, stats = lmr.subset_flags_in_chunks(
        src.positions, lambda c: vals[:, labels.index(c)], ORIGIN, grid, ground,
        chunk_rows=rows * 10)
    assert 0 < want.sum() < len(want) and want_stats.closed_with_return > 0
    np.testing.assert_array_equal(got, want)
    assert stats == want_stats

    refl = np.random.default_rng(0).normal(-10, 2, len(vals))
    xyz = src.positions.copy()
    xyz[:, 2] = 0.01
    parts = [slice(a, a + rows * 10) for a in range(0, len(xyz), rows * 10)]
    floor = lmr.detection_floor(xyz, ORIGIN, refl, vals[:, 1], vals[:, 2], ground)
    assert floor is not None
    assert floor == lmr.detection_floor_in_chunks(
        ((xyz[p], refl[p], vals[p, 1], vals[p, 2]) for p in parts), ORIGIN, ground)


# ---- the store ---------------------------------------------------------------------------

def test_column_matrix_indexes_like_the_array(tmp_path):
    beams = store.ScanBeams(tmp_path / "s")
    a, b = np.arange(10, dtype=np.uint8), np.linspace(0, 1, 10)
    beams.append({"a": a[:4], "b": b[:4]})
    beams.append({"a": a[4:], "b": b[4:]})
    beams.seal()
    beams.add_column("c", a[::-1])
    m, want = beams.values(["a", "b", "c"]), np.column_stack([a, b, a[::-1]]).astype(float)
    assert m.shape == want.shape and len(m) == 10
    rows = np.array([7, 2, 2])
    for key in (slice(None), slice(3, 8), rows, (slice(None), 1), (slice(None), [2, 0]),
                (rows, 2), (slice(2, 5), slice(None))):
        np.testing.assert_array_equal(m[key], want[key])
        assert m[key].dtype == np.float64
    np.testing.assert_array_equal(np.asarray(m), want)
    # Rows AND columns by list: the block of both, where numpy would pair them up.
    np.testing.assert_array_equal(m[rows, [0, 2]], want[rows][:, [0, 2]])
    beams.delete()
    assert not (tmp_path / "s").exists()


def test_a_column_that_changes_between_chunks_is_an_error(tmp_path):
    beams = store.ScanBeams(tmp_path / "s")
    beams.append({"a": np.zeros(3, np.uint8)})
    for bad in ({"a": np.zeros(3)}, {"b": np.zeros(3, np.uint8)}, {"a": np.zeros((3, 2), np.uint8)}):
        with pytest.raises(ValueError):
            beams.append(bad)


# ---- one run's files ---------------------------------------------------------------------

def _request(n=1):
    src = _scan()
    cols = {k: v.tolist() for k, v in {"timestamp": src.timestamps, **src.extras}.items()
            if k in ("timestamp", "target_index", "target_count", "is_miss")}
    return main.LADComputeRequest(
        scans=[main.HeliosScanEntry(points=src.positions.tolist(), scalar_columns=cols,
                                    origin=ORIGIN, label=f"S{i}", return_type="multi")
               for i in range(n)],
        grid=main.HeliosGrid(center=GRID["grid_center"], size=GRID["grid_size"], nx=2, ny=2, nz=2),
        gtheta=0.5, gtheta_override=True, min_voxel_hits=1)


@pytest.fixture
def spill(tmp_path, monkeypatch):
    monkeypatch.setenv("PHYTOGRAPH_SESSION_SPILL_ROOT", str(tmp_path / "spill"))
    return tmp_path / "spill"


def _left(spill):
    return sorted(p.name for p in spill.rglob("*")) if spill.exists() else []


def test_the_files_exist_during_a_run_and_not_after(spill, monkeypatch):
    seen = []
    real = lad_stream.StreamedBeams.invert
    monkeypatch.setattr(lad_stream.StreamedBeams, "invert",
                        lambda *a, **k: (seen.append(_left(spill)), real(*a, **k))[1])
    assert main._do_lad_computation(_request(2))["success"]
    assert {"scan0", "scan1"} <= set(seen[0]) and _left(spill) == []


def test_a_failed_or_canceled_run_leaves_no_files(spill, monkeypatch):
    """Stopped partway through the inversion, which Helios must then be told to abandon."""
    from pyhelios import LiDARCloud
    monkeypatch.setattr(store, "CHUNK_ROWS", 50)
    abandoned = []
    real_add, real_cancel = LiDARCloud.addLeafAreaChunk, LiDARCloud.cancelLeafArea

    def failing(error):
        left = iter(range(3, -1, -1))

        def add(self, *a, **k):
            assert _left(spill)
            if next(left) == 0:
                raise error
            return real_add(self, *a, **k)
        return add

    def cancel(self):
        real_cancel(self)
        self.beginLeafArea(1, 0.05, Gtheta=0.5)     # refused while one is in progress
        real_cancel(self)
        abandoned.append(True)
    monkeypatch.setattr(LiDARCloud, "cancelLeafArea", cancel)
    monkeypatch.setattr(LiDARCloud, "addLeafAreaChunk", failing(RuntimeError("boom")))
    assert "boom" in main._do_lad_computation(_request())["error"]
    assert _left(spill) == [] and len(abandoned) == 1
    monkeypatch.setattr(LiDARCloud, "addLeafAreaChunk", failing(main.ScanCanceled()))
    with pytest.raises(main.ScanCanceled):
        main._do_lad_computation(_request())
    assert _left(spill) == [] and len(abandoned) == 2


def test_a_full_disk_is_refused_by_name_before_anything_is_written(spill, monkeypatch):
    written = []
    real = store.ScanBeams.append
    monkeypatch.setattr(store.ScanBeams, "append", lambda self, columns: (
        written.append(len(columns["xyz"])), real(self, columns))[1])
    disk = lambda free: lambda path: types.SimpleNamespace(free=free)
    monkeypatch.setattr(main.shutil, "disk_usage", disk(main._LAD_STORE_HEADROOM_BYTES + 1000))
    out = main._do_lad_computation(_request())
    assert not out["success"] and out["error"].startswith("Scan 'S0' cannot be prepared: its ")
    assert "temporary disk space" in out["error"] and sum(written) == 0 and _left(spill) == []
    # Room for what the grid keeps, though not for the whole scan: it runs.
    src = _scan()
    kept = int(main._cull_to_grid(src.positions, ORIGIN, **GRID).sum())
    monkeypatch.setattr(main.shutil, "disk_usage",
                        disk(main._LAD_STORE_HEADROOM_BYTES + kept * 80))
    assert kept < 0.7 * len(src.positions)
    assert main._do_lad_computation(_request())["success"]

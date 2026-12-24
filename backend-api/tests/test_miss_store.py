"""Recovered sky/miss points on disk (`miss_store`) and recovered without storing the scan in
Helios (`lad_stream.gapfill`): the same misses as before, and nothing left behind or lost
when their cloud is unloaded, moved, saved or deleted.
"""
import time

import numpy as np
import pytest

import lad_scan_store
import lad_stream
import main
import miss_store
from tests import test_backfill_by_direction as scans

pytest.importorskip("pyhelios")


@pytest.fixture(autouse=True)
def folder(tmp_path, monkeypatch):
    """Every buffer goes to disk, in a folder of the test's own."""
    root = tmp_path / "sessions"
    monkeypatch.setenv("PHYTOGRAPH_SESSION_SPILL_ROOT", str(root))
    monkeypatch.setattr(miss_store, "DISK_MIN_ROWS", 1)
    monkeypatch.setattr(main, "_build_miss_octree", lambda *a, **k: None)
    with main._cloud_session_lock:
        before = dict(main._cloud_sessions)
        spilled = dict(main._spilled_sessions)
    yield root
    with main._cloud_session_lock:
        main._cloud_sessions.clear()
        main._cloud_sessions.update(before)
        main._spilled_sessions.clear()
        main._spilled_sessions.update(spilled)


@pytest.fixture(scope="module")
def scan():
    return scans._scan()


def _dirs(folder):
    return sorted(p.name for p in folder.glob("*")) if folder.exists() else []


def _times(pulse):
    """With the pause a scanner makes between lines; without it Helios refuses a raster
    this small, stored or streamed, over the last digit of its column period."""
    return scans._timestamps(pulse) + 2e-4 * (pulse // scans.NT)


def _backfilled(scan, sid="c", order=None, columns=("timestamp",)):
    xyz, miss, pulse = scan
    hit = np.flatnonzero(miss == 0)
    hit = hit if order is None else hit[order(len(hit))]
    every = {"timestamp": _times(pulse), "row_index": pulse % scans.NT,
             "column_index": pulse // scans.NT}
    sess = scans._session(xyz[hit], {k: every[k][hit] for k in columns}, sid)
    res = scans._backfill(sid, **scans.RASTER)
    assert "error" not in res, res.get("error")
    assert res["backfilled"] == int((miss != 0).sum()) > 500
    return sess


def _stored_in_helios(sess):
    """The buffer as Backfill made it when Helios held every return."""
    import math
    from pyhelios import LiDARCloud
    cloud = LiDARCloud()
    cloud.disableMessages()
    cloud.addScan(origin=scans.ORIGIN, Ntheta=scans.NT, Nphi=scans.NP,
                  theta_range=tuple(math.radians(v) for v in scans.THETA),
                  phi_range=tuple(math.radians(v) for v in scans.PHI),
                  exit_diameter=0.0, beam_divergence=0.0)
    if "timestamp" in sess.extras:
        labels, columns = ["timestamp"], ["timestamp"]
    else:
        labels, columns = ["row", "column"], ["row_index", "column_index"]
    main._add_hits_bulk(cloud, 0, sess.positions,
                        main._directions_from_origin(sess.positions, scans.ORIGIN), labels,
                        np.column_stack([sess.extras[c] for c in columns]))
    cloud.gapfillMisses()
    missing = np.asarray(cloud.getHitMissArray()) != 0
    return np.asarray(cloud.getHitsXYZRGBArrays()[0], np.float64)[missing]


# ---- the same misses ---------------------------------------------------------------------

@pytest.mark.parametrize("chunk", [97, None])
@pytest.mark.parametrize("columns", [("timestamp",), ("row_index", "column_index")],
                         ids=["by-time", "by-row-and-column"])
def test_streamed_misses_are_the_stored_ones(scan, monkeypatch, columns, chunk):
    if chunk:
        monkeypatch.setattr(lad_scan_store, "CHUNK_ROWS", chunk)
    sess = _backfilled(scan, columns=columns)
    got = sess.backfilled_misses
    assert isinstance(got["positions"], np.memmap)
    np.testing.assert_array_equal(got["positions"], _stored_in_helios(sess))
    np.testing.assert_array_equal(
        got["directions"], main._directions_from_origin(np.asarray(got["positions"]), scans.ORIGIN))
    if columns == ("timestamp",):
        # Its own pulse time, and no cell: Helios counts from the first return's column.
        assert set(got) == {"positions", "directions", "timestamp"}
        assert len(set(got["timestamp"]) | set(sess.extras["timestamp"])) == scans.NT * scans.NP
        return
    # Each miss names a cell of its own, and none that a return came from.
    cells = set(zip(got["row_index"].astype(int), got["column_index"].astype(int)))
    assert len(cells) == len(got["positions"]) and "timestamp" not in got
    assert not cells & set(zip(sess.extras["row_index"], sess.extras["column_index"]))


def test_a_scan_out_of_time_order_gives_the_same_misses(scan, folder):
    straight = dict(_backfilled(scan, "a").backfilled_misses)
    mixed = _backfilled(scan, "b", lambda n: np.random.default_rng(0).permutation(n)).backfilled_misses
    for k in straight:
        np.testing.assert_array_equal(mixed[k], straight[k])
    assert not [d for d in _dirs(folder) if d.startswith("backfill-")]


@pytest.mark.parametrize("deleted", [False, True])
def test_helios_reads_pulses_in_time_order_and_returns_in_return_order(tmp_path, monkeypatch, deleted):
    """It takes a pulse's direction from the first return it reads. Sorted by time alone, a
    shuffled real scan moved one voxel's leaf area by 3%."""
    monkeypatch.setattr(lad_scan_store, "CHUNK_ROWS", 7)
    order = np.random.default_rng(0).permutation(60)
    pulse, index = np.repeat(np.arange(20), 3)[order], np.tile([1, 2, 3], 20)[order]
    keep = np.arange(60) % 5 != 0 if deleted else None
    rows = lad_scan_store.ScanRows(np.column_stack([pulse, index, order]).astype(float),
                                   {"timestamp": pulse * 0.5, "target_index": index}, keep)
    read = []

    class Cloud:
        def gapfillMissesStreamed(self, scan_id, source):
            for a in range(0, source.count, 11):
                xyz, values = source.read(a, min(11, source.count - a))
                read.append(np.column_stack([xyz, values]))
            return 5
    assert lad_stream.gapfill(Cloud(), 0, rows, {"timestamp": "timestamp", "target_index": "target_index"},
                              tmp_path / "scratch", lambda: None) == 5
    got = np.vstack(read)
    want = sorted(zip(pulse, index)) if keep is None else sorted(zip(pulse[keep], index[keep]))
    assert [tuple(r) for r in got[:, :2]] == want
    np.testing.assert_array_equal(got[:, 3:], np.column_stack([got[:, 0] * 0.5, got[:, 1]]))
    assert not (tmp_path / "scratch").exists()


def test_disk_and_memory_hold_the_same(scan, monkeypatch, folder):
    disk = _backfilled(scan, "a").backfilled_misses
    monkeypatch.setattr(miss_store, "DISK_MIN_ROWS", 10**9)
    memory = _backfilled(scan, "b").backfilled_misses
    assert memory.store is None and disk.store is not None and len(_dirs(folder)) == 1
    assert disk.keys() == memory.keys()
    for k in disk:
        assert disk[k].dtype == memory[k].dtype
        np.testing.assert_array_equal(disk[k], memory[k])


# ---- their life --------------------------------------------------------------------------

def test_on_disk_they_do_not_count_as_memory(scan):
    sess = _backfilled(scan)
    points = sum(np.asarray(a).nbytes for a in (sess.positions, sess.deleted, *sess.extras.values()))
    assert main._session_ram_bytes(sess) == points


@pytest.mark.parametrize("cloud_on_disk", [False, True])
def test_unloading_the_cloud_leaves_them_where_they_are(scan, monkeypatch, folder, cloud_on_disk):
    monkeypatch.setattr(main, "_session_should_use_store", lambda n: cloud_on_disk)
    sess = _backfilled(scan)
    want, home = np.array(sess.backfilled_misses["positions"]), sess.backfilled_misses.root
    entry = main._spill_cloud_session(sess)
    pickled = entry["path"].stat().st_size
    assert pickled < sess.positions.nbytes * (0.5 if cloud_on_disk else 2)
    with main._cloud_session_lock:
        main._cloud_sessions.pop("c")
        main._spilled_sessions["c"] = entry
    back = main._get_cloud_session("c")
    assert back is not sess and back.backfilled_misses.root == home
    assert isinstance(back.backfilled_misses["positions"], np.memmap)
    np.testing.assert_array_equal(back.backfilled_misses["positions"], want)


def test_running_again_replaces_them_and_deletes_the_old(scan, folder):
    sess = _backfilled(scan)
    old, home = sess.backfilled_misses["positions"], sess.backfilled_misses.root
    want = np.array(old)
    scans._backfill("c", **scans.RASTER)
    assert sess.backfilled_misses.root != home and not home.exists()
    assert len(_dirs(folder)) == 1
    np.testing.assert_array_equal(old, want)            # a run still reading them is not disturbed


@pytest.mark.parametrize("on_disk", [True, False])
def test_moving_the_cloud_moves_a_copy(scan, monkeypatch, folder, on_disk):
    if not on_disk:
        monkeypatch.setattr(miss_store, "DISK_MIN_ROWS", 10**9)
    monkeypatch.setattr(main, "_session_rebuild", lambda s, **k: ("c", main._Path("/tmp/x"), {}))
    sess = _backfilled(scan)
    with main._cloud_session_lock:
        run = main._lad_source_snapshot_locked(sess).backfilled_misses
    want = {k: np.array(v) for k, v in run.items()}
    main.session_transform("c", main.SessionTransformRequest(
        matrix=[0, -1, 0, 5, 1, 0, 0, 0, 0, 0, 1, 0, 0, 0, 0, 1], octree_mode="none"))
    now = sess.backfilled_misses
    p = want["positions"]
    np.testing.assert_allclose(now["positions"], np.column_stack([5 - p[:, 1], p[:, 0], p[:, 2]]),
                               atol=1e-6)
    assert sess.backfilled_misses_moved and sess.backfilled_misses_stale
    for k in want:
        np.testing.assert_array_equal(run[k], want[k])
        if k != "positions":
            np.testing.assert_array_equal(now[k], want[k])
    assert len(_dirs(folder)) == int(on_disk)


def test_deleting_the_cloud_deletes_them(scan, folder):
    _backfilled(scan)
    assert _dirs(folder)
    assert main._discard_cloud_session("c")
    assert _dirs(folder) == []


def test_a_canceled_or_failed_run_leaves_nothing(scan, monkeypatch, folder):
    xyz, miss, pulse = scan
    hit = miss == 0
    sess = scans._session(xyz[hit], {"timestamp": _times(pulse)[hit]}, "c")

    def broken(*a):
        raise OSError("the disk went away")
    monkeypatch.setattr(main, "_directions_from_origin", broken)
    try:
        scans._backfill("c", **scans.RASTER)
    except Exception:
        pass
    assert sess.backfilled_misses is None and _dirs(folder) == []


def test_a_nearly_full_disk_keeps_them_in_memory(scan, monkeypatch, folder):
    import types
    monkeypatch.setattr(miss_store.shutil, "disk_usage", lambda p: types.SimpleNamespace(free=10**6))
    sess = _backfilled(scan)
    assert sess.backfilled_misses.store is None and len(sess.backfilled_misses["positions"]) > 500


def test_the_shell_drawn_is_the_same_from_disk(scan, tmp_path):
    sess = _backfilled(scan)
    memory, r0 = main._gather_miss_positions(sess, scans.ORIGIN)
    disk, r1 = main._gather_miss_positions(sess, scans.ORIGIN, scratch_dir=tmp_path)
    assert r0 == r1 and isinstance(disk, np.memmap)
    np.testing.assert_array_equal(memory, disk)
    np.testing.assert_allclose(np.linalg.norm(disk - scans.ORIGIN, axis=1), r0)


def test_a_project_brings_them_back_to_disk(scan, tmp_path, folder):
    import zipfile
    import project_file
    sess = _backfilled(scan)
    path = tmp_path / "p.zip"
    with zipfile.ZipFile(path, "w") as zf:
        project_file.write_session(zf, "c", main._project_session_snapshot(sess))
    with zipfile.ZipFile(path) as zf:
        back = main._project_restore_session(zf, "c")
    assert back.backfilled_misses.store is not None
    assert back.backfilled_misses.keys() == sess.backfilled_misses.keys()
    for k, v in sess.backfilled_misses.items():
        np.testing.assert_array_equal(back.backfilled_misses[k], v)
    main._project_drop_restored({"c": back})
    assert len(_dirs(folder)) == 1                       # the original's

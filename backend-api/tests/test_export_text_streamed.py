"""A text export of a session streams it, and must write exactly the same file.

The general path copied the whole cloud and built every row as float64 (~280 B a
point: 2.6 GB beside 10 M points), then formatted 500,000 rows per call. One such
call holds the GIL for over a second, so label strokes, previews and even the
export's own Cancel waited behind it.
"""
import threading
import time

import numpy as np
import pytest

import main

N = 5000


def _session(**kw):
    rng = np.random.default_rng(4)
    miss = np.zeros(N, np.uint8)
    miss[::97] = 1
    extras = {
        "reflectance": rng.uniform(-20, 0, N).astype(np.float32),
        "ground_class": rng.integers(1, 3, N).astype(np.uint8),
        "pulse_id": 2.0 ** 33 + np.arange(N, dtype=np.float64),   # whole, past int32
        "whole_until_late": np.where(np.arange(N) == N - 7, 0.5, 3.0).astype(np.float32),
        "holes": np.where(np.arange(N) % 5 == 0, np.nan, 1.0).astype(np.float32),
        "precise": rng.uniform(0, 1, N),
        "is_miss": miss,
    }
    fields = dict(
        session_id="text-stream", source_path="<test>", ascii_format=None, column_plan=None,
        positions=rng.uniform(-50, 50, (N, 3)),
        colors=rng.integers(0, 65536, (N, 3)).astype(np.uint16),
        intensity=rng.integers(0, 65536, N).astype(np.uint16), extras=extras,
        extra_dims_meta=[{"slug": s, "label": s} for s in extras],
        deleted=rng.random(N) < 0.3, deleted_history=[], octree_cache_id=None,
        created_at=time.time(), world_shift=np.array([609000.0, 4264000.0, 0.0]),
        timestamps=345678.0 + np.arange(N) * 1e-5)
    return main.CloudSession(**{**fields, **kw})


@pytest.fixture
def register():
    added = []

    def add(sess):
        main._cloud_sessions[sess.session_id] = sess
        added.append(sess.session_id)
        return sess

    yield add
    for sid in added:
        main._cloud_sessions.pop(sid, None)


COLUMNS = {
    "default": None,
    "picked": ["z", "x", "y", "precise", "g", "whole_until_late", "pulse_id", "nonexistent"],
    "everything": ["x", "y", "z", "r", "g", "b", "intensity", "timestamp", "reflectance",
                   "ground_class", "pulse_id", "whole_until_late", "holes", "precise", "is_miss"],
}


@pytest.mark.parametrize("columns", list(COLUMNS))
@pytest.mark.parametrize("fmt", sorted(main._TEXT_EXPORT_FORMATS | {"pcd"}))
def test_the_streamed_file_is_byte_identical(tmp_path, monkeypatch, register, fmt, columns):
    monkeypatch.setattr(main, "_TEXT_EXPORT_CHUNK_ROWS", 300)
    monkeypatch.setattr(main, "_TEXT_EXPORT_GATHER_ROWS", 1100)     # neither divides N
    for name, kw in (("full", {}), ("bare", {"colors": None, "intensity": None,
                                             "world_shift": None, "timestamps": None})):
        sess = register(_session(**kw))
        cols, move = COLUMNS[columns], [0.25, -1.0, 3.0]
        out = main._export_session_to_text(sess, tmp_path / "streamed", fmt=fmt,
                                           columns=cols, translation=move)
        pts, rgb, inten, extras = main._read_points_and_extras(main.PointSource(
            session_id=sess.session_id, want_colors=True, want_extras=True,
            include_misses=True, translation=move))
        if fmt == "pcd":
            main._write_points_as_pcd(tmp_path / "whole", pts, rgb)
        else:
            main._write_points_as_text(
                tmp_path / "whole", fmt, pts, rgb, inten, extras=extras,
                columns=main._columns_keeping_miss_flag(cols, True))
        assert (tmp_path / "streamed").read_bytes() == (tmp_path / "whole").read_bytes(), name
        assert out["point_count"] == len(pts) == int((~sess.deleted).sum())


def test_the_endpoint_streams_and_never_copies_the_cloud(client, tmp_path, register, monkeypatch):
    register(_session())
    monkeypatch.setattr(main, "_read_points_and_extras",
                        lambda src: pytest.fail("a session's text export copied the cloud"))
    dest = tmp_path / "out.csv"
    r = client.post("/api/pointcloud/export", json={
        "source": {"session_id": "text-stream"}, "format": "csv", "dest_path": str(dest)})
    assert r.status_code == 200 and b'"success": true' in r.content.lower()
    assert len(dest.read_text().splitlines()) == 1 + int((~_session().deleted).sum())


def test_a_cancel_leaves_no_file(tmp_path):
    def cancel(frac, msg):
        if frac > 0.5:
            raise main.ScanCanceled()

    sess = _session()
    old = main._TEXT_EXPORT_CHUNK_ROWS
    main._TEXT_EXPORT_CHUNK_ROWS = 200
    try:
        with pytest.raises(main.ScanCanceled):
            main._export_session_to_text(sess, tmp_path / "a.xyz", fmt="xyz", columns=None,
                                         translation=None, progress=cancel)
    finally:
        main._TEXT_EXPORT_CHUNK_ROWS = old
    assert list(tmp_path.iterdir()) == []


def test_formatting_lets_other_threads_run(tmp_path):
    """The longest another thread waits is one formatting call, not one per half a
    million rows. Compared with this machine's own speed, so load cannot fail it."""
    n = 200_000
    cols = [np.random.default_rng(i).random(n) for i in range(12)]
    gaps, stop = [], threading.Event()

    def heartbeat():
        last = time.perf_counter()
        while not stop.is_set():
            time.sleep(0.001)
            now = time.perf_counter()
            gaps.append(now - last)
            last = now

    t = threading.Thread(target=heartbeat)
    t.start()
    began = time.perf_counter()
    main._write_text_rows(tmp_path / "a", [], n, " ".join(["%.17g"] * 12),
                          lambda a, b: [c[a:b] for c in cols])
    took = time.perf_counter() - began
    stop.set()
    t.join()
    assert max(gaps) < 0.4 * took

"""Tests for the explicit Backfill Misses step (POST .../backfill-misses) and the
session miss buffer it persists.

LAD needs miss points (transmitted beams) for the Beer's-law denominator. Some
formats retain them; others carry only the data to reconstruct them (a per-hit
timestamp and/or scan-grid row/column indices). This endpoint recovers them up
front via PyHelios gapfillMisses(), stores them in a lightweight per-session
buffer (CloudSession.backfilled_misses), and leaves the hit arrays untouched.

These tests stub pyhelios with a fake cloud that models the gapfill contract:
ingested hits are tagged gapfillMisses_code 0.0; gapfillMisses() APPENDS synthetic
miss rows tagged 1.0. The bulk getters (getHitsXYZRGBArrays / getHitDataArray)
return hits-then-misses so _run_gapfill_extract can slice the misses out. No
native lib required.
"""

import asyncio
import time

import numpy as np
import pytest

import main


def _converter_available() -> bool:
    """True when the PotreeConverter binary is present, so the miss-octree build
    (which runs it) can be asserted. Off it, the build returns None by design."""
    try:
        main._resolve_potree_converter_path()
        return True
    except Exception:
        return False


# ---------------------------------------------------------------------------
# Fake PyHelios cloud modeling the gapfill contract
# ---------------------------------------------------------------------------

class _FakeCloud:
    """Models addScan/addHitPointsWithData + gapfillMisses + the bulk getters.

    On ingest, every hit is recorded with code 0.0. gapfillMisses() synthesizes
    a fixed number of sky misses (far-field) tagged code 1.0, appended after the
    hits — mirroring how Helios tags synthesized misses in-cloud. The number of
    synthesized misses and the data keys seen are recorded for assertions.
    """
    instances = []
    SYNTH = 3  # synthetic misses produced per gapfill
    gapfill_error = None  # set to an exception instance to make gapfillMisses raise
    # Which C++ gapfill path to model. The ROW/COLUMN path iterates the grid to
    # find empty cells, so it attaches 'row'/'column' to every miss it emits;
    # the TIMESTAMP path reconstructs pulse grouping from times without ever
    # forming a raster and attaches neither. `_run_gapfill_extract` has to tell
    # them apart from the hit data alone.
    grid_path = False

    # Whether gapfillMisses() stamps each synthesized miss with a reconstructed
    # pulse time, as the C++ timestamp path does (and the row/column path when the
    # scan carried times). Off models a timeless raster.
    stamp_timestamps = True

    def __init__(self):
        self.calls = []
        self._hit_xyz = np.empty((0, 3), np.float32)
        self._ts = np.empty((0,), np.float64)
        self._codes = np.empty((0,), np.float64)
        self._row = np.empty((0,), np.float64)
        self._col = np.empty((0,), np.float64)
        self._labels_seen = []
        _FakeCloud.instances.append(self)

    def disableMessages(self):
        pass

    def addScan(self, **kwargs):
        self.calls.append(("addScan", kwargs))
        return 0

    def addHitPointsWithData(self, scanID, xyz, dirs, labels, vals):
        self.calls.append(("addHitPointsWithData", scanID, len(xyz)))
        self._labels_seen = list(labels or [])
        self._hit_xyz = np.ascontiguousarray(xyz, dtype=np.float32)
        self._codes = np.zeros(len(xyz), dtype=np.float64)
        # Hits keep whatever raster address they were ingested with.
        n = len(xyz)
        self._row = np.zeros(n, np.float64)
        self._col = np.zeros(n, np.float64)
        for i, lab in enumerate(self._labels_seen):
            if lab == "row" and vals is not None:
                self._row = np.asarray(vals, dtype=np.float64)[:, i]
            elif lab == "column" and vals is not None:
                self._col = np.asarray(vals, dtype=np.float64)[:, i]
            elif lab == "timestamp" and vals is not None:
                self._ts = np.asarray(vals, dtype=np.float64)[:, i]

    # The native bulk path the backend ingests through (helios-core v1.3.86);
    # modeled by the same recording as addHitPointsWithData.
    def addHitPointsBulk(self, scanID, xyz, dir_spherical=None, labels=None, values=None):
        self.addHitPointsWithData(scanID, xyz, dir_spherical, labels, values)

    def setMaxHitPoints(self, max_hits):
        pass

    def reserveHitPoints(self, hit_count):
        self.calls.append(("reserveHitPoints", int(hit_count)))

    def gapfillMisses(self):
        self.calls.append(("gapfill",))
        if _FakeCloud.gapfill_error is not None:
            raise _FakeCloud.gapfill_error
        # Append SYNTH far-field misses tagged code 1.0, after the hits.
        synth = np.array([[100.0 + i, 0.0, 0.0] for i in range(self.SYNTH)],
                         dtype=np.float32)
        self._hit_xyz = np.vstack([self._hit_xyz, synth]) if self._hit_xyz.size else synth
        self._codes = np.concatenate([self._codes, np.ones(self.SYNTH, np.float64)])
        n_hits = self._codes.shape[0] - self.SYNTH
        if self._ts.shape[0] != n_hits:
            self._ts = np.full(n_hits, np.nan, np.float64)
        if _FakeCloud.stamp_timestamps:
            # Each synthesized miss gets its own reconstructed pulse time.
            self._ts = np.concatenate(
                [self._ts, 1000.0 + np.arange(self.SYNTH, dtype=np.float64)])
        else:
            self._ts = np.concatenate([self._ts, np.full(self.SYNTH, np.nan, np.float64)])
        if _FakeCloud.grid_path:
            # Row/column path: each synthesized miss knows the empty cell it fills.
            self._row = np.concatenate(
                [self._row, np.arange(self.SYNTH, dtype=np.float64)])
            self._col = np.concatenate(
                [self._col, np.arange(self.SYNTH, dtype=np.float64) + 10.0])
        else:
            # Timestamp path: no raster, so the label is absent on these hits.
            nan = np.full(self.SYNTH, np.nan, np.float64)
            self._row = np.concatenate([self._row, nan])
            self._col = np.concatenate([self._col, nan])

    def getHitDataArray(self, label):
        if label == "gapfillMisses_code":
            return self._codes.copy()
        return np.full(self._codes.shape[0], np.nan, np.float64)

    def getHitDataColumnArray(self, label, absent_value=-9999.0):
        """Columnar bulk read; `absent_value` where the label was never set."""
        col = {"row": self._row, "column": self._col, "timestamp": self._ts}.get(label)
        if col is None:
            return np.full(self._codes.shape[0], absent_value, np.float64)
        return np.where(np.isnan(col), absent_value, col)

    def getHitsXYZRGBArrays(self):
        rgb = np.zeros_like(self._hit_xyz)
        return self._hit_xyz.copy(), rgb

    def getHitMissArray(self):
        return (self._codes >= 1.0).astype(np.int32)


@pytest.fixture
def stub_pyhelios(monkeypatch):
    import sys
    import types
    _FakeCloud.instances = []
    _FakeCloud.gapfill_error = None
    _FakeCloud.grid_path = False
    _FakeCloud.stamp_timestamps = True
    fake = types.ModuleType("pyhelios")
    fake.LiDARCloud = _FakeCloud
    monkeypatch.setitem(sys.modules, "pyhelios", fake)
    return _FakeCloud


# ---------------------------------------------------------------------------
# Session construction helpers
# ---------------------------------------------------------------------------

def _make_session(positions, extras, extra_dims_meta, session_id="bf-test"):
    n = len(positions)
    return main.CloudSession(
        session_id=session_id,
        source_path="<test>",
        ascii_format=None,
        column_plan=None,
        positions=np.asarray(positions, dtype=np.float64),
        colors=None,
        intensity=None,
        extras={k: np.asarray(v, dtype=np.float32) for k, v in extras.items()},
        extra_dims_meta=extra_dims_meta,
        deleted=np.zeros(n, dtype=bool),
        deleted_history=[],
        octree_cache_id=None,
        created_at=time.time(),
    )


def _register(sess):
    with main._cloud_session_lock:
        main._cloud_sessions[sess.session_id] = sess


@pytest.fixture(autouse=True)
def _clear_sessions():
    """Keep the global session table clean between tests."""
    with main._cloud_session_lock:
        before = dict(main._cloud_sessions)
    yield
    with main._cloud_session_lock:
        main._cloud_sessions.clear()
        main._cloud_sessions.update(before)


def _drain(resp):
    """Decode a backfill endpoint response into (result_dict, progress_markers).

    The endpoint returns a plain JSONResponse for the already-has-misses no-op, or
    a StreamingResponse (PHP1 progress markers + JSON tail) for the heavy path.
    Returns the parsed result dict plus the list of (fraction, message) markers.
    """
    import json

    # JSONResponse (no-op path): body is the JSON dict, no markers.
    if hasattr(resp, "body") and not hasattr(resp, "body_iterator"):
        return json.loads(bytes(resp.body)), []

    async def _collect():
        return b"".join([
            c if isinstance(c, (bytes, bytearray)) else c.encode()
            async for c in resp.body_iterator])

    # The canonical decoder, not a local copy. The walk that lived here skipped
    # markers only while they were CONTIGUOUS from the start, so a whitespace
    # keepalive landing BETWEEN two markers — which the stream emits once the
    # work runs long enough — ended the skip early and left `PHP1...` in the
    # buffer, failing as a bare "Expecting value: line 1 column 1". That made the
    # equivalent code in test_lad.py flaky in proportion to machine load.
    from tests.binframe import decode_streamed_json_with_markers

    return decode_streamed_json_with_markers(asyncio.run(_collect()))


def _call(session_id, **body):
    """Run the endpoint and return the result dict (progress markers discarded)."""
    req = main.BackfillMissesRequest(**body)
    resp = main.backfill_cloud_misses(session_id, req, http_request=None)
    result, _markers = _drain(resp)
    return result


_TS_POSITIONS = [[0.0, 0.0, 0.0], [1.0, 1.0, 1.0], [0.5, 0.5, 0.5]]


# ---------------------------------------------------------------------------
# Eligibility + persistence
# ---------------------------------------------------------------------------

def test_timestamp_session_backfills_and_populates_buffer(stub_pyhelios):
    sess = _make_session(
        _TS_POSITIONS,
        {"timestamp": [1.0, 2.0, 3.0]},
        [{"slug": "timestamp", "label": "Timestamp"}],
    )
    _register(sess)
    before_positions = sess.positions.copy()

    resp = _call(sess.session_id, origin=[0, 0, 5])

    assert resp["already_had_misses"] is False
    assert resp["backfilled"] == _FakeCloud.SYNTH
    assert resp["has_misses"] is True
    # Buffer populated with positions + directions; hit arrays untouched.
    assert sess.backfilled_misses is not None
    assert sess.backfilled_misses["positions"].shape == (_FakeCloud.SYNTH, 3)
    assert sess.backfilled_misses["directions"].shape == (_FakeCloud.SYNTH, 3)
    np.testing.assert_array_equal(sess.positions, before_positions)
    assert "is_miss" not in sess.extras  # not interleaved into the column arrays
    # Each synthesized miss carries its own reconstructed pulse time.
    ts = sess.backfilled_misses["timestamp"]
    assert ts.shape == (_FakeCloud.SYNTH,)
    assert len(np.unique(ts)) == _FakeCloud.SYNTH


def test_timeless_gapfill_leaves_no_timestamp_in_buffer(stub_pyhelios):
    # A gapfill that stamps no time on its misses (a timeless raster) must not
    # invent one in the buffer; the LAD read path supplies distinct sentinels.
    _FakeCloud.stamp_timestamps = False
    sess = _make_session(
        _TS_POSITIONS,
        {"timestamp": [1.0, 2.0, 3.0]},
        [{"slug": "timestamp", "label": "Timestamp"}],
    )
    _register(sess)
    _call(sess.session_id, origin=[0, 0, 5])
    assert "timestamp" not in sess.backfilled_misses


def test_grid_only_session_relabels_row_column(stub_pyhelios):
    # A session with row_index/column_index but NO timestamp is eligible (has_grid).
    sess = _make_session(
        _TS_POSITIONS,
        {"row_index": [0, 1, 2], "column_index": [0, 0, 1]},
        [{"slug": "row_index", "label": "Row Index"},
         {"slug": "column_index", "label": "Column Index"}],
    )
    _register(sess)

    resp = _call(sess.session_id, origin=[0, 0, 5])

    assert resp["backfilled"] == _FakeCloud.SYNTH
    # The C++ gapfill dispatcher probes the bare 'row'/'column' hit-data keys, so
    # the slugs must be relabeled on the way into addHitPointsWithData.
    cloud = stub_pyhelios.instances[-1]
    assert "row" in cloud._labels_seen and "column" in cloud._labels_seen
    assert "row_index" not in cloud._labels_seen
    assert "column_index" not in cloud._labels_seen
    # The row/column backfill must also BUILD the projected-miss octree and return
    # its id, so the renderer can stream the shell. (Regression: the row/col path
    # recovered misses but showed none, because the build/return was missing or the
    # display gated on a live scanner origin the backfilled scan didn't have.)
    if _converter_available():
        assert resp["miss_octree_cache_id"], "row/col backfill built no miss octree"
        assert sess.miss_octree_cache_id == resp["miss_octree_cache_id"]
        assert sess.backfilled_misses_stale is False


def test_timestamp_preferred_over_grid_drops_grid_columns(stub_pyhelios):
    # A scan carrying BOTH a timestamp and a row/column grid: the timestamp path
    # is far more robust than the brittle row/column one (which errors on a sparse
    # grid), so the grid columns are DROPPED and only 'timestamp' reaches the
    # cloud — steering the C++ dispatcher onto the timestamp path.
    sess = _make_session(
        _TS_POSITIONS,
        {"timestamp": [1.0, 2.0, 3.0], "row_index": [0, 0, 0], "column_index": [0, 0, 0]},
        [{"slug": "timestamp", "label": "Timestamp"},
         {"slug": "row_index", "label": "Row Index"},
         {"slug": "column_index", "label": "Column Index"}],
    )
    _register(sess)

    resp = _call(sess.session_id, origin=[0, 0, 5])

    assert resp["backfilled"] == _FakeCloud.SYNTH
    cloud = stub_pyhelios.instances[-1]
    assert "timestamp" in cloud._labels_seen
    assert "row" not in cloud._labels_seen and "column" not in cloud._labels_seen
    assert "row_index" not in cloud._labels_seen


def _addscan_kwargs(cloud):
    """The kwargs of the addScan call captured by the stub cloud."""
    return next(k for (name, k) in cloud.calls if name == "addScan")


def test_supplied_raster_drives_addscan_grid_and_sweep(stub_pyhelios):
    # The frontend forwards the scan's REAL angular raster (Ntheta/Nphi + the
    # theta/phi sweep) so the C++ gapfiller reconstructs misses over the actual
    # scan grid — not a point-count estimate that assumes a full 0–180°/0–360°
    # sweep. This is the fix for the 360° miss-ring bug: a row/column scan with a
    # limited zenith (thetaMax 150) and a 3415×8122 grid must build the cloud with
    # exactly those values, not an estimate.
    import math
    sess = _make_session(
        _TS_POSITIONS,
        {"row_index": [0, 1, 2], "column_index": [0, 0, 1]},
        [{"slug": "row_index", "label": "Row Index"},
         {"slug": "column_index", "label": "Column Index"}],
    )
    _register(sess)

    resp = _call(
        sess.session_id, origin=[0, 0, 5],
        n_theta=3415, n_phi=8122,
        theta_min=0.0, theta_max=150.0, phi_min=0.0, phi_max=360.0,
    )

    assert resp["backfilled"] == _FakeCloud.SYNTH
    kw = _addscan_kwargs(stub_pyhelios.instances[-1])
    # Grid dimensions reach addScan verbatim (no estimate).
    assert kw["Ntheta"] == 3415
    assert kw["Nphi"] == 8122
    # Sweep is forwarded in RADIANS — crucially theta_max is 150°, NOT the 180°
    # default that would over-fill misses into the unscanned polar cap.
    assert kw["theta_range"][0] == pytest.approx(0.0)
    assert kw["theta_range"][1] == pytest.approx(math.radians(150.0))
    assert kw["phi_range"][0] == pytest.approx(0.0)
    assert kw["phi_range"][1] == pytest.approx(math.radians(360.0))


def test_omitted_raster_falls_back_to_estimate(stub_pyhelios):
    # Backward-compatible default: with no raster supplied, the backend estimates
    # the grid from point count and assumes a full 0–180°/0–360° sweep. (This is
    # the legacy behavior the frontend now overrides; kept as a regression guard
    # so the fallback isn't accidentally removed.)
    import math
    sess = _make_session(
        _TS_POSITIONS,
        {"row_index": [0, 1, 2], "column_index": [0, 0, 1]},
        [{"slug": "row_index", "label": "Row Index"},
         {"slug": "column_index", "label": "Column Index"}],
    )
    _register(sess)

    resp = _call(sess.session_id, origin=[0, 0, 5])  # no raster

    assert resp["backfilled"] == _FakeCloud.SYNTH
    kw = _addscan_kwargs(stub_pyhelios.instances[-1])
    assert kw["theta_range"][1] == pytest.approx(math.radians(180.0))
    assert kw["phi_range"][1] == pytest.approx(math.radians(360.0))


def test_helios_gapfill_failure_returns_error_in_json_tail(stub_pyhelios):
    # When Helios can't reconstruct the grid (e.g. a sparse row/column raster), it
    # raises mid-stream. The streamed worker must convert that into a clean,
    # actionable `error` field in the JSON tail rather than breaking the stream
    # with a raw 500.
    _FakeCloud.gapfill_error = RuntimeError(
        "ERROR (LiDARcloud::gapfillMisses): scan 0 has too few populated scan rows")
    sess = _make_session(
        _TS_POSITIONS,
        {"row_index": [0, 1, 2], "column_index": [0, 0, 1]},
        [{"slug": "row_index", "label": "Row Index"},
         {"slug": "column_index", "label": "Column Index"}],
    )
    _register(sess)

    resp = _call(sess.session_id, origin=[0, 0, 5])
    assert resp["backfilled"] == 0
    assert resp["has_misses"] is False
    assert "reconstruct" in resp["error"].lower()
    assert sess.backfilled_misses is None  # nothing persisted on failure


def test_streams_progress_markers_then_json_tail(stub_pyhelios):
    # The eligible path streams PHP1 progress markers ahead of the JSON tail so the
    # renderer can show a per-stage bar. Assert ≥1 marker fires, the stage sequence
    # includes the indeterminate gapfill step, and the JSON tail is the result.
    sess = _make_session(
        _TS_POSITIONS, {"timestamp": [1.0, 2.0, 3.0]},
        [{"slug": "timestamp", "label": "Timestamp"}])
    _register(sess)

    req = main.BackfillMissesRequest(origin=[0, 0, 5])
    resp = main.backfill_cloud_misses(sess.session_id, req, http_request=None)
    result, markers = _drain(resp)

    assert result["backfilled"] == _FakeCloud.SYNTH
    assert len(markers) >= 1
    messages = [m[1] for m in markers]
    assert any("Reconstructing misses" in m for m in messages)
    # The gapfill stage reports an indeterminate (None) fraction.
    assert any(frac is None for frac, _ in markers)
    # And a terminal 1.0 "Done" marker.
    assert any(frac == 1.0 for frac, _ in markers)


def test_already_has_misses_short_circuits(stub_pyhelios):
    sess = _make_session(
        _TS_POSITIONS,
        {"timestamp": [1.0, 2.0, 3.0], "is_miss": [0.0, 0.0, 1.0]},
        [{"slug": "timestamp", "label": "Timestamp"},
         {"slug": "is_miss", "label": "Miss"}],
    )
    _register(sess)

    resp = _call(sess.session_id, origin=[0, 0, 5])

    assert resp["already_had_misses"] is True
    assert resp["backfilled"] == 0
    assert sess.backfilled_misses is None      # buffer not created
    # gapfill must never be attempted for a scan that already has misses.
    assert not stub_pyhelios.instances  # no cloud built at all


def test_plain_xyz_is_rejected(stub_pyhelios):
    sess = _make_session(_TS_POSITIONS, {}, [])
    _register(sess)

    # No timestamp, no grid and no declared raster: nothing to place the misses
    # by. (With a raster, a static scan is placed by direction -- see
    # test_backfill_by_direction.py.)
    with pytest.raises(main.HTTPException) as exc:
        _call(sess.session_id, origin=[0, 0, 5])
    assert exc.value.status_code == 400
    assert "scan's parameters" in str(exc.value.detail)


def test_orphaned_session_404(stub_pyhelios):
    with pytest.raises(main.HTTPException) as exc:
        _call("does-not-exist", origin=[0, 0, 5])
    assert exc.value.status_code == 404


# ---------------------------------------------------------------------------
# A KNOWN SCANNER ORIGIN IS REQUIRED
#
# The reconstruction is geometric: `_directions_from_origin` derives every hit's
# ray as cart2sphere(xyz - origin), and cloud.addScan() fans the recovered misses
# from that same apex. So a placeholder origin does not merely degrade the
# result, it invalidates it — while still returning a full, plausible-looking
# miss cloud, which is the worst possible failure mode.
#
# THE REPORTED BUG: a scan with row/column indices but no scan position ran to
# completion and produced garbage, because the renderer substituted [0,0,0].
# Measured for a scanner 22 m from the world origin: 76 deg mean beam-direction
# error (max 176 deg), and a constant 8 m return radius smeared over 14.6-30.6 m.
# ---------------------------------------------------------------------------

def test_unknown_origin_is_rejected(stub_pyhelios):
    """A scan whose caller admits the origin is a placeholder must be refused."""
    sess = _make_session(
        _TS_POSITIONS,
        {"row_index": [0, 1, 2], "column_index": [0, 0, 1]},
        [{"slug": "row_index", "label": "Row Index"},
         {"slug": "column_index", "label": "Column Index"}],
    )
    _register(sess)

    with pytest.raises(main.HTTPException) as exc:
        _call(sess.session_id, origin=[0, 0, 0], origin_known=False)
    assert exc.value.status_code == 400
    assert "scanner position" in str(exc.value.detail).lower()
    # Refused BEFORE any work: no cloud built, no buffer written.
    assert not stub_pyhelios.instances
    assert sess.backfilled_misses is None


def test_known_origin_at_world_zero_is_allowed(stub_pyhelios):
    """[0,0,0] is a legitimate scanner position when it is the REAL one.

    The guard keys off the explicit flag, not the coordinates — a scan actually
    authored at the world origin must still backfill, which is exactly why the
    numbers alone cannot decide this.
    """
    sess = _make_session(
        _TS_POSITIONS,
        {"timestamp": [1.0, 2.0, 3.0]},
        [{"slug": "timestamp", "label": "Timestamp"}],
    )
    _register(sess)

    resp = _call(sess.session_id, origin=[0, 0, 0], origin_known=True)
    assert resp["backfilled"] == _FakeCloud.SYNTH


def test_origin_known_defaults_true_for_existing_callers(stub_pyhelios):
    """Omitting the flag keeps the old behavior, so a caller that always sends a
    real origin is unaffected by the new field."""
    sess = _make_session(
        _TS_POSITIONS,
        {"timestamp": [1.0, 2.0, 3.0]},
        [{"slug": "timestamp", "label": "Timestamp"}],
    )
    _register(sess)

    resp = _call(sess.session_id, origin=[0, 0, 5])
    assert resp["backfilled"] == _FakeCloud.SYNTH


def test_moving_platform_is_exempt_from_the_origin_guard(stub_pyhelios):
    """A moving scan's geometry rests on per-beam trajectory origins, not the
    static apex, so an unknown `origin` is not disqualifying there.

    Asserted by the error it DOES produce: this fixture has no timestamp, so the
    trajectory join fails with its own message. Reaching that error proves the
    origin guard did not fire first.
    """
    sess = _make_session(
        _TS_POSITIONS,
        {"row_index": [0, 1, 2], "column_index": [0, 0, 1]},
        [{"slug": "row_index", "label": "Row Index"},
         {"slug": "column_index", "label": "Column Index"}],
    )
    _register(sess)

    resp = _call(
        sess.session_id, origin=[0, 0, 0], origin_known=False,
        trajectory={"poses": [
            {"t": 0.0, "x": 0.0, "y": 0.0, "z": 0.0,
             "qx": 0.0, "qy": 0.0, "qz": 0.0, "qw": 1.0},
            {"t": 1.0, "x": 1.0, "y": 0.0, "z": 0.0,
             "qx": 0.0, "qy": 0.0, "qz": 0.0, "qw": 1.0},
        ]},
    )
    assert "timestamp" in resp.get("error", "").lower()


# ---------------------------------------------------------------------------
# Reader integration: the buffer flows into the misses overlay + LAD arrays
# ---------------------------------------------------------------------------

def test_gather_miss_positions_no_cap(stub_pyhelios):
    # The miss octree streams via LOD, so there is NO subsample cap (unlike the
    # old overlay). _gather_miss_positions must return the FULL placeable set —
    # well above the old 200k cap conceptually; here we use a count that would
    # have been capped by any small stride and assert every point survives.
    n = 1000
    rng = np.arange(n, dtype=np.float64)
    miss_pos = np.column_stack([rng, np.zeros(n), np.full(n, 50.0)])  # spread out
    sess = _make_session(
        _TS_POSITIONS, {"timestamp": [1.0, 2.0, 3.0]},
        [{"slug": "timestamp", "label": "Timestamp"}])
    sess.backfilled_misses = {
        "positions": miss_pos,
        "directions": main._directions_from_origin(miss_pos, [0, 0, 5]),
    }
    _register(sess)

    # With an origin every miss is projected onto a sphere of the computed radius;
    # none are dropped (all have a beam direction), and the FULL count is returned.
    origin = [0.0, 0.0, 5.0]
    relocated, radius = main._gather_miss_positions(sess, origin)
    assert relocated.shape[0] == n          # no cap, no subsample
    assert radius > 0
    dists = np.linalg.norm(relocated - np.asarray(origin), axis=1)
    assert np.allclose(dists, radius, rtol=1e-6)  # all on the sphere


def test_gather_miss_positions_true_coords_no_origin(stub_pyhelios):
    # No origin → misses returned at their true stored coordinates, untouched.
    sess = _make_session(
        _TS_POSITIONS,
        {"timestamp": [1.0, 2.0, 3.0]},
        [{"slug": "timestamp", "label": "Timestamp"}],
    )
    _register(sess)
    _call(sess.session_id, origin=[0, 0, 5])

    positions, radius = main._gather_miss_positions(sess, None)
    assert radius == 0.0
    assert positions.shape[0] == _FakeCloud.SYNTH
    assert np.allclose(positions, sess.backfilled_misses["positions"])


def test_session_to_lad_arrays_appends_buffer_as_misses(stub_pyhelios):
    sess = _make_session(
        _TS_POSITIONS,
        {"timestamp": [1.0, 2.0, 3.0]},
        [{"slug": "timestamp", "label": "Timestamp"}],
    )
    _register(sess)
    _call(sess.session_id, origin=[0, 0, 5])

    # Default read path INCLUDES the buffer: hits + misses, has_misses True.
    xyz, dirs, labels, vals, flags = main._session_to_lad_arrays(sess, [0, 0, 5])
    assert flags["has_misses"] is True
    assert "is_miss" in labels
    assert xyz.shape[0] == len(_TS_POSITIONS) + _FakeCloud.SYNTH
    miss_col = vals[:, labels.index("is_miss")]
    # First rows are hits (0), appended rows are misses (1).
    assert miss_col[:len(_TS_POSITIONS)].tolist() == [0.0, 0.0, 0.0]
    assert miss_col[len(_TS_POSITIONS):].tolist() == [1.0] * _FakeCloud.SYNTH
    # Every miss reaches Helios with its OWN timestamp — Helios groups beams by
    # shared timestamp, so equal values would fold the sky population into one
    # transmitted pulse. Here the buffer carries the reconstructed pulse times.
    ts_col = vals[:, labels.index("timestamp")]
    assert len(np.unique(ts_col)) == len(_TS_POSITIONS) + _FakeCloud.SYNTH


def test_dedupe_miss_timestamps_drops_hit_collisions_and_nudges_miss_duplicates():
    # A synthesized miss on a real pulse's time IS that pulse (the gapfiller
    # reconstructs the pulse clock), so it is dropped: the hit already accounts
    # for the pulse, and Helios would otherwise refuse the merged beam. Misses
    # that merely duplicate each other are separated by one float step, so a
    # trajectory join still resolves the same pose.
    hits = np.array([100.0, 101.0, 102.0])
    misses = np.array([100.0, 150.0, 150.0, 200.0])
    out, keep = main._dedupe_miss_timestamps(misses, hits)
    assert keep.tolist() == [False, True, True, True]
    assert out.shape == (3,)
    assert len(np.unique(np.concatenate([hits, out]))) == 6
    assert abs(out[0] - 150.0) < 1e-9 and abs(out[1] - 150.0) < 1e-9 and out[0] != out[1]
    assert out[2] == 200.0
    # No collisions: untouched.
    out2, keep2 = main._dedupe_miss_timestamps(np.array([5.0, 6.0]), hits)
    np.testing.assert_array_equal(out2, np.array([5.0, 6.0]))
    assert keep2.all()


def test_append_backfilled_misses_drops_a_miss_on_a_hits_pulse(stub_pyhelios):
    # The buffer carries a miss stamped with the same time as a surviving hit
    # (the case a re-run of Backfill on a cropped cloud produces, once the LAD
    # reader restores the deleted hit). The miss row must not reach Helios.
    xyz = np.array([[0.0, 0.0, 1.0], [0.1, 0.0, 1.0]])
    dirs = main._directions_from_origin(xyz, [0, 0, 5])
    labels = ["timestamp"]
    vals = np.array([[10.0], [11.0]])
    buffer = {"positions": np.array([[9.0, 9.0, 9.0], [9.5, 9.0, 9.0]]),
              "directions": np.zeros((2, 3), np.float32),
              "timestamp": np.array([11.0, 12.0])}
    oxyz, odirs, olabels, ovals, flags = main._append_backfilled_misses(
        xyz, dirs, labels, vals, {"has_misses": False}, buffer)
    assert oxyz.shape[0] == 3  # 2 hits + the one miss that is its own pulse
    ts = ovals[:, olabels.index("timestamp")]
    assert ts.tolist() == [10.0, 11.0, 12.0]
    assert ovals[:, olabels.index("is_miss")].tolist() == [0.0, 0.0, 1.0]
    assert flags["has_misses"] is True


def test_session_to_lad_arrays_gives_timeless_misses_distinct_sentinels(stub_pyhelios):
    # Same contract when the buffer has no pulse times: distinct sentinels, none
    # colliding with a hit's time or with each other, all below any real clock.
    _FakeCloud.stamp_timestamps = False
    sess = _make_session(
        _TS_POSITIONS,
        {"timestamp": [1.0, 2.0, 3.0]},
        [{"slug": "timestamp", "label": "Timestamp"}],
    )
    _register(sess)
    _call(sess.session_id, origin=[0, 0, 5])
    assert "timestamp" not in sess.backfilled_misses

    xyz, dirs, labels, vals, flags = main._session_to_lad_arrays(sess, [0, 0, 5])
    ts_col = vals[:, labels.index("timestamp")]
    miss_ts = ts_col[len(_TS_POSITIONS):]
    assert len(np.unique(ts_col)) == len(_TS_POSITIONS) + _FakeCloud.SYNTH
    assert (miss_ts < 0).all()
    assert (miss_ts < ts_col[:len(_TS_POSITIONS)].min()).all()

    # The backfill endpoint itself must NOT see the buffer (operates on raw hits).
    rxyz, *_rest, rflags = main._session_to_lad_arrays(
        sess, [0, 0, 5], include_backfilled=False)
    assert rxyz.shape[0] == len(_TS_POSITIONS)
    assert rflags["has_misses"] is False


# ---------------------------------------------------------------------------
# Moving-platform path: a request carrying a trajectory reconstructs per-beam
# emission origins (joined by timestamp) instead of fanning misses from a single
# static apex. Mirrors what the renderer now forwards (poseStreamToWire) and the
# LAD beam path already does via _apply_trajectory_origins.
# ---------------------------------------------------------------------------

def _trajectory(t0=1.0, t1=3.0):
    """A two-pose PoseStream spanning [t0, t1] with distinct positions (identity
    attitude) so the timestamp join yields per-return origins that VARY."""
    return main.PoseStream(
        poses=[
            main.PoseSample(t=t0, x=0.0, y=0.0, z=10.0, qx=0.0, qy=0.0, qz=0.0, qw=1.0),
            main.PoseSample(t=t1, x=20.0, y=0.0, z=10.0, qx=0.0, qy=0.0, qz=0.0, qw=1.0),
        ],
    )


def test_moving_trajectory_reconstructs_per_beam_origins(stub_pyhelios):
    # A moving-platform scan: timestamps in [1,3] join to a trajectory spanning the
    # same range. _apply_trajectory_origins must run — appending origin_x/y/z data
    # columns the C++ beam path reads — and the persisted buffer must carry the
    # per-miss origins so the LAD reader gets an origin column.
    sess = _make_session(
        _TS_POSITIONS, {"timestamp": [1.0, 2.0, 3.0]},
        [{"slug": "timestamp", "label": "Timestamp"}])
    _register(sess)

    resp = _call(sess.session_id, origin=[0, 0, 10], trajectory=_trajectory())

    assert resp["backfilled"] == _FakeCloud.SYNTH
    assert resp["has_misses"] is True
    # The trajectory join attached origin_x/y/z to the hit data map (proof the
    # moving branch ran, not the static single-origin one).
    cloud = stub_pyhelios.instances[-1]
    for slug in ("origin_x", "origin_y", "origin_z"):
        assert slug in cloud._labels_seen
    # The miss buffer carries a broadcast per-miss origin column for the LAD reader.
    assert sess.backfilled_misses is not None
    origins = sess.backfilled_misses.get("origins")
    assert origins is not None
    assert origins.shape == (_FakeCloud.SYNTH, 3)


def test_static_request_omits_trajectory_keeps_single_origin(stub_pyhelios):
    # Regression: with no trajectory the moving branch is skipped entirely — no
    # origin_x/y/z columns, no buffer origins — identical to the legacy static path.
    sess = _make_session(
        _TS_POSITIONS, {"timestamp": [1.0, 2.0, 3.0]},
        [{"slug": "timestamp", "label": "Timestamp"}])
    _register(sess)

    resp = _call(sess.session_id, origin=[0, 0, 5])  # no trajectory

    assert resp["backfilled"] == _FakeCloud.SYNTH
    cloud = stub_pyhelios.instances[-1]
    assert "origin_x" not in cloud._labels_seen
    assert sess.backfilled_misses.get("origins") is None


def test_moving_without_timestamp_returns_clean_error(stub_pyhelios):
    # A grid-only session is eligible (has_grid) but a trajectory needs a per-return
    # timestamp to join. The unguarded join would raise ValueError mid-stream; the
    # worker must instead return a clean, actionable error in the JSON tail.
    sess = _make_session(
        _TS_POSITIONS,
        {"row_index": [0, 1, 2], "column_index": [0, 0, 1]},
        [{"slug": "row_index", "label": "Row Index"},
         {"slug": "column_index", "label": "Column Index"}],
    )
    _register(sess)

    resp = _call(sess.session_id, origin=[0, 0, 10], trajectory=_trajectory())

    assert resp["backfilled"] == 0
    assert resp["has_misses"] is False
    assert "timestamp" in resp["error"].lower()
    assert sess.backfilled_misses is None  # nothing persisted on the guarded error


# ---------------------------------------------------------------------------
# Raster address of the synthesized misses
#
# The C++ row/column path iterates the grid to find empty cells, so it attaches
# 'row'/'column' to every miss it emits (LiDAR.cpp). `_run_gapfill_extract` used
# to read back only the coordinates and the miss flag, discarding that address —
# so a recovered miss had no cell, and a structured export could only fall back
# to angular binning. The timestamp path forms no raster and attaches none, and
# must keep reporting none rather than a fabricated cell.
# ---------------------------------------------------------------------------

def test_rowcolumn_gapfill_keeps_the_raster_address(stub_pyhelios):
    _FakeCloud.grid_path = True
    sess = _make_session(
        _TS_POSITIONS,
        {"row_index": [0, 1, 2], "column_index": [0, 0, 1]},
        [{"slug": "row_index", "label": "Row Index"},
         {"slug": "column_index", "label": "Column Index"}],
    )
    _register(sess)

    resp = _call(sess.session_id, origin=[0, 0, 5])

    assert resp["backfilled"] == _FakeCloud.SYNTH
    buf = sess.backfilled_misses
    # Stored under the session/export spelling, not the bare C++ label.
    assert buf.get("row_index") is not None, "the miss cell was discarded"
    assert buf.get("column_index") is not None
    assert len(buf["row_index"]) == _FakeCloud.SYNTH
    # The fake's row/column path emits row = i, column = i + 10.
    assert list(buf["row_index"]) == [0.0, 1.0, 2.0]
    assert list(buf["column_index"]) == [10.0, 11.0, 12.0]


def test_timestamp_gapfill_reports_no_raster_address(stub_pyhelios):
    """The timestamp path never forms a raster, so there is no cell to carry. A
    fabricated one would be worse than none — it would put every recovered miss
    somewhere real-looking and wrong."""
    _FakeCloud.grid_path = False
    sess = _make_session(
        _TS_POSITIONS,
        {"timestamp": [1.0, 2.0, 3.0]},
        [{"slug": "timestamp", "label": "Timestamp"}],
    )
    _register(sess)

    resp = _call(sess.session_id, origin=[0, 0, 5])

    assert resp["backfilled"] == _FakeCloud.SYNTH
    buf = sess.backfilled_misses
    assert buf.get("row_index") is None
    assert buf.get("column_index") is None


def test_partial_raster_address_is_refused_wholesale(stub_pyhelios):
    """Some misses with a cell and some without is unusable — a consumer cannot
    place the ones that lack it. Take the grid only when every miss carries one."""
    _FakeCloud.grid_path = True
    sess = _make_session(
        _TS_POSITIONS,
        {"row_index": [0, 1, 2], "column_index": [0, 0, 1]},
        [{"slug": "row_index", "label": "Row Index"},
         {"slug": "column_index", "label": "Column Index"}],
    )
    _register(sess)

    real_gapfill = _FakeCloud.gapfillMisses

    def holey(self):
        real_gapfill(self)
        self._row[-1] = np.nan  # one synthesized miss with no cell

    _FakeCloud.gapfillMisses = holey
    try:
        resp = _call(sess.session_id, origin=[0, 0, 5])
    finally:
        _FakeCloud.gapfillMisses = real_gapfill

    assert resp["backfilled"] == _FakeCloud.SYNTH  # the misses still land
    assert sess.backfilled_misses.get("row_index") is None


def test_recovered_cells_reach_the_lad_arrays(stub_pyhelios):
    """The buffer feeds `_session_to_lad_arrays` via `_append_backfilled_misses`,
    which fills each label column for the miss rows. Without this the recovered
    misses would all land in row 0 / column 0 of a structured export."""
    _FakeCloud.grid_path = True
    sess = _make_session(
        _TS_POSITIONS,
        {"row_index": [0, 1, 2], "column_index": [0, 0, 1]},
        [{"slug": "row_index", "label": "Row Index"},
         {"slug": "column_index", "label": "Column Index"}],
    )
    _register(sess)
    _call(sess.session_id, origin=[0, 0, 5])

    xyz, dirs, labels, vals, flags = main._session_to_lad_arrays(
        sess, [0, 0, 5], include_backfilled=True)

    assert flags["has_misses"] is True
    assert "row_index" in labels and "column_index" in labels
    n_hits = len(_TS_POSITIONS)
    miss_rows = np.asarray(vals)[n_hits:]
    row_col = miss_rows[:, labels.index("row_index")]
    col_col = miss_rows[:, labels.index("column_index")]
    assert list(row_col) == [0.0, 1.0, 2.0]
    assert list(col_col) == [10.0, 11.0, 12.0]
    assert not np.all(col_col == 0.0), "every recovered miss landed in column 0"


# ---------------------------------------------------------------------------
# Re-running backfill on a CROPPED session
# ---------------------------------------------------------------------------
#
# gapfillMisses() reconstructs the angular raster from the returns it is handed
# and synthesizes a miss into every cell that has none. So if a re-run were fed
# only the survivors of a crop, a pulse whose sole return was cropped away would
# come back as a MISS — a fully transmitted beam. That is wrong twice over: the
# beam was extinguished at its (deleted) hit, and if that hit was in FRONT of the
# LAD voxel grid the pulse should not sample the grid at all, whereas a
# synthesized miss is projected ~1 km out and rays straight through it. The
# endpoint therefore restores deleted hits before gap-filling.

def test_backfill_rerun_feeds_deleted_hits_to_the_gapfill(stub_pyhelios):
    """A cropped-away hit must still reach the ephemeral cloud, so its pulse is
    reconstructed as the extinguished beam it was — never as a sky miss."""
    sess = _make_session(
        _TS_POSITIONS,
        {"timestamp": [1.0, 2.0, 3.0]},
        [{"slug": "timestamp", "label": "Timestamp"}],
    )
    _register(sess)
    # Crop away the middle point (index 1 → [1, 1, 1]).
    sess.deleted[1] = True

    resp = _call(sess.session_id, origin=[0, 0, 5])

    cloud = stub_pyhelios.instances[-1]
    # Read the INGEST call, not `_hit_xyz` — the fake's gapfillMisses() appends
    # its synthetic misses to that array, so it holds hits+misses afterwards.
    ingested = [c for c in cloud.calls if c[0] == "addHitPointsWithData"]
    assert len(ingested) == 1
    # All three hits ingested, not the two survivors.
    assert ingested[0][2] == len(_TS_POSITIONS), (
        "backfill gap-filled over the crop survivors only — the cropped pulse "
        "will be resurrected as a transmitted beam")
    assert np.isclose(cloud._hit_xyz[:len(_TS_POSITIONS)],
                      np.float32([1.0, 1.0, 1.0])).all(axis=1).any(), (
        "the deleted hit's coordinates never reached the gapfill")
    # Its pulse time must ride along too, or the timestamp path groups it wrong.
    assert 2.0 in list(cloud._ts)
    assert resp["restored_deleted_hits"] == 1


class _RasterCloud(_FakeCloud):
    """Models the part of gapfillMisses() the fixed-count fake cannot: a miss is
    synthesized for every raster cell that has NO return.

    `_FakeCloud` emits a constant 3 misses whatever it is fed, so it cannot tell
    a re-run that resurrects a cropped pulse from one that reproduces the
    measured scan — both come back as 3. Here the scan is a fixed 4-cell raster
    (pulse times 1..4) of which 3 returned, so an honest re-run yields exactly
    one miss (the never-returned pulse) and a survivors-only re-run yields two
    (that pulse PLUS the cropped one, wrongly called transmitted)."""

    RASTER_TIMES = (1.0, 2.0, 3.0, 4.0)

    def gapfillMisses(self):
        self.calls.append(("gapfill",))
        seen = set(np.asarray(self._ts, dtype=np.float64).tolist())
        empty = [t for t in self.RASTER_TIMES if t not in seen]
        n = len(empty)
        synth = np.array([[100.0 + i, 0.0, 0.0] for i in range(n)], dtype=np.float32)
        self._hit_xyz = (np.vstack([self._hit_xyz, synth])
                         if self._hit_xyz.size else synth)
        self._codes = np.concatenate([self._codes, np.ones(n, np.float64)])
        self._ts = np.concatenate([self._ts, np.asarray(empty, np.float64)])
        nan = np.full(n, np.nan, np.float64)
        self._row = np.concatenate([self._row, nan])
        self._col = np.concatenate([self._col, nan])


@pytest.fixture
def stub_raster_pyhelios(monkeypatch):
    import sys
    import types
    _RasterCloud.instances = []
    _RasterCloud.gapfill_error = None
    _RasterCloud.grid_path = False
    _RasterCloud.stamp_timestamps = True
    fake = types.ModuleType("pyhelios")
    fake.LiDARCloud = _RasterCloud
    monkeypatch.setitem(sys.modules, "pyhelios", fake)
    return _RasterCloud


def test_backfill_rerun_reproduces_the_uncropped_miss_set(stub_raster_pyhelios):
    """The buffer a re-run produces after a crop equals the one from before it.

    This is the property the user cares about: cropping then re-running Backfill
    must not change the miss population, because the miss population is a fact
    about the instrument, not about which points are currently kept. Without the
    restore, cropping pulse 2 makes its cell read empty and the re-run returns it
    as a sky miss — a beam that was actually extinguished at the cropped hit."""
    def _buffer_for(deleted_idx):
        sess = _make_session(
            _TS_POSITIONS,
            {"timestamp": [1.0, 2.0, 3.0]},
            [{"slug": "timestamp", "label": "Timestamp"}],
            session_id=f"bf-crop-{deleted_idx}",
        )
        _register(sess)
        if deleted_idx is not None:
            sess.deleted[deleted_idx] = True
        _call(sess.session_id, origin=[0, 0, 5])
        return np.asarray(sess.backfilled_misses["positions"])

    uncropped = _buffer_for(None)
    cropped = _buffer_for(1)

    # 3 returns over a 4-cell raster => exactly one genuinely transmitted pulse.
    assert uncropped.shape[0] == 1, uncropped
    assert cropped.shape[0] == 1, (
        "cropping resurrected the deleted hit's pulse as a sky miss: the buffer "
        f"grew to {cropped.shape[0]} misses")
    np.testing.assert_allclose(cropped, uncropped)


def test_backfill_rerun_clears_the_stale_flag(stub_pyhelios):
    """A re-run is computed against the measured scan, so the buffer is no longer
    stale regardless of the crop that set the flag."""
    sess = _make_session(
        _TS_POSITIONS,
        {"timestamp": [1.0, 2.0, 3.0]},
        [{"slug": "timestamp", "label": "Timestamp"}],
    )
    _register(sess)
    sess.deleted[1] = True
    sess.backfilled_misses_stale = True

    _call(sess.session_id, origin=[0, 0, 5])

    assert sess.backfilled_misses_stale is False


def test_backfill_with_no_deletions_restores_nothing(stub_pyhelios):
    """The restore path must be inert on an uncropped session — no double-count,
    and `restored_deleted_hits` reports 0 so the renderer says nothing."""
    sess = _make_session(
        _TS_POSITIONS,
        {"timestamp": [1.0, 2.0, 3.0]},
        [{"slug": "timestamp", "label": "Timestamp"}],
    )
    _register(sess)

    resp = _call(sess.session_id, origin=[0, 0, 5])

    cloud = stub_pyhelios.instances[-1]
    ingested = [c for c in cloud.calls if c[0] == "addHitPointsWithData"]
    assert len(ingested) == 1 and ingested[0][2] == len(_TS_POSITIONS)
    assert resp["restored_deleted_hits"] == 0


# ---------------------------------------------------------------------------
# The session changing, or Cancel arriving, during the gapfill
# ---------------------------------------------------------------------------

def _during_gapfill(monkeypatch, action):
    real = main._run_gapfill_extract

    def wrapped(cloud):
        out = real(cloud)
        action()
        return out

    monkeypatch.setattr(main, "_run_gapfill_extract", wrapped)


def _ts_session():
    sess = _make_session(_TS_POSITIONS, {"timestamp": [1.0, 2.0, 3.0]},
                         [{"slug": "timestamp", "label": "Timestamp"}])
    _register(sess)
    return sess


def test_a_cancel_during_the_gapfill_stores_nothing(stub_pyhelios, monkeypatch):
    """The gapfill is one native call, so a cancel can only land after it. It used
    to land nowhere: the buffer and miss octree were stored anyway."""
    sess = _ts_session()
    events = []
    real_token = main._new_cancel_token

    def recording_token():
        run_id, event = real_token()
        events.append(event)
        return run_id, event

    monkeypatch.setattr(main, "_new_cancel_token", recording_token)
    built = []
    monkeypatch.setattr(main, "_build_miss_octree", lambda *a, **k: built.append(a) or "miss")
    _during_gapfill(monkeypatch, lambda: events[0].set())

    try:
        _call(sess.session_id, origin=[0, 0, 5])
    except Exception:
        pass   # a canceled stream need not carry a JSON tail
    assert sess.backfilled_misses is None
    assert built == []


def test_a_transform_during_the_gapfill_refuses_the_buffer(stub_pyhelios, monkeypatch):
    """Stored, these misses would be in the old frame, with `stale` and `moved`
    cleared, so LAD would invert them without a warning."""
    sess = _ts_session()
    monkeypatch.setattr(main, "_session_rebuild", lambda s, **k: ("c", main._Path("/tmp/x"), {}))
    _during_gapfill(monkeypatch, lambda: main.session_transform(
        sess.session_id, main.SessionTransformRequest(
            matrix=[0, -1, 0, 0, 1, 0, 0, 0, 0, 0, 1, 0, 0, 0, 0, 1], octree_mode="pose")))
    resp = _call(sess.session_id, origin=[0, 0, 5])
    assert "moved" in resp["error"]
    assert resp["backfilled"] == 0
    assert sess.backfilled_misses is None


def test_a_crop_during_the_gapfill_keeps_the_stale_flag(stub_pyhelios, monkeypatch):
    sess = _ts_session()

    def crop():
        with main._cloud_session_lock:
            sess.deleted[0] = True

    _during_gapfill(monkeypatch, crop)
    resp = _call(sess.session_id, origin=[0, 0, 5])
    assert resp["backfilled"] == _FakeCloud.SYNTH
    assert sess.backfilled_misses is not None
    assert sess.backfilled_misses_stale is True


def test_a_bake_during_the_gapfill_keeps_its_lost_hits_counted(stub_pyhelios, monkeypatch):
    """Those hits were in the gapfill's input, so it recreated nothing for them."""
    sess = _ts_session()
    sess.unrestorable_hit_count = 1

    def bake():
        with main._cloud_session_lock:
            sess.unrestorable_hit_count = 2

    _during_gapfill(monkeypatch, bake)
    _call(sess.session_id, origin=[0, 0, 5])
    assert sess.unrestorable_hit_count == 2


def test_an_undisturbed_gapfill_still_clears_the_loss_count(stub_pyhelios):
    sess = _ts_session()
    sess.unrestorable_hit_count = 1
    _call(sess.session_id, origin=[0, 0, 5])
    assert sess.unrestorable_hit_count == 0
    assert sess.backfilled_misses_stale is False


def test_mismatched_getters_recover_nothing_instead_of_crashing():
    """The defensive early return (the bulk getters disagree on the hit count)
    returned three values where every caller unpacks four, so 'recover nothing'
    raised instead. It must be the same shape as the normal return."""
    class Mismatched:
        def gapfillMisses(self):
            pass

        def getHitMissArray(self):
            return [0, 1, 1]

        def getHitsXYZRGBArrays(self):
            return np.zeros((2, 3)), np.zeros((2, 3))

    synth_xyz, count, grid, ts = main._run_gapfill_extract(Mismatched())
    assert synth_xyz.shape == (0, 3) and count == 0 and grid is None and ts is None

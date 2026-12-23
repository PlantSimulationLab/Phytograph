"""A LiDARCloud that answers the calls LAD makes through helios-core's STREAMED APIs.

LAD stores every beam in the cloud and calls `triangulateHitPoints` and
`calculateLeafArea`. `StreamedCloud` keeps the hits out of the cloud and answers the same
calls with `triangulateHitPointsStreamed` and `beginLeafArea` ... `finishLeafArea`, so one
request can run both ways and be compared (test_lad_streamed_equivalence.py).

Three rules the streamed calls impose, each of which changes the answer if broken:
  * triangulation reads a scan's returns in the ORIGINAL order (its result depends on it);
  * the inversion reads them in time order, never splitting a pulse between chunks;
  * a scan with some returns untimed counts as untimed, as a stored one does.
"""
from __future__ import annotations

import contextlib

import numpy as np


@contextlib.contextmanager
def streamed_lad(monkeypatch, chunk_rows: int = 997):
    """Within the block, `from pyhelios import LiDARCloud` yields a StreamedCloud. Yields a
    dict counting the streamed calls made, so a caller can show the path really ran."""
    import pyhelios
    from pyhelios.LiDARCloud import ScanReturnSource

    real = pyhelios.LiDARCloud
    calls = {"triangulations": 0, "inversions": 0, "blocks": 0, "chunks": 0}

    class StreamedCloud(real):
        def __init__(self, *args, **kwargs):
            super().__init__(*args, **kwargs)
            self._returns = {}      # scan id -> (xyz, labels, values)
            self._scans = 0

        def addScan(self, *args, **kwargs):
            sid = super().addScan(*args, **kwargs)
            self._scans += 1
            return sid

        def reserveHitPoints(self, *args, **kwargs):
            pass                    # nothing is stored

        def addHitPointsBulk(self, scan_id, xyz, dir_spherical=None, labels=None, values=None):
            new = (np.array(xyz), list(labels or []),
                   None if values is None else np.array(values))
            if scan_id in self._returns:        # LAD adds a large scan in several calls
                old = self._returns[scan_id]
                assert old[1] == new[1]
                new = (np.vstack([old[0], new[0]]), new[1],
                       None if values is None else np.vstack([old[2], new[2]]))
            self._returns[scan_id] = new

        def deleteHitData(self, label):
            for sid, (xyz, labels, values) in list(self._returns.items()):
                if label in labels:
                    self._returns[sid] = _without(xyz, labels, values, label)

        def triangulateHitPoints(self, lmax, max_aspect_ratio=4.0):
            empty = (np.empty((0, 3)), [], None)
            calls["triangulations"] += 1
            self.triangulateHitPointsStreamed(
                [ScanReturnSource.from_arrays(*self._returns.get(s, empty))
                 for s in range(self._scans)], lmax, max_aspect_ratio)

        def calculateLeafArea(self, context, min_voxel_hits=None, element_width=None, Gtheta=None):
            self._invert(min_voxel_hits, element_width, Gtheta)

        def calculateLeafAreaBlock(self, context, ijk_min, ijk_max, min_voxel_hits=None,
                                   element_width=None, Gtheta=None):
            calls["blocks"] += 1
            self._invert(min_voxel_hits, element_width, Gtheta, ijk_min, ijk_max)

        def _invert(self, min_voxel_hits, element_width, gtheta, ijk_min=None, ijk_max=None):
            calls["inversions"] += 1
            self.beginLeafArea(int(min_voxel_hits), float(element_width), Gtheta=gtheta,
                               ijk_min=ijk_min, ijk_max=ijk_max)
            for sid, (xyz, labels, values) in self._returns.items():
                times = values[:, labels.index("timestamp")] if "timestamp" in labels else None
                if times is not None and not np.isfinite(times).all():
                    xyz, labels, values = _without(xyz, labels, values, "timestamp")
                    times = None
                order = np.arange(len(xyz)) if times is None else np.argsort(times, kind="stable")
                start = 0
                while start < len(xyz):
                    stop = min(len(xyz), start + chunk_rows)
                    if times is not None:       # to the end of the pulse it lands in
                        stop = int(np.searchsorted(times, times[order[stop - 1]], side="right",
                                                   sorter=order))
                    rows = order[start:stop]
                    self.addLeafAreaChunk(sid, xyz[rows], labels or None,
                                          None if values is None else values[rows])
                    calls["chunks"] += 1
                    start = stop
                self.endLeafAreaScan(sid)
            self.finishLeafArea()

    with monkeypatch.context() as patch:
        patch.setattr(pyhelios, "LiDARCloud", StreamedCloud)
        yield calls


def _without(xyz, labels, values, label):
    keep = [i for i, name in enumerate(labels) if name != label]
    return xyz, [labels[i] for i in keep], values[:, keep] if keep else None


# Helios adds each voxel's beams in an order that depends on its threads, and documents the
# two inversions as equal "to the last bit or two of a float". Variances and intervals
# subtract such numbers, so allow a little more than that and nothing else.
REL_TOL = 1e-5


def differences(a, b, path=""):
    """Every place two LAD results differ, as text. Numbers may differ by REL_TOL; counts,
    flags, warnings, errors and the presence of a field may not differ at all."""
    if isinstance(a, dict) and isinstance(b, dict):
        if a.keys() != b.keys():
            return [f"{path}: fields {sorted(a.keys() ^ b.keys())}"]
        return [d for k in a for d in differences(a[k], b[k], f"{path}.{k}")]
    if isinstance(a, (list, tuple)) and isinstance(b, (list, tuple)):
        if len(a) != len(b):
            return [f"{path}: length {len(a)} != {len(b)}"]
        return [d for i, (x, y) in enumerate(zip(a, b)) for d in differences(x, y, f"{path}[{i}]")]
    if isinstance(a, (float, np.floating)) and isinstance(b, (float, np.floating)):
        same = a == b or (a != a and b != b) or abs(a - b) <= REL_TOL * max(abs(a), abs(b))
    else:
        same = type(a) is type(b) and a == b
    return [] if same else [f"{path}: {a!r} != {b!r}"]

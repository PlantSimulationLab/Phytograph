"""The leaf mesh of a "New triangulation", built inside a LAD run and kept on disk.

The app builds this mesh with /api/triangulate/helios, shows it, filters it by Lmax and
aspect ratio, and sends the kept triangles back with the LAD request. Both ends hold the
mesh of every scan at once, so a large run does the same steps here instead: triangulate
each scan with no limits, write its triangles out, estimate Lmax from all of them, then
read back the ones the filter keeps, a chunk at a time.

The order matters. For multi-return scans Helios derives its own separation filter from the
triangles left at the Lmax it is given, so triangulating AT an Lmax does not give the
triangles that filtering an unlimited mesh at that Lmax does. And each scan gets its own
cloud, because that filter is otherwise shared between the scans of one cloud.
"""
from __future__ import annotations

import math
from typing import Callable, Iterator, Optional, Tuple

import numpy as np

import lad_scan_store

PULSE_LABELS = ("target_index", "target_count", "timestamp")
_NO_LIMIT = 1.0e9       # the app's "no limit" for both filters


class GridBox:
    """The voxel grid as the triangulation endpoint sees it: which cell a point is in (-1
    for none), terrain-following columns, rotation and dropped columns included."""

    def __init__(self, center, size, ndiv, rotation_deg=0.0, column_offsets=None, kept_columns=None):
        self.center, self.size = [float(v) for v in center], [float(v) for v in size]
        self.ndiv = tuple(int(n) for n in ndiv)
        self.rotation_deg = float(rotation_deg or 0.0)
        self.column_offsets = None if column_offsets is None else [float(v) for v in column_offsets]
        self.kept_columns = None if kept_columns is None else [bool(v) for v in kept_columns]

    def cells(self, points) -> np.ndarray:
        # Imported on use, as main.py does: `main` imports this module, and a process that
        # imports `main` need not have the qsm package on its path.
        from qsm.grid import bin_points_to_cells_terrain
        return np.asarray(bin_points_to_cells_terrain(
            points, self.center, self.size, *self.ndiv, column_offsets=self.column_offsets,
            rotation_deg=self.rotation_deg, kept_columns=self.kept_columns))

    def envelope(self) -> Tuple[list, list]:
        """Center and size of the flat box holding every kept column. Helios's
        triangulation grid cannot follow terrain (`triangulationGridEnvelope` in the app)."""
        if not self.column_offsets:
            return self.center, self.size
        offsets = [o for i, o in enumerate(self.column_offsets)
                   if self.kept_columns is None or self.kept_columns[i]]
        if not offsets:
            return self.center, self.size
        lo = self.center[2] - self.size[2] / 2 + min(offsets)
        hi = self.center[2] + self.size[2] / 2 + max(offsets)
        return [*self.center[:2], (lo + hi) / 2], [*self.size[:2], hi - lo]


def count_returns(rows: "lad_scan_store.ScanRows", box: GridBox, stop_after: int,
                  checkpoint: Callable[[], None]) -> int:
    """Returns of a scan the triangulation would use: hits inside the grid, and only first
    returns of a multi-return scan. Stops once there are more than `stop_after`."""
    n = 0
    multi = all(c in rows for c in PULSE_LABELS)
    first = min((c.column("target_index").min() for c in rows.chunks()), default=0) if multi else None
    for chunk in rows.chunks():
        checkpoint()
        keep = box.cells(chunk.xyz()) >= 0
        if "is_miss" in rows:
            keep &= chunk.column("is_miss") == 0
        if multi:
            keep &= chunk.column("target_index") == first
        n += int(np.count_nonzero(keep))
        if n > stop_after:
            break
    return n


class LeafMesh:
    """Triangles of every scan, on disk under `root`: nine float32 vertex coordinates, the
    longest edge and the scan's number."""

    def __init__(self, root, box: GridBox):
        self._store, self._box = lad_scan_store.ScanBeams(root), box
        self._store.append({"tri": np.empty((0, 9), np.float32), "edge": np.empty(0, np.float32),
                            "scan": np.empty(0, np.uint16)})

    def __len__(self) -> int:
        return len(self._store)

    def add_scan(self, number: int, scan: dict, new_cloud: Callable, checkpoint) -> None:
        """Triangulate one of LAD's stored scans (its entry) as the app's tool would."""
        from pyhelios import ScanReturnSource
        labels = scan["labels"] or []
        names = list(PULSE_LABELS) if all(c in labels for c in PULSE_LABELS) else []
        columns = [labels.index(c) for c in names]
        xyz, vals = scan["xyz"], scan["vals"]
        rows, step = [], lad_scan_store.CHUNK_ROWS
        for a in range(0, len(xyz), step):
            checkpoint()
            inside = self._box.cells(xyz[a:a + step]) >= 0
            if "is_miss" in labels:
                inside &= vals[a:a + step, labels.index("is_miss")] == 0
            rows.append(a + np.flatnonzero(inside))
        rows = np.concatenate(rows) if rows else np.empty(0, np.int64)
        if len(rows) < 3:
            return

        def read(first, n):
            checkpoint()
            at = rows[first:first + n]
            if not names:
                return xyz[at], None
            return xyz[at], (vals[at][:, columns] if isinstance(vals, np.ndarray)
                             else vals[at, columns])

        cloud = new_cloud()
        cloud.disableMessages()
        cloud.addScan(
            origin=[float(v) for v in scan["origin"]],
            Ntheta=scan["n_theta"], Nphi=scan["n_phi"],
            theta_range=(math.radians(scan["theta_min"]), math.radians(scan["theta_max"])),
            phi_range=(math.radians(scan["phi_min"]), math.radians(scan["phi_max"])),
            exit_diameter=0.0, beam_divergence=0.0)
        center, size = self._box.envelope()
        cloud.addGrid(center=center, size=size, ndiv=list(self._box.ndiv),
                      rotation=self._box.rotation_deg)
        cloud.setTriangulationSink(lambda _scan, vertices, _ids: self._write(number, vertices))
        try:
            cloud.triangulateHitPointsStreamed(
                [ScanReturnSource(len(rows), names, read)], _NO_LIMIT, _NO_LIMIT)
        finally:
            cloud.setTriangulationSink(None)

    def _write(self, number: int, vertices) -> None:
        for a in range(0, len(vertices), lad_scan_store.CHUNK_ROWS):
            tri = np.asarray(vertices[a:a + lad_scan_store.CHUNK_ROWS], np.float32).reshape(-1, 9)
            v = tri.reshape(-1, 3, 3)
            # float32, as the triangulation endpoint measures it for its estimate.
            edge = np.maximum.reduce([np.linalg.norm(v[:, i] - v[:, j], axis=1)
                                      for i, j in ((0, 1), (1, 2), (0, 2))])
            self._store.append({"tri": tri, "edge": edge.astype(np.float32),
                                "scan": np.full(len(tri), number, np.uint16)})

    def seal(self) -> None:
        self._store.seal()

    @property
    def edges(self) -> np.ndarray:
        return self._store.column("edge")

    @property
    def scans(self) -> np.ndarray:
        return self._store.column("scan")

    def kept(self, lmax: float, max_aspect_ratio: float,
             checkpoint) -> Iterator[Tuple[np.ndarray, np.ndarray]]:
        """(vertices (T, 3, 3) float32, scan numbers) of the triangles the app would send:
        within both limits, with their center in a cell. Measured as the app measures them
        (`computeTriangleMetrics`): from float32 vertices, in float64, kept as float32."""
        tri, scan, step = self._store.column("tri"), self.scans, lad_scan_store.CHUNK_ROWS
        for a in range(0, len(self), step):
            checkpoint()
            v = np.asarray(tri[a:a + step]).reshape(-1, 3, 3)
            w = v.astype(np.float64)
            e = np.stack([np.sqrt(((w[:, i] - w[:, j]) ** 2).sum(axis=1))
                          for i, j in ((0, 1), (1, 2), (0, 2))])
            longest, shortest = e.max(axis=0), e.min(axis=0)
            with np.errstate(divide="ignore", invalid="ignore"):
                aspect = np.where(shortest > 0, longest / shortest, _NO_LIMIT)
            keep = (longest.astype(np.float32) <= lmax) & (aspect.astype(np.float32) <= max_aspect_ratio)
            keep[keep] = self._box.cells(w[keep].mean(axis=1)) >= 0
            if keep.any():
                yield v[keep], np.asarray(scan[a:a + step])[keep]

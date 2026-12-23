"""Gives Helios a run's beams from disk instead of storing them in its point cloud.

The stored route (`main._StoredBeams`, PHYTOGRAPH_LAD_STREAM=0) needs memory for every beam
of every scan. Here triangulation needs memory for one scan's returns inside the grid, and
the inversion for the voxel grid plus one chunk. Both give the same results.

Three rules, each of which changes the answer without an error if broken:
  * triangulation reads a scan in the cloud's own order (its result depends on it);
  * the inversion reads it in time order, never splitting a pulse between chunks;
  * a scan with any return untimed is untimed, as a stored one is.
"""
from __future__ import annotations

from typing import Callable, List, Optional

import numpy as np

import lad_scan_store

_TRIANGULATION_LABELS = ("timestamp", "target_index", "target_count", "is_miss")
_INVERSION_LABELS = _TRIANGULATION_LABELS + ("origin_x", "origin_y", "origin_z")


def _block(values, rows, columns: List[int]) -> np.ndarray:
    """Rows by columns of a stored `ColumnMatrix` or a plain array."""
    if isinstance(values, np.ndarray):
        return values[rows][:, columns]
    return values[rows, columns]


class StreamedBeams:
    """The beams of `scans` (LAD's per-scan entries, in the order they were added to
    `cloud`), for the calls that would otherwise read hits stored in it."""

    def __init__(self, cloud, scans: list, checkpoint: Callable[[], None],
                 subset_label: Optional[str] = None):
        self._cloud, self._scans, self._checkpoint = cloud, scans, checkpoint
        self._inversion_labels = _INVERSION_LABELS + ((subset_label,) if subset_label else ())
        self._dropped: set = set()
        self._untimed = [not self._fully_timed(s) for s in scans]

    @staticmethod
    def _fully_timed(scan) -> bool:
        labels = scan["labels"] or []
        if "timestamp" not in labels:
            return False
        at, n, step = labels.index("timestamp"), len(scan["xyz"]), lad_scan_store.CHUNK_ROWS
        return all(np.isfinite(scan["vals"][a:a + step, at]).all() for a in range(0, n, step))

    @staticmethod
    def _pick(scan, wanted):
        names = [name for name in scan["labels"] or [] if name in wanted]
        return names, [scan["labels"].index(name) for name in names]

    def triangulate(self, lmax: float, max_aspect_ratio: float) -> None:
        from pyhelios import ScanReturnSource

        def _source(scan):
            names, columns = self._pick(scan, _TRIANGULATION_LABELS)

            def _read(first, n):
                self._checkpoint()
                rows = slice(first, first + n)
                return scan["xyz"][rows], (_block(scan["vals"], rows, columns) if names else None)
            return ScanReturnSource(len(scan["xyz"]), names, _read)

        self._cloud.triangulateHitPointsStreamed(
            [_source(s) for s in self._scans], lmax, max_aspect_ratio)

    def drop_pulse_columns(self) -> None:
        """Invert each return as its own pulse from here on (see main._drop_pulse_columns)."""
        self._dropped = {"timestamp", "target_index"}

    def invert(self, _context, min_hits: int, element_width: float, gtheta=None,
               block: Optional[tuple] = None) -> None:
        lo, hi = block or (None, None)
        self._cloud.beginLeafArea(int(min_hits), float(element_width), Gtheta=gtheta,
                                  ijk_min=lo, ijk_max=hi)
        try:
            for sid, scan in enumerate(self._scans):
                self._add_scan(sid, scan)
                self._cloud.endLeafAreaScan(sid)
            self._cloud.finishLeafArea()
        except BaseException:
            # A cancel or a failed read is not Helios's own error, so it is still waiting
            # for the next chunk and would refuse the retry.
            self._cloud.cancelLeafArea()
            raise

    def _add_scan(self, sid: int, scan) -> None:
        skip = self._dropped | ({"timestamp"} if self._untimed[sid] else set())
        names, columns = self._pick(scan, [n for n in self._inversion_labels if n not in skip])
        n = len(scan["xyz"])
        if "timestamp" in names:
            at = scan["labels"].index("timestamp")
            chunks = lad_scan_store.pulse_chunks(scan["vals"][:, at])
        else:
            step = lad_scan_store.CHUNK_ROWS
            chunks = (slice(a, min(n, a + step)) for a in range(0, n, step))
        for rows in chunks:
            self._checkpoint()
            self._cloud.addLeafAreaChunk(
                sid, scan["xyz"][rows], names or None,
                _block(scan["vals"], rows, columns) if names else None)

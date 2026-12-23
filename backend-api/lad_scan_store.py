"""A scan's beams on disk, and a chunked view of the arrays they are read from.

Leaf area density needs every beam that crosses the voxel grid, from every scan. Built as
arrays in memory that is about 250 bytes per point of a scan while it is being prepared,
and the prepared beams of all scans at once after that. `main._lad_store_scan` instead
reads a scan through `ScanRows`, a chunk at a time, and appends the beams that cross the
grid to a `ScanBeams`, whose columns are then memory-mapped.

Row order is part of the contract: a scan's kept rows in the cloud's own order, then its
backfilled misses. Triangulation reads them in that order and its result depends on it.
Anything that needs whole pulses walks `pulse_chunks` instead.

The files are private to one run: no header, no version, deleted when the run ends.
"""
from __future__ import annotations

import shutil
from pathlib import Path
from typing import Callable, Dict, Iterator, List, Optional, Sequence

import numpy as np

# Rows prepared at once. The grid cull is the widest step, at roughly 300 bytes per row.
CHUNK_ROWS = 1 << 19


def _plain(array) -> np.ndarray:
    """`array` in a dtype that can be written raw: anything not numeric becomes float64
    (a JSON column holding nulls arrives as objects, and a null is a NaN)."""
    array = np.asanyarray(array)
    return array if array.dtype.kind in "biuf" else np.asarray(array, dtype=np.float64)


class ScanRows:
    """The rows of one scan that LAD reads: whole source arrays (in memory or mapped) and
    the mask of rows that count. Nothing is gathered until a chunk is asked for."""

    def __init__(self, positions, columns: Dict[str, np.ndarray],
                 keep: Optional[np.ndarray] = None, beam_origins=None):
        self.positions = positions
        self.columns = {k: _plain(v) for k, v in columns.items() if v is not None}
        self.keep = keep
        self.beam_origins = beam_origins
        self.count = int(len(positions) if keep is None else np.count_nonzero(keep))

    def __contains__(self, slug: str) -> bool:
        return slug in self.columns

    def chunks(self, rows: Optional[int] = None) -> Iterator["RowChunk"]:
        """The kept rows in source order. Every chunk holds at least one."""
        rows = max(1, int(rows or CHUNK_ROWS))
        for a in range(0, len(self.positions), rows):
            b = min(len(self.positions), a + rows)
            picked = None if self.keep is None else self.keep[a:b]
            if picked is not None and picked.all():
                picked = None
            if picked is None or picked.any():
                yield RowChunk(self, a, b, picked)


class RowChunk:
    def __init__(self, rows: ScanRows, a: int, b: int, picked: Optional[np.ndarray]):
        self._rows, self._a, self._b, self._picked = rows, a, b, picked

    def _take(self, array) -> np.ndarray:
        part = array[self._a:self._b]
        return np.asarray(part if self._picked is None else part[self._picked])

    def __len__(self) -> int:
        return self._b - self._a if self._picked is None else int(np.count_nonzero(self._picked))

    def xyz(self) -> np.ndarray:
        return self._take(self._rows.positions).astype(np.float64, copy=False)

    def beam_origins(self) -> np.ndarray:
        return self._take(self._rows.beam_origins).astype(np.float64, copy=False)

    def column(self, slug: str) -> Optional[np.ndarray]:
        source = self._rows.columns.get(slug)
        return None if source is None else self._take(source)

    def source_rows(self) -> np.ndarray:
        """Each row's number in the source arrays."""
        if self._picked is None:
            return np.arange(self._a, self._b)
        return self._a + np.flatnonzero(self._picked)


def pulse_chunks(times: np.ndarray, rows: Optional[int] = None) -> Iterator[np.ndarray]:
    """Row numbers in time order, a chunk at a time, never splitting rows that share a time.

    Rows sharing a time keep their original order. Rows with no time (NaN) sort last and
    come out together, as one group, which is how `np.unique` treats them."""
    n = len(times)
    rows = max(1, int(rows or CHUNK_ROWS))
    # Scans are usually recorded in time order already: then there is nothing to sort, and
    # no row numbers to hold. A NaN fails this test.
    if all((times[a + 1:a + rows + 1] >= times[a:min(a + rows, n - 1)]).all()
           for a in range(0, n - 1, rows)):
        start = 0
        while start < n:
            stop = min(n, start + rows)
            stop = int(np.searchsorted(times, times[stop - 1], side="right"))
            yield np.arange(start, stop)
            start = stop
        return
    order = np.argsort(times, kind="stable")
    n_timed = n - int(np.count_nonzero(np.isnan(times)))
    start = 0
    while start < n:
        stop = min(n, start + rows)
        if stop < n:
            if stop > n_timed:
                stop = n
            else:
                stop = int(np.searchsorted(times, times[order[stop - 1]], side="right",
                                           sorter=order))
        yield order[start:stop]
        start = stop


class ScanBeams:
    """One scan's beams in a directory, one raw file per column, written by appending and
    read back as memory maps once sealed."""

    def __init__(self, root):
        self.root = Path(root)
        self.root.mkdir(parents=True)
        self._specs: Dict[str, tuple] = {}
        self._files: dict = {}
        self._maps: dict = {}
        self._n = 0

    def __len__(self) -> int:
        return self._n

    def append(self, columns: Dict[str, np.ndarray]) -> None:
        """Add rows. Every call names the same columns, with the same dtypes."""
        if not self._specs:
            for i, (name, array) in enumerate(columns.items()):
                self._specs[name] = (f"{i}.bin", array.dtype, array.shape[1:])
                self._files[name] = open(self.root / f"{i}.bin", "wb")
        if columns.keys() != self._specs.keys():
            raise ValueError(f"columns {sorted(columns)} do not match {sorted(self._specs)}")
        lengths = {len(a) for a in columns.values()}
        if len(lengths) != 1:
            raise ValueError(f"columns of one chunk differ in length: {sorted(lengths)}")
        for name, array in columns.items():
            _, dtype, shape = self._specs[name]
            if array.dtype != dtype or array.shape[1:] != shape:
                raise ValueError(f"column {name!r} changed type between chunks")
            np.ascontiguousarray(array).tofile(self._files[name])
        self._n += lengths.pop()

    def seal(self) -> None:
        for f in self._files.values():
            f.close()
        self._files.clear()

    def add_column(self, name: str, array: np.ndarray) -> None:
        """A further column, for the rows already stored."""
        if self._files or name in self._specs or len(array) != self._n:
            raise ValueError(f"cannot add column {name!r}")
        file = f"{len(self._specs)}.bin"
        np.ascontiguousarray(array).tofile(self.root / file)
        self._specs[name] = (file, array.dtype, array.shape[1:])

    def column(self, name: str) -> np.ndarray:
        if name not in self._maps:
            file, dtype, shape = self._specs[name]
            # An empty file cannot be mapped.
            self._maps[name] = (np.empty((0, *shape), dtype) if self._n == 0 else
                                np.memmap(self.root / file, dtype=dtype, mode="r",
                                          shape=(self._n, *shape)))
        return self._maps[name]

    def values(self, labels: Sequence[str]) -> "Optional[ColumnMatrix]":
        return ColumnMatrix(self, list(labels)) if labels else None

    def close(self) -> None:
        self.seal()
        self._maps.clear()

    def delete(self) -> None:
        self.close()
        shutil.rmtree(self.root, ignore_errors=True)


class ColumnMatrix:
    """Stored columns presented as the (rows, labels) float64 matrix LAD's steps index,
    reading only what is indexed: `m[:, 2]`, `m[a:b]`, `m[rows]`. `m[rows, [0, 1]]` is the
    block of those rows and columns, where numpy would pair them up."""

    def __init__(self, beams: ScanBeams, labels: List[str]):
        self._beams, self._labels = beams, labels

    @property
    def shape(self):
        return len(self._beams), len(self._labels)

    def __len__(self) -> int:
        return len(self._beams)

    def __getitem__(self, key) -> np.ndarray:
        rows, cols = key if isinstance(key, tuple) else (key, slice(None))
        if isinstance(cols, (int, np.integer)):
            return np.array(self._beams.column(self._labels[cols])[rows], dtype=np.float64)
        names = self._labels[cols] if isinstance(cols, slice) else [self._labels[i] for i in cols]
        first = self._beams.column(names[0])[rows]
        out = np.empty((len(first), len(names)), dtype=np.float64)
        out[:, 0] = first
        for j, name in enumerate(names[1:], 1):
            out[:, j] = self._beams.column(name)[rows]
        return out

    def __array__(self, dtype=None, copy=None):
        whole = self[:]
        return whole if dtype is None else whole.astype(dtype, copy=False)


def times_found_in(values: np.ndarray, chunks) -> np.ndarray:
    """Which `values` occur in any of `chunks`, holding only `values` sorted: `np.isin`
    without the other side in memory. A NaN is never found."""
    values = np.asarray(values, dtype=np.float64)
    known = np.unique(values)
    known = known[~np.isnan(known)]
    seen = np.zeros(len(known) + 1, dtype=bool)
    if len(known):
        for chunk in chunks:
            chunk = np.asarray(chunk, dtype=np.float64)
            at = np.searchsorted(known, chunk)
            inside = at < len(known)
            at = at[inside]
            seen[at[known[at] == chunk[inside]]] = True
    return seen[np.searchsorted(known, values)] & ~np.isnan(values)


def sample_in_blocks(rows: ScanRows, wanted: Callable[[RowChunk], np.ndarray],
                     slugs: Sequence[str], max_rows: int, n_blocks: int = 10,
                     chunk_rows: Optional[int] = None) -> Dict[str, np.ndarray]:
    """Columns `slugs` of the rows `wanted` selects: all of them, or beyond `max_rows` the
    same evenly spaced contiguous blocks of that selection a whole-array read would take."""
    total = sum(int(np.count_nonzero(wanted(c))) for c in rows.chunks(chunk_rows))
    if total > max_rows:
        block = max_rows // n_blocks
        firsts = np.linspace(0, total - block, n_blocks).astype(np.int64)
    else:
        block, firsts = total, np.zeros(1, dtype=np.int64)
    out: Dict[str, list] = {s: [] for s in slugs if s in rows}
    done = 0
    for chunk in rows.chunks(chunk_rows):
        at = np.flatnonzero(wanted(chunk))
        ends = (firsts < done + len(at)) & (firsts + block > done)
        for f in firsts[ends]:
            part = at[max(0, f - done):max(0, f + block - done)]
            for s in out:
                out[s].append(chunk.column(s)[part])
        done += len(at)
    return {s: np.concatenate(v) if v else np.empty(0) for s, v in out.items()}

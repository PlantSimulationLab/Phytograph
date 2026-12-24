"""A cloud's recovered sky/miss points, on disk when there are many.

`CloudSession.backfilled_misses` is a dict of arrays, one row per miss. At 52 bytes a miss a
scan's 20 million were a gigabyte held for as long as the cloud was loaded, even when the
cloud's own points were on disk, and unloading the cloud copied them all again. A
`MissBuffer` is that dict with its arrays memory-mapped from a `SessionStore` of its own (it
cannot share the cloud's: its rows are misses, not points).

The arrays are never written in place once the buffer is installed on a session. Whatever
changes them makes a new buffer in a new directory, so a run reading the old one is not
disturbed. The caller deletes the old directory afterwards.
"""
from __future__ import annotations

import os
import shutil
import uuid
from pathlib import Path
from typing import Callable, Dict, Optional

import numpy as np

import session_store

# Rows from which a buffer goes to disk: about 25 MB of them.
DISK_MIN_ROWS = 500_000
# Disk a buffer may need per miss, and what must stay free after it.
_ROW_BYTES = 84
_HEADROOM_BYTES = 512 * 2**20


def goes_to_disk(rows: int) -> bool:
    """PHYTOGRAPH_SESSION_STORE_MIN_POINTS, which sends smaller clouds to disk, does the
    same here."""
    try:
        limit = min(DISK_MIN_ROWS, int(os.environ["PHYTOGRAPH_SESSION_STORE_MIN_POINTS"]))
    except (KeyError, ValueError):
        limit = DISK_MIN_ROWS
    return rows > 0 and rows >= limit


class MissBuffer(dict):
    """The arrays, and the store holding them (None: they are in memory)."""

    def __init__(self, store: Optional["session_store.SessionStore"] = None):
        super().__init__()
        self.store = store
        if store is not None:
            self.update({name: store.column(name) for name in store.columns()})

    @classmethod
    def create(cls, folder, session_id: str, rows: int) -> "MissBuffer":
        """An empty buffer for `rows` misses, on disk under `folder` if there are many. Its
        directory is named for the session, so that deleting the session finds it. In
        memory after all when the disk is nearly full: writing to a map there would kill
        the process."""
        if not goes_to_disk(rows):
            return cls()
        root = Path(folder) / f"{session_id}.m{uuid.uuid4().hex[:8]}.store"
        root.parent.mkdir(parents=True, exist_ok=True)
        if shutil.disk_usage(root.parent).free < rows * _ROW_BYTES + _HEADROOM_BYTES:
            return cls()
        return cls(session_store.SessionStore.create(root, rows))

    def allocate(self, name: str, shape, dtype) -> np.ndarray:
        """A new array to fill, added to the buffer."""
        self[name] = (np.zeros(shape, dtype) if self.store is None
                      else self.store.allocate_column(name, dtype, tuple(shape)[1:]))
        return self[name]

    @property
    def root(self) -> Optional[Path]:
        return None if self.store is None else self.store.root

    def discard(self, delete_store: Callable) -> None:
        """Drop the arrays and delete their directory with `delete_store`."""
        store, self.store = self.store, None
        self.clear()
        if store is not None:
            store.close()
            delete_store(store.root)


def moved(misses: Dict[str, np.ndarray], folder, session_id: str,
          move: Callable[[np.ndarray], np.ndarray], delete_store: Callable) -> MissBuffer:
    """A new buffer: `misses` with `move` applied to the positions and emission origins.
    The beam directions stay as they were (the caller marks the misses moved)."""
    out = MissBuffer.create(folder, session_id, len(misses["positions"]))
    try:
        for name, source in misses.items():
            if source is None:
                continue
            geometry = name in ("positions", "origins")
            target = out.allocate(name, source.shape, np.float64 if geometry else source.dtype)
            for a, b in session_store.iter_ranges(len(source)):
                part = np.asarray(source[a:b])
                target[a:b] = move(part) if geometry else part
        if out.store is not None:
            out.store.flush()
    except BaseException:
        out.discard(delete_store)
        raise
    return out


def as_buffer(misses: Optional[Dict[str, np.ndarray]]) -> Optional[MissBuffer]:
    """`misses` as a MissBuffer (a plain dict of arrays in memory becomes one)."""
    if misses is None or isinstance(misses, MissBuffer):
        return misses
    out = MissBuffer()
    out.update(misses)
    return out

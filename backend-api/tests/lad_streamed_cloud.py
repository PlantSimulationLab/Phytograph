"""Runs LAD with its beams stored in Helios, or streamed to it, and compares the results.

LAD streams by default (`lad_stream.StreamedBeams`); PHYTOGRAPH_LAD_STREAM=0 stores every
beam in the cloud and calls `triangulateHitPoints` and `calculateLeafArea`, which is the
reference (test_lad_streamed_equivalence.py).
"""
from __future__ import annotations

import contextlib

import numpy as np


@contextlib.contextmanager
def stored_lad(monkeypatch):
    with monkeypatch.context() as patch:
        patch.setenv("PHYTOGRAPH_LAD_STREAM", "0")
        yield


@contextlib.contextmanager
def streamed_lad(monkeypatch, chunk_rows: int = 997):
    """Within the block, LAD streams its beams `chunk_rows` at a time. Yields a dict
    counting the streamed calls made, so a caller can show the path really ran, and fails
    on any hit stored in the cloud."""
    import lad_scan_store
    from pyhelios import LiDARCloud

    calls = {"triangulations": 0, "inversions": 0, "blocks": 0, "chunks": 0}

    def count(patch, name, key, also=None):
        real = getattr(LiDARCloud, name)

        def spy(self, *args, **kwargs):
            calls[key] += 1
            if also is not None:
                also(kwargs)
            return real(self, *args, **kwargs)
        patch.setattr(LiDARCloud, name, spy)

    def block(kwargs):
        calls["blocks"] += kwargs.get("ijk_min") is not None

    def stored(self, *args, **kwargs):
        raise AssertionError("a beam was stored in the cloud")

    with monkeypatch.context() as patch:
        patch.setattr(lad_scan_store, "CHUNK_ROWS", chunk_rows)
        count(patch, "triangulateHitPointsStreamed", "triangulations")
        count(patch, "beginLeafArea", "inversions", block)
        count(patch, "addLeafAreaChunk", "chunks")
        patch.setattr(LiDARCloud, "addHitPointsBulk", stored)
        yield calls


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

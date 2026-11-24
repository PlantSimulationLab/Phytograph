"""Mesh.leaf_angles() (phytograph/_leaf_angles.py) against
src/shared/leafAngles.contract.json, which vitest generates from and asserts
against the renderer's leafAngleDistribution.ts. Keys, labels and the chosen
de Wit model exact; numbers to rounding (the two languages' trig may differ in
the last bit). No backend."""
from __future__ import annotations

import json
import math
from pathlib import Path

import numpy as np
import pytest

from phytograph import _leaf_angles

ROOT = Path(__file__).resolve().parents[2]
DOC = json.loads((ROOT / "src" / "shared" / "leafAngles.contract.json").read_text())
INP = DOC["input"]


def _same(got, want, where):
    if isinstance(want, dict):
        assert isinstance(got, dict) and set(map(str, got)) == set(want), f"{where}: keys"
        for k in want:
            g = got[k] if k in got else got[int(k)]
            _same(g, want[k], f"{where}.{k}")
    elif isinstance(want, list):
        assert len(got) == len(want), f"{where}: length"
        for i, (g, w) in enumerate(zip(got, want)):
            _same(g, w, f"{where}[{i}]")
    elif want is None or isinstance(want, (str, bool)):
        assert got == want, f"{where}: {got!r} != {want!r}"
    else:
        assert math.isclose(got, want, rel_tol=1e-9, abs_tol=1e-12), f"{where}: {got!r} != {want!r}"


@pytest.mark.parametrize("label,with_scans", [("with_scans", True), ("nadir", False)])
def test_leaf_angles_match_the_app(label, with_scans):
    kw = dict(cell_ids=INP["triangle_cell_ids"])
    if with_scans:
        kw.update(scan_ids=INP["triangle_scan_ids"], scan_origins=INP["scan_origins"])
    v, f = np.asarray(INP["vertices"]), np.asarray(INP["indices"])
    want = DOC["outputs"][label]
    _same(_leaf_angles.distributions(v, f, **kw), want["whole"], f"{label}.whole")
    _same(_leaf_angles.distributions(v, f, by_cell=True, **kw), want["by_cell"], f"{label}.by_cell")


def test_a_spherical_canopy_reads_spherical():
    """Unit normals uniform over the sphere: the inclination density is sin
    theta, the de Wit fit picks spherical, and G = 0.5 from nadir."""
    rng = np.random.default_rng(3)
    n = rng.normal(size=(20000, 3))
    n /= np.linalg.norm(n, axis=1)[:, None]
    u = np.cross(n, [0.3, 0.5, 0.8])
    u /= np.linalg.norm(u, axis=1)[:, None]
    w = np.cross(n, u)
    c = rng.uniform(0, 10, size=(20000, 3))
    verts = np.stack([c, c + 0.01 * u, c + 0.01 * w], axis=1).reshape(-1, 3)
    faces = np.arange(len(verts)).reshape(-1, 3)
    d = _leaf_angles.distributions(verts, faces)
    assert d["de_wit"]["best"] == "spherical"
    assert d["gtheta"] == pytest.approx(0.5, abs=0.01)

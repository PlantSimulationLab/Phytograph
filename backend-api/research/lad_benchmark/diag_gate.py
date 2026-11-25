"""Candidate gates for the triangulated-G correction: does the mesh resolve leaves? (dev only)

The leaf cube (1 cm leaves, 6 mm spacing, one scanner) and the 2.5 cm-leaf box at coarse
resolution showed the correction failing silently: most of its kept mesh is gap-bridging
triangles (98.7% of kept area on box_sph_w2 coarse), which the fit reads as leaves too oblique
to mesh, so G comes out low and LAD high. A gate must tell those cases from the ones where the
correction works, without leaf width and without truth. Two signals per case:

    low_share     kept-mesh area share with own-scan |n.d| < 0.35 (bridges are edge-on)
    repeat_share  kept-mesh area share whose triangle has a near twin from ANOTHER scan
                  (centroid within half the local point spacing x 2, normals within 20 deg):
                  a leaf meshed by two scans repeats, a bridge depends on the view

scored against the exact bridge share of the kept mesh (leaf boxes) and the error of C.

    venv/bin/python research/lad_benchmark/diag_gate.py
"""
from __future__ import annotations

import json
import os
import sys
from pathlib import Path

import numpy as np
import pandas as pd
from scipy.spatial import cKDTree

sys.path.insert(0, str(Path(__file__).resolve().parent))
import common  # noqa: E402
from diag_tri_g import vertex_leaf  # noqa: E402
from proto_tri_g import methods, tri_geometry, true_g, unit  # noqa: E402
from test5_sensitivity import leaf_frames_blocks  # noqa: E402

os.environ.update(common.THREAD_ENV)
CASES = [(s, c) for s in ("box_sph", "box_plano", "box_sph_w2", "box_sph_w10") for c in ("base", "coarse", "fine")] \
    + [("asym", "base"), ("asym", "coarse"), ("box_sph", "noise3"), ("box_sph", "noise")] \
    + [("almond", "base"), ("almond", "coarse"), ("walnut", "base"), ("olive", "base"), ("row", "coarse")]
BOXES = {"box_sph", "box_plano", "box_sph_w2", "box_sph_w10", "asym"}


def repeat_share(n, a, c, sid, keep, spacing):
    """Area share of kept triangles with a near twin from another scan."""
    idx = np.flatnonzero(keep)
    rep = np.zeros(len(idx), bool)
    for s in np.unique(sid[idx]):
        mine = idx[sid[idx] == s]
        other = idx[sid[idx] != s]
        if len(other) == 0:
            continue
        tree = cKDTree(c[other])
        r = 2.0 * np.median(spacing[mine])
        nb = tree.query_ball_point(c[mine], r)
        for j, (t, lst) in enumerate(zip(mine, nb)):
            if lst and np.max(np.abs(n[other[lst]] @ n[t])) > np.cos(np.radians(20)):
                rep[np.searchsorted(idx, t)] = True
    return float(a[idx][rep].sum() / a[idx].sum())


def main_cli():
    sys.path.insert(0, str(common.BACKEND))
    import main  # noqa: E402
    import run_phytograph as rp
    rows = []
    for scene, scan in CASES:
        d = common.scene_dir("dev", scene, scan)
        if not (d / "beams.npz").exists():
            continue
        info = json.loads((d / "scans.json").read_text())
        geo = np.load(common.SCENES_DIR / "dev" / f"{scene}__geometry.npz")
        meta = json.loads((common.SCENES_DIR / "dev" / f"{scene}__truth.json").read_text())
        O = np.array([s["origin"] for s in info["scans"]])
        steps = np.array([(s["theta_range"][1] - s["theta_range"][0]) / (s["n_theta"] - 1) for s in info["scans"]])
        _, entries, grid = rp._request(main, "dev", scene, scan, common.BASE_VOXEL, "tri")
        lmax = float(rp.auto_lmax(main, entries, grid)["lmax"])
        r = main._do_helios_computation(main.HeliosTriangulationRequest(
            scans=entries, grid=grid, lmax=lmax, max_aspect_ratio=4.0))
        V, T = np.asarray(r["vertices"]), np.asarray(r["triangles"])
        sid = np.asarray(r["triangle_scan_ids"]).astype(int)
        n, a, c = tri_geometry(V[T])
        R = np.linalg.norm(c - O[sid], axis=1)
        spacing = R * steps[sid]
        cos_own = np.abs((n * unit(c - O[sid])).sum(1))
        keep = cos_own > np.maximum(0.25, spacing / lmax)
        gt = true_g(geo["leaf_tris"], O)
        out = methods(n, a, c, sid, O, steps, lmax, 4.0)
        row = dict(scene=scene, scan=scan, leaf_w=meta["geometry"].get("leaf_w"),
                   spacing_mm=1e3 * float(np.median(spacing)), lmax=lmax,
                   low_share=float(a[keep & (cos_own < 0.35)].sum() / a[keep].sum()),
                   repeat_share=repeat_share(n, a, c, sid, keep, spacing),
                   err_C=100 * (out["C"] / gt - 1), err_default=100 * (out["default"] / gt - 1))
        if scene in BOXES:
            fr = leaf_frames_blocks(geo["leaf_tris"], meta["geometry"])
            vl = vertex_leaf(V, fr)[T]
            intra = (vl[:, 0] >= 0) & (vl[:, 0] == vl[:, 1]) & (vl[:, 1] == vl[:, 2])
            row["bridge_share_kept"] = float(a[keep & ~intra].sum() / a[keep].sum())
        rows.append(row)
        print({k: (round(v, 3) if isinstance(v, float) else v) for k, v in row.items()}, flush=True)
    df = pd.DataFrame(rows)
    df.to_csv(common.RESULTS / "dev_diag_gate.csv", index=False, float_format="%.4g")
    print(df.round(3).to_string(index=False))


if __name__ == "__main__":
    main_cli()

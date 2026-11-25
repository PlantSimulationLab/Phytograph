"""How many triangles a cross-scan repeat filter would leave per voxel (dev only).

For option C (keep only triangles with a twin from another scan, diag_gate.py's rule), per
0.5 m voxel holding leaf area: kept triangles under the current bridge rule, and of those,
how many repeat. Reports the distribution over voxels, weighted by true leaf area.

    venv/bin/python research/lad_benchmark/diag_repeat_counts.py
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
from proto_tri_g import tri_geometry, unit  # noqa: E402

os.environ.update(common.THREAD_ENV)
CASES = [("box_sph", "base"), ("box_sph", "coarse"), ("box_plano", "base"), ("box_plano", "coarse"),
         ("box_sph_w2", "base"), ("box_sph_w2", "coarse"), ("box_sph_dense", "twopos"),
         ("almond", "base"), ("almond", "coarse"), ("walnut", "base"), ("olive", "base"), ("row", "coarse")]
VOXEL = 0.5


def repeated(n, c, sid, keep, spacing):
    rep = np.zeros(len(n), bool)
    cosmax = np.cos(np.radians(20))
    for s in np.unique(sid[keep]):
        mine = np.flatnonzero(keep & (sid == s))
        other = np.flatnonzero(keep & (sid != s))
        if len(other) == 0:
            continue
        tree = cKDTree(c[other])
        nb = tree.query_ball_point(c[mine], 2.0 * np.median(spacing[mine]))
        for t, lst in zip(mine, nb):
            if lst and np.max(np.abs(n[other[lst]] @ n[t])) > cosmax:
                rep[t] = True
    return rep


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
        O = np.array([s["origin"] for s in info["scans"]])
        steps = np.array([(s["theta_range"][1] - s["theta_range"][0]) / (s["n_theta"] - 1) for s in info["scans"]])
        g = common.Grid(tuple(info["grid_lo"]), tuple(info["grid_size"]))
        dims = g.dims(VOXEL)
        lo = np.asarray(g.lo)
        tla = np.load(common.SCENES_DIR / "dev" / f"{scene}__truth.npz")[f"leaf_area_{VOXEL:g}"].ravel()
        _, entries, grid = rp._request(main, "dev", scene, scan, VOXEL, "tri")
        lmax = float(rp.auto_lmax(main, entries, grid)["lmax"])
        r = main._do_helios_computation(main.HeliosTriangulationRequest(
            scans=entries, grid=grid, lmax=lmax, max_aspect_ratio=4.0))
        V, T = np.asarray(r["vertices"]), np.asarray(r["triangles"])
        sid = np.asarray(r["triangle_scan_ids"]).astype(int)
        n, a, c = tri_geometry(V[T])
        ijk = np.floor((c - lo) / VOXEL).astype(int)
        inb = np.all((ijk >= 0) & (ijk < dims), axis=1)
        vid = np.full(len(c), -1)
        vid[inb] = np.ravel_multi_index(ijk[inb].T, dims)
        R = np.linalg.norm(c - O[sid], axis=1)
        spacing = R * steps[sid]
        keep = inb & (np.abs((n * unit(c - O[sid])).sum(1)) > np.maximum(0.25, spacing / lmax))
        rep = repeated(n, c, sid, keep, spacing)
        N = int(np.prod(dims))
        n_keep = np.bincount(vid[keep], minlength=N)
        n_rep = np.bincount(vid[rep], minlength=N)
        leafy = tla > 0.05 * tla.max()          # voxels holding real leaf area
        w = tla[leafy]

        def wq(x, q):
            o = np.argsort(x)
            return float(x[o][np.searchsorted(np.cumsum(w[o]) / w.sum(), q)])
        row = dict(scene=scene, scan=scan, scans=len(O), leafy_voxels=int(leafy.sum()),
                   tri_total_kept=int(keep.sum()), tri_total_rep=int(rep.sum()),
                   kept_med=wq(n_keep[leafy], 0.5), kept_p10=wq(n_keep[leafy], 0.10),
                   rep_med=wq(n_rep[leafy], 0.5), rep_p10=wq(n_rep[leafy], 0.10),
                   leaf_area_in_voxels_under_30_rep=float(w[n_rep[leafy] < 30].sum() / w.sum()),
                   leaf_area_in_voxels_under_30_kept=float(w[n_keep[leafy] < 30].sum() / w.sum()))
        rows.append(row)
        print(row, flush=True)
    df = pd.DataFrame(rows)
    df.to_csv(common.RESULTS / "dev_repeat_counts.csv", index=False, float_format="%.4g")
    pd.set_option("display.width", 220)
    print(df.round(3).to_string(index=False))


if __name__ == "__main__":
    main_cli()

"""G(theta) from the mesh's leaf inclination distribution vs Helios's computeGtheta (dev only).

Murithi et al. (2025, New Phytol.) found the Bailey & Mahaffee (2017) mesh recovers the leaf
inclination angle distribution (LIAD) well. computeGtheta does not use the LIAD: it averages
each triangle's |n.d| against its OWN scan's beam, and the mesh keeps mostly the leaves each
scan saw face on. This scores, per scene (as proto_tri_g.py does):

    default   computeGtheta's estimate (own beam, area x sin(zenith))
    liad      the mesh's inclination histogram (B&M weight area x sin(own beam zenith), every
              kept... every triangle, no bridge rule, no fit) turned into G with the standard
              kernel A(theta_beam, theta_L), uniform leaf azimuth, at each scanner's beams
    liad_kept the same on triangles passing C's bridge rule
    C         the frozen correction (proto methods v1)

    venv/bin/python research/lad_benchmark/diag_liad_g.py
"""
from __future__ import annotations

import json
import os
import sys
from pathlib import Path

import numpy as np
import pandas as pd

sys.path.insert(0, str(Path(__file__).resolve().parent))
import common  # noqa: E402
from proto_tri_g import AK, NL, methods, sin_zen, tri_geometry, true_g, unit, zen_index  # noqa: E402

os.environ.update(common.THREAD_ENV)
CASES = [(s, c) for s in ("box_sph", "box_plano", "asym", "almond", "olive", "walnut", "row", "box_sph_w2")
         for c in ("base", "coarse", "onepos")] + [("box_plano_under", "base"), ("box_plano_far30", "tls04"),
                                                 ("box_erect", "base"), ("box_sph_dense", "twopos")]


def liad_g(n, a, c, sid, O, mask):
    d_own = unit(c - O[sid])
    th = np.arccos(np.clip(np.abs(n[:, 2]), 0, 1))
    li = np.clip((th / (np.pi / 2) * NL).astype(int), 0, NL - 1)
    w = (a * sin_zen(d_own))[mask]
    h = np.bincount(li[mask], weights=w, minlength=NL)
    g = h / h.sum()
    gs = []
    for s in range(len(O)):
        D = unit(c - O[s])
        zs = zen_index(D)
        ws = a * sin_zen(D)                       # the beams that meet the canopy, as in true_g
        gs.append(np.sum(ws * (g @ AK[:, zs])) / np.sum(ws))
    return float(np.mean(gs))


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
        geo = np.load(common.SCENES_DIR / "dev" / f"{scene}__geometry.npz")
        _, entries, grid = rp._request(main, "dev", scene, scan, common.BASE_VOXEL, "tri")
        lmax = float(rp.auto_lmax(main, entries, grid)["lmax"])
        r = main._do_helios_computation(main.HeliosTriangulationRequest(
            scans=entries, grid=grid, lmax=lmax, max_aspect_ratio=4.0))
        V, T = np.asarray(r["vertices"]), np.asarray(r["triangles"])
        sid = np.asarray(r["triangle_scan_ids"]).astype(int)
        n, a, c = tri_geometry(V[T])
        gt = true_g(geo["leaf_tris"], O)
        out = methods(n, a, c, sid, O, steps, lmax, 4.0)
        cos_own = np.abs((n * unit(c - O[sid])).sum(1))
        keep = cos_own > np.maximum(0.25, np.linalg.norm(c - O[sid], axis=1) * steps[sid] / lmax)
        row = dict(scene=scene, scan=scan, scans=len(O), g_true=gt,
                   err_default=100 * (out["default"] / gt - 1),
                   err_liad=100 * (liad_g(n, a, c, sid, O, np.ones(len(n), bool)) / gt - 1),
                   err_liad_kept=100 * (liad_g(n, a, c, sid, O, keep) / gt - 1),
                   err_C=100 * (out["C"] / gt - 1))
        rows.append(row)
        print({k: (round(v, 2) if isinstance(v, float) else v) for k, v in row.items()}, flush=True)
    df = pd.DataFrame(rows)
    df.to_csv(common.RESULTS / "dev_liad_g.csv", index=False, float_format="%.4g")
    pd.set_option("display.width", 200)
    print(df.round(1).to_string(index=False))
    for k in ("err_default", "err_liad", "err_liad_kept", "err_C"):
        print(k, "median abs", round(df[k].abs().median(), 1))


if __name__ == "__main__":
    main_cli()

"""A range-discontinuity bridge detector for the scan-grid triangulation (dev only).

Within one scan's angular grid, the points of one smooth surface, even a steeply tilted
leaf, have ranges that change smoothly from cell to cell. A bridge joins two surfaces, so
its range jump is not what either surface predicts. For each triangle edge p-q (grid
offset delta), the range of q is extrapolated from p's side (2 r_p - r_{p-delta}) and the
range of p from q's side (2 r_q - r_{q+delta}). The edge is continuous when either
prediction is within tau; a triangle is a leaf triangle when all three edges are.

tau is set from the scan, with two multipliers fixed before scoring:
    tau = max(4 sqrt(6) sigma, 0.25 x spacing at the point's range)
where sigma is the scan's range noise, estimated from the lower quartile of the second
difference of range along scan columns (see noise_sigma). The spacing floor covers the
curvature of range across a tilted plane in a noise-free scan.

Scored on the dev leaf boxes against exact intra-leaf / bridge labels (labels of a noisy
scan come from the same pulse in the noise-free base scan), and plugged into the G
correction C in place of its old rule.

    venv/bin/python research/lad_benchmark/diag_bridges.py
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
K_NOISE, K_SPACING = 4.0, 0.25
CASES = [(s, c) for s in ("box_sph", "box_plano", "asym") for c in ("base", "coarse", "noise3")]


def range_images(beams, info):
    """Per scan: range image (n_theta x n_phi, NaN where no return) of FIRST returns."""
    imgs = []
    for i, s in enumerate(info["scans"]):
        nt, nphi = s["n_theta"], s["n_phi"]
        sel = (beams["scan"] == i) & ~beams["miss"] & (beams["tidx"] <= 1)
        p = beams["pulse"][sel]
        r = np.linalg.norm(beams["xyz"][sel] - np.asarray(s["origin"]), axis=1)
        img = np.full((nt, nphi), np.nan)
        img[p % nt, p // nt] = r
        imgs.append(img)
    return imgs


def noise_sigma(img):
    """Range noise from second differences along scan columns. Most consecutive triples
    in a sparse canopy straddle different leaves, so a median (or MAD) measures the gaps
    between leaves, not noise (it read 43 mm on a noise-free scan). Triples on one smooth
    surface dominate the LOW end: the lower quartile of |d2| is 0.3186 sd for a Gaussian."""
    d2 = img[2:, :] - 2 * img[1:-1, :] + img[:-2, :]
    d2 = np.abs(d2[np.isfinite(d2)])
    return float(np.quantile(d2, 0.25) / 0.3186 / np.sqrt(6))


def continuity_keep(V, T, sid, beams, info, step_by_scan):
    """True for triangles whose three edges are range-continuous in their scan's grid."""
    imgs = range_images(beams, info)
    keep = np.zeros(len(T), bool)
    sig = []
    for s, info_s in enumerate(info["scans"]):
        tri = np.flatnonzero(sid == s)
        if len(tri) == 0:
            sig.append(np.nan)
            continue
        nt = info_s["n_theta"]
        sel = (beams["scan"] == s) & ~beams["miss"] & (beams["tidx"] <= 1)
        hx, hp = beams["xyz"][sel], beams["pulse"][sel]
        tree = cKDTree(hx)
        vv, inv = np.unique(T[tri].ravel(), return_inverse=True)
        _, j = tree.query(V[vv])
        rows, cols = hp[j] % nt, hp[j] // nt
        R = rows[inv].reshape(-1, 3)
        C = cols[inv].reshape(-1, 3)
        img = imgs[s]
        H, W = img.shape
        sigma = noise_sigma(img)
        sig.append(sigma)
        rng0 = np.linalg.norm(V[vv][inv].reshape(-1, 3, 3) - np.asarray(info_s["origin"]), axis=2)
        ok = np.ones(len(tri), bool)
        for a_, b_ in ((0, 1), (1, 2), (2, 0)):
            pr, pc, qr, qc = R[:, a_], C[:, a_], R[:, b_], C[:, b_]
            dr, dc = qr - pr, qc - pc
            rp, rq = rng0[:, a_], rng0[:, b_]

            def look(rr, cc):
                inside = (rr >= 0) & (rr < H) & (cc >= 0) & (cc < W)
                out = np.full(len(rr), np.nan)
                out[inside] = img[rr[inside], cc[inside]]
                return out
            r_before = look(pr - dr, pc - dc)          # beyond p, away from q
            r_after = look(qr + dr, qc + dc)           # beyond q, away from p
            e1 = np.abs(rq - (2 * rp - r_before))
            e2 = np.abs(rp - (2 * rq - r_after))
            tau = np.maximum(K_NOISE * np.sqrt(6) * sigma, K_SPACING * rp * step_by_scan[s])
            cont = (np.nan_to_num(e1, nan=np.inf) < tau) | (np.nan_to_num(e2, nan=np.inf) < tau)
            ok &= cont
        keep[tri] = ok
    return keep, sig


def main_cli():
    sys.path.insert(0, str(common.BACKEND))
    import main  # noqa: E402
    import run_phytograph as rp
    rows = []
    for scene, scan in CASES:
        info = json.loads((common.scene_dir("dev", scene, scan) / "scans.json").read_text())
        beams = np.load(common.scene_dir("dev", scene, scan) / "beams.npz")
        geo = np.load(common.SCENES_DIR / "dev" / f"{scene}__geometry.npz")
        meta = json.loads((common.SCENES_DIR / "dev" / f"{scene}__truth.json").read_text())
        O = np.array([s["origin"] for s in info["scans"]])
        steps = np.array([(s["theta_range"][1] - s["theta_range"][0]) / (s["n_theta"] - 1)
                          for s in info["scans"]])
        _, entries, grid = rp._request(main, "dev", scene, scan, common.BASE_VOXEL, "tri")
        lmax = float(rp.auto_lmax(main, entries, grid)["lmax"])
        r = main._do_helios_computation(main.HeliosTriangulationRequest(
            scans=entries, grid=grid, lmax=lmax, max_aspect_ratio=4.0))
        V, T = np.asarray(r["vertices"]), np.asarray(r["triangles"])
        sid = np.asarray(r["triangle_scan_ids"]).astype(int)
        n, a, c = tri_geometry(V[T])
        # exact labels; a noisy scan takes the noise-free point of the same pulse from base
        fr = leaf_frames_blocks(geo["leaf_tris"], meta["geometry"])
        if scan == "noise3":
            bb = np.load(common.scene_dir("dev", scene, "base") / "beams.npz")
            key_b = bb["scan"].astype(np.int64) * (1 << 40) + bb["pulse"]
            hb = ~bb["miss"]
            lut = dict(zip(key_b[hb], np.flatnonzero(hb)))
            hn = ~beams["miss"]
            tree = cKDTree(beams["xyz"][hn])
            _, j = tree.query(V)
            kn = (beams["scan"][hn][j].astype(np.int64) * (1 << 40) + beams["pulse"][hn][j])
            Vlab = np.array([bb["xyz"][lut[k]] if k in lut else [np.nan] * 3 for k in kn])
        else:
            Vlab = V
        vl = vertex_leaf(np.nan_to_num(Vlab, nan=1e9), fr)[T]
        intra = (vl[:, 0] >= 0) & (vl[:, 0] == vl[:, 1]) & (vl[:, 1] == vl[:, 2])
        keep_c, sig = continuity_keep(V, T, sid, beams, info, steps)
        cos_own = np.abs((n * unit(c - O[sid])).sum(1))
        cut_own = np.maximum(0.25, np.linalg.norm(c - O[sid], axis=1) * steps[sid] / lmax)
        keep_old = cos_own > cut_own
        gt = true_g(geo["leaf_tris"], O)
        A = a.sum()
        row = dict(scene=scene, scan=scan, g_true=gt, sigma_est_mm=1e3 * float(np.nanmedian(sig)),
                   bridge_area_pct=100 * a[~intra].sum() / A)
        for tag, keep in (("old", keep_old), ("cont", keep_c), ("both", keep_old & keep_c)):
            row[f"{tag}_bridge_recall"] = a[~keep & ~intra].sum() / max(a[~intra].sum(), 1e-12)
            row[f"{tag}_intra_kept"] = a[keep & intra].sum() / max(a[intra].sum(), 1e-12)
            row[f"{tag}_kept_bridge_pct"] = 100 * a[keep & ~intra].sum() / max(a[keep].sum(), 1e-12)
            out = methods(n, a, c, sid, O, steps, lmax, 4.0, keep_override=keep)
            row[f"err_C_{tag}"] = 100 * (out["C"] / gt - 1)
        out = methods(n, a, c, sid, O, steps, lmax, 4.0, keep_override=intra)
        row["err_C_oracle"] = 100 * (out["C"] / gt - 1)
        row["err_default"] = 100 * (out["default"] / gt - 1)
        rows.append(row)
        print({k: (round(v, 3) if isinstance(v, float) else v) for k, v in row.items()}, flush=True)
    df = pd.DataFrame(rows)
    df.to_csv(common.RESULTS / "dev_diag_bridges.csv", index=False, float_format="%.4g")
    pd.set_option("display.width", 250)
    print(df.round(3).to_string(index=False))


if __name__ == "__main__":
    main_cli()

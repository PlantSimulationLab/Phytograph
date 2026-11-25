"""Per-voxel test of the triangulated-G correction C (dev split only).

proto_tri_g.py scored C as one G per scene. The app needs G per voxel, from the triangles
in that voxel, so this scores every method voxel by voxel against the true per-voxel G and
reports the LAD that follows. Three ways to supply C's fitted leaf-angle distribution:

    C_scene  one beta fitted to every kept triangle of the scene
    C_layer  one beta per horizontal layer of voxels
    C_voxel  one beta per voxel, refitted from that voxel's triangles (unguarded)

The covered part (A: pooled, 1/k weighted, bridges dropped) is always the voxel's own.
Per-voxel truth: the voxel's leaf triangles (assigned by centroid), mean over the scan's
scanners of the area-weighted |n.d| for the beam from each scanner to the voxel center.
Per-voxel LAD with a method's G is exact without rerunning the inversion: Helios solves for
LAD x G, so LAD_m = LAD_beta x G_beta / G_m, from the true-angle (beta) run of the same
voxels. A voxel with no kept triangle takes its method's scene-level value.

    venv/bin/python research/lad_benchmark/proto_voxel.py --set test1
"""
from __future__ import annotations

import argparse
import json
import os
import sys
from pathlib import Path

import numpy as np
import pandas as pd
from scipy.optimize import minimize
from scipy.stats import beta as beta_dist

sys.path.insert(0, str(Path(__file__).resolve().parent))
import common  # noqa: E402
from proto_tri_g import (AK, NL, PK, c_index, g_density, sin_zen, tri_geometry,  # noqa: E402
                         unit, zen_index)

os.environ.update(common.THREAD_ENV)

SETS = {
    "test1": [(s, c, v) for s in ("box_sph", "box_plano", "asym", "almond", "olive", "walnut", "row")
              for c, v in (("base", 0.5), ("base", 0.25), ("coarse", 0.5), ("onepos", 0.5))],
    "test2": [("box_plano_far15", "base", 0.5), ("box_plano_far15", "tls04", 0.5),
              ("box_plano_far30", "base", 0.5), ("box_plano_far30", "tls04", 0.5),
              ("box_erect", "base", 0.5), ("box_erect", "coarse", 0.5), ("box_erect", "onepos", 0.5),
              ("box_erect_far30", "tls04", 0.5), ("box_plano_under", "base", 0.5)],
    "test3": [(s, c, 0.5) for s in ("box_azim_face", "box_azim_edge")
              for c in ("base", "onepos", "twopos")],
    "test4": [("box_layers", "base", 0.5), ("box_layers", "onepos", 0.5),
              ("box_sph_ground", "base", 0.5), ("almond_wood", "base", 0.5)],
}
METHODS = ("default", "pooled", "A", "C_scene", "C_layer", "C_voxel")
M_SAMPLES = 2000


def fit_beta(n, d_own, cut_own, w):
    """Truncated MLE of (mu, nu) (proto_tri_g method B). Returns (mu, nu, converged)."""
    th_L = np.arccos(np.clip(np.abs(n[:, 2]), 0, 1))
    li = np.clip((th_L / (np.pi / 2) * NL).astype(int), 0, NL - 1)
    zi, ci = zen_index(d_own), c_index(cut_own)
    w = w / w.sum()

    def nll(x):
        mu, nu = np.exp(x)
        g = g_density(mu, nu)
        Z = np.einsum("l,lt->t", g, PK[:, zi, ci])
        return -np.sum(w * (np.log(np.maximum(g[li], 1e-300)) - np.log(np.maximum(Z, 1e-300))))
    res = minimize(nll, x0=np.log([1.5, 1.5]), method="Nelder-Mead",
                   options=dict(xatol=1e-4, fatol=1e-8, maxiter=2000))
    mu, nu = np.exp(res.x)
    return float(mu), float(nu), bool(res.success)


def sample_normals(mu, nu, rng):
    t = (np.pi / 2) * beta_dist.rvs(nu, mu, size=M_SAMPLES, random_state=rng)
    az = rng.uniform(0, 2 * np.pi, M_SAMPLES)
    return np.column_stack([np.sin(t) * np.cos(az), np.sin(t) * np.sin(az), np.cos(t)])


def run(scene, scan, voxel):
    sys.path.insert(0, str(common.BACKEND))
    import main  # noqa: E402
    import run_phytograph as rp
    split = "dev"
    info = json.loads((common.scene_dir(split, scene, scan) / "scans.json").read_text())
    O = np.array([s["origin"] for s in info["scans"]])
    S = len(O)
    steps = np.array([(s["theta_range"][1] - s["theta_range"][0]) / (s["n_theta"] - 1)
                      for s in info["scans"]])
    g = common.Grid(tuple(info["grid_lo"]), tuple(info["grid_size"]))
    nx, ny, nz = g.dims(voxel)
    lo = np.asarray(g.lo)
    geo = np.load(common.SCENES_DIR / split / f"{scene}__geometry.npz")
    leaf = geo["leaf_tris"]
    t_la = np.load(common.SCENES_DIR / split / f"{scene}__truth.npz")[f"leaf_area_{voxel:g}"]

    # --- mesh, as the app makes it (auto Lmax, aspect 4)
    _, entries, grid = rp._request(main, split, scene, scan, voxel, "tri")
    lmax = float(rp.auto_lmax(main, entries, grid)["lmax"])
    aspect = 4.0
    r = main._do_helios_computation(main.HeliosTriangulationRequest(
        scans=entries, grid=grid, lmax=lmax, max_aspect_ratio=aspect))
    V, T = np.asarray(r["vertices"]), np.asarray(r["triangles"])
    sid = np.asarray(r["triangle_scan_ids"]).astype(int)
    n, a, c = tri_geometry(V[T])
    ijk = np.floor((c - lo) / voxel).astype(int)
    inb = np.all((ijk >= 0) & (ijk < [nx, ny, nz]), axis=1)
    n, a, c, sid, ijk = n[inb], a[inb], c[inb], sid[inb], ijk[inb]
    vid = np.ravel_multi_index(ijk.T, (nx, ny, nz))

    # --- per-triangle meshability (proto_tri_g v1)
    D = np.stack([unit(c - o) for o in O], axis=1)
    R = np.stack([np.linalg.norm(c - o, axis=1) for o in O], axis=1)
    cosS = np.abs(np.einsum("tj,tsj->ts", n, D))
    cut = np.maximum(1.0 / aspect, R * steps[None, :] / lmax)
    own = np.arange(len(n))
    cos_own, cut_own, d_own = cosS[own, sid], cut[own, sid], D[own, sid]
    keep = cos_own > cut_own
    k = np.maximum((cosS > cut).sum(1), 1)
    wA = np.where(keep, a / k, 0.0)
    w_fit = a * sin_zen(d_own)

    # --- voxel geometry: center, beam direction and cutoff per scanner
    allv = np.arange(nx * ny * nz)
    vc = lo + (np.stack(np.unravel_index(allv, (nx, ny, nz)), 1) + 0.5) * voxel
    Dv = np.stack([unit(vc - o) for o in O], axis=1)                     # (V, S, 3)
    Rv = np.stack([np.linalg.norm(vc - o, axis=1) for o in O], axis=1)
    cutv = np.maximum(1.0 / aspect, Rv * steps[None, :] / lmax)

    # --- truth per voxel
    ln, la_, lc = *tri_geometry(leaf)[:2], leaf.mean(1)
    lijk = np.floor((lc - lo) / voxel).astype(int)
    lin = np.all((lijk >= 0) & (lijk < [nx, ny, nz]), axis=1)
    lvid = np.ravel_multi_index(lijk[lin].T, (nx, ny, nz))
    ln, la_ = ln[lin], la_[lin]
    gt = np.full(nx * ny * nz, np.nan)
    num = np.zeros((nx * ny * nz, S))
    den = np.bincount(lvid, weights=la_, minlength=nx * ny * nz)
    for s in range(S):
        num[:, s] = np.bincount(lvid, weights=la_ * np.abs((ln * Dv[lvid, s]).sum(1)),
                                minlength=nx * ny * nz)
    has = den > 0
    gt[has] = (num[has] / den[has, None]).mean(1)

    # --- beta fits: scene, per layer, per voxel
    rng = np.random.default_rng(0)
    fits = {}
    mu, nu, ok = fit_beta(n[keep], d_own[keep], cut_own[keep], w_fit[keep])
    fits["scene"] = (mu, nu)
    layer_of = ijk[:, 2]
    layer_fit = {}
    for kz in np.unique(layer_of[keep]):
        m = keep & (layer_of == kz)
        if m.sum() >= 30:
            layer_fit[kz] = fit_beta(n[m], d_own[m], cut_own[m], w_fit[m])[:2]
    samp = {"scene": sample_normals(mu, nu, rng)}
    samp_layer = {kz: sample_normals(*layer_fit[kz], rng) for kz in layer_fit}

    def c_value(v, normals, e_cov):
        cosN = np.abs(normals @ Dv[v].T)                                 # (M, S)
        cov = (cosN > cutv[v][None, :]).any(axis=1)
        F = cov.mean()
        return float(np.mean([F * e_cov[s] + np.mean(np.where(~cov, cosN[:, s], 0.0))
                              for s in range(S)]))

    order = np.argsort(vid)
    vs, starts = np.unique(vid[order], return_index=True)
    ends = np.r_[starts[1:], len(order)]
    G = {m: np.full(nx * ny * nz, np.nan) for m in METHODS}
    nvox_fit_fail = 0
    for v, i0, i1 in zip(vs, starts, ends):
        idx = order[i0:i1]
        sw = a[idx] * sin_zen(d_own[idx])
        G["default"][v] = np.sum(sw * cos_own[idx]) / np.sum(sw)
        cosv = np.abs(n[idx] @ Dv[v].T)                                  # (t, S)
        G["pooled"][v] = np.mean((a[idx][:, None] * cosv).sum(0) / a[idx].sum())
        wv = wA[idx]
        if wv.sum() <= 0:
            continue
        e_cov = (wv[:, None] * cosv).sum(0) / wv.sum()
        G["A"][v] = e_cov.mean()
        G["C_scene"][v] = c_value(v, samp["scene"], e_cov)
        kz = int(np.unravel_index(v, (nx, ny, nz))[2])
        G["C_layer"][v] = c_value(v, samp_layer.get(kz, samp["scene"]), e_cov)
        kk = idx[keep[idx]]
        if len(kk) >= 3:
            mv, nv, okv = fit_beta(n[kk], d_own[kk], cut_own[kk], w_fit[kk])
            nvox_fit_fail += int(not okv)
            G["C_voxel"][v] = c_value(v, sample_normals(mv, nv, rng), e_cov)

    # --- the true-angle (beta) inversion of the same voxels, for LAD scaling
    req, _, _ = rp._request(main, split, scene, scan, voxel, "beta")
    res = main._do_lad_computation(req)
    lad_b = np.zeros(nx * ny * nz)
    g_b = np.full(nx * ny * nz, np.nan)
    for cell in res["cells"]:
        q = np.floor((np.asarray(cell["center"]) - lo) / voxel + 1e-9).astype(int)
        j = np.ravel_multi_index(q, (nx, ny, nz))
        lad_b[j] = cell["lad"] if not cell.get("under_sampled") else 0.0
        g_b[j] = cell["gtheta"]
    Vol = voxel ** 3
    true_total = float(t_la.sum())
    tla = t_la.ravel()
    w_t = np.where(np.isfinite(gt), tla, 0.0)
    rows = []
    for m in METHODS:
        Gm = G[m].copy()
        scene_val = np.nansum(Gm * w_t) / np.sum(w_t[np.isfinite(Gm)]) if np.isfinite(Gm).any() else np.nan
        Gm = np.where(np.isfinite(Gm), Gm, scene_val)
        lad_m = np.where(lad_b > 0, lad_b * g_b / Gm, 0.0)
        ev = np.isfinite(G[m]) & np.isfinite(gt) & (tla > 0)
        err = 100 * (G[m][ev] / gt[ev] - 1)
        ww = tla[ev]
        o = np.argsort(err)
        cw = np.cumsum(ww[o]) / ww.sum()
        pct = lambda q: float(err[o][np.searchsorted(cw, q)]) if len(err) else np.nan  # noqa: E731
        laygrid = lad_m.reshape(nx, ny, nz).sum(axis=(0, 1)) * Vol
        lay_t = t_la.sum(axis=(0, 1))
        mk = lay_t > 0
        rows.append(dict(
            scene=scene, scan=scan, voxel=voxel, method=m, n_vox=int(ev.sum()),
            g_err_med_abs=float(np.median(np.abs(err))) if len(err) else np.nan,
            g_err_wmed=pct(0.5), g_err_p05=pct(0.05), g_err_p95=pct(0.95),
            g_err_worst=float(err[np.argmax(np.abs(err))]) if len(err) else np.nan,
            lad_total_err=100 * (lad_m.sum() * Vol / true_total - 1),
            lad_profile_rrmse=float(100 * np.sqrt(np.mean((laygrid[mk] - lay_t[mk]) ** 2))
                                    / lay_t[mk].mean()),
            lad_beta_total_err=100 * (lad_b.sum() * Vol / true_total - 1),
            scene_mu=mu, scene_nu=nu, lmax=lmax, voxel_fit_failures=nvox_fit_fail))
    return rows


def main_cli():
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--set", required=True, choices=list(SETS))
    args = ap.parse_args()
    rows = []
    for scene, scan, voxel in SETS[args.set]:
        if not (common.scene_dir("dev", scene, scan) / "beams.npz").exists():
            print("missing", scene, scan, flush=True)
            continue
        rr = run(scene, scan, voxel)
        rows += rr
        short = {r["method"]: (round(r["g_err_wmed"], 1), round(r["g_err_p95"], 1),
                               round(r["lad_total_err"], 1)) for r in rr}
        print(scene, scan, voxel, short, flush=True)
    df = pd.DataFrame(rows)
    df.to_csv(common.RESULTS / f"dev_proto_voxel_{args.set}.csv", index=False, float_format="%.4g")


if __name__ == "__main__":
    main_cli()

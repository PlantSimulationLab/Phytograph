"""Prototype: G(theta) from the scan triangulation without the face-on bias (dev split only).

Diagnosis (diag_tri_g.py): a leaf seen at a grazing incidence cosine |n.d| is sampled too
sparsely to be triangulated, so the mesh holds almost no leaf area below |n.d| ~ 0.25 for
the scan that meshed it, and Helios' computeGtheta, which pairs each triangle with its own
scan's beam, reads G high. Bailey & Mahaffee (2017, RSE) weight triangles by area x
sin(zenith) and name the two remaining effects without correcting them: leaves (nearly)
parallel to the beam carry no hits, and multiple scans sample a leaf more than once.

Every method below keeps the area x sin(zenith) weighting and returns one G for the
scene, as the mean over the scan's scanners of the G their beams see (each scanner's
beams aimed at each mesh triangle). The truth is the same quantity over the true leaves.

  default  Helios' computeGtheta: each triangle with its own scan's beam
  pooled   each triangle against every scanner's beam (world-frame pooling)
  A        pooled; a triangle is weighted 1/k, k = scanners that could mesh its
           orientation at its position (each leaf counted once); a triangle too oblique to
           have been meshed by its own scan is dropped (it can only be a bridge)
  B        two-parameter beta fitted to the triangle inclinations by maximum likelihood
           conditioned on each triangle being meshable from its scan; G from the fit
  C        A for the orientations at least one scanner can mesh, B for the rest

"Meshable" comes from the triangulation's own filters, not a tuned constant: a scan-grid
triangle on a surface at incidence cosine c has aspect ratio ~1/c and an along-tilt edge
~spacing/c, so it survives only if c > max(1 / max_aspect_ratio, spacing / Lmax), with
spacing = range x angular step of that scanner.

    venv/bin/python research/lad_benchmark/proto_tri_g.py              # all dev scenes
    venv/bin/python research/lad_benchmark/proto_tri_g.py --lad        # + LAD with each G
"""
from __future__ import annotations

import argparse
import json
import math
import os
import sys
from pathlib import Path

import numpy as np
import pandas as pd
from scipy.optimize import minimize
from scipy.stats import beta as beta_dist

sys.path.insert(0, str(Path(__file__).resolve().parent))
import common  # noqa: E402  (pins threads and the octree cache)

os.environ.update(common.THREAD_ENV)

SCENES = ["box_sph", "box_plano", "asym", "almond", "olive", "walnut", "row", "box_sph_w2", "box_sph_w10"]
SCANS = ["base", "coarse", "fine", "noise", "noise3", "onepos"]
NL, NZ, NPHI = 90, 91, 181          # leaf inclination bins, beam zenith grid, azimuth grid
TL = (np.arange(NL) + 0.5) * (np.pi / 2) / NL
TZ = np.linspace(0, np.pi / 2, NZ)
PHI = np.linspace(0, np.pi, NPHI)   # |n.d| is symmetric in azimuth
CS = np.round(np.arange(0.0, 1.0001, 0.01), 2)


def _cosgrid():
    # |n.d| for leaf inclination TL, beam zenith TZ, relative azimuth PHI
    return np.abs(np.cos(TL)[:, None, None] * np.cos(TZ)[None, :, None]
                  + np.sin(TL)[:, None, None] * np.sin(TZ)[None, :, None]
                  * np.cos(PHI)[None, None, :])


COS = _cosgrid()                                   # (NL, NZ, NPHI)
AK = COS.mean(axis=2)                              # projection kernel A(theta_L, theta_d)
# P(|n.d| > c | theta_L, theta_d), azimuth uniform: (NL, NZ, len(CS))
PK = np.stack([(COS > c).mean(axis=2) for c in CS], axis=2)


def g_density(mu, nu):
    """Leaf inclination area density on TL bins, Phytograph's beta convention
    (t = 2 thetaL / pi ~ Beta(nu, mu))."""
    edges = np.linspace(0, 1, NL + 1)
    p = np.diff(beta_dist.cdf(edges, nu, mu))
    return p / p.sum()


def zen_index(d):
    """Beam zenith folded to [0, pi/2] (|n.d| is unchanged by d -> -d)."""
    z = np.arccos(np.clip(np.abs(d[:, 2]), 0, 1))
    return np.clip(np.rint(z / (np.pi / 2) * (NZ - 1)).astype(int), 0, NZ - 1)


def c_index(c):
    return np.clip(np.rint(c * 100).astype(int), 0, len(CS) - 1)


def tri_geometry(tri):
    n = np.cross(tri[:, 1] - tri[:, 0], tri[:, 2] - tri[:, 0])
    a = 0.5 * np.linalg.norm(n, axis=1)
    n /= np.maximum(2 * a, 1e-300)[:, None]
    return n, a, tri.mean(axis=1)


def unit(v):
    return v / np.linalg.norm(v, axis=-1, keepdims=True)


def sin_zen(d):
    return np.sqrt(np.clip(1 - d[..., 2] ** 2, 0, 1))


def true_g(leaf_tris, origins):
    n, a, c = tri_geometry(leaf_tris)
    gs = []
    for o in origins:
        d = unit(c - o)
        w = a * sin_zen(d)
        gs.append(np.sum(w * np.abs((n * d).sum(1))) / np.sum(w))
    return float(np.mean(gs))


def methods(n, a, c, sid, origins, steps, lmax, aspect, keep_override=None):
    S = len(origins)
    D = np.stack([unit(c - o) for o in origins], axis=1)        # (T, S, 3) beams at each tri
    R = np.stack([np.linalg.norm(c - o, axis=1) for o in origins], axis=1)
    cosS = np.abs(np.einsum("tj,tsj->ts", n, D))                # |n.d| per scanner
    cut = np.maximum(1.0 / aspect, R * steps[None, :] / lmax)    # meshable cutoff per scanner
    own = np.arange(len(n))
    d_own = D[own, sid]
    w_own = a * sin_zen(d_own)
    out = {}
    out["default"] = float(np.sum(w_own * cosS[own, sid]) / np.sum(w_own))

    def g_eval(wt):
        # mean over scanners of the weighted mean |n.d| their beams see at each triangle
        return float(np.mean([np.sum(wt * sin_zen(D[:, s]) * cosS[:, s])
                              / np.sum(wt * sin_zen(D[:, s])) for s in range(S)]))
    out["pooled"] = g_eval(a)
    keep = cosS[own, sid] > cut[own, sid]                       # not a bridge
    if keep_override is not None:                               # e.g. exact intra-leaf labels
        keep = keep_override
    meshable = cosS > cut
    k = np.maximum(meshable.sum(1), 1)
    wA = np.where(keep, a / k, 0.0)
    out["A"] = g_eval(wA)

    # B: truncated MLE of (mu, nu) on the kept triangles
    th_L = np.arccos(np.clip(np.abs(n[:, 2]), 0, 1))
    li = np.clip((th_L / (np.pi / 2) * NL).astype(int), 0, NL - 1)
    zi = zen_index(d_own)
    ci = c_index(cut[own, sid])
    kk = keep
    wB = w_own[kk] / w_own[kk].sum()

    def nll(x):
        mu, nu = np.exp(x)
        g = g_density(mu, nu)
        Z = np.einsum("l,lt->t", g, PK[:, zi[kk], ci[kk]])      # P(meshable) per triangle
        lg = np.log(np.maximum(g[li[kk]], 1e-300)) - np.log(np.maximum(Z, 1e-300))
        return -np.sum(wB * lg)
    res = minimize(nll, x0=np.log([1.5, 1.5]), method="Nelder-Mead",
                   options=dict(xatol=1e-4, fatol=1e-8, maxiter=2000))
    mu, nu = np.exp(res.x)
    g = g_density(mu, nu)
    out["B_mu"], out["B_nu"] = float(mu), float(nu)

    def g_from_density(gd):
        gs = []
        for s in range(S):
            zs = zen_index(D[:, s])
            w = a * sin_zen(D[:, s])
            gs.append(np.sum(w * (gd @ AK[:, zs])) / np.sum(w))
        return float(np.mean(gs))
    out["B"] = g_from_density(g)

    # C: covered orientations from A, uncovered from B, per triangle position
    #   F_cov(t)  = P(some scanner can mesh it | B)      (Monte Carlo over B's orientations)
    #   E_unc(t,s)= E[|n.d_s| 1(uncovered) | B]
    rng = np.random.default_rng(0)
    M = 3000
    t_s = (np.pi / 2) * beta_dist.rvs(nu, mu, size=M, random_state=rng)
    az = rng.uniform(0, 2 * np.pi, M)
    N = np.column_stack([np.sin(t_s) * np.cos(az), np.sin(t_s) * np.sin(az), np.cos(t_s)])
    sub = rng.choice(len(n), size=min(1500, len(n)), replace=False)
    cosN = np.abs(np.einsum("mj,tsj->tsm", N, D[sub]))          # (t, S, M)
    cov = (cosN > cut[sub][:, :, None]).any(axis=1)              # (t, M)
    F_cov = cov.mean()
    gs = []
    for s in range(S):
        wcov = wA * sin_zen(D[:, s])
        e_cov = np.sum(wcov * cosS[:, s]) / np.sum(wcov)           # E[|n.d| | covered], from A
        e_unc = np.mean(np.where(~cov, cosN[:, s, :], 0.0))       # E[|n.d| 1(uncovered)], B
        gs.append(F_cov * e_cov + e_unc)
    out["C"] = float(np.mean(gs))
    out["F_covered"] = float(F_cov)
    out["bridges_dropped_pct"] = float(100 * a[~keep].sum() / a.sum())
    return out


# ---------------------------------------------------------------------------------
# v2: meshability as a ramp in u = |n.d| x leaf width / spacing (diag_mesh_ramp.py),
# capped by the triangulation's own Lmax and aspect cuts
# ---------------------------------------------------------------------------------
# Piecewise-linear ramp read off the collapsed dev-box curves (2.5, 5, 10 cm leaves;
# base, coarse, fine scans where the Lmax cut did not bind), fixed before scoring.
RAMP_U = np.array([0.0, 0.5, 0.75, 1.0, 1.25, 1.5, 2.0, 3.0, 1e9])
RAMP_M = np.array([0.0, 0.0, 0.08, 0.30, 0.55, 0.75, 0.88, 1.0, 1.0])


def ramp(u):
    return np.interp(u, RAMP_U, RAMP_M)


def estimate_leaf_width(n, a, c, T, sid, origins, face_on=0.8):
    """Leaf width from the scan itself: connected patches (shared vertices) of
    triangles seen nearly face on (|n.d| > face_on) by their own scan; the area-weighted
    median patch area, square-rooted. Face-on leaves are fully meshed and bridges are
    edge-on, so a face-on patch is close to one leaf."""
    from scipy.sparse import coo_matrix
    from scipy.sparse.csgraph import connected_components
    d = unit(c - origins[sid])
    sel = np.flatnonzero(np.abs((n * d).sum(1)) > face_on)
    if len(sel) < 50:
        return float("nan")
    tri = T[sel]
    # triangle-vertex incidence -> triangles sharing a vertex are connected
    rows = np.repeat(np.arange(len(sel)), 3)
    inc = coo_matrix((np.ones(len(rows)), (rows, tri.ravel())))
    adj = (inc @ inc.T).tocsr()
    ncomp, lab = connected_components(adj, directed=False)
    comp_area = np.bincount(lab, weights=a[sel], minlength=ncomp)
    order = np.argsort(comp_area)
    cum = np.cumsum(comp_area[order])
    med = comp_area[order][np.searchsorted(cum, cum[-1] / 2)]
    return float(np.sqrt(med))


def methods_v2(n, a, c, sid, origins, steps, lmax, aspect, w):
    S = len(origins)
    D = np.stack([unit(c - o) for o in origins], axis=1)
    R = np.stack([np.linalg.norm(c - o, axis=1) for o in origins], axis=1)
    sp = R * steps[None, :]
    cosS = np.abs(np.einsum("tj,tsj->ts", n, D))
    hard = np.maximum(1.0 / aspect, sp / lmax)
    m = ramp(cosS * w / sp) * (cosS > hard)                    # P(meshed by scanner s)
    own = np.arange(len(n))
    m_own = m[own, sid]
    msum = m.sum(1)
    COV = 0.2                                                  # "covered": E[# scans] >= 0.2
    keep = (m_own >= 0.05) & (msum >= COV)
    wA = np.where(keep, a / np.maximum(msum, COV), 0.0)
    out = {}

    def g_eval(wt):
        return float(np.mean([np.sum(wt * sin_zen(D[:, s]) * cosS[:, s])
                              / np.sum(wt * sin_zen(D[:, s])) for s in range(S)]))
    out["A2"] = g_eval(wA)
    # B2: soft-truncated MLE on a subsample of kept triangles
    rng = np.random.default_rng(0)
    kk = np.flatnonzero(m_own >= 0.05)
    kk = rng.choice(kk, size=min(4000, len(kk)), replace=False)
    d_own = D[kk, sid[kk]]
    zi = zen_index(d_own)
    th_L = np.arccos(np.clip(np.abs(n[kk, 2]), 0, 1))
    li = np.clip((th_L / (np.pi / 2) * NL).astype(int), 0, NL - 1)
    sp_k, hard_k = sp[kk, sid[kk]], hard[kk, sid[kk]]
    # Q[l, t] = E_phi[ m(|n.d|) | theta_L = l, beam zenith of t ]
    Q = np.empty((NL, len(kk)))
    for j0 in range(0, len(kk), 500):
        j1 = min(j0 + 500, len(kk))
        cg = COS[:, zi[j0:j1], :]                              # (NL, b, NPHI)
        mm = ramp(cg * (w / sp_k[j0:j1])[None, :, None]) * (cg > hard_k[j0:j1][None, :, None])
        Q[:, j0:j1] = mm.mean(axis=2)
    wB = a[kk] * sin_zen(d_own)
    wB = wB / wB.sum()

    def nll(x):
        mu, nu = np.exp(x)
        g = g_density(mu, nu)
        Z = g @ Q
        return -np.sum(wB * (np.log(np.maximum(g[li], 1e-300)) - np.log(np.maximum(Z, 1e-300))))
    res = minimize(nll, x0=np.log([1.5, 1.5]), method="Nelder-Mead",
                   options=dict(xatol=1e-4, fatol=1e-8, maxiter=2000))
    mu, nu = np.exp(res.x)
    g = g_density(mu, nu)
    out["B2_mu"], out["B2_nu"] = float(mu), float(nu)
    gs = []
    for s in range(S):
        zs = zen_index(D[:, s])
        wt = a * sin_zen(D[:, s])
        gs.append(np.sum(wt * (g @ AK[:, zs])) / np.sum(wt))
    out["B2"] = float(np.mean(gs))
    # C2: covered (E[# scans meshing] >= COV) from A2, the rest from B2
    M = 3000
    t_s = (np.pi / 2) * beta_dist.rvs(nu, mu, size=M, random_state=rng)
    az = rng.uniform(0, 2 * np.pi, M)
    N = np.column_stack([np.sin(t_s) * np.cos(az), np.sin(t_s) * np.sin(az), np.cos(t_s)])
    sub = rng.choice(len(n), size=min(1500, len(n)), replace=False)
    cosN = np.abs(np.einsum("mj,tsj->tsm", N, D[sub]))         # (t, S, M)
    mN = ramp(cosN * (w / sp[sub])[:, :, None]) * (cosN > hard[sub][:, :, None])
    cov = mN.sum(axis=1) >= COV
    F_cov = cov.mean()
    gs = []
    for s in range(S):
        wcov = wA * sin_zen(D[:, s])
        e_cov = np.sum(wcov * cosS[:, s]) / np.sum(wcov)
        e_unc = np.mean(np.where(~cov, cosN[:, s, :], 0.0))
        gs.append(F_cov * e_cov + e_unc)
    out["C2"] = float(np.mean(gs))
    out["F_covered2"] = float(F_cov)
    return out


def run(split, scene, scan, lad=False):
    sys.path.insert(0, str(common.BACKEND))
    import main  # noqa: E402
    import run_phytograph as rp
    info = json.loads((common.scene_dir(split, scene, scan) / "scans.json").read_text())
    origins = np.array([s["origin"] for s in info["scans"]])
    steps = np.array([(s["theta_range"][1] - s["theta_range"][0]) / (s["n_theta"] - 1)
                      for s in info["scans"]])
    leaf = np.load(common.SCENES_DIR / split / f"{scene}__geometry.npz")["leaf_tris"]
    gt = true_g(leaf, origins)
    _, entries, grid = rp._request(main, split, scene, scan, common.BASE_VOXEL, "tri")
    est = rp.auto_lmax(main, entries, grid)
    lmax = float(est["lmax"])
    aspect = 4.0                                    # LADComputeRequest default
    r = main._do_helios_computation(main.HeliosTriangulationRequest(
        scans=entries, grid=grid, lmax=lmax, max_aspect_ratio=aspect))
    V, T = np.asarray(r["vertices"]), np.asarray(r["triangles"])
    sid = np.asarray(r["triangle_scan_ids"]).astype(int)
    n, a, c = tri_geometry(V[T])
    out = dict(scene=scene, scan=scan, g_true=gt, lmax_auto=lmax, n_tri=int(len(T)))
    out.update(methods(n, a, c, sid, origins, steps, lmax, aspect))
    truth = json.loads((common.SCENES_DIR / split / f"{scene}__truth.json").read_text())
    out["true_mu"], out["true_nu"] = truth["beta_mu"], truth["beta_nu"]
    w_est = estimate_leaf_width(n, a, c, T, sid, origins)
    out["w_est"] = w_est
    out["w_known"] = truth["geometry"].get("leaf_w", float("nan"))
    for tag, w in (("est", w_est), ("ew", 0.05)):
        if np.isfinite(w):
            v2 = methods_v2(n, a, c, sid, origins, steps, lmax, aspect, w)
            out.update({f"{k}_{tag}": v for k, v in v2.items()})
    if lad:
        for m in ("default", "pooled", "A", "B", "C", "C2_est", "C2_ew"):
            if m not in out:
                continue
            req, _, _ = rp._request(main, split, scene, scan, common.BASE_VOXEL, "beta")
            req.gtheta_spec = main.GThetaOverrideSpec(
                spatial="constant", spec=main.GThetaValueSpec(kind="constant", value=out[m]))
            res = main._do_lad_computation(req)
            out[f"lad_{m}"] = 100 * (res["total_leaf_area"] / truth["leaf_area_in_grid"] - 1)
        req, _, _ = rp._request(main, split, scene, scan, common.BASE_VOXEL, "beta")
        res = main._do_lad_computation(req)
        out["lad_true_beta"] = 100 * (res["total_leaf_area"] / truth["leaf_area_in_grid"] - 1)
    return out


def main_cli():
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--scenes", nargs="*", default=SCENES)
    ap.add_argument("--scans", nargs="*", default=SCANS)
    ap.add_argument("--lad", action="store_true")
    ap.add_argument("--out", default="dev_proto_tri_g.csv")
    args = ap.parse_args()
    rows = []
    for scene in args.scenes:
        for scan in args.scans:
            if not (common.scene_dir("dev", scene, scan) / "beams.npz").exists():
                continue
            o = run("dev", scene, scan, lad=args.lad)
            rows.append(o)
            print({k: (round(v, 3) if isinstance(v, float) else v) for k, v in o.items()},
                  flush=True)
    df = pd.DataFrame(rows)
    MS = ["default", "pooled", "A", "B", "C", "A2_est", "B2_est", "C2_est", "C2_ew"]
    for m in MS:
        if m in df:
            df[f"err_{m}"] = 100 * (df[m] / df.g_true - 1)
    common.RESULTS.mkdir(exist_ok=True)
    df.to_csv(common.RESULTS / args.out, index=False, float_format="%.4g")
    cols = ["scene", "scan", "g_true", "w_est"] + [f"err_{m}" for m in MS if f"err_{m}" in df]
    print(df[cols].round(1).to_string(index=False))


if __name__ == "__main__":
    main_cli()

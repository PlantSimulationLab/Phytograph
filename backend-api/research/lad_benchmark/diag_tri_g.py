"""Why the triangulated G(theta) reads high: a diagnostic on the dev leaf boxes.

For one scene and scan, triangulates the scans through the shipping path
(main._do_helios_computation) over a grid of (Lmax, max_aspect_ratio) and labels every
mesh triangle from the exact geometry: a vertex belongs to the leaf whose square it lies
on (plane distance < 0.1 mm, inside the square), and a triangle is INTRA-leaf when its
three vertices share a leaf, a BRIDGE otherwise. Reports, per setting:

    G_all     area x sin(theta)-weighted mean |n.d| over all mesh triangles (Helios'
              computeGtheta weighting, pooled over the grid)
    G_intra   the same over intra-leaf triangles only
    bridge%   share of mesh area in bridges
    the area share of intra-leaf triangles per |n.d| bin, against the truth

and the truth: every leaf triangle seen from every scanner of the scan, same weighting.

Dev split only. Boxes only (their leaves are known squares).

    venv/bin/python research/lad_benchmark/diag_tri_g.py --scene box_sph --scan base
"""
from __future__ import annotations

import argparse
import json
import os
import sys
from pathlib import Path

import numpy as np
from scipy.spatial import cKDTree

sys.path.insert(0, str(Path(__file__).resolve().parent))
import common  # noqa: E402  (pins threads and the octree cache)

os.environ.update(common.THREAD_ENV)
BINS = np.linspace(0, 1, 11)


def leaf_frames(leaf_tris):
    # scenes._square_leaves stores every leaf's first triangle (q0 q1 q2), then every
    # leaf's second (q0 q2 q3)
    m = len(leaf_tris) // 2
    q0, q1, q2 = leaf_tris[:m, 0], leaf_tris[:m, 1], leaf_tris[:m, 2]
    q3 = leaf_tris[m:, 2]
    c = (q0 + q1 + q2 + q3) / 4
    u, v = q1 - q0, q3 - q0
    n = np.cross(u, v)
    n /= np.linalg.norm(n, axis=1, keepdims=True)
    return c, u, v, n, q0


def vertex_leaf(points, frames, k=12):
    c, u, v, n, q0 = frames
    tree = cKDTree(c)
    _, idx = tree.query(points, k=k)
    out = np.full(len(points), -1)
    best = np.full(len(points), np.inf)
    for j in range(k):
        L = idx[:, j]
        d = points - q0[L]
        pd = np.abs((d * n[L]).sum(1))
        a = (d * u[L]).sum(1) / (u[L] * u[L]).sum(1)
        b = (d * v[L]).sum(1) / (v[L] * v[L]).sum(1)
        ok = (pd < 1e-4) & (a > -1e-3) & (a < 1 + 1e-3) & (b > -1e-3) & (b < 1 + 1e-3) & (pd < best)
        out[ok] = L[ok]
        best[ok] = pd[ok]
    return out


def weighted_g(n, d, a):
    w = a * np.sqrt(np.clip(1 - d[:, 2] ** 2, 0, 1))   # area x sin(theta), as computeGtheta
    return float(np.sum(np.abs((n * d).sum(1)) * w) / np.sum(w)), w


def main_cli():
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--scene", default="box_sph")
    ap.add_argument("--scan", default="base")
    ap.add_argument("--lmax", nargs="*", type=float, default=[0.06, 0.1, 0.2])
    ap.add_argument("--aspect", nargs="*", type=float, default=[4, 10, 1000])
    args = ap.parse_args()
    sys.path.insert(0, str(common.BACKEND))
    import main  # noqa: E402
    import run_phytograph as rp
    from scenes import tri_area, tri_normal
    split = "dev"
    info = json.loads((common.scene_dir(split, args.scene, args.scan) / "scans.json").read_text())
    origins = np.array([s["origin"] for s in info["scans"]])
    leaf = np.load(common.SCENES_DIR / split / f"{args.scene}__geometry.npz")["leaf_tris"]
    frames = leaf_frames(leaf)
    ln, la, lc = tri_normal(leaf), tri_area(leaf), leaf.mean(1)
    tv, tw = [], []
    for o in origins:
        d = lc - o
        d /= np.linalg.norm(d, axis=1, keepdims=True)
        g, w = weighted_g(ln, d, la)
        tv.append(np.abs((ln * d).sum(1)))
        tw.append(w)
    tv, tw = np.concatenate(tv), np.concatenate(tw)
    g_true = float(np.average(tv, weights=tw))
    th = np.histogram(tv, BINS, weights=tw)[0]
    print(f"{args.scene} {args.scan}: true G {g_true:.3f}")
    print("  |n.d| bins           " + " ".join(f"{b:.1f}" for b in BINS[:-1]))
    print("  truth area share     " + " ".join(f"{x:.2f}" for x in th / th.sum()))
    _, entries, grid = rp._request(main, split, args.scene, args.scan, 0.5, "tri")
    for lmax in args.lmax:
        for asp in args.aspect:
            r = main._do_helios_computation(main.HeliosTriangulationRequest(
                scans=entries, grid=grid, lmax=lmax, max_aspect_ratio=asp))
            V, T = np.asarray(r["vertices"]), np.asarray(r["triangles"])
            sid = np.asarray(r["triangle_scan_ids"])
            tri = V[T]
            n, a, c = tri_normal(tri), tri_area(tri), tri.mean(1)
            d = c - origins[sid]
            d /= np.linalg.norm(d, axis=1, keepdims=True)
            vl = vertex_leaf(V, frames)[T]
            intra = (vl[:, 0] >= 0) & (vl[:, 0] == vl[:, 1]) & (vl[:, 1] == vl[:, 2])
            g_all, w = weighted_g(n, d, a)
            g_in, _ = weighted_g(n[intra], d[intra], a[intra])
            mh = np.histogram(np.abs((n[intra] * d[intra]).sum(1)), BINS, weights=w[intra])[0]
            print(f"  Lmax {lmax:<5} aspect {asp:<6g} G_all {g_all:.3f}  G_intra {g_in:.3f}  "
                  f"bridge {100 * a[~intra].sum() / a.sum():4.1f}% of area   intra share "
                  + " ".join(f"{x:.2f}" for x in mh / max(mh.sum(), 1e-12)))


if __name__ == "__main__":
    main_cli()

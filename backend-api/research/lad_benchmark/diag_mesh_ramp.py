"""Is a leaf's chance of being triangulated a function of |n.d| x leaf width / spacing?

Cross-scan check on dev leaf boxes (2.5, 5 and 10 cm leaves; base, coarse, fine scans).
For a triangle meshed by scan A, scan B "also meshed it" when one of B's triangles lies
within 2.5 B-spacings of its centroid, on its plane (< 3 mm) and with a parallel normal
(|n.n'| > 0.9). The match rate is binned on u = |n.d_B| x w / spacing_B(range) and divided
by its level at large u (3 < u < 6), which removes occlusion: whether B can see the patch
at all does not depend on the patch's orientation. If meshability depends only on u, the
curves for every leaf size and resolution coincide.

    venv/bin/python research/lad_benchmark/diag_mesh_ramp.py
"""
from __future__ import annotations

import json
import os
import sys
from pathlib import Path

import numpy as np
from scipy.spatial import cKDTree

sys.path.insert(0, str(Path(__file__).resolve().parent))
import common  # noqa: E402

os.environ.update(common.THREAD_ENV)
EDGES = np.array([0, .25, .5, .75, 1, 1.25, 1.5, 1.75, 2, 2.5, 3, 6])
CASES = [("box_sph_w2", 0.025), ("box_sph", 0.05), ("box_sph_w10", 0.10)]


def ramp(scene, scan, w, main, rp):
    from proto_tri_g import tri_geometry, unit
    info = json.loads((common.scene_dir("dev", scene, scan) / "scans.json").read_text())
    O = np.array([s["origin"] for s in info["scans"]])
    steps = np.array([(s["theta_range"][1] - s["theta_range"][0]) / (s["n_theta"] - 1)
                      for s in info["scans"]])
    _, entries, grid = rp._request(main, "dev", scene, scan, 0.5, "tri")
    lmax = rp.auto_lmax(main, entries, grid)["lmax"]
    r = main._do_helios_computation(main.HeliosTriangulationRequest(
        scans=entries, grid=grid, lmax=lmax, max_aspect_ratio=4))
    V, T = np.asarray(r["vertices"]), np.asarray(r["triangles"])
    sid = np.asarray(r["triangle_scan_ids"]).astype(int)
    n, a, c = tri_geometry(V[T])
    rng = np.random.default_rng(0)
    us, hits = [], []
    for A in range(len(O)):
        idxA = np.flatnonzero(sid == A)
        idxA = rng.choice(idxA, min(8000, len(idxA)), replace=False)
        for B in range(len(O)):
            if B == A:
                continue
            inB = np.flatnonzero(sid == B)
            tree = cKDTree(c[inB])
            spB = np.linalg.norm(c[idxA] - O[B], axis=1) * steps[B]
            cosB = np.abs((n[idxA] * unit(c[idxA] - O[B])).sum(1))
            found = np.zeros(len(idxA), bool)
            for j, (p, rad) in enumerate(zip(c[idxA], 2.5 * spB)):
                for k in tree.query_ball_point(p, rad):
                    kk = inB[k]
                    if abs(n[idxA[j]] @ n[kk]) > 0.9 and abs((c[kk] - p) @ n[idxA[j]]) < 0.003:
                        found[j] = True
                        break
            us.append(cosB * w / spB)
            hits.append(found)
    u, h = np.concatenate(us), np.concatenate(hits)
    pl = h[(u > 3) & (u < 6)].mean()
    return [h[(u >= lo) & (u < hi)].mean() / pl if np.any((u >= lo) & (u < hi)) else np.nan
            for lo, hi in zip(EDGES[:-1], EDGES[1:])], pl, lmax


def main_cli():
    sys.path.insert(0, str(common.BACKEND))
    import main  # noqa: E402
    import run_phytograph as rp
    print("u bin:" + "".join(f"{(lo + hi) / 2:6.2f}" for lo, hi in zip(EDGES[:-1], EDGES[1:])))
    for scene, w in CASES:
        for scan in ("coarse", "base", "fine"):
            m, pl, lmax = ramp(scene, scan, w, main, rp)
            print(f"{scene:12s} {scan:6s} w={w:<5} plateau {pl:.2f} lmax {lmax:.3f}: "
                  + "".join(f"{x:6.2f}" for x in m), flush=True)


if __name__ == "__main__":
    main_cli()

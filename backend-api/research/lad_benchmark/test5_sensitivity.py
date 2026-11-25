"""Test 5 of the triangulated-G review: parameter sensitivity and the bridge rule (dev only).

(i) Model sensitivity: on the app-default mesh, perturb each input of C's meshability
    cutoff max(1/aspect, spacing/Lmax) by x0.7 and x1.3 (Lmax, aspect, angular step),
    leaving the mesh unchanged. Tests how wrong the meshability model may be.
(ii) Settings sensitivity: re-triangulate with Lmax x0.7 / x1.3 and max_aspect_ratio
    2.8 / 5.2 (4 x 0.7, 4 x 1.3), the model using the same values. Tests robustness to
    the triangulation settings a user picks.
(iii) Bridge rule (boxes only): area-weighted cross-tabulation of C's keep rule (triangle
    meshable from its own scan) against exact intra-leaf / bridge labels (diag_tri_g), and
    C with the exact labels in place of the rule.

Reports scene-level G error of C (and B) against the true G, as proto_tri_g.py does.

    venv/bin/python research/lad_benchmark/test5_sensitivity.py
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
from diag_tri_g import vertex_leaf  # noqa: E402
from proto_tri_g import methods, tri_geometry, true_g, unit  # noqa: E402

os.environ.update(common.THREAD_ENV)
SCENES = ["box_sph", "box_plano", "asym", "almond", "walnut", "row"]
BOXES = {"box_sph", "box_plano", "asym"}
SCANS = ["base", "coarse"]


def leaf_frames_blocks(leaf, meta):
    """Leaf square frames for a (multi-block) leaf box: each block stores its leaves'
    first triangles, then their second (scenes.build_box / _square_leaves)."""
    w = meta["leaf_w"]
    cs, us, vs, ns, q0s = [], [], [], [], []
    i = 0
    for blk in meta["blocks"]:
        lo, hi, lad = np.asarray(blk[0]), np.asarray(blk[1]), blk[2]
        m = int(round(lad * np.prod(hi - lo) / w ** 2))
        A, B = leaf[i:i + m], leaf[i + m:i + 2 * m]
        i += 2 * m
        q0, q1, q3 = A[:, 0], A[:, 1], B[:, 2]
        u, v = q1 - q0, q3 - q0
        n = np.cross(u, v)
        n /= np.linalg.norm(n, axis=1, keepdims=True)
        cs.append((q0 + A[:, 1] + A[:, 2] + q3) / 4)
        us.append(u), vs.append(v), ns.append(n), q0s.append(q0)
    assert i == len(leaf), "block bookkeeping does not cover the leaves"
    return tuple(np.concatenate(x) for x in (cs, us, vs, ns, q0s))


def mesh(main, rp, scene, scan, lmax=None, aspect=4.0):
    _, entries, grid = rp._request(main, "dev", scene, scan, common.BASE_VOXEL, "tri")
    auto = float(rp.auto_lmax(main, entries, grid)["lmax"])
    lm = auto if lmax is None else lmax
    r = main._do_helios_computation(main.HeliosTriangulationRequest(
        scans=entries, grid=grid, lmax=lm, max_aspect_ratio=aspect))
    V, T = np.asarray(r["vertices"]), np.asarray(r["triangles"])
    return V, T, np.asarray(r["triangle_scan_ids"]).astype(int), auto


def main_cli():
    sys.path.insert(0, str(common.BACKEND))
    import main  # noqa: E402
    import run_phytograph as rp
    rows = []
    for scene in SCENES:
        geo = np.load(common.SCENES_DIR / "dev" / f"{scene}__geometry.npz")
        meta = json.loads((common.SCENES_DIR / "dev" / f"{scene}__truth.json").read_text())
        for scan in SCANS:
            info = json.loads((common.scene_dir("dev", scene, scan) / "scans.json").read_text())
            O = np.array([s["origin"] for s in info["scans"]])
            steps = np.array([(s["theta_range"][1] - s["theta_range"][0]) / (s["n_theta"] - 1)
                              for s in info["scans"]])
            gt = true_g(geo["leaf_tris"], O)
            V, T, sid, auto = mesh(main, rp, scene, scan)
            n, a, c = tri_geometry(V[T])

            def rec(kind, factor, out, lmax_used, aspect_used, **extra):
                rows.append(dict(scene=scene, scan=scan, kind=kind, factor=factor,
                                 lmax=lmax_used, aspect=aspect_used, g_true=gt,
                                 err_C=100 * (out["C"] / gt - 1), err_B=100 * (out["B"] / gt - 1),
                                 err_default=100 * (out["default"] / gt - 1),
                                 bridges_dropped_pct=out["bridges_dropped_pct"], **extra))
            base = methods(n, a, c, sid, O, steps, auto, 4.0)
            rec("baseline", 1.0, base, auto, 4.0)
            # (i) model inputs perturbed, mesh fixed
            for f in (0.7, 1.3):
                rec("model_lmax", f, methods(n, a, c, sid, O, steps, auto * f, 4.0), auto, 4.0)
                rec("model_aspect", f, methods(n, a, c, sid, O, steps, auto, 4.0 * f), auto, 4.0)
                rec("model_steps", f, methods(n, a, c, sid, O, steps * f, auto, 4.0), auto, 4.0)
            # (ii) triangulation settings perturbed, model consistent
            for f in (0.7, 1.3):
                V2, T2, s2, _ = mesh(main, rp, scene, scan, lmax=auto * f)
                n2, a2, c2 = tri_geometry(V2[T2])
                rec("tri_lmax", f, methods(n2, a2, c2, s2, O, steps, auto * f, 4.0), auto * f, 4.0)
                V3, T3, s3, _ = mesh(main, rp, scene, scan, aspect=4.0 * f)
                n3, a3, c3 = tri_geometry(V3[T3])
                rec("tri_aspect", f, methods(n3, a3, c3, s3, O, steps, auto, 4.0 * f), auto, 4.0 * f)
            # (iii) the bridge rule against exact labels
            if scene in BOXES:
                fr = leaf_frames_blocks(geo["leaf_tris"], meta["geometry"])
                vl = vertex_leaf(V, fr)[T]
                intra = (vl[:, 0] >= 0) & (vl[:, 0] == vl[:, 1]) & (vl[:, 1] == vl[:, 2])
                cos_own = np.abs((n * unit(c - O[sid])).sum(1))
                cut_own = np.maximum(0.25, np.linalg.norm(c - O[sid], axis=1) * steps[sid] / auto)
                keep = cos_own > cut_own
                A_ = a.sum()
                xt = dict(kept_intra=a[keep & intra].sum() / A_, kept_bridge=a[keep & ~intra].sum() / A_,
                          dropped_intra=a[~keep & intra].sum() / A_, dropped_bridge=a[~keep & ~intra].sum() / A_)
                bridge_area = a[~intra].sum()
                xt["bridge_recall"] = a[~keep & ~intra].sum() / max(bridge_area, 1e-12)
                xt["drop_precision"] = a[~keep & ~intra].sum() / max(a[~keep].sum(), 1e-12)
                rec("oracle_bridges", 1.0, methods(n, a, c, sid, O, steps, auto, 4.0,
                                                   keep_override=intra), auto, 4.0, **xt)
            print(scene, scan, "done", flush=True)
    df = pd.DataFrame(rows)
    df.to_csv(common.RESULTS / "dev_test5_sensitivity.csv", index=False, float_format="%.4g")
    pd.set_option("display.width", 220)
    print(df[["scene", "scan", "kind", "factor", "err_C", "err_B", "err_default"]].round(1).to_string(index=False))


if __name__ == "__main__":
    main_cli()

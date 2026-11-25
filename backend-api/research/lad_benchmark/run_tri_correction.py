"""Triangulated-G estimators, run through the BACKEND (dev split, and once on test).

Runs the app's LAD request on each case with each `gtheta_estimator` (lad_tri_gtheta.py):
Helios's own-beam G (`default`), the LIAD-based G and its dev variants (`liad`,
`liad_layer` one distribution per layer, `liad_all` no bridge rule), the experimental fit
(`corrected`), plus the true-angle (beta) run, and scores:

* per-voxel G against the true per-voxel G (the voxel's leaf triangles by centroid, mean
  over scanners of the area-weighted |n.d| for the beam to the voxel center, as in
  proto_voxel.py): leaf-area-weighted median and 5th/95th percentiles. THIS is the judged
  quantity (README, "Revised C");
* LAD totals of each real inversion against the truth (reported, not judged);
* the correction's own report: flagged voxels, layer fallbacks, fits at a bound.

Settings come from the frozen spec. --force-fallback and --force-bounds patch the module's
constants in this process to make the fallback and the bounds fire.

Each case runs in its own process and appends its rows to the CSV as it finishes.

    venv/bin/python research/lad_benchmark/run_tri_correction.py --set test6
    venv/bin/python research/lad_benchmark/run_tri_correction.py --case box_sph,base,0.5
"""
from __future__ import annotations

import argparse
import json
import os
import subprocess
import sys
from pathlib import Path

import numpy as np
import pandas as pd

sys.path.insert(0, str(Path(__file__).resolve().parent))
import common  # noqa: E402  (pins threads and the octree cache)

os.environ.update(common.THREAD_ENV)

PLANTS = ("almond", "olive", "walnut", "row")
SETS = {
    # backend vs prototype C_layer on cases proto_voxel.py scored (test 1, 4)
    "repro": [(s, "base", 0.5, "tri") for s in ("box_sph", "box_plano", "asym", "almond", "walnut")]
    + [("box_sph_ground", "base", 0.5, "tri"), ("box_layers", "base", 0.5, "tri")],
    # test 6: multi-return scans, fine scans, range noise
    "test6": [(s, c, 0.5, "tri") for s in ("box_sph", "box_plano", "asym", "almond", "walnut", "row")
              for c in ("multi", "multiwide", "fine", "noise3", "noise")],
    # test 7: dense canopies, all four positions and a lopsided two or one
    "test7": [(s, c, 0.5, "tri") for s in ("box_sph_dense", "box_plano_dense")
              for c in ("base", "twopos", "onepos")],
    # leaf-only: wood with and without its classification; a ground plane, unclassified
    "mixed": [("almond_wood", "base", 0.5, "tri"), ("almond_wood", "base", 0.5, "nowood_tri"),
              ("box_sph_ground", "base", 0.5, "tri"), ("box_sph_ground", "base", 0.25, "tri")],
    # make the fallback and the bounds fire
    "force": [("box_sph", "base", 0.5, "tri:force_fallback"), ("box_plano", "base", 0.5, "tri:force_bounds"),
              ("almond", "base", 0.25, "tri")],
}
_LIAD_SCENES = ("box_sph", "box_plano", "asym", "almond", "olive", "walnut", "row")
SETS["liad"] = (
    [(s, c, 0.5, "tri") for s in _LIAD_SCENES for c in ("base", "coarse", "onepos")]
    + [(s, c, 0.5, "tri") for s in ("box_sph_w2", "box_sph_w10") for c in ("base", "coarse", "fine")]
    + [(s, c, 0.5, "tri") for s in ("box_sph", "box_plano", "almond")
       for c in ("fine", "noise3", "noise", "multi", "multiwide")]
    + SETS["test7"] + SETS["mixed"]
    + [("box_plano_under", "base", 0.5, "tri"), ("box_plano_far30", "tls04", 0.5, "tri"),
       ("box_erect", "base", 0.5, "tri"), ("box_azim_face", "onepos", 0.5, "tri"),
       ("box_azim_edge", "onepos", 0.5, "tri"), ("box_layers", "base", 0.5, "tri"),
       ("almond", "base", 0.25, "tri")])
METHODS = {"default": ("own_beam", {}), "liad": ("liad", {}),
           "liad_layer": ("liad", {"LIAD_PER_VOXEL": False}),
           "liad_all": ("liad", {"LIAD_BRIDGE_RULE": False}),
           "liad_eq": ("liad", {"LIAD_SCANNER_WEIGHTS": False}),
           "corrected": ("fit", {})}
# The ONE test-split run (frozen 2026-11-25, README "LIAD-based G"): every test scene and scan.
SETS["test_split"] = ([(s, c, 0.5, "tri") for s in _LIAD_SCENES
                       for c in ("base", "coarse", "fine", "multi", "multiwide", "noise", "onepos")]
                      + [("almond_wood", "base", 0.5, "tri")])
SETS["liad_weights"] = SETS["liad"]
SET_METHODS = {"liad": ("default", "liad", "liad_layer", "liad_all", "corrected"),
               "test_split": ("default", "liad", "corrected"),
               "liad_weights": ("default", "liad", "liad_eq")}
CSV = {k: common.RESULTS / (f"dev_tri_correction_{k}.csv" if k != "test_split"
                            else "test_tri_gtheta_estimators.csv") for k in SETS}


def true_voxel_g(split, scene, info, voxel):
    from proto_tri_g import tri_geometry, unit
    g = common.Grid(tuple(info["grid_lo"]), tuple(info["grid_size"]))
    nx, ny, nz = g.dims(voxel)
    lo = np.asarray(g.lo)
    O = np.array([s["origin"] for s in info["scans"]])
    leaf = np.load(common.SCENES_DIR / split / f"{scene}__geometry.npz")["leaf_tris"]
    ln, la = tri_geometry(leaf)[:2]
    lc = leaf.mean(1)
    ijk = np.floor((lc - lo) / voxel).astype(int)
    inn = np.all((ijk >= 0) & (ijk < [nx, ny, nz]), axis=1)
    vid = np.ravel_multi_index(ijk[inn].T, (nx, ny, nz))
    ln, la = ln[inn], la[inn]
    N = nx * ny * nz
    vc = lo + (np.stack(np.unravel_index(np.arange(N), (nx, ny, nz)), 1) + 0.5) * voxel
    den = np.bincount(vid, weights=la, minlength=N)
    num = np.zeros((N, len(O)))
    for s, o in enumerate(O):
        d = unit(vc[vid] - o)
        num[:, s] = np.bincount(vid, weights=la * np.abs((ln * d).sum(1)), minlength=N)
    gt = np.full(N, np.nan)
    has = den > 0
    gt[has] = (num[has] / den[has, None]).mean(1)
    return gt, (nx, ny, nz), lo


def cell_array(res, key, shape, lo, voxel, fill=np.nan):
    out = np.full(int(np.prod(shape)), fill, dtype=float)
    for c in res["cells"]:
        q = np.floor((np.asarray(c["center"]) - lo) / voxel + 1e-9).astype(int)
        v = c.get(key)
        if v is None:
            continue
        out[np.ravel_multi_index(q, shape)] = float(v)
    return out


def wpct(err, w, q):
    o = np.argsort(err)
    cw = np.cumsum(w[o]) / w.sum()
    return float(err[o][min(np.searchsorted(cw, q), len(err) - 1)])


def run_case(scene, scan, voxel, config, split="dev", methods=("default", "corrected")):
    sys.path.insert(0, str(common.BACKEND))
    import lad_tri_gtheta
    import main  # noqa: E402
    import run_phytograph as rp
    rp.VARIANT_OF.setdefault("nowood_tri", "nowood")
    base_cfg, _, force = config.partition(":")
    if force == "force_fallback":
        lad_tri_gtheta.MIN_LAYER_TRIANGLES = 10 ** 9
    elif force == "force_bounds":
        lad_tri_gtheta.MU_NU_BOUNDS = (0.9, 1.1)
    info = json.loads((common.scene_dir(split, scene, scan) / "scans.json").read_text())
    truth_la = np.load(common.SCENES_DIR / split / f"{scene}__truth.npz")[f"leaf_area_{voxel:g}"]
    true_total = float(truth_la.sum())
    gt, shape, lo = true_voxel_g(split, scene, info, voxel)

    _, entries, grid = rp._request(main, split, scene, scan, voxel, base_cfg)
    lmax = float(rp.auto_lmax(main, entries, grid)["lmax"])
    out = {}
    frozen = {k: getattr(lad_tri_gtheta, k)
              for k in ("LIAD_PER_VOXEL", "LIAD_BRIDGE_RULE", "LIAD_SCANNER_WEIGHTS")}
    for tag in methods:
        est, patch = METHODS[tag]
        for k, v in {**frozen, **patch}.items():
            setattr(lad_tri_gtheta, k, v)
        req, _, _ = rp._request(main, split, scene, scan, voxel, base_cfg, lmax=lmax)
        req.gtheta_estimator = est
        out[tag] = main._do_lad_computation(req)
        if not out[tag].get("success"):
            raise RuntimeError(f"{tag}: {out[tag].get('error')}")
    for k, v in frozen.items():
        setattr(lad_tri_gtheta, k, v)
    reqb, _, _ = rp._request(main, split, scene, scan, voxel, "beta")
    out["beta"] = main._do_lad_computation(reqb)

    tla = truth_la.ravel()
    Vol = voxel ** 3
    rep = (out.get("corrected") or {}).get("gtheta_estimate") or {}
    rows = []
    for tag in (*methods, "beta"):
        res = out[tag]
        G = cell_array(res, "gtheta", shape, lo, voxel)
        hits = cell_array(res, "hit_count", shape, lo, voxel, fill=0)
        lad = cell_array(res, "lad", shape, lo, voxel, fill=0.0)
        under = cell_array(res, "under_sampled", shape, lo, voxel, fill=0.0) > 0
        ev = np.isfinite(gt) & (tla > 0) & (hits > 0) & np.isfinite(G) & (G > 0)
        err = 100 * (G[ev] / gt[ev] - 1)
        w = tla[ev]
        row = dict(scene=scene, scan=scan, voxel=voxel, config=config, method=tag, lmax=lmax,
                   n_vox=int(ev.sum()), true_area_covered=float(w.sum() / true_total),
                   g_err_wmed=wpct(err, w, 0.5) if len(err) else np.nan,
                   g_err_p05=wpct(err, w, 0.05) if len(err) else np.nan,
                   g_err_p95=wpct(err, w, 0.95) if len(err) else np.nan,
                   g_err_med_abs=float(np.median(np.abs(err))) if len(err) else np.nan,
                   lad_total_err=100 * (float(np.where(under, 0, lad).sum()) * Vol / true_total - 1))
        if tag.startswith("liad"):
            r2 = res.get("gtheta_estimate") or {}
            row.update(median_mesh_triangles=r2.get("median_mesh_triangles"),
                       voxels_without_triangles=r2.get("voxels_without_triangles"),
                       layers_flat=r2.get("layers_at_bound"), layers_fallback=r2.get("layers_fallback"))
        if tag == "corrected":
            share = cell_array(res, "gtheta_fitted_share", shape, lo, voxel)
            row.update(
                voxels_flagged=rep.get("voxels_flagged"), voxels_with_returns=rep.get("voxels_with_returns"),
                median_fitted_share=rep.get("median_fitted_share"),
                flagged_area_frac=float(tla[np.nan_to_num(share) > lad_tri_gtheta.FITTED_SHARE_FLAG].sum()
                                        / true_total),
                layers_fitted=rep.get("layers_fitted"), layers_fallback=rep.get("layers_fallback"),
                layers_at_bound=rep.get("layers_at_bound"),
                bridge_area_fraction=rep.get("bridge_area_fraction"),
                wood_excluded=rep.get("triangles_wood_excluded"),
                fits=json.dumps([[f["layer"], f["source"], f["mu"] and round(f["mu"], 3),
                                  f["nu"] and round(f["nu"], 3), f["kept_triangles"]]
                                 for f in rep.get("layers", [])]))
        rows.append(row)
    return rows


def main_cli():
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--set", choices=list(SETS))
    ap.add_argument("--case", help="scene,scan,voxel[,config]; appends to --out")
    ap.add_argument("--out")
    ap.add_argument("--methods", default="default,corrected")
    ap.add_argument("--split", default="dev")
    ap.add_argument("--jobs", type=int, default=2)
    args = ap.parse_args()
    if args.case:
        p = args.case.split(",")
        rows = run_case(p[0], p[1], float(p[2]), p[3] if len(p) > 3 else "tri", split=args.split,
                        methods=tuple(args.methods.split(",")))
        df = pd.DataFrame(rows)
        out = Path(args.out)
        import fcntl
        with open(out.with_suffix(".lock"), "w") as lk:     # parallel cases append safely
            fcntl.flock(lk, fcntl.LOCK_EX)
            df.to_csv(out, mode="a", header=not out.exists(), index=False, float_format="%.4g")
        short = {r["method"]: (round(r["g_err_wmed"], 1), round(r["g_err_p05"], 1),
                               round(r["g_err_p95"], 1), round(r["lad_total_err"], 1)) for r in rows}
        print(args.case, short, flush=True)
        return
    assert __name__ == "__main__"
    cases = SETS[args.set]
    out = CSV[args.set]
    if out.exists():
        out.unlink()
    jobs = max(1, min(args.jobs, 4))
    running = []
    for scene, scan, voxel, cfg in cases:
        if not (common.scene_dir(args.split, scene, scan) / "beams.npz").exists():
            print("missing", scene, scan, flush=True)
            continue
        cmd = [sys.executable, "-u", __file__, "--case", f"{scene},{scan},{voxel},{cfg}",
               "--out", str(out), "--split", args.split,
               "--methods", ",".join(SET_METHODS.get(args.set, ("default", "corrected")))]
        running.append(subprocess.Popen(cmd, env={**os.environ, **common.THREAD_ENV}))
        while len(running) >= jobs:
            running[0].wait()
            running = [r for r in running if r.poll() is None]
    for r in running:
        r.wait()


if __name__ == "__main__":
    main_cli()

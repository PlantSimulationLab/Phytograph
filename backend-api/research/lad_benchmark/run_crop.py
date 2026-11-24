"""Cropped-cloud ablation (Phytograph only): LAD of the middle tree of the `row` scene.

The grid covers the middle pistachio only (x in [-1, 1], y in [-2, 2], z in [0, 4]); the
neighbors' crowns touch it. Three inputs, G from the head-to-head beta:

    full      every return and miss of the scan. Equivalent to cropping in Phytograph,
              which keeps deleted points' coordinates and restores those outside the grid
              to the inversion (docs/docs/concepts/leaf-area-density.md).
    precrop   the cloud as a tree segmented BEFORE import: only returns inside the grid,
              no misses; Backfill Misses then rebuilds every pulse with no return as a miss.
              On multi-return scans the surviving return numbers let the inversion place
              removed returns (LiDARcloud::inferHiddenReturns); a pulse whose only returns
              hit a neighbor in front of the grid comes back as a miss, i.e. transmitted.

Truth: the row scene's leaf area in the voxels of the sub-grid (same 0.5 m lattice).

Usage (from backend-api/):
    venv/bin/python research/lad_benchmark/run_crop.py --split dev
"""
from __future__ import annotations

import argparse
import json
import os
import sys
import time
from pathlib import Path

import numpy as np
import pandas as pd

sys.path.insert(0, str(Path(__file__).resolve().parent))
from common import BACKEND, RESULTS, SCENES_DIR, THREAD_ENV, Grid, run_dir, scene_dir

SUB = Grid((-1.0, -2.0, 0.0), (2.0, 4.0, 4.0))
VOXEL = 0.5
SCANS = ("base", "multi")


def _inputs(split, scan, variant):
    d = scene_dir(split, "row", scan)
    info = json.loads((d / "scans.json").read_text())
    b = np.load(d / "beams.npz")
    out = run_dir("phytograph", split, "row", scan) / f"inputs_crop_{variant}"
    out.mkdir(parents=True, exist_ok=True)
    multi = info["config"]["multi"]
    lo, hi = np.asarray(SUB.lo), np.asarray(SUB.hi)
    paths = []
    for i, _ in enumerate(info["scans"]):
        sel = b["scan"] == i
        if variant == "precrop":
            sel &= ~b["miss"] & np.all((b["xyz"] >= lo) & (b["xyz"] <= hi), axis=1)
        cols = "x y z" + (" is_miss" if variant == "full" else "") + " timestamp" + \
            (" target_index target_count" if multi else "")
        arr = [b["xyz"][sel]]
        fmt = ["%.6f"] * 3
        if variant == "full":
            arr.append(b["miss"][sel, None].astype(float))
            fmt.append("%d")
        arr.append(b["pulse"][sel, None].astype(float))
        fmt.append("%d")
        if multi:
            arr += [b["tidx"][sel, None].astype(float), b["tcount"][sel, None].astype(float)]
            fmt += ["%d", "%d"]
        p = out / f"scan{i}.xyz"
        if not p.exists():
            np.savetxt(p, np.hstack(arr), fmt=" ".join(fmt))
        paths.append((str(p), cols))
    return info, paths


def run(split: str) -> pd.DataFrame:
    os.environ.update(THREAD_ENV)
    sys.path.insert(0, str(BACKEND))
    import main  # noqa: E402
    import run_phytograph as rp
    truth = json.loads((SCENES_DIR / split / "row__truth.json").read_text())
    t = np.load(SCENES_DIR / split / "row__truth.npz")["leaf_area_0.5"]
    g_row = Grid(tuple(truth["grid_lo"]), tuple(truth["grid_size"]))
    o = np.rint((np.asarray(SUB.lo) - np.asarray(g_row.lo)) / VOXEL).astype(int)
    n = SUB.dims(VOXEL)
    t_sub = t[o[0]:o[0] + n[0], o[1]:o[1] + n[1], o[2]:o[2] + n[2]]
    rows = []
    for scan in SCANS:
        for variant in ("full", "precrop"):
            info, paths = _inputs(split, scan, variant)
            multi = info["config"]["multi"]
            entries = []
            backfill = []
            for i, ((path, cols), s) in enumerate(zip(paths, info["scans"])):
                ang = dict(origin=s["origin"], n_theta=s["n_theta"], n_phi=s["n_phi"],
                           theta_min=float(np.degrees(s["theta_range"][0])),
                           theta_max=float(np.degrees(s["theta_range"][1])),
                           phi_min=float(np.degrees(s["phi_range"][0])),
                           phi_max=float(np.degrees(s["phi_range"][1])),
                           return_type="multi" if multi else "single")
                if variant == "precrop":
                    sid = f"ladbench-crop-{split}-{scan}-{i}"
                    if sid not in main._cloud_sessions:
                        bf = rp._gapfill_session(main, path, cols, s, sid)
                        backfill.append({k: v for k, v in bf.items() if not isinstance(v, (list, dict))})
                    entries.append(main.HeliosScanEntry(session_id=sid, **ang))
                else:
                    entries.append(main.HeliosScanEntry(file_path=path, ascii_format=cols, **ang))
            req = main.LADComputeRequest(
                scans=entries,
                grid=main.HeliosGrid(center=list(SUB.center), size=list(SUB.size),
                                     nx=n[0], ny=n[1], nz=n[2]),
                gtheta_spec=main.GThetaOverrideSpec(spatial="constant", spec=main.GThetaValueSpec(
                    kind="beta", beta_mu=truth["beta_mu"], beta_nu=truth["beta_nu"])))
            a = time.perf_counter()
            res = main._do_lad_computation(req)
            assert res.get("success"), res.get("error")
            cells = res["cells"]
            est = np.zeros(n)
            under = np.zeros(n, bool)
            for c in cells:
                ijk = np.floor((np.asarray(c["center"]) - np.asarray(SUB.lo)) / VOXEL).astype(int)
                est[tuple(ijk)] = c["leaf_area"]
                under[tuple(ijk)] = bool(c.get("under_sampled"))
            rows.append(dict(split=split, scan=scan, variant=variant,
                             total_true=float(t_sub.sum()),
                             total_est=float(res["total_leaf_area"]),
                             total_err_pct=100 * (res["total_leaf_area"] / t_sub.sum() - 1),
                             total_all_err_pct=100 * (est.sum() / t_sub.sum() - 1),
                             n_under=int(under.sum()),
                             cropped_stats=json.dumps(res.get("cropped_returns")),
                             warnings=" | ".join(res.get("warnings") or [])[:400],
                             backfill=json.dumps(backfill)[:400],
                             seconds=time.perf_counter() - a))
            print(rows[-1]["scan"], variant, f"{rows[-1]['total_err_pct']:.1f}%", flush=True)
    df = pd.DataFrame(rows)
    RESULTS.mkdir(parents=True, exist_ok=True)
    df.to_csv(RESULTS / f"{split}_crop.csv", index=False, float_format="%.4g")
    return df


def main_cli() -> None:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--split", required=True)
    args = ap.parse_args()
    print(run(args.split).to_string(index=False))


if __name__ == "__main__":
    main_cli()

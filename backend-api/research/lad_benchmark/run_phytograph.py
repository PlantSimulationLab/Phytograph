"""Run Phytograph's LAD inversion on the canonical beams.

Calls ``main._do_lad_computation``, the function behind the app's Compute LAD and
``pg.Backend.lad``, with each scan as a file-path entry (x y z is_miss timestamp
[target_index target_count] [wood_class]). Options are the request defaults except
where a configuration says otherwise:

Ablations (Phytograph only): first_beta (first returns only, on multi-return scans),
nowood_beta (wood scene without its classes), gapfill_beta (no recorded misses: Backfill
Misses rebuilds them from the timestamps, as in the app), fill (tri + LAD-kriging).

    tri    app default: G(theta) per voxel from the scan-grid triangulation, Lmax chosen
           as the app's "auto" does (the backend's Otsu estimate from a first
           triangulation, then the inversion at that Lmax)
    beta   G(theta) from the two-parameter beta fitted to the scene's TRUE leaf angles
           (the same distribution every tool receives in the head-to-head)
    sph    G(theta) from the spherical distribution (the common default assumption)
    fill   tri + LAD-kriging of occluded voxels (ablation)

Per run: <run_dir>/phytograph_<config>_v<voxel>.npz (per-cell arrays) and a JSON in out/.

Usage (from backend-api/):
    venv/bin/python research/lad_benchmark/run_phytograph.py --split dev --jobs 3
"""
from __future__ import annotations

import argparse
import json
import os
import sys
import time
from concurrent.futures import ProcessPoolExecutor, as_completed
from multiprocessing import get_context
from pathlib import Path

import numpy as np

sys.path.insert(0, str(Path(__file__).resolve().parent))
from common import (BACKEND, BASE_VOXEL, MAX_PROCS, OUT, SCAN_CONFIGS, SCENES, SCENES_DIR,
                    THREAD_ENV, VOXEL_SIZES, Grid, diag_matrix, matrix, run_dir,
                    scene_dir)

CONFIGS = ("tri", "beta", "sph")
# Ablations, each on the scans where it means something (see jobs_for)
ABLATION_CONFIGS = ("fill", "first_beta", "nowood_beta", "gapfill_beta")


VARIANT_OF = {"tri": "full", "tri_liad": "full", "beta": "full", "sph": "full", "fill": "full",
              "first_beta": "first", "nowood_beta": "nowood", "gapfill_beta": "hitsonly"}


def export_phyto_inputs(split: str, scene: str, scan: str, variant: str = "full") -> list:
    """One ASCII file per scanner, derived from the canonical beam table.

    variant  full      every row (returns + misses) with every column the scan carries
             first     the first return of each pulse only, as a single-return file
                       (the "first-hit" method a first-echo export forces)
             nowood    full, without the wood_class column (wood split off)
             hitsonly  returns only, no miss rows (misses are then rebuilt by Backfill)
    """
    d = scene_dir(split, scene, scan)
    info = json.loads((d / "scans.json").read_text())
    out = run_dir("phytograph", split, scene, scan) / ("inputs" if variant == "full"
                                                       else f"inputs_{variant}")
    out.mkdir(parents=True, exist_ok=True)
    multi = info["config"]["multi"] and variant != "first"
    wood_scene = SCENES[scene].wood and variant != "nowood"
    with_miss = variant != "hitsonly"
    cols = "x y z" + (" is_miss" if with_miss else "") + " timestamp" \
        + (" target_index target_count" if multi else "") + (" wood_class" if wood_scene else "")
    paths = []
    b = None
    for i, s in enumerate(info["scans"]):
        p = out / f"scan{i}.xyz"
        paths.append((str(p), cols))
        if p.exists():
            continue
        if b is None:
            b = np.load(d / "beams.npz")
        sel = b["scan"] == i
        if variant == "first":
            sel &= (b["tidx"] <= 1)          # first return, or the miss row of an empty pulse
        if variant == "hitsonly":
            sel &= ~b["miss"]
        arr = [b["xyz"][sel]]
        fmt = ["%.6f"] * 3
        if with_miss:
            arr.append(b["miss"][sel, None].astype(float))
            fmt.append("%d")
        arr.append(b["pulse"][sel, None].astype(float))
        fmt.append("%d")
        if multi:
            arr += [b["tidx"][sel, None].astype(float), b["tcount"][sel, None].astype(float)]
            fmt += ["%d", "%d"]
        if wood_scene:
            wc = np.where(b["miss"][sel], 0, np.where(b["wood"][sel], 1, 2))
            arr.append(wc[:, None].astype(float))
            fmt.append("%d")
        tmp = p.with_suffix(".tmp")
        np.savetxt(tmp, np.hstack(arr), fmt=" ".join(fmt))
        tmp.rename(p)
    return paths


def _gapfill_session(main, path, cols, s, sid):
    """Import a hits-only scan as a live session (the app's import path) and run the
    explicit Backfill Misses step on it, as tests/test_lad.py does."""
    import asyncio
    import tempfile
    sys.path.insert(0, str(BACKEND / "tests"))
    from binframe import decode_streamed_json
    resp = main._preview_ascii(path, cols, 20)
    plan = main.ColumnPlan(columns=[main.ColumnPlanEntry(
        index=c.index, role=c.detected_role,
        slug=(c.suggested_slug if c.detected_role == "extra" else None),
        label=(c.suggested_label if c.detected_role == "extra" else None),
        categorical=False) for c in resp.columns], rgb_is_255=False)
    tmp = Path(tempfile.mkdtemp(prefix="ladbench_"))
    las_path, _, _, _, _ = main._source_to_las(main._Path(path), cols, tmp, plan)
    r = main._read_las_into_arrays(las_path)
    sess = main.CloudSession(session_id=sid, source_path=path, ascii_format=cols,
                             column_plan=plan, positions=r.positions, colors=r.colors,
                             intensity=r.intensity, extras=r.extras,
                             extra_dims_meta=r.extra_dims_meta, timestamps=r.timestamps,
                             deleted=np.zeros(len(r.positions), dtype=bool), deleted_history=[],
                             octree_cache_id=None, created_at=0.0)
    with main._cloud_session_lock:
        main._cloud_sessions[sid] = sess
    raster = dict(origin=s["origin"], n_theta=s["n_theta"], n_phi=s["n_phi"],
                  theta_min=float(np.degrees(s["theta_range"][0])),
                  theta_max=float(np.degrees(s["theta_range"][1])),
                  phi_min=float(np.degrees(s["phi_range"][0])),
                  phi_max=float(np.degrees(s["phi_range"][1])))
    bresp = main.backfill_cloud_misses(sid, main.BackfillMissesRequest(**raster), http_request=None)

    async def _collect():
        return b"".join([c if isinstance(c, (bytes, bytearray)) else c.encode()
                         async for c in bresp.body_iterator])
    out = decode_streamed_json(asyncio.run(_collect()))
    if not out.get("success", True):
        raise RuntimeError(f"backfill failed: {out}")
    return out


def _request(main, split, scene, scan, voxel, config, lmax=None, backfill_log=None):
    d = scene_dir(split, scene, scan)
    info = json.loads((d / "scans.json").read_text())
    truth = json.loads((SCENES_DIR / split / f"{scene}__truth.json").read_text())
    g = Grid(tuple(info["grid_lo"]), tuple(info["grid_size"]))
    nx, ny, nz = g.dims(voxel)
    cfg = info["config"]
    variant = VARIANT_OF[config]
    multi = cfg["multi"] and variant != "first"
    entries = []
    for i, ((path, cols), s) in enumerate(zip(export_phyto_inputs(split, scene, scan, variant),
                                              info["scans"])):
        if variant == "hitsonly":
            sid = f"ladbench-{split}-{scene}-{scan}-{i}"
            if sid not in main._cloud_sessions:
                bf = _gapfill_session(main, path, cols, s, sid)
                if backfill_log is not None:
                    backfill_log.append({k: v for k, v in bf.items()
                                         if not isinstance(v, (list, dict))})
            entries.append(main.HeliosScanEntry(
                session_id=sid, origin=s["origin"], n_theta=s["n_theta"], n_phi=s["n_phi"],
                theta_min=float(np.degrees(s["theta_range"][0])),
                theta_max=float(np.degrees(s["theta_range"][1])),
                phi_min=float(np.degrees(s["phi_range"][0])),
                phi_max=float(np.degrees(s["phi_range"][1])),
                return_type="multi" if multi else "single"))
            continue
        entries.append(main.HeliosScanEntry(
            file_path=path, ascii_format=cols, origin=s["origin"],
            n_theta=s["n_theta"], n_phi=s["n_phi"],
            theta_min=float(np.degrees(s["theta_range"][0])),
            theta_max=float(np.degrees(s["theta_range"][1])),
            phi_min=float(np.degrees(s["phi_range"][0])),
            phi_max=float(np.degrees(s["phi_range"][1])),
            return_type="multi" if multi else "single",
            beam_exit_diameter=cfg["exit_diameter"] or None,
            beam_divergence=cfg["divergence_mrad"] or None))
    grid = main.HeliosGrid(center=list(g.center), size=list(g.size), nx=nx, ny=ny, nz=nz)
    kw = {}
    if config.endswith("beta"):
        kw["gtheta_spec"] = main.GThetaOverrideSpec(spatial="constant", spec=main.GThetaValueSpec(
            kind="beta", beta_mu=truth["beta_mu"], beta_nu=truth["beta_nu"]))
    elif config == "sph":
        kw["gtheta_spec"] = main.GThetaOverrideSpec(spatial="constant", spec=main.GThetaValueSpec(
            kind="dewit", dewit="spherical"))
    elif config == "fill":
        kw["fill_occluded"] = True
    # The frozen protocol's "tri" is Helios's per-beam G, the app default when it was run;
    # the default has since become the leaf-angle-distribution G ("tri_liad").
    if config in ("tri", "fill"):
        kw["gtheta_estimator"] = "own_beam"
    elif config == "tri_liad":
        kw["gtheta_estimator"] = "liad"
    if lmax is not None:
        kw["lmax"] = lmax
    return main.LADComputeRequest(scans=entries, grid=grid, **kw), entries, grid


def auto_lmax(main, entries, grid) -> dict:
    """The app's "auto" Lmax: triangulate once at the triangulation default cap and take
    the backend's estimate from the candidate edge lengths."""
    req = main.HeliosTriangulationRequest(scans=entries, grid=grid)
    res = main._do_helios_computation(req)
    if not res.get("success"):
        raise RuntimeError(f"triangulation failed: {res.get('error')}")
    est = dict(res.get("estimate") or {})
    return est


CELL_KEYS = ("lad", "gtheta", "leaf_area", "hit_count", "beam_count", "mean_path_length",
             "path_length_total", "under_sampled", "lad_filled", "lad_solved", "ci_valid",
             "leaf_area_ci_lower", "leaf_area_ci_upper", "lad_std", "wad", "wood_area",
             "pad", "wood_fraction")


def run_one(split: str, scene: str, scan: str, voxel: float, config: str, force=False) -> dict:
    os.environ.update(THREAD_ENV)
    sys.path.insert(0, str(BACKEND))
    rd = run_dir("phytograph", split, scene, scan)
    npz = rd / f"phytograph_{config}_v{voxel:g}.npz"
    js = OUT / "phytograph" / split / f"{scene}__{scan}__{config}__v{voxel:g}.json"
    if npz.exists() and js.exists() and not force:
        return json.loads(js.read_text())
    import main  # noqa: E402  (inside the worker: never fork with libhelios loaded)
    t_in = time.perf_counter()
    export_phyto_inputs(split, scene, scan, VARIANT_OF[config])
    t_export = time.perf_counter() - t_in
    t0 = time.perf_counter()
    est = None
    lmax = None
    backfill = []
    req, entries, grid = _request(main, split, scene, scan, voxel, config, backfill_log=backfill)
    if config in ("tri", "fill"):
        est = auto_lmax(main, entries, grid)
        lmax = est.get("lmax")
        req, entries, grid = _request(main, split, scene, scan, voxel, config, lmax=lmax)
    t1 = time.perf_counter()
    res = main._do_lad_computation(req)
    t2 = time.perf_counter()
    if not res.get("success"):
        raise RuntimeError(f"LAD failed: {res.get('error')}")
    cells = res["cells"]
    arrs = {"center": np.array([c["center"] for c in cells], float)}
    for k in CELL_KEYS:
        arrs[k] = np.array([np.nan if c.get(k) is None else float(c[k]) for c in cells], float)
    rd.mkdir(parents=True, exist_ok=True)
    np.savez_compressed(npz, **arrs)
    summary = {k: v for k, v in res.items() if k != "cells" and not isinstance(v, (list, dict))
               or k in ("warnings", "gtheta_profile")}
    rec = dict(tool="phytograph", split=split, scene=scene, scan=scan, voxel=voxel,
               config=config, lmax_used=lmax, lmax_estimate=est,
               seconds_estimate_triangulation=t1 - t0, seconds_lad=t2 - t1,
               seconds_total=t2 - t0, seconds_export=t_export, n_cells=len(cells),
               backfill=backfill, result=summary)
    js.parent.mkdir(parents=True, exist_ok=True)
    js.write_text(json.dumps(rec, indent=1, default=str))
    return rec


def jobs_for(split, scenes=None, scans=None, configs=CONFIGS):
    out = []
    for s, c in matrix() + diag_matrix(scans or []):
        if (scenes and s not in scenes) or (scans and c not in scans):
            continue
        voxels = VOXEL_SIZES if c == "base" else (BASE_VOXEL,)
        for v in voxels:
            for cfg in configs:
                multi = SCAN_CONFIGS[c].multi
                if cfg == "first_beta" and not multi:
                    continue
                if cfg == "nowood_beta" and not SCENES[s].wood:
                    continue
                if cfg in ("fill", "gapfill_beta") and v != BASE_VOXEL:
                    continue
                out.append((split, s, c, v, cfg))
    return out


def main_cli() -> None:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--split", required=True)
    ap.add_argument("--scenes", nargs="*")
    ap.add_argument("--scans", nargs="*")
    ap.add_argument("--configs", nargs="*", default=list(CONFIGS))
    ap.add_argument("--jobs", type=int, default=2)
    ap.add_argument("--force", action="store_true")
    args = ap.parse_args()
    todo = jobs_for(args.split, args.scenes, args.scans, tuple(args.configs))
    print(f"{len(todo)} Phytograph runs", flush=True)
    # Inputs are shared by every config / voxel size of a scan: write them first, once.
    for key in sorted({(j[0], j[1], j[2], VARIANT_OF[j[4]]) for j in todo}):
        export_phyto_inputs(*key)
    os.environ.update(THREAD_ENV)
    with ProcessPoolExecutor(max_workers=min(args.jobs, MAX_PROCS),
                             mp_context=get_context("spawn")) as ex:
        futs = {ex.submit(run_one, *j, args.force): j for j in todo}
        for f in as_completed(futs):
            j = futs[f]
            try:
                r = f.result()
                print(f"{j[1]:12s} {j[2]:9s} v{j[3]:<4g} {j[4]:5s} total LA="
                      f"{r['result'].get('total_leaf_area', float('nan')):.2f} "
                      f"lmax={r['lmax_used']} {r['seconds_total']:.1f}s", flush=True)
            except Exception as e:
                print(f"{j} FAILED {e!r}", flush=True)


if __name__ == "__main__":
    main_cli()

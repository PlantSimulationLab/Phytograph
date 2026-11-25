"""Build the benchmark scenes, their exact truth, and one canonical beam table per scan.

For each (split, scene):
    <scene>__geometry.npz   leaf / wood triangles, grid
    <scene>__truth.npz      per voxel size: leaf area, wood area, true G per voxel
    <scene>__truth.json     totals, inclination beta fit, grid
For each (split, scene, scan config), in <scene>__<scan>/:
    beams.npz               every recorded return + every pulse that returned nothing
    scans.json              scanner origins and scan grids

The canonical beam table is the single source every tool's input is derived from:

    scan   (int16)   scanner index
    pulse  (int64)   pulse index in its scan grid (Helios timestamp = col * Ntheta + row)
    xyz    (f64,3)   return position; for a miss, a point 1000 m out along the beam
    miss   (bool)    the pulse returned nothing
    tidx   (int8)    return number within the pulse (1-based); 0 for a miss
    tcount (int8)    returns recorded for the pulse; 0 for a miss
    wood   (bool)    the return is on a woody surface

Helios records misses only for pulses whose ray reaches the scene's bounding box; pulses
outside it leave no row at all. They are rebuilt here as misses from the scan grid, since
they are real transmitted beams for voxels at the edge of the grid.

Usage (from backend-api/):
    venv/bin/python research/lad_benchmark/make_scenes.py --split dev --jobs 4
    venv/bin/python research/lad_benchmark/make_scenes.py --split dev --scenes box_sph --scans base
"""
from __future__ import annotations

import argparse
import json
import math
import os
import sys
import time
from concurrent.futures import ProcessPoolExecutor, as_completed
from multiprocessing import get_context
from pathlib import Path

import numpy as np

sys.path.insert(0, str(Path(__file__).resolve().parent))
from common import (MAX_PROCS, MAX_RETURNS, SCAN_CONFIGS, SCENES, SCENES_DIR, SPLIT_SEED,
                    THREAD_ENV, VOXEL_SIZES, Grid, diag_matrix, matrix, scanner_ring, scene_scanners,
                    scene_dir)

MISS_RANGE = 1000.0


def scan_window(origin, grid: Grid, step: float):
    """Zenith / azimuth window (radians, Helios convention: azimuth 0 = +y, 90 deg = +x)
    covering the whole grid, padded by two angular steps."""
    lo, hi = np.asarray(grid.lo), np.asarray(grid.hi)
    corners = np.array([[x, y, z] for x in (lo[0], hi[0]) for y in (lo[1], hi[1])
                        for z in (lo[2], hi[2])]) - np.asarray(origin)
    r = np.linalg.norm(corners, axis=1)
    zen = np.arccos(np.clip(corners[:, 2] / r, -1, 1))
    o = np.asarray(origin)
    if lo[0] < o[0] < hi[0] and lo[1] < o[1] < hi[1]:
        # scanner inside the grid's footprint: the grid surrounds it in azimuth
        pad = 2 * step
        th = (0.0, min(math.pi, zen.max() + pad))
        ph = (0.0, 2 * math.pi - step)
        return th, ph, max(2, int(round(th[1] / step))), max(2, int(round(ph[1] / step)))
    az = np.arctan2(corners[:, 0], corners[:, 1])
    azc = math.atan2(np.mean(np.sin(az)), np.mean(np.cos(az)))
    daz = np.angle(np.exp(1j * (az - azc)))
    pad = 2 * step
    th = (max(0.0, zen.min() - pad), min(math.pi, zen.max() + pad))
    p0 = (azc + daz.min() - pad) % (2 * math.pi)
    ph = (p0, p0 + (daz.max() - daz.min()) + 2 * pad)
    nt = max(2, int(round((th[1] - th[0]) / step)))
    nphi = max(2, int(round((ph[1] - ph[0]) / step)))
    return th, ph, nt, nphi


def grid_directions(th, ph, nt, nphi, pulses):
    """Unit beam direction of scan-grid pulses (pulse = col * nt + row), as the Helios
    synthetic scanner fires them."""
    row = pulses % nt
    col = pulses // nt
    theta = th[0] + row * (th[1] - th[0]) / (nt - 1)
    # The synthetic scanner's head keeps turning while it sweeps a column, so a row's
    # azimuth is advanced by row * dphi / Ntheta (helios-core LiDAR.cpp, direction2rc).
    dphi = (ph[1] - ph[0]) / (nphi - 1)
    phi = ph[0] + col * dphi + row * dphi / nt
    return np.column_stack([np.sin(theta) * np.sin(phi), np.sin(theta) * np.cos(phi),
                            np.cos(theta)])


def build_geometry_and_truth(split: str, scene: str) -> dict:
    from scenes import (area_per_voxel, beta_moments, build_geometry, leaf_inclinations,
                        tri_area, true_g_per_voxel)
    spec = SCENES[scene]
    seed = SPLIT_SEED[split]
    out = SCENES_DIR / split
    out.mkdir(parents=True, exist_ok=True)
    gpath = out / f"{scene}__geometry.npz"
    tpath = out / f"{scene}__truth.npz"
    jpath = out / f"{scene}__truth.json"
    if gpath.exists() and tpath.exists() and jpath.exists():
        return json.loads(jpath.read_text())
    t0 = time.perf_counter()
    geo = build_geometry(spec, seed)
    g = geo.grid
    scanners = scene_scanners(SCENES[scene], g, 4)
    np.savez_compressed(gpath, leaf_tris=geo.leaf_tris, wood_tris=geo.wood_tris,
                        grid_lo=np.asarray(g.lo), grid_size=np.asarray(g.size))
    truth = {}
    for v in VOXEL_SIZES:
        key = f"{v:g}"
        truth[f"leaf_area_{key}"] = area_per_voxel(geo.leaf_tris, g, v)
        truth[f"wood_area_{key}"] = area_per_voxel(geo.wood_tris, g, v)
        truth[f"true_g_{key}"] = true_g_per_voxel(geo.leaf_tris, g, v, scanners)
    np.savez_compressed(tpath, **truth)
    tl, w = leaf_inclinations(geo.leaf_tris)
    mu, nu = beta_moments(tl, w)
    hist, edges = np.histogram(np.degrees(tl), bins=np.arange(0, 91, 10), weights=w)
    la = float(tri_area(geo.leaf_tris).sum())
    meta = dict(scene=scene, split=split, seed=seed, grid_lo=list(g.lo), grid_size=list(g.size),
                leaf_area_total=la,
                leaf_area_in_grid=float(truth[f"leaf_area_{VOXEL_SIZES[0]:g}"].sum()),
                wood_area_total=float(tri_area(geo.wood_tris).sum()),
                n_leaf_tris=int(len(geo.leaf_tris)), n_wood_tris=int(len(geo.wood_tris)),
                mean_lad_over_grid=la / float(np.prod(g.size)),
                beta_mu=mu, beta_nu=nu,
                mean_leaf_inclination_deg=float(np.degrees(np.average(tl, weights=w))),
                inclination_hist_10deg=(hist / hist.sum()).tolist(),
                scanners_ring=scanners, geometry=geo.meta,
                seconds=time.perf_counter() - t0)
    jpath.write_text(json.dumps(meta, indent=1))
    return meta


def scan_scene(split: str, scene: str, scan: str) -> dict:
    os.environ.update(THREAD_ENV)
    from pyhelios import Context, LiDARCloud
    from pyhelios.LiDARCloud import ReturnMode, SingleReturnSelection

    cfg = SCAN_CONFIGS[scan]
    d = scene_dir(split, scene, scan)
    if (d / "beams.npz").exists() and (d / "scans.json").exists():
        return json.loads((d / "scans.json").read_text())
    d.mkdir(parents=True, exist_ok=True)
    meta = build_geometry_and_truth(split, scene)
    geo = np.load(SCENES_DIR / split / f"{scene}__geometry.npz")
    g = Grid(tuple(geo["grid_lo"]), tuple(geo["grid_size"]))
    leaf, wood = geo["leaf_tris"], geo["wood_tris"]
    scanners = scene_scanners(SCENES[scene], g, cfg.n_scanners)
    step = math.radians(cfg.step_deg)
    t0 = time.perf_counter()

    tris = np.concatenate([leaf, wood]) if len(wood) else leaf
    verts = tris.reshape(-1, 3).astype(np.float32)
    faces = np.arange(len(verts), dtype=np.int32).reshape(-1, 3)
    scans = []
    with Context() as ctx:
        uu = ctx.addTrianglesFromArrays(verts, faces)
        is_wood = np.r_[np.zeros(len(leaf), np.int32), np.ones(len(wood), np.int32)]
        ctx.setPrimitiveDataInt(list(uu), "wood", is_wood.tolist())
        with LiDARCloud() as L:
            L.disableMessages()
            for i, o in enumerate(scanners):
                th, ph, nt, nphi = scan_window(o, g, step)
                sid = L.addScan(origin=list(o), Ntheta=nt, theta_range=th, Nphi=nphi,
                                phi_range=ph, exit_diameter=cfg.exit_diameter,
                                beam_divergence=cfg.divergence_mrad * 1e-3,
                                column_format=["wood"], range_noise_stddev=cfg.range_noise)
                L.setScanRecordPartialMisses(sid, False)
                if cfg.multi:
                    # A 5-echo recorder: Helios' MULTI mode ignores maxReturns and wrote up
                    # to 26 returns per pulse here, more than AMAPVox's shot format holds;
                    # the limited mode keeps the nearest MAX_RETURNS (helios-core LiDAR.h).
                    L.setScanReturnMode(sid, ReturnMode.SINGLE)
                    L.setScanMaxReturns(sid, MAX_RETURNS)
                    L.setScanSingleReturnSelection(sid, SingleReturnSelection.FIRST)
                scans.append(dict(origin=list(map(float, o)), n_theta=nt, n_phi=nphi,
                                  theta_range=list(th), phi_range=list(ph)))
            ctx.seedRandomGenerator(12345)
            if cfg.rays_per_pulse > 1:
                L.syntheticScan(ctx, rays_per_pulse=cfg.rays_per_pulse,
                                pulse_distance_threshold=cfg.pulse_distance_threshold,
                                record_misses=True)
            else:
                L.syntheticScan(ctx, record_misses=True)
            xyz, _ = L.getHitsXYZRGBArrays()
            xyz = np.asarray(xyz, np.float64)
            miss = np.asarray(L.getHitMissArray()).astype(bool)
            sid = np.asarray(L.getHitScanIDArray()).astype(np.int16)
            ts = np.rint(np.asarray(L.getHitDataColumnArray("timestamp"))).astype(np.int64)
            tidx = np.asarray(L.getHitDataColumnArray("target_index"))
            tcnt = np.asarray(L.getHitDataColumnArray("target_count"))
            woodcol = np.asarray(L.getHitDataColumnArray("wood", absent_value=0.0))
    t_scan = time.perf_counter() - t0

    # Helios writes misses as returns ~1001 m out with sentinel return indices; a pulse
    # that returned something may also keep a miss row in single mode. Normalize.
    tidx = np.where(miss, 0, np.rint(tidx)).astype(np.int8)
    tcnt = np.where(miss, 0, np.rint(tcnt)).astype(np.int8)
    if not cfg.multi:
        tidx[~miss] = 1
        tcnt[~miss] = 1
    else:
        tidx[~miss] += 1 if (tidx[~miss].min(initial=1) == 0) else 0   # 1-based

    # Rebuild absent pulses, and check the grid formula against the exact single-ray rows.
    add_xyz, add_sid, add_ts = [], [], []
    max_dir_err = 0.0
    for i, s in enumerate(scans):
        nt, nphi = s["n_theta"], s["n_phi"]
        sel = sid == i
        present = np.unique(ts[sel])
        if cfg.rays_per_pulse == 1:
            o = np.asarray(s["origin"])
            dd = xyz[sel] - o
            dd /= np.linalg.norm(dd, axis=1, keepdims=True)
            gd = grid_directions(s["theta_range"], s["phi_range"], nt, nphi, ts[sel])
            max_dir_err = max(max_dir_err, float(np.degrees(np.arccos(
                np.clip((dd * gd).sum(1), -1, 1))).max()))
        absent = np.setdiff1d(np.arange(nt * nphi, dtype=np.int64), present)
        dirs = grid_directions(s["theta_range"], s["phi_range"], nt, nphi, absent)
        add_xyz.append(np.asarray(s["origin"]) + MISS_RANGE * dirs)
        add_sid.append(np.full(len(absent), i, np.int16))
        add_ts.append(absent)
        s["n_pulses"] = nt * nphi
        s["n_rebuilt_misses"] = int(len(absent))
    n_add = sum(len(a) for a in add_ts)
    xyz = np.concatenate([xyz] + add_xyz)
    miss = np.r_[miss, np.ones(n_add, bool)]
    sid = np.r_[sid, np.concatenate(add_sid)]
    ts = np.r_[ts, np.concatenate(add_ts)]
    tidx = np.r_[tidx, np.zeros(n_add, np.int8)]
    tcnt = np.r_[tcnt, np.zeros(n_add, np.int8)]
    woodb = np.r_[np.rint(woodcol) == 1, np.zeros(n_add, bool)] & ~miss

    # Order by scan, pulse, return number.
    order = np.lexsort((tidx, ts, sid))
    xyz, miss, sid, ts, tidx, tcnt, woodb = (a[order] for a in (xyz, miss, sid, ts, tidx, tcnt, woodb))

    # A pulse with a return keeps no miss row (single mode can write both).
    key = sid.astype(np.int64) * (1 << 40) + ts
    uk, inv = np.unique(key, return_inverse=True)
    hit_by_pulse = np.bincount(inv, weights=(~miss).astype(float), minlength=len(uk)) > 0
    drop = miss & hit_by_pulse[inv]
    keep = ~drop
    xyz, miss, sid, ts, tidx, tcnt, woodb = (a[keep] for a in (xyz, miss, sid, ts, tidx, tcnt, woodb))
    # Every pulse appears exactly once as a miss, or as 1..tcount returns.
    uk, inv, cnt = np.unique(sid.astype(np.int64) * (1 << 40) + ts, return_inverse=True,
                             return_counts=True)
    assert len(uk) == sum(s["n_pulses"] for s in scans), "pulse count mismatch"
    assert np.all(cnt[inv][miss] == 1)
    assert cnt.max() <= MAX_RETURNS, f"{cnt.max()} rows in one pulse"

    np.savez_compressed(d / "beams.npz", scan=sid, pulse=ts, xyz=xyz, miss=miss,
                        tidx=tidx, tcount=tcnt, wood=woodb)
    info = dict(scene=scene, scan=scan, split=split, config=cfg.__dict__, scans=scans,
                grid_lo=list(g.lo), grid_size=list(g.size),
                n_rows=int(len(xyz)), n_hits=int((~miss).sum()), n_miss=int(miss.sum()),
                n_pulses=int(len(uk)), n_rebuilt_misses=int(n_add),
                n_dropped_duplicate_miss_rows=int(drop.sum()),
                max_grid_direction_error_deg=max_dir_err,
                seconds_scan=t_scan, seconds_total=time.perf_counter() - t0)
    (d / "scans.json").write_text(json.dumps(info, indent=1))
    return info


def _job(split, scene, scan):
    return scan_scene(split, scene, scan)


def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--split", required=True, choices=list(SPLIT_SEED))
    ap.add_argument("--scenes", nargs="*")
    ap.add_argument("--scans", nargs="*")
    ap.add_argument("--jobs", type=int, default=2)
    args = ap.parse_args()
    jobs = min(args.jobs, MAX_PROCS)
    todo = [(s, c) for s, c in matrix() + diag_matrix(args.scans or [])
            if (not args.scenes or s in args.scenes) and (not args.scans or c in args.scans)]
    # Geometry + truth first, one process per scene, so scan jobs never race on it.
    scenes = sorted({s for s, _ in todo})
    ctx = get_context("spawn")
    os.environ.update(THREAD_ENV)
    with ProcessPoolExecutor(max_workers=jobs, mp_context=ctx) as ex:
        futs = {ex.submit(build_geometry_and_truth, args.split, s): s for s in scenes}
        for f in as_completed(futs):
            m = f.result()
            print(f"truth {m['scene']:12s} LA={m['leaf_area_total']:.2f} m2 "
                  f"(in grid {m['leaf_area_in_grid']:.2f}) grid={m['grid_size']} "
                  f"beta=({m['beta_mu']:.2f},{m['beta_nu']:.2f}) {m['seconds']:.0f}s", flush=True)
    with ProcessPoolExecutor(max_workers=jobs, mp_context=ctx) as ex:
        futs = {ex.submit(_job, args.split, s, c): (s, c) for s, c in todo}
        for f in as_completed(futs):
            s, c = futs[f]
            try:
                m = f.result()
                print(f"scan  {s:12s} {c:9s} pulses={m['n_pulses']:,} hits={m['n_hits']:,} "
                      f"rebuilt={m['n_rebuilt_misses']:,} dir_err={m['max_grid_direction_error_deg']:.2e} "
                      f"{m['seconds_total']:.0f}s", flush=True)
            except Exception as e:  # keep the rest of the matrix going
                print(f"scan  {s:12s} {c:9s} FAILED {e!r}", flush=True)


if __name__ == "__main__":
    main()

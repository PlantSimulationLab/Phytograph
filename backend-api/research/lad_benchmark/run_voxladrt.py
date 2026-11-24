"""Run VoxLAD_RT V1 (Béland, Digital Forest Lab; Zenodo 10.5281/zenodo.21537175) on the
canonical beams.

VoxLAD_RT is MATLAB code that reads RIEGL RXP through a Windows-only reader
(readRXP_mb_binary_class.cpp). That reader's output is a simple binary stream, so this
runner writes the same stream directly from the canonical beam table, then runs the
user-guide steps "File 11" (ray tracing, wooRaytraceTests_mb_v3_binary_split_workers.m
with the wooRaytrace mex) and "File 12" (read_RXP_statistics_compute_LAD_..._pathlenght.m)
unmodified except for documented parameter substitutions made at run time. No VoxLAD_RT
code is committed to this repository.

Binary stream, as the reader writes it: six doubles (bbox xmin ymin zmin xmax ymax zmax),
then per pulse an int32 0 and six doubles (origin, unit direction), followed, when the
pulse's FIRST return lies inside the bbox, by an int32 class (1 leaf, 2 wood/noise) and
three doubles (x y z). The reader keeps only the first return of each pulse, so VoxLAD_RT
is a first-return method whatever the scan recorded.

Conversions (all forced by the input route, none tuned):
* Only pulses that enter the bbox are written. The scanners here stand outside the grid,
  whereas VoxLAD_RT's protocol puts them inside the plot; for a pulse that never enters
  the box its miss branch would trace a line to a clamped point on the box surface.
* A pulse whose first return lies BEFORE the box would be traced as transmitted through
  it. No scene has geometry between the scanners and the grid; the count is recorded.
* Scanner positions are written as RiSCAN-style .RPY files (three header lines, then
  "X x", "Y y", "Z z"), which File 12 reads to compute each voxel's beam zenith for G.
* File 12's leaf-angle table (nine 10-degree bins) is the beta fitted to the true leaf
  angles ("beta", the head-to-head distribution) or its own spherical table ("sph").

The voxel LAD is File 12's: sum over hits of 1/G(theta) divided by the total path length
in the voxel (Béland et al. 2014's contact frequency). File 13's occlusion fill uses a
site-calibrated Poisson factor, clumping curve and LAD cap and drops four voxel layers
above the lowest return (it assumes a forest floor), so it is not run; its 30 m
total-path occlusion threshold is applied at scoring time instead.

Usage (from backend-api/):
    venv/bin/python research/lad_benchmark/run_voxladrt.py --split dev --jobs 3
"""
from __future__ import annotations

import argparse
import json
import re
import shutil
import subprocess
import sys
import time
from concurrent.futures import ThreadPoolExecutor, as_completed
from pathlib import Path

import numpy as np

sys.path.insert(0, str(Path(__file__).resolve().parent))
from common import (BASE_VOXEL, MAX_PROCS, OUT, SCENES, SCENES_DIR, TOOLS, VOXEL_SIZES, Grid,
                    matrix, run_dir, scene_dir, thread_env)

VX = TOOLS / "VoxLAD_RT"
MEX = TOOLS / "voxladrt_build" / "wooRaytrace.mexmaci64"
MATLAB = "/Applications/MATLAB_R2023a.app/bin/matlab"
CONFIGS = ("beta", "sph")
THETA_L_BINS = np.arange(0, 91, 10)


def beta_bins(mu: float, nu: float) -> np.ndarray:
    """Fraction of leaf area per 10-degree inclination bin for Phytograph's beta
    convention (t = 2 thetaL/pi ~ Beta(nu, mu))."""
    from scipy.stats import beta
    t = THETA_L_BINS / 90.0
    p = np.diff(beta.cdf(t, nu, mu))
    return p / p.sum()


def _enter_box(o, d, lo, hi):
    """Slab test: entry parameter t0 and exit t1 of rays o + t d (t >= 0)."""
    with np.errstate(divide="ignore", invalid="ignore"):
        inv = 1.0 / d
        ta = (lo - o) * inv
        tb = (hi - o) * inv
    t0 = np.nanmax(np.minimum(ta, tb), axis=1)
    t1 = np.nanmin(np.maximum(ta, tb), axis=1)
    return np.maximum(t0, 0.0), t1


def export_bins(split: str, scene: str, scan: str, work: Path) -> dict:
    d = scene_dir(split, scene, scan)
    info = json.loads((d / "scans.json").read_text())
    done = work / "export.json"
    if done.exists():
        return json.loads(done.read_text())
    work.mkdir(parents=True, exist_ok=True)
    b = np.load(d / "beams.npz")
    g = Grid(tuple(info["grid_lo"]), tuple(info["grid_size"]))
    lo, hi = np.asarray(g.lo), np.asarray(g.hi)
    key = b["scan"].astype(np.int64) * (1 << 40) + b["pulse"]
    first = np.flatnonzero(np.r_[True, key[1:] != key[:-1]])   # first row of each pulse
    stats = dict(n_pulses=int(len(first)), written=0, entering=0, first_hit_in_box=0,
                 first_hit_before_box=0)
    for i, s in enumerate(info["scans"]):
        o = np.asarray(s["origin"], float)
        rows = first[b["scan"][first] == i]
        xyz = b["xyz"][rows]
        miss = b["miss"][rows]
        wood = b["wood"][rows]
        v = xyz - o
        r = np.linalg.norm(v, axis=1)
        dirs = v / r[:, None]
        t0, t1 = _enter_box(np.broadcast_to(o, dirs.shape), dirs, lo, hi)
        enters = t1 > t0
        inside = (~miss) & np.all((xyz >= lo) & (xyz <= hi), axis=1)
        before = (~miss) & enters & (r < t0)
        keep = enters & ~before
        stats["entering"] += int(enters.sum())
        stats["first_hit_before_box"] += int(before.sum())
        stats["first_hit_in_box"] += int((inside & keep).sum())
        stats["written"] += int(keep.sum())
        # assemble the record stream with numpy (identical bytes to the reader's writes)
        n = int(keep.sum())
        hit = inside[keep]
        pulse_rec = np.zeros(n, dtype=[("e", "<i4"), ("v", "<f8", 6)])
        pulse_rec["v"][:, :3] = o
        pulse_rec["v"][:, 3:] = dirs[keep]
        pt_rec = np.zeros(int(hit.sum()), dtype=[("e", "<i4"), ("v", "<f8", 3)])
        pt_rec["e"] = np.where(wood[keep][hit], 2, 1)
        pt_rec["v"] = xyz[keep][hit]
        pb = pulse_rec.view(np.uint8).reshape(n, -1)            # 52 bytes per pulse
        qb = pt_rec.view(np.uint8).reshape(len(pt_rec), -1)     # 28 bytes per point
        sizes = np.where(hit, 52 + 28, 52)
        buf = np.zeros(int(sizes.sum()), np.uint8)
        offs = np.r_[0, np.cumsum(sizes)[:-1]]
        idx = offs[:, None] + np.arange(52)
        buf[idx.ravel()] = pb.ravel()
        hoff = offs[hit] + 52
        buf[(hoff[:, None] + np.arange(28)).ravel()] = qb.ravel()
        with open(work / f"ScanPos{i + 1}lewos.bin", "wb") as f:
            f.write(np.r_[lo, hi].astype("<f8").tobytes())
            f.write(buf.tobytes())
        with open(work / f"ScanPos{i + 1:03d}.RPY", "w") as f:
            f.write("benchmark scanner position\n\n\n")
            f.write(f"X {o[0]:.6f}\nY {o[1]:.6f}\nZ {o[2]:.6f}\n")
    done.write_text(json.dumps(stats, indent=1))
    return stats


def _sub(text: str, pattern: str, repl: str, count: int = 1) -> str:
    new, n = re.subn(pattern, repl, text, flags=re.M)
    if n != count:
        raise RuntimeError(f"VoxLAD_RT patch {pattern!r} matched {n} times, expected {count}")
    return new


def patch_scripts(work: Path, voxel: float, n_pos: int, gbins: np.ndarray, plot: str) -> None:
    """Write the two driver scripts with the documented parameter substitutions."""
    tr = (VX / "WooRay" / "wooRaytraceTests_mb_v3_binary_split_workers.m").read_text(errors="replace")
    tr = _sub(tr, r"^voxel_size=0\.3;", f"voxel_size={voxel};")
    tr = _sub(tr, r"^path=strcat\('F:.*$", f"path='{work}/';")
    tr = _sub(tr, r"^worker=8;", "worker=999;")
    tr = _sub(tr, r"(case 999 %does not split between workers\s*\n\s*start_pos=1;\s*\n\s*end_pos=)98;",
              rf"\g<1>{n_pos};")
    (work / "vx_trace.m").write_text(tr)
    st = (VX / "read_RXP_statistics_compute_LAD_multidirectional_pathlenght.m").read_text(errors="replace")
    st = _sub(st, r"^end_pos=98;", f"end_pos={n_pos};")
    st = _sub(st, r"^plot='Bartlett'", f"plot='{plot}'")
    st = _sub(st, r"^path_rpy=strcat\('F:.*$", f"path_rpy='{work}/';")
    st = _sub(st, r"^theta_l=deg2rad", "gbench=[" + ", ".join(f"{x:.9f}" for x in gbins)
              + "];\ntheta_l=deg2rad")
    st = _sub(st, r"(if strcmp\(plot,'Bartlett'\)\r?\n(?:.*\n){1,4}?\s*g_height\(1,:\)=)plano;",
              r"\g<1>gbench;")
    st = _sub(st, r"^beep", "")
    (work / "vx_stats.m").write_text(st)
    shutil.copy(VX / "WooRay" / "rayBoxIntersection.m", work / "rayBoxIntersection.m")
    shutil.copy(MEX, work / MEX.name)


def _matlab(work: Path, script: str) -> float:
    t0 = time.perf_counter()
    r = subprocess.run([MATLAB, "-nodisplay", "-nosplash", "-singleCompThread", "-batch",
                        f"cd('{work}'); {script}"], env=thread_env(), capture_output=True,
                       text=True)
    (work / f"{script}.log").write_text(r.stdout + "\n" + r.stderr)
    if r.returncode != 0:
        raise RuntimeError(f"MATLAB {script} failed: {(r.stdout + r.stderr)[-1500:]}")
    return time.perf_counter() - t0


def _read_gap_paths(work: Path, n_pos: int, g: Grid, voxel: float) -> np.ndarray:
    """Total gap path per voxel summed over the scan positions (File 11 output); used to
    know which voxels were probed at all and for the occlusion screen."""
    nx, ny, nz = g.dims(voxel)
    tot = np.zeros((nx, ny, nz))
    for kind in ("gaps", "hits"):
        for p in range(1, n_pos + 1):
            f = work / f"ScanPos{p}lewos.bin_statistics_{kind}.txt"
            a = np.loadtxt(f, skiprows=2 if kind == "gaps" else 0, ndmin=2)
            if a.size == 0:
                if kind == "gaps":   # every written pulse enters the box: never empty
                    raise RuntimeError(f"empty VoxLAD_RT gap statistics: {f}")
                continue
            ijk = np.rint((a[:, :3] - np.asarray(g.lo)) / voxel).astype(int)
            np.add.at(tot, (ijk[:, 0], ijk[:, 1], ijk[:, 2]), a[:, 6])
    return tot


def run_one(split: str, scene: str, scan: str, voxel: float, force=False) -> dict:
    base = run_dir("voxladrt", split, scene, scan) / f"v{voxel:g}"
    js = OUT / "voxladrt" / split / f"{scene}__{scan}__v{voxel:g}.json"
    outs = {c: base / f"voxladrt_{c}.npz" for c in CONFIGS}
    if js.exists() and all(p.exists() for p in outs.values()) and not force:
        return json.loads(js.read_text())
    info = json.loads((scene_dir(split, scene, scan) / "scans.json").read_text())
    truth = json.loads((SCENES_DIR / split / f"{scene}__truth.json").read_text())
    g = Grid(tuple(info["grid_lo"]), tuple(info["grid_size"]))
    n_pos = len(info["scans"])
    trace = base / "trace"
    t_exp = time.perf_counter()
    exp = export_bins(split, scene, scan, trace)
    t_exp = time.perf_counter() - t_exp
    patch_scripts(trace, voxel, n_pos, beta_bins(truth["beta_mu"], truth["beta_nu"]), "Bartlett")
    t_trace = 0.0
    sentinel = trace / "trace_done.json"
    # File 11 opens each position's output files as it starts that position, so after a
    # crash a partial last file exists; only a sentinel written on a clean exit counts.
    if not sentinel.exists() or force:
        t_trace = _matlab(trace, "vx_trace")
        sentinel.write_text(json.dumps(dict(seconds=t_trace)))
    else:
        t_trace = json.loads(sentinel.read_text())["seconds"]
    path_tot = _read_gap_paths(trace, n_pos, g, voxel)
    rec = dict(tool="voxladrt", split=split, scene=scene, scan=scan, voxel=voxel,
               export=exp, seconds_export=t_exp, seconds_trace=t_trace, seconds_stats={})
    for cfg in CONFIGS:
        # spherical uses VoxLAD_RT's own table (the 'spheri' row of File 12)
        gb = beta_bins(truth["beta_mu"], truth["beta_nu"]) if cfg == "beta" else None
        if cfg == "beta":
            patch_scripts(trace, voxel, n_pos, gb, "Bartlett")
        else:
            st = (trace / "vx_stats.m").read_text()
            st = _sub(st, r"^gbench=\[.*\];", "gbench=spheri;")
            (trace / "vx_stats.m").write_text(st)
        t_st = _matlab(trace, "vx_stats")
        rec["seconds_stats"][cfg] = t_st
        lad_file = trace / "Bartlett_5mgrid_LAD_no_zeros.asc"
        a = np.loadtxt(lad_file, ndmin=2)
        nx, ny, nz = g.dims(voxel)
        lad = np.zeros((nx, ny, nz))
        if a.size:
            ijk = np.rint(a[:, :3] / voxel).astype(int)   # File 12 writes box-relative corners
            lad[ijk[:, 0], ijk[:, 1], ijk[:, 2]] = a[:, 6]
        np.savez_compressed(outs[cfg], lad=lad, path_total=path_tot,
                            grid_lo=np.asarray(g.lo), voxel=voxel)
        shutil.copy(lad_file, base / f"LAD_no_zeros_{cfg}.asc")
        shutil.copy(trace / "Bartlett_5mgrid_statistics.asc", base / f"statistics_{cfg}.asc")
    js.parent.mkdir(parents=True, exist_ok=True)
    js.write_text(json.dumps(rec, indent=1))
    return rec


def jobs_for(split, scenes=None, scans=None):
    out = []
    for s, c in matrix():
        if (scenes and s not in scenes) or (scans and c not in scans):
            continue
        for v in (VOXEL_SIZES if c == "base" else (BASE_VOXEL,)):
            out.append((split, s, c, v))
    return out


def main_cli() -> None:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--split", required=True)
    ap.add_argument("--scenes", nargs="*")
    ap.add_argument("--scans", nargs="*")
    ap.add_argument("--voxels", nargs="*", type=float)
    ap.add_argument("--jobs", type=int, default=2)
    ap.add_argument("--force", action="store_true")
    args = ap.parse_args()
    todo = [j for j in jobs_for(args.split, args.scenes, args.scans)
            if not args.voxels or j[3] in args.voxels]
    print(f"{len(todo)} VoxLAD_RT runs", flush=True)
    # one MATLAB per job; the driver is the fourth process at most
    with ThreadPoolExecutor(max_workers=min(args.jobs, MAX_PROCS - 1)) as ex:
        futs = {ex.submit(run_one, *j, args.force): j for j in todo}
        for f in as_completed(futs):
            j = futs[f]
            try:
                r = f.result()
                print(f"{j[1]:12s} {j[2]:9s} v{j[3]:<4g} trace {r['seconds_trace']:.0f}s "
                      f"pulses {r['export']['written']:,}", flush=True)
            except Exception as e:
                print(f"{j} FAILED {e!r}", flush=True)


if __name__ == "__main__":
    main_cli()

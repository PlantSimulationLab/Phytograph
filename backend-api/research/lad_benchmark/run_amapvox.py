"""Run AMAPVox 2.4.2 on the canonical beams.

1. Shot file (AMAPVox's text "SHT" input): one line per pulse,
       xOrigin yOrigin zOrigin xDirection yDirection zDirection nbEchoes r1..r7 c1..c7
   with the pulse's unit direction, the range of each recorded return, and class codes
   (0 everywhere: the leaf-only scenes need none, and AMAPVox has no leaf/wood split).
   A pulse that returned nothing is a row with nbEchoes = 0. Every scanner's pulses go
   in one file, so one voxel space accumulates all positions.
2. Voxelization job (XML in AMAPVox's own schema, written field for field as its
   VoxelizationCfg.writeProcessElements does): the scene grid; laser specification =
   the scan's exit diameter and divergence (0, 0 for the exact single-ray scans, which
   AMAPVox treats as a constant unit beam section); echo weighting = EqualEchoWeight,
   the GUI default ("energy evenly distributed among the hits of a pulse"); default
   output variables. Run headless: java ... org.amapvox.Main cfg.xml --T=1 --TT=1.
3. PAD with the R package's plantAreaDensity() (amapvox_pad.R), package defaults
   (pad.max = 5, pulse.min = 5), for the leaf angle distribution of the configuration:
       beta  the beta fitted to the true leaf angles (parameters swapped into AMAPVox's
             convention, see below)
       sph   spherical
   The primary estimator, fixed before the test set was generated, is
   pad_attenuation_FPL_unbiasedMLE (Pimont et al. 2018's bias-corrected MLE).
   AMAPVox's voxel file gives angleMean in degrees and computeG() expects radians, which
   plantAreaDensity() does not convert; the primary outputs pass the angle in radians
   (amapvox_pad.R), and "beta_asis" keeps the package's own call for comparison.
   "beta_nocap" lifts the pad.max = 5 cap (side variant; the cap binds in dense voxels).

Beta convention: Phytograph draws t = 2 thetaL / pi ~ Beta(nu, mu) (mean nu/(mu+nu));
AMAPVox's dtwoParamBeta uses dbeta(t, mu, nu) (mean mu/(mu+nu)). The same distribution
is therefore passed to AMAPVox as (mu_A, nu_A) = (nu_P, mu_P).

Usage (from backend-api/):
    venv/bin/python research/lad_benchmark/run_amapvox.py --split dev --jobs 2
"""
from __future__ import annotations

import argparse
import json
import os
import subprocess
import sys
import time
from concurrent.futures import ThreadPoolExecutor, as_completed
from pathlib import Path

import numpy as np

sys.path.insert(0, str(Path(__file__).resolve().parent))
from common import (BASE_VOXEL, HERE, MAX_PROCS, OUT, SCENES, SCENES_DIR, TOOLS, VOXEL_SIZES,
                    Grid, matrix, run_dir, scene_dir, thread_env)

JDK = TOOLS / "jdk-21.0.13.1-full.jdk"
AMAPVOX_JAR = TOOLS / "AMAPVox" / "java" / "amapvox.main" / "target" / "AMAPVox-2.4.2.jar"
AMAPVOX_DEPS = TOOLS / "AMAPVox" / "java" / "amapvox.main" / "target" / "dependency"
RLIB = TOOLS / "Rlib"
CONFIGS = ("beta", "sph", "beta_asis", "beta_nocap")
PRIMARY = "pad_attenuation_FPL_unbiasedMLE"


def export_shots(split: str, scene: str, scan: str) -> Path:
    d = scene_dir(split, scene, scan)
    out = run_dir("amapvox", split, scene, scan)
    out.mkdir(parents=True, exist_ok=True)
    p = out / "shots.sht"
    if p.exists():
        return p
    info = json.loads((d / "scans.json").read_text())
    b = np.load(d / "beams.npz")
    origins = np.array([s["origin"] for s in info["scans"]], float)
    scan_i, pulse, xyz, miss = b["scan"].astype(np.int64), b["pulse"], b["xyz"], b["miss"]
    # rows are sorted by (scan, pulse, return); group them into pulses
    key = scan_i * (1 << 40) + pulse
    starts = np.flatnonzero(np.r_[True, key[1:] != key[:-1]])
    counts = np.diff(np.r_[starts, len(key)])
    o = origins[scan_i]
    rng = np.linalg.norm(xyz - o, axis=1)
    first = starts
    dirs = (xyz[first] - o[first]) / rng[first, None]
    n_echo = np.where(miss[first], 0, counts)
    assert n_echo.max() <= 7
    R = np.zeros((len(starts), 7))
    for k in range(int(n_echo.max())):
        has = n_echo > k
        R[has, k] = rng[starts[has] + k]
    C = np.zeros((len(starts), 7), dtype=np.int64)
    tab = np.column_stack([o[first], dirs, n_echo, R, C])
    fmt = ["%.6f"] * 3 + ["%.9f"] * 3 + ["%d"] + ["%.5f"] * 7 + ["%d"] * 7
    tmp = p.with_suffix(".tmp")
    with open(tmp, "w") as f:
        f.write("xOrigin yOrigin zOrigin xDirection yDirection zDirection nbEchoes "
                "r1 r2 r3 r4 r5 r6 r7 c1 c2 c3 c4 c5 c6 c7\n")
        np.savetxt(f, tab, fmt=" ".join(fmt))
    tmp.rename(p)
    (out / "shots.json").write_text(json.dumps(dict(
        n_shots=int(len(starts)), n_empty=int((n_echo == 0).sum()),
        n_echoes=int(n_echo.sum()), max_echoes=int(n_echo.max()))))
    return p


ENABLED_VARS = ["ground_distance", "number_of_echoes", "number_of_shots", "total_length",
                "mean_total_length", "mean_angle", "potential_beam_surface",
                "entering_beam_surface", "intercepted_beam_surface",
                "attenuation_fpl_biased_mle", "attenuation_fpl_bias_correction",
                "attenuation_fpl_unbiased_mle", "weighted_effective_freepath",
                "weighted_freepath", "attenuation_ppl_mle", "dist_laser"]
DISABLED_VARS = ["sd_length", "estimated_transmittance", "exploration_rate"]


def write_cfg(path: Path, shots: Path, vox: Path, grid: Grid, voxel: float, exit_d: float,
              div_rad: float) -> None:
    nx, ny, nz = grid.dims(voxel)
    lo, hi = grid.lo, grid.hi
    ident = "1.0 0.0 0.0 0.0 0.0 1.0 0.0 0.0 0.0 0.0 1.0 0.0 0.0 0.0 0.0 1.0"
    var_xml = "\n".join(
        [f'          <variable name="{v}" enabled="true"/>' for v in ENABLED_VARS]
        + [f'          <variable name="{v}" enabled="false"/>' for v in DISABLED_VARS])
    xml = f"""<?xml version="1.0" encoding="UTF-8"?>
<configuration creation-date="benchmark" build-version="2.4.2">
  <process mode="VOXELIZATION" classname="org.amapvox.voxelisation.VoxelizationCfg">
    <input type="SHT">
      <scans>
        <scan src="{shots}" name="{shots.name}">
          <matrix id="sop">{ident}</matrix>
        </scan>
      </scans>
      <dtm src="" use-vop="false"/>
    </input>
    <output src="{vox}">
      <voxels enabled="true" format="VOXEL" skip-empty-voxel="false" fraction-digits="7">
        <variables>
{var_xml}
        </variables>
      </voxels>
      <pathlength enabled="false" array-max-size="100"/>
    </output>
    <voxelspace min="({lo[0]}, {lo[1]}, {lo[2]})" max="({hi[0]}, {hi[1]}, {hi[2]})" split="({nx}, {ny}, {nz})" resolution="({voxel}, {voxel}, {voxel})" subvoxel="4"/>
    <echo-weights>
      <echo-weight enabled="true" classname="org.amapvox.shot.weight.EqualEchoWeight">
        <parameters/>
      </echo-weight>
    </echo-weights>
    <laser-specification name="benchmark" beam-diameter-at-exit="{exit_d}" beam-divergence="{div_rad}"/>
    <transformation use-pop="false" use-sop="false" use-vop="false">
      <matrix id="pop">{ident}</matrix>
      <matrix id="vop">{ident}</matrix>
    </transformation>
    <filters/>
  </process>
</configuration>
"""
    path.write_text(xml)


def run_one(split: str, scene: str, scan: str, voxel: float, force=False) -> dict:
    """Voxelize once per (scan, voxel); PAD for every leaf-angle configuration."""
    rd = run_dir("amapvox", split, scene, scan)
    js = OUT / "amapvox" / split / f"{scene}__{scan}__v{voxel:g}.json"
    csvs = {c: rd / f"amapvox_{c}_v{voxel:g}.csv" for c in CONFIGS}
    if js.exists() and all(p.exists() for p in csvs.values()) and not force:
        return json.loads(js.read_text())
    info = json.loads((scene_dir(split, scene, scan) / "scans.json").read_text())
    truth = json.loads((SCENES_DIR / split / f"{scene}__truth.json").read_text())
    g = Grid(tuple(info["grid_lo"]), tuple(info["grid_size"]))
    shots = export_shots(split, scene, scan)
    cfgx = rd / f"cfg_v{voxel:g}.xml"
    vox = rd / f"voxels_v{voxel:g}.vox"
    c = info["config"]
    write_cfg(cfgx, shots, vox, g, voxel, float(c["exit_diameter"]),
              float(c["divergence_mrad"]) * 1e-3)
    env = thread_env({"JAVA_HOME": str(JDK)})
    cp = f"{AMAPVOX_JAR}:{AMAPVOX_DEPS}/*"
    old = json.loads(js.read_text()) if js.exists() else {}
    t_vox = old.get("seconds_voxelisation")
    if force or not vox.exists() or t_vox is None:
        t0 = time.perf_counter()
        r = subprocess.run([str(JDK / "bin" / "java"), "-Xms2048m", "-XX:ActiveProcessorCount=1",
                            "-cp", cp, "org.amapvox.Main", str(cfgx), "--T=1", "--TT=1"],
                           env=env, capture_output=True, text=True)
        t_vox = time.perf_counter() - t0
        (rd / f"java_v{voxel:g}.log").write_text(r.stdout + "\n" + r.stderr)
        if r.returncode != 0 or not vox.exists():
            raise RuntimeError(f"AMAPVox failed ({r.returncode}): {r.stderr[-800:]}")
    t_pad = {}
    renv = thread_env({"R_LIBS_USER": str(RLIB)})
    for cfg in CONFIGS:
        args = ["Rscript", str(HERE / "amapvox_pad.R"), str(vox), str(csvs[cfg]),
                "1" if cfg.endswith("_asis") else "0",
                "1e9" if cfg.endswith("_nocap") else "default"]
        if cfg.startswith("beta"):
            # swap into AMAPVox's convention (see module docstring)
            args += ["twoParamBeta", repr(truth["beta_nu"]), repr(truth["beta_mu"])]
        else:
            args += ["spherical"]
        t1 = time.perf_counter()
        rr = subprocess.run(args, env=renv, capture_output=True, text=True)
        t_pad[cfg] = time.perf_counter() - t1
        if rr.returncode != 0:
            raise RuntimeError(f"plantAreaDensity failed: {rr.stderr[-800:]}")
    import re as _re
    log = (rd / f"java_v{voxel:g}.log").read_text() if (rd / f"java_v{voxel:g}.log").exists() else ""
    m = _re.search(r"Shots summary: processed (\d+), discarded (\d+), out (\d+)", log)
    rec_counts = dict(processed=int(m.group(1)), discarded=int(m.group(2)), out=int(m.group(3))) if m else {}
    rec = dict(tool="amapvox", split=split, scene=scene, scan=scan, voxel=voxel,
               java_shot_counts=rec_counts,
               seconds_voxelisation=t_vox, seconds_pad=t_pad,
               shots=json.loads((rd / "shots.json").read_text()))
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
    ap.add_argument("--jobs", type=int, default=2)
    ap.add_argument("--force", action="store_true")
    args = ap.parse_args()
    todo = jobs_for(args.split, args.scenes, args.scans)
    for key in sorted({(j[0], j[1], j[2]) for j in todo}):
        export_shots(*key)
    print(f"{len(todo)} AMAPVox runs", flush=True)
    # The work runs in child processes (one JVM, then one Rscript, per job), so threads
    # drive them: driver + jobs <= MAX_PROCS.
    with ThreadPoolExecutor(max_workers=min(args.jobs, MAX_PROCS - 1)) as ex:
        futs = {ex.submit(run_one, *j, args.force): j for j in todo}
        for f in as_completed(futs):
            j = futs[f]
            try:
                r = f.result()
                print(f"{j[1]:12s} {j[2]:9s} v{j[3]:<4g} vox {r['seconds_voxelisation']:.1f}s",
                      flush=True)
            except Exception as e:
                print(f"{j} FAILED {e!r}", flush=True)


if __name__ == "__main__":
    main_cli()

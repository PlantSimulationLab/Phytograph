"""Compute time of the three tools on identical inputs, one at a time, single-threaded.

For each leaf-only scene, base scan, 0.5 m voxels, with the head-to-head (beta) leaf
angles. Inputs are already converted (the conversion is not timed). Wall time of:

    phytograph_beta   _do_lad_computation with the prescribed G (in-process call)
    phytograph_tri    the app default: auto-Lmax triangulation + inversion
    amapvox           Java voxelisation (JVM start included) + R plantAreaDensity
    voxladrt          MATLAB File 11 ray tracing + File 12 statistics (MATLAB start
                      included, once per step)

The start-up cost of each runtime (JVM, Rscript, MATLAB -batch on an empty command,
Python import of the backend) is measured separately and reported, so it can be
subtracted. Run with nothing else on the machine.

Usage (from backend-api/):
    venv/bin/python research/lad_benchmark/time_tools.py --split test
"""
from __future__ import annotations

import argparse
import json
import os
import subprocess
import sys
import time
from pathlib import Path

import pandas as pd

sys.path.insert(0, str(Path(__file__).resolve().parent))
from common import BACKEND, HERE, RESULTS, SCENES, SCENES_DIR, THREAD_ENV, run_dir, thread_env

LEAF_SCENES = [s for s, spec in SCENES.items() if not spec.wood and not spec.diag]


def _t(cmd, env, cwd=None):
    t0 = time.perf_counter()
    r = subprocess.run(cmd, env=env, cwd=cwd, capture_output=True, text=True)
    if r.returncode != 0:
        raise RuntimeError(f"{cmd[0]} failed: {(r.stdout + r.stderr)[-800:]}")
    return time.perf_counter() - t0


def main_cli() -> None:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--split", required=True)
    ap.add_argument("--scenes", nargs="*", default=LEAF_SCENES)
    args = ap.parse_args()
    os.environ.update(THREAD_ENV)
    import run_amapvox as ra
    import run_voxladrt as rv
    t0 = time.perf_counter()
    sys.path.insert(0, str(BACKEND))
    import main  # noqa: E402
    import run_phytograph as rp
    t_import = time.perf_counter() - t0
    rows = []
    jenv = thread_env({"JAVA_HOME": str(ra.JDK)})
    renv = thread_env({"R_LIBS_USER": str(ra.RLIB)})
    startup = dict(
        python_backend_import=t_import,
        jvm=_t([str(ra.JDK / "bin" / "java"), "-version"], jenv),
        rscript=_t(["Rscript", "-e", "suppressPackageStartupMessages(library(AMAPVox))"], renv),
        matlab=_t([rv.MATLAB, "-nodisplay", "-nosplash", "-singleCompThread", "-batch", "1;"],
                  thread_env()))
    print("startup", {k: round(v, 1) for k, v in startup.items()}, flush=True)
    v = 0.5
    for scene in args.scenes:
        scan = "base"
        truth = json.loads((SCENES_DIR / args.split / f"{scene}__truth.json").read_text())
        rec = dict(split=args.split, scene=scene, scan=scan, voxel=v)
        # Phytograph, prescribed G
        rp.export_phyto_inputs(args.split, scene, scan)
        req, entries, grid = rp._request(main, args.split, scene, scan, v, "beta")
        a = time.perf_counter()
        res = main._do_lad_computation(req)
        rec["phytograph_beta_s"] = time.perf_counter() - a
        assert res["success"]
        # Phytograph, app default
        req, entries, grid = rp._request(main, args.split, scene, scan, v, "tri")
        a = time.perf_counter()
        est = rp.auto_lmax(main, entries, grid)
        req, entries, grid = rp._request(main, args.split, scene, scan, v, "tri",
                                         lmax=est.get("lmax"))
        res = main._do_lad_computation(req)
        rec["phytograph_tri_s"] = time.perf_counter() - a
        rec["n_pulses"] = sum(s["n_theta"] * s["n_phi"] for s in json.loads(
            (SCENES_DIR / args.split / f"{scene}__{scan}" / "scans.json").read_text())["scans"])
        # AMAPVox
        rd = run_dir("amapvox", args.split, scene, scan)
        cfgx = rd / f"cfg_v{v:g}.xml"
        cp = f"{ra.AMAPVOX_JAR}:{ra.AMAPVOX_DEPS}/*"
        rec["amapvox_vox_s"] = _t([str(ra.JDK / "bin" / "java"), "-Xms2048m",
                                   "-XX:ActiveProcessorCount=1", "-cp", cp, "org.amapvox.Main",
                                   str(cfgx), "--T=1", "--TT=1"], jenv)
        tmpcsv = rd / f"timing_pad_v{v:g}.csv"
        rec["amapvox_pad_s"] = _t(["Rscript", str(HERE / "amapvox_pad.R"),
                                   str(rd / f"voxels_v{v:g}.vox"), str(tmpcsv), "0",
                                   "default", "twoParamBeta", repr(truth["beta_nu"]),
                                   repr(truth["beta_mu"])], renv)
        tmpcsv.unlink(missing_ok=True)
        # VoxLAD_RT (rewrites the trace outputs in place; deterministic)
        trace = run_dir("voxladrt", args.split, scene, scan) / f"v{v:g}" / "trace"
        n_pos = len(json.loads((SCENES_DIR / args.split / f"{scene}__{scan}" / "scans.json")
                               .read_text())["scans"])
        rv.patch_scripts(trace, v, n_pos, rv.beta_bins(truth["beta_mu"], truth["beta_nu"]),
                         "Bartlett")
        mat = [rv.MATLAB, "-nodisplay", "-nosplash", "-singleCompThread", "-batch"]
        rec["voxladrt_trace_s"] = _t(mat + [f"cd('{trace}'); vx_trace"], thread_env())
        rec["voxladrt_stats_s"] = _t(mat + [f"cd('{trace}'); vx_stats"], thread_env())
        rows.append(rec)
        print({k: (round(x, 1) if isinstance(x, float) else x) for k, x in rec.items()}, flush=True)
    df = pd.DataFrame(rows)
    df["amapvox_s"] = df["amapvox_vox_s"] + df["amapvox_pad_s"]
    df["voxladrt_s"] = df["voxladrt_trace_s"] + df["voxladrt_stats_s"]
    for k, val in startup.items():
        df[f"startup_{k}_s"] = val
    RESULTS.mkdir(parents=True, exist_ok=True)
    df.to_csv(RESULTS / f"{args.split}_timing.csv", index=False, float_format="%.2f")
    print(df[["scene", "n_pulses", "phytograph_beta_s", "phytograph_tri_s", "amapvox_s",
              "voxladrt_s"]].to_string(index=False, float_format=lambda x: f"{x:.1f}"))


if __name__ == "__main__":
    main_cli()

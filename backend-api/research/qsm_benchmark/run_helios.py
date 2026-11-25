"""QSM benchmark on synthetic Helios trees with exact ground truth.

For each tree made by make_helios_trees.py, each scan setting (hi, lo, hinoisy)
and each input-density configuration, merges the four scans, runs Phytograph's
``main._qsm_pipeline`` (app defaults) and scores the result against the exact
ground truth with ``qsm.validation.report.build_report`` plus volume by
diameter class. One JSON per run goes to out/helios/<variant>/.

``--variant NAME --radius-opts JSON`` overrides ``RadiusCorrectionOptions``
fields (e.g. '{"pipe_strength": 0}') so candidate fixes can be scored on the
synthetic set without touching the Demol hold-out.

Usage (from backend-api/):
    venv/bin/python research/qsm_benchmark/run_helios.py --jobs 4
    venv/bin/python research/qsm_benchmark/summarize_helios.py
"""

from __future__ import annotations

import argparse
import json
import math
import os
import sys
import time
from concurrent.futures import ProcessPoolExecutor, as_completed
from pathlib import Path

import numpy as np

# Keep backend octrees out of the desktop app's cache (research_env.py).
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
from research_env import pin_octree_cache  # noqa: E402
pin_octree_cache("qsm_helios")

HERE = Path(__file__).resolve().parent
BACKEND = HERE.parents[1]
REPO = BACKEND.parent
DATA = REPO / "example-datasets" / "qsm_benchmark" / "helios"
OUT = HERE / "out" / "helios"

SCANS = ("hi", "lo", "hinoisy")
CONFIGS = ("n30", "app", "n120", "full", "vox10", "vox20")
DIAM_EDGES_CM = (0, 1, 2, 5, 10, 20, 1000)


def _thin(points: np.ndarray, config: str) -> np.ndarray:
    sys.path.insert(0, str(HERE))
    from run_demol import APP_MAX_POINTS, random_thin, stride_thin, voxel_thin
    if config == "app":
        return stride_thin(points, APP_MAX_POINTS)
    if config.startswith("r"):
        k, _, sd = config[1:].partition("s")
        return random_thin(points, int(k) * 1000, int(sd or 0))
    if config.startswith("n"):
        return stride_thin(points, int(config[1:]) * 1000)
    if config.startswith("vox"):
        return voxel_thin(points, int(config[3:]) / 1000.0)
    return points


def _volume_by_class(qsm) -> list[float]:
    vols = np.zeros(len(DIAM_EDGES_CM) - 1)
    for c in qsm.cylinders:
        d_cm = 200 * c.radius
        i = np.searchsorted(DIAM_EDGES_CM, d_cm, side="right") - 1
        vols[min(i, len(vols) - 1)] += math.pi * c.radius ** 2 * float(np.linalg.norm(c.end - c.start))
    return vols.tolist()


def _stem_diameter_at(qsm, height: float) -> float:
    """Diameter (m) of the rank-0 cylinder spanning `height` above the lowest point."""
    z0 = min(min(c.start[2], c.end[2]) for c in qsm.cylinders)
    best = None
    for c in qsm.cylinders:
        if c.rank != 0:
            continue
        lo, hi = sorted((c.start[2] - z0, c.end[2] - z0))
        if lo <= height <= hi:
            best = max(best or 0.0, 2 * c.radius)
    return float("nan") if best is None else best


def run_one(tree: str, scan: str, config: str, variant: str, radius_opts: dict,
            out_dir: str, fit_variant: str = "baseline") -> dict:
    sys.path.insert(0, str(BACKEND))
    os.chdir(BACKEND)
    import main  # noqa: E402
    import qsm.radius as qr  # noqa: E402
    from qsm.validation.gt_io import parse_ground_truth  # noqa: E402
    from qsm.validation.report import build_report  # noqa: E402
    sys.path.insert(0, str(HERE))
    import variants  # noqa: E402
    variants.apply(fit_variant)

    gt = parse_ground_truth(DATA / f"{tree}_topology.json")
    radius_opts = dict(radius_opts)
    if radius_opts.get("twig_radius") == "gt":
        # What a user would enter as the species' measured twig radius: the median
        # radius of the ground truth's terminal (childless) cylinders.
        parents = {c.parent_id for c in gt.cylinders}
        radius_opts["twig_radius"] = float(np.median(
            [c.radius for c in gt.cylinders if c.cyl_id not in parents]))
    if radius_opts:
        orig = qr.RadiusCorrectionOptions.__init__

        def patched(self, *a, **k):
            orig(self, *a, **k)
            for kk, vv in radius_opts.items():
                setattr(self, kk, vv)
        qr.RadiusCorrectionOptions.__init__ = patched

    scans = sorted(DATA.glob(f"{tree}__{scan}_cloud_*.xyz"))
    pts = np.vstack([np.loadtxt(p, usecols=(0, 1, 2)) for p in scans])
    n_raw = len(pts)
    pts = _thin(pts, config)
    rec = {"tree": tree, "scan": scan, "config": config, "variant": variant,
           "radius_opts": radius_opts, "fit_variant": fit_variant,
           "git": variants.git_commit(), "n_points_raw": n_raw, "n_points_used": len(pts)}
    t0 = time.perf_counter()
    try:
        recon, m = main._qsm_pipeline(pts, main.QSMBuildRequest(), lambda f, s: None)
        rep = build_report(recon, gt)
        from qsm.metrics import compute_metrics
        gt_m = compute_metrics(gt)
        h_ref = min(1.3, 0.3 * gt_m.tree_height_m)
        rec.update(
            success=True, seconds=time.perf_counter() - t0,
            gt_volume_m3=gt_m.total_woody_volume_m3, recon_volume_m3=m.total_woody_volume_m3,
            gt_length_m=gt_m.total_length_m, recon_length_m=m.total_length_m,
            gt_vol_by_class=_volume_by_class(gt), recon_vol_by_class=_volume_by_class(recon),
            stem_ref_height_m=h_ref,
            gt_stem_diam_m=_stem_diameter_at(gt, h_ref),
            recon_stem_diam_m=_stem_diameter_at(recon, h_ref),
            gt_scaffolds=gt_m.n_scaffolds, recon_scaffolds=m.n_scaffolds,
            centerline_mean_mm=1000 * rep.centerline.mean_sym,
            cov_gt=rep.centerline.cov_gt, cov_recon=rep.centerline.cov_recon,
            radius_relerr_stem=rep.radius.mean_relerr_stem,
            radius_relerr_branch=rep.radius.mean_relerr_branch,
            rmse_radius_mm=1000 * rep.radius.rmse_radius,
            rank_accuracy=rep.rank.overall_accuracy,
            rank_unmatched=rep.rank.unmatched_fraction,
            rank_precision={str(k): v for k, v in rep.rank.precision.items()},
            rank_recall={str(k): v for k, v in rep.rank.recall.items()},
            n_shoots_gt=rep.topometric.n_shoots_gt, n_shoots_recon=rep.topometric.n_shoots_recon,
        )
    except Exception as e:
        rec.update(success=False, seconds=time.perf_counter() - t0, error=repr(e))
    Path(out_dir, f"{tree}__{scan}__{config}.json").write_text(json.dumps(rec))
    return rec


def main_cli() -> None:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--jobs", type=int, default=4)
    ap.add_argument("--trees", nargs="*")
    ap.add_argument("--scans", nargs="*", default=list(SCANS))
    ap.add_argument("--configs", nargs="*", default=list(CONFIGS))
    ap.add_argument("--variant", default="baseline")
    ap.add_argument("--radius-opts", default="{}")
    ap.add_argument("--fit-variant", default="baseline",
                    help="variants.py spec, e.g. gap120+rmad10")
    ap.add_argument("--force", action="store_true")
    args = ap.parse_args()
    radius_opts = json.loads(args.radius_opts)

    trees = sorted(p.stem for p in DATA.glob("*.json") if not p.stem.endswith("_topology"))
    if args.trees:
        trees = [t for t in trees if t in args.trees]
    out_dir = OUT / args.variant
    out_dir.mkdir(parents=True, exist_ok=True)
    jobs = [(t, s, c) for t in trees for s in args.scans for c in args.configs
            if args.force or not (out_dir / f"{t}__{s}__{c}.json").exists()]
    print(f"{len(jobs)} runs, variant={args.variant}", flush=True)
    with ProcessPoolExecutor(max_workers=args.jobs) as ex:
        futs = [ex.submit(run_one, t, s, c, args.variant, radius_opts, str(out_dir),
                          args.fit_variant)
                for t, s, c in jobs]
        for f in as_completed(futs):
            r = f.result()
            if r["success"]:
                print(f"{r['tree']:18s} {r['scan']:7s} {r['config']:6s} "
                      f"vol {100*(r['recon_volume_m3']/r['gt_volume_m3']-1):+6.1f}%  "
                      f"rank acc {r['rank_accuracy']:.2f}  t={r['seconds']:.0f}s", flush=True)
            else:
                print(f"{r['tree']} {r['scan']} {r['config']} FAILED {r['error'][:120]}", flush=True)


if __name__ == "__main__":
    main_cli()

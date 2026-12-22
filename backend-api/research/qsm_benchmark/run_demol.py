"""QSM benchmark on the Demol et al. (2021/2022) destructive-harvest dataset.

Runs Phytograph's QSM pipeline -- the exact function the app calls,
``main._qsm_pipeline``, with ``QSMBuildRequest`` defaults -- on each of the 65
harvested trees and writes one JSON per tree (metrics + cylinders) so the
analysis script can compare against harvested volume and the published TreeQSM
volumes without re-running.

Dataset: Demol, M. et al. (2021). QSMs, point cloud and harvest data from a
destructive forest biomass experiment in Belgium using terrestrial laser
scanning. Zenodo, doi:10.5281/zenodo.4557401 (CC-BY-4.0). Download into
``example-datasets/qsm_benchmark/demol2021/`` (see README.md here).

Configurations:
  ``app``     -- the cloud is stride-thinned to 60 000 points, as the app's Build
                 QSM did until 2026-11-24. Since then every QSM path uses a seeded
                 uniform subsample (backend-api/qsm/thin.py), which is ``r60``;
                 ``app`` keeps its old meaning so earlier results stay comparable.
  ``full``    -- every point (the clouds are 80 k - 930 k points).
  ``n<K>``    -- stride-thinned to K thousand points, e.g. ``n120``.
  ``r<K>[s<S>]`` -- seeded uniform random subsample to K thousand points
                 (seed S, default 0), as phytograph.recipes does, e.g. ``r60s1``.
  ``vox<MM>`` -- voxel-thinned (one point per occupied voxel, the point nearest
                 the voxel centroid) at MM millimetres, e.g. ``vox20``.

Usage (from backend-api/):
    venv/bin/python research/qsm_benchmark/run_demol.py --config app --jobs 6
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
pin_octree_cache("qsm_demol")

HERE = Path(__file__).resolve().parent
BACKEND = HERE.parents[1]
REPO = BACKEND.parent
DATA = REPO / "example-datasets" / "qsm_benchmark" / "demol2021"
CLOUDS = DATA / "clouds" / "pointclouds_clean"
OUT = HERE / "out" / "demol"

# The app's genus presets (src/renderer/lib/twigRadius.ts), mm, for --twig genus.
GENUS_TWIG_MM = {"FEXC": 2.24, "FSYL": 0.92, "LXDC": 0.59, "PSYLA": 3.01, "PSYLB": 3.01}

APP_MAX_POINTS = 60_000  # PointCloudViewer.tsx MAX_QSM_POINTS


def stride_thin(points: np.ndarray, cap: int) -> np.ndarray:
    """Even stride down to at most `cap` points (the app's max_points cap)."""
    n = len(points)
    if n <= cap:
        return points
    step = math.ceil(n / cap)
    return points[::step]


def random_thin(points: np.ndarray, cap: int, seed: int = 0) -> np.ndarray:
    """Seeded uniform subsample to at most `cap` points, in original order --
    the same draw as phytograph.recipes._thin."""
    if len(points) <= cap:
        return points
    keep = np.sort(np.random.default_rng(seed).choice(len(points), size=cap, replace=False))
    return points[keep]


def voxel_thin(points: np.ndarray, voxel: float) -> np.ndarray:
    """One representative point per occupied voxel: the point nearest its
    voxel's centroid (keeps real measured coordinates)."""
    keys = np.floor((points - points.min(axis=0)) / voxel).astype(np.int64)
    _, inv = np.unique(keys, axis=0, return_inverse=True)
    inv = inv.ravel()
    n_vox = inv.max() + 1
    cent = np.zeros((n_vox, 3))
    np.add.at(cent, inv, points)
    cent /= np.bincount(inv, minlength=n_vox)[:, None]
    d = np.linalg.norm(points - cent[inv], axis=1)
    order = np.lexsort((d, inv))
    first = np.ones(len(order), bool)
    first[1:] = inv[order[1:]] != inv[order[:-1]]
    return points[order[first]]


def run_one(cloud_path: str, config: str, out_dir: str, fit_variant: str = "baseline",
            twig: str = "default") -> dict:
    sys.path.insert(0, str(BACKEND))
    os.chdir(BACKEND)
    import main  # noqa: E402  (heavy import, once per worker process)
    sys.path.insert(0, str(HERE))
    import variants  # noqa: E402
    variants.apply(fit_variant)

    name = Path(cloud_path).stem
    pts = np.loadtxt(cloud_path, usecols=(0, 1, 2), dtype=np.float64)
    n_raw = len(pts)
    # Recentre: QSM geometry is translation-invariant and float precision is
    # better near the origin. The base is kept at z = min(z).
    origin = np.array([pts[:, 0].mean(), pts[:, 1].mean(), pts[:, 2].min()])
    pts = pts - origin
    if config == "app":
        pts = stride_thin(pts, APP_MAX_POINTS)
    elif config.startswith("n"):
        pts = stride_thin(pts, int(config[1:]) * 1000)
    elif config.startswith("r"):
        k, _, sd = config[1:].partition("s")
        pts = random_thin(pts, int(k) * 1000, int(sd or 0))
    elif config.startswith("vox"):
        pts = voxel_thin(pts, int(config[3:]) / 1000.0)

    req = main.QSMBuildRequest()
    if twig == "genus":
        req.twig_radius_mm = GENUS_TWIG_MM[name.rstrip("0123456789")]
    t0 = time.perf_counter()
    rec: dict = {"tree": name, "config": config, "fit_variant": fit_variant,
                 "git": variants.git_commit(), "n_points_raw": n_raw,
                 "n_points_used": len(pts), "origin": origin.tolist(),
                 "request": req.model_dump(exclude={"points", "source", "sources"})}
    try:
        qsm, m = main._qsm_pipeline(pts, req, lambda f, msg: None)
        resp = main._qsm_to_response(qsm, m, points_used=len(pts)).model_dump()
        rec.update(success=True, seconds=time.perf_counter() - t0,
                   metrics=resp["metrics"], n_cylinders=resp["n_cylinders"],
                   n_shoots=resp["n_shoots"],
                   topology={k: resp[k] for k in main._QSM_TOPOLOGY_FIELDS},
                   cylinders=[[*c["start"], *c["end"], c["radius"], c["parent_id"],
                               c["shoot_id"], c["rank"],
                               c["surf_cov"] if c["surf_cov"] is not None else -1.0,
                               c["mad"] if c["mad"] is not None else -1.0]
                              for c in resp["cylinders"]],
                   cylinder_columns=["x0", "y0", "z0", "x1", "y1", "z1", "radius",
                                     "parent_id", "shoot_id", "rank", "surf_cov", "mad"])
    except Exception as e:  # record the failure; the analysis reports it
        rec.update(success=False, seconds=time.perf_counter() - t0, error=repr(e))
    Path(out_dir, f"{name}.json").write_text(json.dumps(rec))
    return {k: rec.get(k) for k in ("tree", "success", "seconds", "n_points_used")}


def main_cli() -> None:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--config", default="app",
                    help="app | full | n<K> | vox<MM> (see module docstring)")
    ap.add_argument("--jobs", type=int, default=max(1, (os.cpu_count() or 2) // 2))
    ap.add_argument("--trees", nargs="*", help="subset of tree names, e.g. FEXC1")
    ap.add_argument("--force", action="store_true", help="re-run trees already done")
    ap.add_argument("--fit-variant", default="baseline",
                    help="variants.py spec applied to the QSM options")
    ap.add_argument("--variant", default=None,
                    help="output name: out/demol/<variant>/<config> (default: the fit variant)")
    ap.add_argument("--twig", choices=["default", "genus"], default="default",
                    help="twig radius: the app's default, or the tree's genus preset")
    args = ap.parse_args()

    if not CLOUDS.is_dir():
        sys.exit(f"Dataset not found at {CLOUDS}; see research/qsm_benchmark/README.md")
    out_dir = OUT / (args.variant or args.fit_variant) / args.config
    out_dir.mkdir(parents=True, exist_ok=True)
    clouds = sorted(CLOUDS.glob("*.txt"))
    if args.trees:
        clouds = [c for c in clouds if c.stem in set(args.trees)]
    if not args.force:
        clouds = [c for c in clouds if not (out_dir / f"{c.stem}.json").exists()]
    print(f"{len(clouds)} trees, config={args.config}, jobs={args.jobs}", flush=True)

    with ProcessPoolExecutor(max_workers=args.jobs) as ex:
        futs = {ex.submit(run_one, str(c), args.config, str(out_dir), args.fit_variant, args.twig): c for c in clouds}
        for f in as_completed(futs):
            r = f.result()
            print(f"{r['tree']:8s} ok={r['success']} n={r['n_points_used']:>7d} "
                  f"t={r['seconds']:.1f}s", flush=True)


if __name__ == "__main__":
    main_cli()

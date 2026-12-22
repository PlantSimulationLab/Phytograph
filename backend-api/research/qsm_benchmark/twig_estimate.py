"""Can a tree's twig radius be estimated from its own scan? (synthetic Helios trees)

The twig radius r_twig is the radius Stage E's taper r = r_twig + s * GL^0.5
ends at in the twigs. It sets most of the fine-wood volume and is a per-species
user setting today (radius_attribution.py). The anchors -- cylinders whose
radius is their own trusted fit -- give (r, GL) pairs on each tree, so r_twig
might be read off as the taper's intercept at GL -> 0.

Two steps:

    # 1. build and save each tree's fit-stage QSM (one gzip pickle per run)
    venv/bin/python research/qsm_benchmark/twig_estimate.py build \
        --scans hi lo hinoisy --configs app full --jobs 3
    # 2. score the estimators against each tree's true twig radius, and the
    #    volume a build would give with the estimate
    venv/bin/python research/qsm_benchmark/twig_estimate.py score

Outputs go to out/twig_estimate/ (gitignored).
"""

from __future__ import annotations

import argparse
import gzip
import json
import os
import pickle
import sys
from concurrent.futures import ProcessPoolExecutor, as_completed
from pathlib import Path

import numpy as np

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
from research_env import pin_octree_cache  # noqa: E402
pin_octree_cache("qsm_twig_estimate")

HERE = Path(__file__).resolve().parent
BACKEND = HERE.parents[1]
OUT = HERE / "out" / "twig_estimate"
R_MIN, R_MAX = 0.0005, 0.010  # clamp an estimate to 0.5-10 mm


def _imports():
    sys.path.insert(0, str(BACKEND))
    sys.path.insert(0, str(HERE))


def build_one(tree: str, scan: str, config: str) -> str:
    _imports()
    from qsm.continuation import ContinuationOptions, choose_continuations
    from qsm.cylinders import fit_qsm_cylinders
    from qsm.segments import SegmentOptions, segments_to_qsm
    from qsm.skeleton import extract_skeleton
    from qsm.validation.gt_io import parse_ground_truth
    from run_helios import DATA, _thin

    gt = parse_ground_truth(DATA / f"{tree}_topology.json")
    parents = {c.parent_id for c in gt.cylinders}
    meta = {
        "tree": tree, "scan": scan, "config": config,
        "gt_twig_m": float(np.median([c.radius for c in gt.cylinders if c.cyl_id not in parents])),
        "v_true": float(sum(np.pi * c.radius ** 2 * c.length for c in gt.cylinders)),
    }
    pts = np.vstack([np.loadtxt(p, usecols=(0, 1, 2))
                     for p in sorted(DATA.glob(f"{tree}__{scan}_cloud_*.xyz"))])
    pts = _thin(pts, config)
    fit = fit_qsm_cylinders(segments_to_qsm(extract_skeleton(pts), SegmentOptions()), pts)
    q = choose_continuations(fit, ContinuationOptions())
    path = OUT / "runs" / f"{tree}__{scan}__{config}.pkl.gz"
    with gzip.open(path, "wb") as f:
        pickle.dump({"meta": meta, "qsm": q}, f)
    return str(path)


# --------------------------------------------------------------------------
# Estimators: each takes the anchors' radii r, growth lengths gl and surface
# coverages sc (numpy arrays) and returns r_twig in meters, or None.
# --------------------------------------------------------------------------


def _theil_sen(x, y):
    from scipy.stats import theilslopes
    slope, intercept, _, _ = theilslopes(y, x)
    return float(intercept), float(slope)


def est_lin(r, gl, sc):
    """Intercept of r against GL^0.5 (the taper Stage E uses), Theil-Sen."""
    return _theil_sen(np.sqrt(gl), r)[0] if len(r) >= 5 else None


def est_quad(r, gl, sc):
    """sqrt of the intercept of r^2 against GL (area-preserving form), Theil-Sen."""
    if len(r) < 5:
        return None
    b0 = _theil_sen(gl, r ** 2)[0]
    return float(np.sqrt(b0)) if b0 > 0 else 0.0


def est_lin_low(r, gl, sc):
    """As est_lin, on the half of the anchors with the smallest GL (nearest the tips)."""
    if len(r) < 10:
        return est_lin(r, gl, sc)
    m = gl <= np.median(gl)
    return est_lin(r[m], gl[m], sc[m])


def est_lin_wls(r, gl, sc):
    """Weighted least squares of r against GL^0.5, weights = surface coverage."""
    if len(r) < 5:
        return None
    w = np.clip(sc, 0.05, 1.0)
    X = np.c_[np.ones_like(r), np.sqrt(gl)]
    beta = np.linalg.lstsq(X * np.sqrt(w)[:, None], r * np.sqrt(w), rcond=None)[0]
    return float(beta[0])


ESTIMATORS = {"lin": est_lin, "lin_low": est_lin_low, "lin_wls": est_lin_wls, "quad": est_quad}


def _anchor_arrays(q, shrink: bool):
    _imports()
    from qsm.radius import RadiusCorrectionOptions, growth_length
    opts = RadiusCorrectionOptions()
    by_id = {c.cyl_id: c for c in q.cylinders}
    gl = growth_length(q, by_id)
    anc = [c for c in q.cylinders if c.radius_anchor]
    r = np.array([c.radius for c in anc])
    sc = np.array([c.surf_cov or 0.0 for c in anc])
    if shrink and opts.branch_shrink_max > 0:
        # The one-sided-arc shrink Stage E applies to branch anchors before the taper.
        trust = np.clip(sc / opts.sc_full, 0.0, 1.0)
        ranks = np.array([c.rank for c in anc])
        r = np.where(ranks >= 1, r * (1.0 - opts.branch_shrink_max * (1.0 - trust)), r)
    return r, np.array([gl[c.cyl_id] for c in anc]), sc


def _volume(q, twig_m: float) -> float:
    _imports()
    from qsm.continuation import ContinuationOptions, retag_ranks
    from qsm.radius import RadiusCorrectionOptions, correct_radii
    co = ContinuationOptions()
    out = retag_ranks(correct_radii(q, RadiusCorrectionOptions(twig_radius=twig_m)), co)
    return float(sum(np.pi * c.radius ** 2 * c.length for c in out.cylinders))


def score_one(path: str) -> dict:
    _imports()  # the pickle holds qsm.model objects
    with gzip.open(path, "rb") as f:
        d = pickle.load(f)
    meta, q = d["meta"], d["qsm"]
    rec = dict(meta)
    rec["n_anchors"] = int(sum(1 for c in q.cylinders if c.radius_anchor))
    rec["vol_default"] = _volume(q, 0.00423) / meta["v_true"]
    rec["vol_gt"] = _volume(q, meta["gt_twig_m"]) / meta["v_true"]
    for shrink in (False, True):
        r, gl, sc = _anchor_arrays(q, shrink)
        for name, fn in ESTIMATORS.items():
            key = f"{name}{'_shr' if shrink else ''}"
            est = fn(r, gl, sc)
            if est is None:
                rec[key] = None
                continue
            est = float(np.clip(est, R_MIN, R_MAX))
            rec[key] = est
            rec[f"vol_{key}"] = _volume(q, est) / meta["v_true"]
    return rec


def build(args) -> None:
    _imports()
    from run_helios import DATA
    trees = sorted(p.stem for p in DATA.glob("*.json") if not p.stem.endswith("_topology"))
    if args.trees:
        trees = [t for t in trees if t in args.trees]
    (OUT / "runs").mkdir(parents=True, exist_ok=True)
    jobs = [(t, s, c) for t in trees for s in args.scans for c in args.configs
            if args.force or not (OUT / "runs" / f"{t}__{s}__{c}.pkl.gz").exists()]
    print(f"{len(jobs)} builds", flush=True)
    with ProcessPoolExecutor(max_workers=args.jobs) as ex:
        for f in as_completed([ex.submit(build_one, *j) for j in jobs]):
            print(f.result(), flush=True)


def score(args) -> None:
    cache = OUT / "scores.json"
    if args.rescore or not cache.exists():
        paths = sorted(str(p) for p in (OUT / "runs").glob("*.pkl.gz"))
        with ProcessPoolExecutor(max_workers=args.jobs) as ex:
            recs = list(ex.map(score_one, paths))
        cache.write_text(json.dumps(recs, indent=1))
    recs = json.loads(cache.read_text())
    keys = [k for k in recs[0] if k in ESTIMATORS or (k.endswith("_shr") and not k.startswith("vol_"))]
    print(f"{len(recs)} runs. Estimate / true twig radius (median, 10th-90th pct over runs), and "
          f"per-tree median volume ratio by scan x config:")
    groups = sorted({(r["scan"], r["config"]) for r in recs})
    hdr = "  ".join(f"{s}/{c}" for s, c in groups)
    print(f"  {'variant':12s} {'est/true':>18s}   volume: {hdr}")
    for k in ["default", "gt"] + keys:
        if k in ("default", "gt"):
            ratio = "-"
        else:
            rr = np.array([r[k] / r["gt_twig_m"] for r in recs if r.get(k) is not None])
            ratio = f"{np.median(rr):.2f} ({np.percentile(rr, 10):.2f}-{np.percentile(rr, 90):.2f})"
        vols = []
        for s, c in groups:
            v = [r.get(f"vol_{k}") for r in recs if r["scan"] == s and r["config"] == c]
            v = [x for x in v if x is not None]
            vols.append(f"{np.median(v):.2f}" if v else "  - ")
        print(f"  {k:12s} {ratio:>18s}   volume: " + "  ".join(f"{x:>{len(s) + len(c) + 1}s}" for x, (s, c) in zip(vols, groups)))
    # density consistency: the same tree's estimate at app vs full
    by = {(r["tree"], r["scan"], r["config"]): r for r in recs}
    print("  full/app estimate ratio per tree (median, 10th-90th):")
    for k in keys:
        rr = [by[(t, s, "full")][k] / by[(t, s, "app")][k] for (t, s, c) in by
              if c == "app" and (t, s, "full") in by and by[(t, s, "app")].get(k) and by[(t, s, "full")].get(k)]
        if rr:
            print(f"    {k:12s} {np.median(rr):.2f} ({np.percentile(rr, 10):.2f}-{np.percentile(rr, 90):.2f})")


def main_cli() -> None:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("step", choices=["build", "score"])
    ap.add_argument("--scans", nargs="*", default=["hi", "lo", "hinoisy"])
    ap.add_argument("--configs", nargs="*", default=["app", "full"])
    ap.add_argument("--trees", nargs="*")
    ap.add_argument("--jobs", type=int, default=3)
    ap.add_argument("--force", action="store_true")
    ap.add_argument("--rescore", action="store_true", help="recompute scores.json")
    args = ap.parse_args()
    build(args) if args.step == "build" else score(args)


if __name__ == "__main__":
    main_cli()

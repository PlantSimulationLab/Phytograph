"""Where does a QSM's volume error sit? Attribution on the synthetic Helios trees.

Each reconstructed cylinder is matched to the nearest true axis sample and its
volume error is filed under (radius source, TRUE diameter class): ``anchor`` =
its final radius started from its own trusted fit (``radius_anchor``),
``taper`` = Stage E inferred it. Cylinders far from any true axis are
``unmatched`` (reported at two match distances, to show the bucket is not an
artifact of the threshold). From the truth side, true wood with no
reconstructed axis nearby is ``missed``, by true diameter class.

Per-class numbers in ``summarize_helios.py`` bin each side by ITS OWN diameter,
so an inflated twig counts as excess 1-2 cm wood and as missing < 1 cm wood;
this script bins both by the true diameter at the same place.

    venv/bin/python research/qsm_benchmark/radius_attribution.py \
        --scans hi lo hinoisy --configs app full --twig 4.23 --jobs 3

One JSON per tree x scan x config in out/attribution/<variant>/; --summary
prints the totals over the 13 trees.
"""

from __future__ import annotations

import argparse
import json
import os
import sys
from concurrent.futures import ProcessPoolExecutor, as_completed
from pathlib import Path

import numpy as np

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
from research_env import pin_octree_cache  # noqa: E402
pin_octree_cache("qsm_attribution")

HERE = Path(__file__).resolve().parent
BACKEND = HERE.parents[1]
OUT = HERE / "out" / "attribution"
EDGES_CM = (1, 2, 5, 10, 20, 1e9)
CLASSES = ("<1", "1-2", "2-5", "5-10", "10-20", ">20")


def _cls(radius_m: float) -> str:
    d = 200.0 * radius_m
    return CLASSES[next(i for i, e in enumerate(EDGES_CM) if d < e)]


def _gt_samples(gt, step=0.005):
    pts, rad = [], []
    for c in gt.cylinders:
        n = max(2, int(np.ceil(c.length / step)) + 1)
        t = np.linspace(0.0, 1.0, n)
        pts.append(c.start + t[:, None] * (c.end - c.start))
        rad.append(np.full(n, c.radius))
    return np.vstack(pts), np.concatenate(rad)


def run_one(tree: str, scan: str, config: str, twig: str, out_dir: str) -> dict:
    sys.path.insert(0, str(BACKEND))
    sys.path.insert(0, str(HERE))
    from scipy.spatial import cKDTree
    from qsm.continuation import ContinuationOptions, choose_continuations, retag_ranks
    from qsm.cylinders import fit_qsm_cylinders
    from qsm.radius import RadiusCorrectionOptions, correct_radii
    from qsm.segments import SegmentOptions, segments_to_qsm
    from qsm.skeleton import extract_skeleton
    from qsm.validation.gt_io import parse_ground_truth
    from run_helios import DATA, _thin

    gt = parse_ground_truth(DATA / f"{tree}_topology.json")
    parents = {c.parent_id for c in gt.cylinders}
    gt_twig = float(np.median([c.radius for c in gt.cylinders if c.cyl_id not in parents]))
    tw = gt_twig if twig == "gt" else float(twig) / 1000.0
    pts = np.vstack([np.loadtxt(p, usecols=(0, 1, 2))
                     for p in sorted(DATA.glob(f"{tree}__{scan}_cloud_*.xyz"))])
    pts = _thin(pts, config)
    fit = fit_qsm_cylinders(segments_to_qsm(extract_skeleton(pts), SegmentOptions()), pts)
    anchored = {c.cyl_id for c in fit.cylinders if c.radius_anchor}
    co = ContinuationOptions()
    q = retag_ranks(correct_radii(choose_continuations(fit, co),
                                  RadiusCorrectionOptions(twig_radius=tw)), co)

    gpts, grad = _gt_samples(gt)
    gtree = cKDTree(gpts)
    rec = {}
    unmatched = {"near": [0, 0.0], "far": [0, 0.0]}  # beyond max(3 cm, 2r) / beyond max(5 cm, 3r)
    for c in q.cylinders:
        d, j = gtree.query(c.midpoint)
        v = float(np.pi * c.radius ** 2 * c.length)
        if d > max(0.03, 2.0 * grad[j]):
            unmatched["near"][0] += 1
            unmatched["near"][1] += v
            if d > max(0.05, 3.0 * grad[j]):
                unmatched["far"][0] += 1
                unmatched["far"][1] += v
            continue
        key = f"{'anchor' if c.cyl_id in anchored else 'taper'}|{_cls(grad[j])}"
        a = rec.setdefault(key, {"n": 0, "v_rec": 0.0, "v_true": 0.0, "len": 0.0, "ratios": []})
        a["n"] += 1
        a["v_rec"] += v
        a["v_true"] += float(np.pi * grad[j] ** 2 * c.length)
        a["len"] += c.length
        a["ratios"].append(c.radius / grad[j])
    for a in rec.values():
        a["r_ratio_median"] = float(np.median(a.pop("ratios")))

    # Truth side: true wood with no reconstructed axis within max(3 cm, 2r).
    samples = []
    for c in q.cylinders:
        n = max(2, int(np.ceil(c.length / 0.01)) + 1)
        t = np.linspace(0.0, 1.0, n)
        samples.append(c.start + t[:, None] * (c.end - c.start))
    rtree = cKDTree(np.vstack(samples))
    missed = {k: [0.0, 0.0] for k in CLASSES}  # [true volume, of which missed]
    for c in gt.cylinders:
        k = _cls(c.radius)
        v = float(np.pi * c.radius ** 2 * c.length)
        d, _ = rtree.query(c.midpoint)
        missed[k][0] += v
        if d > max(0.03, 2.0 * c.radius):
            missed[k][1] += v

    out = {"tree": tree, "scan": scan, "config": config, "twig_m": tw, "gt_twig_m": gt_twig,
           "n_points": int(len(pts)), "n_cylinders": len(q.cylinders),
           "v_true_total": float(sum(np.pi * c.radius ** 2 * c.length for c in gt.cylinders)),
           "v_rec_total": float(sum(np.pi * c.radius ** 2 * c.length for c in q.cylinders)),
           "len_true_total": float(sum(c.length for c in gt.cylinders)),
           "len_rec_total": float(sum(c.length for c in q.cylinders)),
           "matched": rec, "unmatched": unmatched, "missed": missed}
    Path(out_dir, f"{tree}__{scan}__{config}.json").write_text(json.dumps(out))
    return out


def summary(variant: str) -> None:
    runs = [json.loads(p.read_text()) for p in sorted((OUT / variant).glob("*.json"))]
    groups = sorted({(r["scan"], r["config"]) for r in runs})
    for scan, config in groups:
        rs = [r for r in runs if r["scan"] == scan and r["config"] == config]
        vt = sum(r["v_true_total"] for r in rs)
        vr = sum(r["v_rec_total"] for r in rs)
        print(f"\n{scan} {config} ({len(rs)} trees): recon/true volume {vr / vt:.2f}, "
              f"length {sum(r['len_rec_total'] for r in rs) / sum(r['len_true_total'] for r in rs):.2f} "
              f"(per-tree median volume ratio "
              f"{np.median([r['v_rec_total'] / r['v_true_total'] for r in rs]):.2f})")
        print("   excess on matched wood, % of true volume (radius / true radius, median over cylinders):")
        keys = sorted({k for r in rs for k in r["matched"]},
                      key=lambda k: (k.split("|")[0], CLASSES.index(k.split("|")[1])))
        for k in keys:
            a = [r["matched"][k] for r in rs if k in r["matched"]]
            ex = sum(x["v_rec"] - x["v_true"] for x in a)
            print(f"     {k:14s} {100 * ex / vt:+6.1f}%  (x{np.median([x['r_ratio_median'] for x in a]):.2f})")
        for side in ("near", "far"):
            print(f"     unmatched beyond {'max(3 cm, 2r)' if side == 'near' else 'max(5 cm, 3r)'}: "
                  f"{100 * sum(r['unmatched'][side][1] for r in rs) / vt:+.1f}%")
        miss = {k: sum(r["missed"][k][1] for r in rs) for k in CLASSES}
        print("   true wood missed, % of true volume: "
              + "  ".join(f"{k} {100 * miss[k] / vt:.1f}%" for k in CLASSES)
              + f"  (total {100 * sum(miss.values()) / vt:.1f}%)")


def main_cli() -> None:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--scans", nargs="*", default=["hi"])
    ap.add_argument("--configs", nargs="*", default=["app", "full"])
    ap.add_argument("--trees", nargs="*")
    ap.add_argument("--twig", default="4.23", help="twig radius in mm, or 'gt' for each tree's true one")
    ap.add_argument("--variant", default=None, help="output name (default twig<value>)")
    ap.add_argument("--jobs", type=int, default=3)
    ap.add_argument("--summary", action="store_true", help="only print the summary")
    args = ap.parse_args()
    variant = args.variant or f"twig{args.twig}"
    if not args.summary:
        sys.path.insert(0, str(HERE))
        from run_helios import DATA
        trees = sorted(p.stem for p in DATA.glob("*.json") if not p.stem.endswith("_topology"))
        if args.trees:
            trees = [t for t in trees if t in args.trees]
        out_dir = OUT / variant
        out_dir.mkdir(parents=True, exist_ok=True)
        jobs = [(t, s, c) for t in trees for s in args.scans for c in args.configs]
        with ProcessPoolExecutor(max_workers=args.jobs) as ex:
            futs = [ex.submit(run_one, t, s, c, args.twig, str(out_dir)) for t, s, c in jobs]
            for f in as_completed(futs):
                r = f.result()
                print(f"{r['tree']:18s} {r['scan']:7s} {r['config']:5s} "
                      f"vol {r['v_rec_total'] / r['v_true_total']:.2f}", flush=True)
    summary(variant)


if __name__ == "__main__":
    main_cli()

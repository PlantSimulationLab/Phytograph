"""How much true wood does a QSM leave unresolved, and can it be estimated?
(synthetic Helios trees, each tree's TRUE twig radius)

The skeleton's bin width is 6x the point spacing, and shoots shorter than a few
bins (or 0.10 m) are pruned, so thinning a cloud removes fine wood from the QSM.

    # 1. fit-stage QSMs at a ladder of point budgets (one gzip pickle each)
    venv/bin/python research/qsm_benchmark/unresolved_wood.py build --jobs 3
    # 2. what each build missed, against bin width and true shoot length
    venv/bin/python research/qsm_benchmark/unresolved_wood.py measure --jobs 3
    # 3. score the estimators of the missing wood
    venv/bin/python research/qsm_benchmark/unresolved_wood.py estimate

Budgets: r15 ... r120 = seeded random subsamples of that many thousand points
(the app's rule, qsm/thin.py; r60 = the app default); f1, f2, f4 = every point,
a half, a quarter. A budget the cloud does not reach is skipped, so "r120" never
silently means "every point". Outputs: out/unresolved/ (gitignored).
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
pin_octree_cache("qsm_unresolved")

HERE = Path(__file__).resolve().parent
BACKEND = HERE.parents[1]
OUT = HERE / "out" / "unresolved"
BUDGETS = ("r15", "r30", "r60", "r120", "f4", "f2", "f1")
SHOOT_EDGES_M = (0.05, 0.10, 0.20, 0.40, 1e9)
SHOOT_NAMES = ("<5cm", "5-10", "10-20", "20-40", ">40cm")


def _imports():
    for p in (str(BACKEND), str(HERE)):
        if p not in sys.path:
            sys.path.insert(0, p)


def _budget_points(n: int, budget: str) -> int | None:
    """Points a budget keeps of n, or None where the cloud does not reach it."""
    if budget.startswith("f"):
        return n // int(budget[1:])
    k = int(budget[1:]) * 1000
    return k if k < n else None


def build_one(tree: str, scan: str, budget: str) -> str:
    _imports()
    from qsm.continuation import ContinuationOptions, choose_continuations
    from qsm.cylinders import fit_qsm_cylinders
    from qsm.segments import SegmentOptions, segments_to_qsm
    from qsm.skeleton import extract_skeleton
    from qsm.thin import thin_points
    from run_helios import DATA

    pts = np.vstack([np.loadtxt(p, usecols=(0, 1, 2))
                     for p in sorted(DATA.glob(f"{tree}__{scan}_cloud_*.xyz"))])
    n_raw = len(pts)
    k = _budget_points(n_raw, budget)
    if k is None:
        return f"skip {tree} {scan} {budget}: only {n_raw} points"
    pts = thin_points(pts, k)
    graph = extract_skeleton(pts)
    fit = fit_qsm_cylinders(segments_to_qsm(graph, SegmentOptions()), pts)
    q = choose_continuations(fit, ContinuationOptions())
    meta = {"tree": tree, "scan": scan, "budget": budget, "n_raw": n_raw, "n": len(pts),
            "bin_m": float(graph.meta["bin_width"])}
    path = OUT / "runs" / f"{tree}__{scan}__{budget}.pkl.gz"
    with gzip.open(path, "wb", compresslevel=3) as f:
        pickle.dump({"meta": meta, "qsm": q}, f)
    return path.name


def build(args) -> None:
    _imports()
    from run_helios import DATA
    trees = sorted(p.stem for p in DATA.glob("*.json") if not p.stem.endswith("_topology"))
    (OUT / "runs").mkdir(parents=True, exist_ok=True)
    jobs = [(t, s, b) for b in BUDGETS for t in trees for s in args.scans
            if args.force or not (OUT / "runs" / f"{t}__{s}__{b}.pkl.gz").exists()]
    print(f"{len(jobs)} builds", flush=True)
    with ProcessPoolExecutor(max_workers=args.jobs) as ex:
        for f in as_completed([ex.submit(build_one, *j) for j in jobs]):
            print(f.result(), flush=True)


def _axis_samples(cyls, step=0.005):
    """Axis points with unit direction, radius, owning index and the length each stands for."""
    pts, dirs, rad, own, dl = [], [], [], [], []
    for i, c in enumerate(cyls):
        L = c.length
        if L <= 0:
            continue
        n = max(1, int(np.ceil(L / step)))
        t = (np.arange(n) + 0.5) / n
        ab = c.end - c.start
        pts.append(c.start + t[:, None] * ab)
        dirs.append(np.repeat((ab / L)[None], n, 0))
        rad.append(np.full(n, c.radius))
        own.append(np.full(n, i))
        dl.append(np.full(n, L / n))
    return (np.vstack(pts), np.vstack(dirs), np.concatenate(rad),
            np.concatenate(own), np.concatenate(dl))


def _covered(p, d, tol, p2, d2, k=12) -> np.ndarray:
    """Is each sample (p, d) within tol of an axis (p2, d2) running within 60 deg
    of its direction? Direction matters: without it the parent branch "covers" the
    base of every lateral it carries."""
    from scipy.spatial import cKDTree
    dist, j = cKDTree(p2).query(p, k=min(k, len(p2)))
    dist, j = np.atleast_2d(dist.T).T, np.atleast_2d(j.T).T
    along = np.abs(np.einsum("ik,ijk->ij", d, d2[j])) > 0.5
    return np.any((dist <= tol[:, None]) & along, axis=1)


def measure_one(path: str) -> dict:
    _imports()
    from qsm.radius import RadiusCorrectionOptions, correct_radii
    from qsm.validation.gt_io import parse_ground_truth
    from run_helios import DATA

    with gzip.open(path, "rb") as f:
        d = pickle.load(f)
    rec, q = dict(d["meta"]), d["qsm"]
    gt = parse_ground_truth(DATA / f"{rec['tree']}_topology.json")
    parents = {c.parent_id for c in gt.cylinders}
    tw = float(np.median([c.radius for c in gt.cylinders if c.cyl_id not in parents]))
    out = correct_radii(q, RadiusCorrectionOptions(twig_radius=tw))

    gp, gd, gr, gown, gdl = _axis_samples(gt.cylinders)
    rp, rd, rr, rown, rdl = _axis_samples(out.cylinders)
    gv, rv = np.pi * gr ** 2 * gdl, np.pi * rr ** 2 * rdl
    seen = _covered(gp, gd, np.maximum(0.02, 2.0 * gr), rp, rd)
    real = _covered(rp, rd, np.maximum(0.02, 2.0 * rr), gp, gd)
    rec.update(twig_m=tw, L_true=float(gdl.sum()), V_true=float(gv.sum()),
               L_rec=float(rdl.sum()), V_rec=float(rv.sum()),
               L_missed=float(gdl[~seen].sum()), V_missed=float(gv[~seen].sum()),
               L_false=float(rdl[~real].sum()), V_false=float(rv[~real].sum()))
    # Missed wood by the length of the true shoot it is on.
    sh_len: dict = {}
    for c in gt.cylinders:
        sh_len[c.shoot_id] = sh_len.get(c.shoot_id, 0.0) + c.length
    cls = np.searchsorted(SHOOT_EDGES_M, [sh_len[c.shoot_id] for c in gt.cylinders], side="right")
    k = cls[gown]
    rec["by_shoot"] = {SHOOT_NAMES[i]: [float(gdl[k == i].sum()), float(gdl[(k == i) & ~seen].sum()),
                                        float(gv[k == i].sum()), float(gv[(k == i) & ~seen].sum())]
                       for i in range(len(SHOOT_NAMES))}
    # What an estimator may use: the reconstruction's own shoots.
    by_id = {c.cyl_id: c for c in out.cylinders}
    root = {s.shoot_id for s in out.shoots if s.parent_shoot_id < 0}
    rec["shoot_lengths"] = [float(sum(by_id[i].length for i in s.cylinder_ids if i in by_id))
                            for s in out.shoots if s.shoot_id not in root]
    rec["V_rec_lt1cm"] = float(rv[rr < 0.005].sum())
    rec["L_rec_lt1cm"] = float(rdl[rr < 0.005].sum())
    return rec


def measure(args) -> None:
    paths = sorted(str(p) for p in (OUT / "runs").glob("*.pkl.gz"))
    with ProcessPoolExecutor(max_workers=args.jobs) as ex:
        recs = list(ex.map(measure_one, paths))
    (OUT / "measure.json").write_text(json.dumps(recs))
    report(recs)


def report(recs) -> None:
    med = lambda rs, f: float(np.median([f(r) for r in rs]))  # noqa: E731
    print("Per-tree medians, each as a share of the TRUE total (true twig radius):")
    print(f"  {'scan':8s}{'budget':7s}{'n':>3s} {'bin mm':>7s} | {'L rec':>6s} {'missed':>7s} {'false':>6s}"
          f" | {'V rec':>6s} {'missed':>7s} {'false':>6s} {'radii':>6s}")
    for s in ("hi", "lo", "hinoisy"):
        for b in BUDGETS:
            rs = [r for r in recs if r["scan"] == s and r["budget"] == b]
            if not rs:
                continue
            # what is left of V_rec - V_true after missed and false wood: radius error
            print(f"  {s:8s}{b:7s}{len(rs):3d} {1e3 * med(rs, lambda r: r['bin_m']):7.0f} | "
                  f"{med(rs, lambda r: r['L_rec'] / r['L_true']):6.2f} "
                  f"{med(rs, lambda r: r['L_missed'] / r['L_true']):7.2f} "
                  f"{med(rs, lambda r: r['L_false'] / r['L_true']):6.2f} | "
                  f"{med(rs, lambda r: r['V_rec'] / r['V_true']):6.2f} "
                  f"{med(rs, lambda r: r['V_missed'] / r['V_true']):7.2f} "
                  f"{med(rs, lambda r: r['V_false'] / r['V_true']):6.2f} "
                  f"{med(rs, lambda r: (r['V_rec'] - r['V_true'] + r['V_missed'] - r['V_false']) / r['V_true']):+6.2f}")
    print("\nShare of true length missed, by the length of the true shoot it is on "
          "(pooled over trees; [share of all true length]):")
    for s in ("hi", "lo", "hinoisy"):
        for b in BUDGETS:
            rs = [r for r in recs if r["scan"] == s and r["budget"] == b]
            if not rs:
                continue
            tot = sum(r["L_true"] for r in rs)
            cells = []
            for k in SHOOT_NAMES:
                a = np.sum([r["by_shoot"][k] for r in rs], axis=0)
                cells.append(f"{k} {a[1] / a[0]:.2f} [{a[0] / tot:.0%}]" if a[0] > 0 else f"{k} -")
            print(f"  {s:8s}{b:6s} " + "  ".join(cells))


# --------------------------------------------------------------------------
# Estimators of the tree's true length from one build (and, for the ladders,
# coarser builds of the same cloud). Each returns meters, or None.
# --------------------------------------------------------------------------

#: coarser budgets available to a ladder estimator, coarsest first
LADDER = {"r60": ("r15", "r30"), "r120": ("r30", "r60"), "f1": ("f4", "f2")}
L_MAX_FACTOR = 5.0  # never estimate more than this multiple of the resolved length


def est_hyperbola(r, coarser):
    """L(n) = L_inf n / (n + n0) through the last two budgets."""
    l1, l2, n1, n2 = coarser[1]["L_rec"], r["L_rec"], coarser[1]["n"], r["n"]
    # 1/L is linear in 1/n: extrapolate to 1/n = 0
    inv = 1 / l2 - (1 / l1 - 1 / l2) / (1 / n1 - 1 / n2) / n2
    return 1 / inv if inv > 0 else np.inf


def est_aitken(r, coarser):
    """Geometric convergence over the three budgets (Aitken's delta-squared)."""
    d0 = coarser[1]["L_rec"] - coarser[0]["L_rec"]
    d1 = r["L_rec"] - coarser[1]["L_rec"]
    if d1 <= 0:
        return r["L_rec"]
    return r["L_rec"] + d1 * d1 / (d0 - d1) if d0 > d1 else np.inf


def est_exponential(r, coarser):
    """Option 2: shoots below the detection length follow the exponential the
    resolved ones do (memoryless, so no minimum twig length is needed)."""
    x = np.array(r["shoot_lengths"])
    if len(x) < 10:
        return None
    lo = float(np.percentile(x, 10))
    x = x[x >= lo]
    mu = float(x.mean()) - lo
    return r["L_rec"] + len(x) * (mu * (np.exp(lo / mu) - 1.0) - lo)


def fit_curve(recs):
    """g(u) = resolved share of true length at u = points per TRUE meter, as
    1 - exp(-(u/u0)^p) times a ceiling c, least squares over the builds given."""
    from scipy.optimize import least_squares
    u = np.array([r["n"] / r["L_true"] for r in recs])
    y = np.array([r["L_rec"] / r["L_true"] for r in recs])
    g = lambda q, v: q[0] * (1.0 - np.exp(-(v / q[1]) ** q[2]))  # noqa: E731
    q = least_squares(lambda q: g(q, u) - y, [0.9, 100.0, 1.0],
                      bounds=([0.5, 1.0, 0.2], [1.2, 1e4, 3.0]), loss="soft_l1", f_scale=0.05).x
    return lambda v: g(q, v), q


def est_curve(r, g):
    """Solve L_rec = L g(n / L) for L: the smallest root above the resolved length."""
    L = r["L_rec"] * np.geomspace(0.8, L_MAX_FACTOR, 400)
    f = L * g(r["n"] / L) - r["L_rec"]
    up = np.nonzero(f >= 0)[0]
    return float(L[up[0]]) if len(up) else np.inf


def estimate(args) -> None:
    recs = json.loads((OUT / "measure.json").read_text())
    by = {(r["tree"], r["scan"], r["budget"]): r for r in recs}
    species = lambda r: r["tree"].split("_")[0]  # noqa: E731
    names = ("none", "hyperbola", "aitken", "exponential", "curve")
    rows = []
    for r in recs:
        if r["budget"] not in LADDER:
            continue
        co = [by.get((r["tree"], r["scan"], b)) for b in LADDER[r["budget"]]]
        # leave the whole species out; calibrate on the 5 mm noise scans only
        train = [x for x in recs if species(x) != species(r) and x["scan"] in ("hi", "lo")]
        g, _ = fit_curve(train)
        miss = [x for x in train if x["L_missed"] > 0.1 * x["L_true"]]
        # cross-section of missed wood, in twig-radius^2, from the same training species
        k2 = float(np.median([x["V_missed"] / (np.pi * x["L_missed"] * x["twig_m"] ** 2) for x in miss]))
        est = {"none": r["L_rec"], "exponential": est_exponential(r, co), "curve": est_curve(r, g)}
        if all(co):
            est["hyperbola"], est["aitken"] = est_hyperbola(r, co), est_aitken(r, co)
        row = {"r": r, "ppm": r["n"] / r["L_rec"]}
        for k in names:
            if est.get(k) is None:
                continue
            capped = est[k] > L_MAX_FACTOR * r["L_rec"]
            L = min(est[k], L_MAX_FACTOR * r["L_rec"])
            V = r["V_rec"] + max(L - r["L_rec"], 0.0) * np.pi * k2 * r["twig_m"] ** 2
            row[k] = (L / r["L_true"], V / r["V_true"], capped)
        rows.append(row)
    g, q = fit_curve([x for x in recs if x["scan"] in ("hi", "lo")])
    print(f"curve on all 5 mm scans: ceiling {q[0]:.2f}, u0 {q[1]:.0f} points/m, power {q[2]:.2f}")
    print("Error per build: median signed, (mean absolute), share capped. ppm = points per RECONSTRUCTED meter")
    for title, keep in (("5 mm noise", ("hi", "lo")), ("15 mm noise", ("hinoisy",))):
        for lab, lo, hi in (("under 250 ppm", 0, 250), ("250 ppm and up", 250, 1e12)):
            sel = [x for x in rows if x["r"]["scan"] in keep and lo <= x["ppm"] < hi]
            print(f"\n  {title}, {lab}: {len(sel)} builds")
            for k in names:
                v = [x[k] for x in sel if k in x]
                if not v:
                    continue
                L, V = np.array([a[0] for a in v]) - 1, np.array([a[1] for a in v]) - 1
                print(f"    {k:12s} length {np.median(L):+.0%} ({np.mean(np.abs(L)):.0%})   "
                      f"volume {np.median(V):+.0%} ({np.mean(np.abs(V)):.0%})   "
                      f"capped {np.mean([a[2] for a in v]):.0%}  n={len(v)}")
    print("\n  Density dependence: |estimate at r60 / estimate at f1 - 1|, mean over trees and 5 mm scans")
    idx = {(x["r"]["tree"], x["r"]["scan"], x["r"]["budget"]): x for x in rows}
    for k in names:
        p = [(idx[(t, s, "r60")][k], idx[(t, s, "f1")][k]) for (t, s, b) in idx
             if b == "r60" and s != "hinoisy" and k in idx[(t, s, "r60")] and k in idx.get((t, s, "f1"), {})]
        print(f"    {k:12s} length {np.mean([abs(a[0] / b[0] - 1) for a, b in p]):.0%}   "
              f"volume {np.mean([abs(a[1] / b[1] - 1) for a, b in p]):.0%}  n={len(p)}")


def main_cli() -> None:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("step", choices=["build", "measure", "report", "estimate"])
    ap.add_argument("--scans", nargs="*", default=["hi", "lo", "hinoisy"])
    ap.add_argument("--jobs", type=int, default=3)
    ap.add_argument("--force", action="store_true")
    args = ap.parse_args()
    if args.step == "report":
        report(json.loads((OUT / "measure.json").read_text()))
    else:
        {"build": build, "measure": measure, "estimate": estimate}[args.step](args)


if __name__ == "__main__":
    main_cli()

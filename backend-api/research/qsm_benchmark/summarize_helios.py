"""Summarize run_helios.py outputs for one or more variants.

Writes results/helios_<variant>_per_run.csv and prints, per variant x scan x
config: total-volume bias (summed over trees) and median per-tree error,
volume error by ground-truth diameter class, stem-diameter error, branch-radius
error, centerline coverage, and shoot-rank accuracy.

Usage (from backend-api/):
    venv/bin/python research/qsm_benchmark/summarize_helios.py [variant ...]
"""

from __future__ import annotations

import csv
import json
import sys
from pathlib import Path

import numpy as np

HERE = Path(__file__).resolve().parent
OUT = HERE / "out" / "helios"
RES = HERE / "results"
CONFIG_ORDER = ["n30", "app", "n120", "full", "vox10", "vox20"]
CLASS_LABELS = ["<1", "1-2", "2-5", "5-10", "10-20", ">20"]


def load(variant: str) -> list[dict]:
    return [json.loads(p.read_text()) for p in sorted((OUT / variant).glob("*.json"))]


def summarize(variant: str) -> None:
    runs = load(variant)
    ok = [r for r in runs if r.get("success")]
    print(f"\n=== variant {variant}: {len(ok)}/{len(runs)} runs succeeded ===")
    RES.mkdir(exist_ok=True)
    flat = []
    for r in ok:
        flat.append({k: v for k, v in r.items() if not isinstance(v, (dict, list))}
                    | {f"gt_vol_{l}": g for l, g in zip(CLASS_LABELS, r["gt_vol_by_class"])}
                    | {f"recon_vol_{l}": g for l, g in zip(CLASS_LABELS, r["recon_vol_by_class"])})
    if flat:
        with open(RES / f"helios_{variant}_per_run.csv", "w", newline="") as f:
            w = csv.DictWriter(f, fieldnames=list(dict.fromkeys(k for r in flat for k in r)))
            w.writeheader()
            w.writerows(flat)

    print(f"{'scan':7s} {'config':6s} {'n':>3s} {'volbias%':>8s} {'medVolErr%':>10s} "
          + " ".join(f"{l+'cm':>7s}" for l in CLASS_LABELS)
          + f" {'stemD%':>7s} {'brR%':>6s} {'covGT':>5s} {'rankAcc':>7s}")
    for scan in ("hi", "lo", "hinoisy"):
        for cfg in CONFIG_ORDER:
            g = [r for r in ok if r["scan"] == scan and r["config"] == cfg]
            if not g:
                continue
            gt = np.array([r["gt_volume_m3"] for r in g])
            rc = np.array([r["recon_volume_m3"] for r in g])
            gtc = np.sum([r["gt_vol_by_class"] for r in g], axis=0)
            rcc = np.sum([r["recon_vol_by_class"] for r in g], axis=0)
            cls = ["   -   " if gtc[i] < 1e-6 else f"{100*(rcc[i]/gtc[i]-1):+7.0f}"
                   for i in range(len(CLASS_LABELS))]
            sd = np.array([(r["recon_stem_diam_m"] - r["gt_stem_diam_m"]) / r["gt_stem_diam_m"]
                           for r in g if r["gt_stem_diam_m"] == r["gt_stem_diam_m"]
                           and r["recon_stem_diam_m"] == r["recon_stem_diam_m"]])
            print(f"{scan:7s} {cfg:6s} {len(g):3d} {100*(rc.sum()/gt.sum()-1):+8.1f} "
                  f"{100*np.median(rc/gt-1):+10.1f} " + " ".join(cls)
                  + f" {100*np.median(sd):+7.1f} "
                  f"{100*np.median([r['radius_relerr_branch'] for r in g]):+6.0f} "
                  f"{np.median([r['cov_gt'] for r in g]):5.2f} "
                  f"{np.median([r['rank_accuracy'] for r in g]):7.2f}")
    # GT volume distribution by class (context: how much volume sits in fine wood)
    gtc = np.sum([r["gt_vol_by_class"] for r in ok if r["scan"] == "hi" and r["config"] == "app"], axis=0)
    if gtc.sum() > 0:
        print("GT volume share by diameter class: "
              + ", ".join(f"{l} cm {100*v/gtc.sum():.0f}%" for l, v in zip(CLASS_LABELS, gtc)))




def compare(variants: list[str], scans=("hi", "lo", "hinoisy"), configs=("n30", "app", "n120", "full", "vox10", "vox20")) -> None:
    """One line per variant x scan: volume bias per config, spread across configs,
    1-2 cm and 2-5 cm class error at 'full', stem diameter and rank accuracy."""
    print(f"\n{'variant':16s} {'scan':7s} " + " ".join(f"{c:>7s}" for c in configs)
          + f" {'spread':>7s} {'1-2cm':>6s} {'2-5cm':>6s} {'stemD%':>7s} {'rank':>5s}")
    for v in variants:
        runs = [r for r in load(v) if r.get("success")]
        for scan in scans:
            row, ok = [], True
            for cfg in configs:
                g = [r for r in runs if r["scan"] == scan and r["config"] == cfg]
                if len(g) < 13:
                    ok = False
                    row.append(float("nan"))
                    continue
                row.append(100 * (sum(r["recon_volume_m3"] for r in g)
                                  / sum(r["gt_volume_m3"] for r in g) - 1))
            g = [r for r in runs if r["scan"] == scan and r["config"] in configs]
            if not g:
                continue
            full = [r for r in g if r["config"] == "full"] or g
            gtc = np.sum([r["gt_vol_by_class"] for r in full], axis=0)
            rcc = np.sum([r["recon_vol_by_class"] for r in full], axis=0)
            sd = [(r["recon_stem_diam_m"] / r["gt_stem_diam_m"] - 1) for r in g
                  if r["gt_stem_diam_m"] == r["gt_stem_diam_m"] and r["recon_stem_diam_m"] == r["recon_stem_diam_m"]]
            vals = [x for x in row if x == x]
            print(f"{v:16s} {scan:7s} " + " ".join(f"{x:+7.1f}" for x in row)
                  + f" {max(vals)-min(vals) if vals else float('nan'):7.1f}"
                  + f" {100*(rcc[1]/gtc[1]-1):+6.0f} {100*(rcc[2]/gtc[2]-1):+6.0f}"
                  + f" {100*np.median(sd):+7.1f} {np.median([r['rank_accuracy'] for r in g]):5.2f}"
                  + ("" if ok else "  (incomplete)"))


if __name__ == "__main__":
    args = sys.argv[1:]
    if args and args[0] == "--compare":
        compare(args[1:] or ["baseline"])
    else:
        for v in (args or ["baseline"]):
            summarize(v)

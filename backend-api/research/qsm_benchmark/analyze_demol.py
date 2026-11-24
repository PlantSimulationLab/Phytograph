"""Score the Demol QSM benchmark runs (run_demol.py) against harvest data.

Writes ``results/demol_per_tree.csv`` and ``results/demol_summary.csv`` (both
committed) and prints the summary table. Harvest volumes in the source CSV are
litres; everything here is m^3.

Reference ("truth") columns from Destructive_and_qsm_data_DEMOL.csv:
  Volume_total_tree_harvested -- whole-tree woody volume from fresh mass and
                                 fresh density (L)
  Volume_stem_harvested       -- main stem volume (L)
  qsm_mean_volume             -- published TreeQSM total volume, mean of the
                                 optimal-parameter QSM repetitions (L)
  qsm_stem_volumes            -- published TreeQSM stem volume (L)
"""

from __future__ import annotations

import csv
import json
import sys
from pathlib import Path

import numpy as np

HERE = Path(__file__).resolve().parent
REPO = HERE.parents[2]
DATA = REPO / "example-datasets" / "qsm_benchmark" / "demol2021"
OUT = HERE / "out" / "demol"
RES = HERE / "results"
SPECIES = {"FEXC": "Fraxinus excelsior", "FSYL": "Fagus sylvatica",
           "LXDC": "Larix decidua", "PSYLA": "Pinus sylvestris",
           "PSYLB": "Pinus sylvestris"}


def ccc(x: np.ndarray, y: np.ndarray) -> float:
    """Lin's concordance correlation coefficient."""
    mx, my = x.mean(), y.mean()
    sxy = ((x - mx) * (y - my)).mean()
    return float(2 * sxy / (x.var() + y.var() + (mx - my) ** 2))


def stats(est: np.ndarray, ref: np.ndarray) -> dict:
    rel = (est - ref) / ref
    r = np.corrcoef(est, ref)[0, 1]
    return {
        "n": int(len(ref)),
        "bias_m3": float((est - ref).mean()),
        "rel_bias_pct": float(100 * (est.sum() - ref.sum()) / ref.sum()),
        "mean_rel_err_pct": float(100 * rel.mean()),
        "mape_pct": float(100 * np.abs(rel).mean()),
        "rmse_m3": float(np.sqrt(((est - ref) ** 2).mean())),
        "rrmse_pct": float(100 * np.sqrt(((est - ref) ** 2).mean()) / ref.mean()),
        "r2": float(r ** 2),
        "ccc": ccc(est, ref),
    }


def load_harvest() -> dict[str, dict]:
    rows = {}
    with open(DATA / "Destructive_and_qsm_data_DEMOL.csv") as f:
        for r in csv.DictReader(f):
            site, num = r["tree_name"].split("-")
            rows[f"{site}{int(num)}"] = r
    return rows


def load_rtwig() -> dict[str, dict]:
    p = RES / "demol_rtwig.csv"
    if not p.exists():
        return {}
    with open(p) as f:
        return {r["tree"]: r for r in csv.DictReader(f)}


CONFIG_ORDER = ["n30", "app", "r60", "r60s1", "r60s2", "n120", "r120", "n250", "full", "vox10", "vox20", "vox40"]


def main(variant: str = "baseline") -> None:
    harvest = load_harvest()
    rtwig = load_rtwig()
    per_tree = []
    vdir = OUT / variant
    for cfg_dir in sorted(vdir.iterdir()) if vdir.is_dir() else []:
        for p in sorted(cfg_dir.glob("*.json")):
            rec = json.loads(p.read_text())
            h = harvest.get(rec["tree"])
            if h is None:
                continue  # cloud without harvest record (FEXC12)
            site = "".join(ch for ch in rec["tree"] if ch.isalpha())
            row = {
                "tree": rec["tree"], "site": site, "species": SPECIES[site],
                "config": rec["config"], "success": rec["success"],
                "n_points_raw": rec["n_points_raw"], "n_points_used": rec["n_points_used"],
                "seconds": round(rec["seconds"], 2),
                "dbh_cm": float(h["DBH"]), "height_m": float(h["TH_felled"]),
                "ref_total_m3": float(h["Volume_total_tree_harvested"]) / 1000,
                "ref_stem_m3": float(h["Volume_stem_harvested"]) / 1000,
                "treeqsm_total_m3": float(h["qsm_mean_volume"]) / 1000,
                "treeqsm_stem_m3": float(h["qsm_stem_volumes"]) / 1000,
            }
            if rec["tree"] in rtwig:
                row["rtwig_total_m3"] = float(rtwig[rec["tree"]]["rtwig_total_m3"])
                row["rtwig_stem_m3"] = float(rtwig[rec["tree"]]["rtwig_stem_m3"])
            if rec["success"]:
                m = rec["metrics"]
                row.update(
                    phyto_total_m3=m["total_woody_volume_m3"],
                    phyto_stem_m3=m["stem_volume_m3"],
                    phyto_branch_m3=m["branch_volume_m3"],
                    phyto_height_m=m["tree_height_m"],
                    phyto_scaffolds=m["n_scaffolds"],
                    n_cylinders=rec["n_cylinders"],
                )
            per_tree.append(row)
    if not per_tree:
        sys.exit("No runs found; run run_demol.py first.")

    RES.mkdir(exist_ok=True)
    cols = list(dict.fromkeys(k for r in per_tree for k in r))
    with open(RES / f"demol_{variant}_per_tree.csv", "w", newline="") as f:
        w = csv.DictWriter(f, fieldnames=cols)
        w.writeheader()
        w.writerows(per_tree)

    summary = []
    cfgs = sorted({r["config"] for r in per_tree},
                  key=lambda c: CONFIG_ORDER.index(c) if c in CONFIG_ORDER else 99)
    for cfg in cfgs:
        rows = [r for r in per_tree if r["config"] == cfg and r["success"]]
        for group in ["all", *sorted({r["site"] for r in rows})]:
            g = rows if group == "all" else [r for r in rows if r["site"] == group]
            ref_t = np.array([r["ref_total_m3"] for r in g])
            ref_s = np.array([r["ref_stem_m3"] for r in g])
            methods = [("phytograph", "phyto_total_m3", "phyto_stem_m3"),
                       ("treeqsm_published", "treeqsm_total_m3", "treeqsm_stem_m3")]
            if all("rtwig_total_m3" in r for r in g):
                methods.append(("treeqsm_rtwig", "rtwig_total_m3", "rtwig_stem_m3"))
            for method, kt, ks in methods:
                if method != "phytograph" and cfg != "app":
                    continue  # config-independent; report once
                summary.append({"config": cfg if method == "phytograph" else "-",
                                "group": group, "method": method, "quantity": "total",
                                **stats(np.array([r[kt] for r in g]), ref_t)})
                summary.append({"config": cfg if method == "phytograph" else "-",
                                "group": group, "method": method, "quantity": "stem",
                                **stats(np.array([r[ks] for r in g]), ref_s)})
    with open(RES / f"demol_{variant}_summary.csv", "w", newline="") as f:
        w = csv.DictWriter(f, fieldnames=list(summary[0]))
        w.writeheader()
        for s in summary:
            w.writerow({k: (round(v, 4) if isinstance(v, float) else v) for k, v in s.items()})

    print(f"{'config':6s} {'group':6s} {'method':18s} {'qty':5s} {'n':>3s} "
          f"{'relbias%':>9s} {'MAPE%':>7s} {'rRMSE%':>7s} {'R2':>5s} {'CCC':>5s}")
    for s in summary:
        print(f"{s['config']:6s} {s['group']:6s} {s['method']:18s} {s['quantity']:5s} "
              f"{s['n']:3d} {s['rel_bias_pct']:9.1f} {s['mape_pct']:7.1f} "
              f"{s['rrmse_pct']:7.1f} {s['r2']:5.2f} {s['ccc']:5.2f}")


if __name__ == "__main__":
    for v in (sys.argv[1:] or ["baseline"]):
        main(v)

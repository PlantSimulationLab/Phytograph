"""Compare variants run on a tree subset (any number of trees): total-volume
bias per density config, spread, and volume error by diameter class at 'full'.
Usage: venv/bin/python research/qsm_benchmark/compare_subset.py VARIANT [VARIANT ...]"""
import glob, json, sys
import numpy as np
L = ["<1", "1-2", "2-5", "5-10", "10-20"]
CFG = ["n30", "app", "full", "vox20"]
print(f"{'variant':34s} " + " ".join(f"{c:>6s}" for c in CFG) + f" {'sprd':>5s} | full: "
      + " ".join(f"{l:>6s}" for l in L) + "  rank")
for v in sys.argv[1:]:
    R = [json.load(open(p)) for p in glob.glob(f"research/qsm_benchmark/out/helios/{v}/*.json")]
    R = [r for r in R if r.get("success")]
    row = []
    for c in CFG:
        g = [r for r in R if r["config"] == c]
        row.append(100 * (sum(r["recon_volume_m3"] for r in g) / sum(r["gt_volume_m3"] for r in g) - 1)
                   if g else float("nan"))
    g = [r for r in R if r["config"] == "full"]
    gt = np.sum([r["gt_vol_by_class"] for r in g], 0)
    rc = np.sum([r["recon_vol_by_class"] for r in g], 0)
    print(f"{v:34s} " + " ".join(f"{x:+6.0f}" for x in row) + f" {np.nanmax(row)-np.nanmin(row):5.0f} | "
          + " ".join(f"{100*(b/a-1):+6.0f}" for a, b in zip(gt[:5], rc[:5]))
          + f"  {np.median([r['rank_accuracy'] for r in R]):.2f}")

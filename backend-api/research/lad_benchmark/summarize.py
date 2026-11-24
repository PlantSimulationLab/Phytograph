"""Headline tables from results/<split>_runs.csv.

Boxes (box_sph, box_plano, asym: random leaves, the inversion's own assumptions) and plants
(almond, olive, walnut, row: clumped foliage) are summarized separately, as medians over
scenes. Writes results/<split>_summary_*.csv and prints them as Markdown.

Usage (from backend-api/):
    venv/bin/python research/lad_benchmark/summarize.py --split test
"""
from __future__ import annotations

import argparse
import sys
from pathlib import Path

import numpy as np
import pandas as pd

sys.path.insert(0, str(Path(__file__).resolve().parent))
from common import RESULTS

BOXES = ["box_sph", "box_plano", "asym"]
PLANTS = ["almond", "olive", "walnut", "row"]
TOOLS = ["phytograph", "amapvox", "voxladrt", "voxladrt30", "amapvox_asis"]
SCANS = ["base", "onepos", "coarse", "noise", "multi", "multiwide"]


def _group(scene):
    return "boxes" if scene in BOXES else "plants" if scene in PLANTS else "other"


def md(df: pd.DataFrame, fmt="{:.1f}") -> str:
    cols = list(df.columns)
    out = ["| " + " | ".join(str(c) for c in cols) + " |",
           "|" + "|".join("---" for _ in cols) + "|"]
    for _, r in df.iterrows():
        out.append("| " + " | ".join(fmt.format(v) if isinstance(v, (float, np.floating))
                                     and np.isfinite(v) else ("" if isinstance(v, float) else str(v))
                                     for v in r) + " |")
    return "\n".join(out)


def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--split", required=True)
    args = ap.parse_args()
    df = pd.read_csv(RESULTS / f"{args.split}_runs.csv")
    df["group"] = df["scene"].map(_group)
    out = {}

    # 1. Head-to-head: beta, 0.5 m, every scan, median over scenes per group
    h = df[(df.config == "beta") & (df.voxel == 0.5) & df.group.isin(["boxes", "plants"])
           & df.tool.isin(TOOLS)]
    rows = []
    for (grp, scan, tool), g in h.groupby(["group", "scan", "tool"]):
        rows.append(dict(group=grp, scan=scan, tool=tool, n_scenes=len(g),
                         total_err_med=g.total_err_pct.median(),
                         abs_total_err_med=g.total_err_pct.abs().median(),
                         vox_relbias_med=g.vox_relbias_pct.median(),
                         vox_r2_med=g.vox_r2.median(),
                         vox_rmse_med=g.vox_rmse.median(),
                         profile_rrmse_med=g.profile_rrmse_pct.median(),
                         coverage_med=g.coverage_pct.median()))
    s1 = pd.DataFrame(rows)
    s1["scan"] = pd.Categorical(s1.scan, SCANS)
    s1["tool"] = pd.Categorical(s1.tool, TOOLS)
    s1 = s1.sort_values(["group", "scan", "tool"])
    out["headtohead"] = s1

    # 2. Per-scene, base, beta, 0.5 m: total error per tool
    b = df[(df.config == "beta") & (df.voxel == 0.5) & (df.scan == "base") & df.tool.isin(TOOLS)]
    out["perscene_base"] = b.pivot_table(index="scene", columns="tool", values="total_err_pct") \
        .reindex(columns=[t for t in TOOLS if t in set(b.tool)]).reset_index()
    out["perscene_base_r2"] = b.pivot_table(index="scene", columns="tool", values="vox_r2") \
        .reindex(columns=[t for t in TOOLS if t in set(b.tool)]).reset_index()

    # 3. Voxel size: base, beta
    v = df[(df.config == "beta") & (df.scan == "base") & df.group.isin(["boxes", "plants"])
           & df.tool.isin(["phytograph", "amapvox", "voxladrt"])]
    out["voxel"] = v.groupby(["group", "voxel", "tool"]).total_err_pct.median().unstack("tool").reset_index()

    # 4. Leaf-angle configurations (base, 0.5 m)
    gcfg = df[(df.scan == "base") & (df.voxel == 0.5) & df.config.isin(["beta", "sph", "tri"])
              & df.tool.isin(["phytograph", "amapvox", "voxladrt"])]
    gcfg = gcfg.assign(run=gcfg.tool + ":" + gcfg.config)
    out["gconfig"] = gcfg.pivot_table(index="scene", columns="run", values="total_err_pct").reset_index()

    # 5. Phytograph extras (base, 0.5 m)
    p = df[(df.tool == "phytograph") & (df.voxel == 0.5) & (df.scan == "base")]
    keep = ["scene", "config", "g_mean_est", "g_mean_true", "g_err_pct", "ci_n", "ci_coverage_pct",
            "under_n", "under_leaf_area_pct", "under_relbias_pct", "filled_n", "filled_relbias_pct"]
    out["phyto_extras"] = p[[c for c in keep if c in p]].sort_values(["config", "scene"])

    # 6. Ablations
    abl = []
    for scene in sorted(set(df.scene)):
        for scan in SCANS:
            sel = df[(df.scene == scene) & (df.scan == scan) & (df.voxel == 0.5)]
            def val(tool, config, col="total_err_pct"):
                x = sel[(sel.tool == tool) & (sel.config == config)][col]
                return float(x.iloc[0]) if len(x) else np.nan
            abl.append(dict(scene=scene, scan=scan,
                            beta=val("phytograph", "beta"),
                            first_beta=val("phytograph", "first_beta"),
                            gapfill_beta=val("phytograph", "gapfill_beta"),
                            nowood_beta=val("phytograph", "nowood_beta"),
                            noscreen_beta=val("phytograph_noscreen", "beta"),
                            tri=val("phytograph", "tri"), fill_tri=val("phytograph", "fill")))
    a = pd.DataFrame(abl)
    out["ablations"] = a.dropna(subset=["beta"])

    # 7. Wood scene
    w = df[(df.scene == "almond_wood") & (df.voxel == 0.5)]
    cols = ["config", "tool", "total_err_pct", "wood_est", "wood_true"]
    out["wood"] = w[[c for c in cols if c in w]]

    # 8. Diagnostics: clumping removed, fine scan
    d = df[(df.config.isin(["beta", "tri"])) & (df.tool.isin(["phytograph", "amapvox", "voxladrt"]))
           & (df.scene.isin(["almond", "olive", "almond_shuf", "olive_shuf"])) & (df.scan == "base")]
    out["clumping"] = d.pivot_table(index=["scene", "voxel"], columns=["tool", "config"],
                                    values="total_err_pct").reset_index()
    f = df[(df.scan == "fine") & (df.tool == "phytograph")]
    out["fine"] = f[[c for c in ["scene", "config", "total_err_pct", "g_mean_est", "g_mean_true",
                                 "g_err_pct"] if c in f]]

    for k, t in out.items():
        t.to_csv(RESULTS / f"{args.split}_summary_{k}.csv", index=False, float_format="%.4g")
        print(f"\n### {k}\n")
        print(md(t))


if __name__ == "__main__":
    main()

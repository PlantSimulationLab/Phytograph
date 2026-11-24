"""Score every tool's voxel LAD against the exact truth.

Each tool's output is mapped onto the truth grid by voxel centre (never by linear index:
Helios is k-major, VoxLAD_RT y-first, AMAPVox i/j/k). For each run:

    est       LAD per voxel, NaN where the tool gives no estimate
    retained  voxels the tool itself reports as measured:
                Phytograph  finite and not under_sampled (its occlusion screen)
                AMAPVox     finite (plantAreaDensity's pulse.min = 5; values above pad.max = 5
                            are capped at 5 and counted in n_capped; amapvox_nocap lifts it)
                VoxLAD_RT   probed (total path > 0); "voxladrt30" also requires a total
                            path >= 30 m, the threshold of its File 13

Metrics (definitions fixed in PROTOCOL.md):
    total_err_pct      (sum of est x V over retained voxels) / true leaf area in the grid - 1
    coverage_pct       share of the true leaf area lying in retained voxels
    vox_*              per-voxel bias / RMSE / R^2 / relative bias of LAD on the COMMON set:
                       voxels holding true leaf area that every tool in the comparison retains
    profile_rrmse_pct  RMSE of the per-layer leaf area the tool reports (retained voxels only)
                       over the mean true layer leaf area
Phytograph extras (own retained voxels): G(theta) error against the true per-voxel G, Pimont
95% CI coverage (per voxel and group), and the bias of under_sampled vs retained voxels.

Usage (from backend-api/):
    venv/bin/python research/lad_benchmark/score.py --split dev
writes results/<split>_runs.csv (one row per run) and prints a summary.
"""
from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

import numpy as np
import pandas as pd

sys.path.insert(0, str(Path(__file__).resolve().parent))
from common import (BASE_VOXEL, DIAG_SCANS, OUT, RESULTS, SCENES, SCENES_DIR, VOXEL_SIZES, Grid, matrix,
                    run_dir, scene_dir)

EPS = 1e-9
VOXLAD_OCC_M = 30.0


def load_truth(split, scene, voxel):
    t = np.load(SCENES_DIR / split / f"{scene}__truth.npz")
    meta = json.loads((SCENES_DIR / split / f"{scene}__truth.json").read_text())
    g = Grid(tuple(meta["grid_lo"]), tuple(meta["grid_size"]))
    k = f"{voxel:g}"
    return g, t[f"leaf_area_{k}"], t[f"wood_area_{k}"], t[f"true_g_{k}"], meta


def _ijk(center, g: Grid, voxel):
    return np.floor((np.asarray(center) - np.asarray(g.lo)) / voxel + 1e-9).astype(int)


def load_phyto(split, scene, scan, voxel, config, g):
    p = run_dir("phytograph", split, scene, scan) / f"phytograph_{config}_v{voxel:g}.npz"
    if not p.exists():
        return None
    js = OUT / "phytograph" / split / f"{scene}__{scan}__{config}__v{voxel:g}.json"
    summary = json.loads(js.read_text())["result"] if js.exists() else {}
    a = np.load(p)
    dims = g.dims(voxel)
    ijk = _ijk(a["center"], g, voxel)
    out = {}
    for k in a.files:
        if k == "center":
            continue
        arr = np.full(dims, np.nan)
        arr[ijk[:, 0], ijk[:, 1], ijk[:, 2]] = a[k]
        out[k] = arr
    lad = np.where(np.abs(out["lad"]) < EPS, 0.0, out["lad"])
    under = out["under_sampled"] == 1
    filled = out["lad_filled"] == 1
    retained = np.isfinite(lad) & ~under & ~filled
    return dict(est=lad, retained=retained, extra=out, summary=summary)


def load_amapvox(split, scene, scan, voxel, config, g, column="pad_attenuation_FPL_unbiasedMLE"):
    p = run_dir("amapvox", split, scene, scan) / f"amapvox_{config}_v{voxel:g}.csv"
    if not p.exists():
        return None
    d = pd.read_csv(p)
    dims = g.dims(voxel)
    est = np.full(dims, np.nan)
    est[d["i"], d["j"], d["k"]] = d[column]
    nsamp = np.zeros(dims)
    nsamp[d["i"], d["j"], d["k"]] = d["nbSampling"]
    return dict(est=est, retained=np.isfinite(est), extra=dict(nbSampling=nsamp),
                n_capped=int((d[column] >= 5 - 1e-9).sum()) if config != "beta_nocap" else 0)


def load_voxladrt(split, scene, scan, voxel, config, g, screened=False):
    p = run_dir("voxladrt", split, scene, scan) / f"v{voxel:g}" / f"voxladrt_{config}.npz"
    if not p.exists():
        return None
    a = np.load(p)
    path = a["path_total"]
    est = np.where(path > 0, a["lad"], np.nan)
    ret = path > 0
    if screened:
        ret = ret & (path >= VOXLAD_OCC_M)
    return dict(est=est, retained=ret, extra=dict(path_total=path))


def _vox_metrics(est, truth_lad, mask):
    e, t = est[mask], truth_lad[mask]
    if e.size < 2:
        return dict(vox_n=int(e.size))
    res = e - t
    sst = ((t - t.mean()) ** 2).sum()
    return dict(vox_n=int(e.size), vox_bias=float(res.mean()),
                vox_rmse=float(np.sqrt((res ** 2).mean())),
                vox_r2=float(1 - (res ** 2).sum() / sst) if sst > 0 else np.nan,
                vox_r=float(np.corrcoef(e, t)[0, 1]) if e.std() > 0 else np.nan,
                vox_relbias_pct=float(100 * (e.sum() / t.sum() - 1)) if t.sum() > 0 else np.nan,
                vox_mean_true_lad=float(t.mean()))


def _profile(est, retained, truth_la, V):
    """RMSE of per-layer leaf area: what the tool reports per layer (its retained voxels;
    an unretained voxel contributes nothing, as in the tool's own total)."""
    nz = truth_la.shape[2]
    t_layer = truth_la.sum(axis=(0, 1))
    e_layer = np.array([np.nansum(np.where(retained[:, :, k], est[:, :, k], 0)) * V
                        for k in range(nz)])
    m = t_layer > 0
    if not m.any():
        return np.nan
    return float(100 * np.sqrt(((e_layer[m] - t_layer[m]) ** 2).mean()) / t_layer[m].mean())


def score_run(r, truth_la, common, V, true_total):
    est, ret = r["est"], r["retained"]
    truth_lad = truth_la / V
    tot = float(np.nansum(np.where(ret, est, 0)) * V)
    row = dict(total_est=tot, total_true=true_total,
               total_err_pct=100 * (tot / true_total - 1) if true_total > 0 else np.nan,
               coverage_pct=100 * float(truth_la[ret].sum() / truth_la.sum()) if truth_la.sum() > 0 else np.nan,
               n_retained=int(ret.sum()),
               total_all_est=float(np.nansum(est) * V),
               profile_rrmse_pct=_profile(est, ret, truth_la, V))
    row.update(_vox_metrics(est, truth_lad, common & np.isfinite(est)))
    return row


def phyto_extras(r, truth_la, true_g, V):
    x = r["extra"]
    out = {}
    veg = truth_la > 0
    ret = r["retained"]
    g = x["gtheta"]
    m = veg & ret & np.isfinite(g) & np.isfinite(true_g) & (g > 0)
    if m.any():
        out["g_mean_est"] = float(np.average(g[m], weights=truth_la[m]))
        out["g_mean_true"] = float(np.average(true_g[m], weights=truth_la[m]))
        out["g_err_pct"] = 100 * (out["g_mean_est"] / out["g_mean_true"] - 1)
        out["g_vox_rmse"] = float(np.sqrt(((g[m] - true_g[m]) ** 2).mean()))
    # Pimont per-voxel CI coverage on voxels with a valid interval
    lo, hi = x["leaf_area_ci_lower"], x["leaf_area_ci_upper"]
    civ = (x["ci_valid"] == 1) & np.isfinite(lo) & np.isfinite(hi) & veg & ret
    if civ.any():
        cov = (truth_la[civ] >= lo[civ]) & (truth_la[civ] <= hi[civ])
        out["ci_n"] = int(civ.sum())
        out["ci_coverage_pct"] = float(100 * cov.mean())
    # occlusion flag: voxels flagged under_sampled that hold leaves, raw estimate vs truth
    under = (x["under_sampled"] == 1) & veg
    if under.any():
        e = x["lad"][under]
        t = truth_la[under] / V
        ok = np.isfinite(e)
        out["under_n"] = int(under.sum())
        out["under_leaf_area_pct"] = float(100 * truth_la[under].sum() / truth_la.sum())
        if ok.any():
            out["under_relbias_pct"] = float(100 * (e[ok].sum() / t[ok].sum() - 1)) if t[ok].sum() > 0 else np.nan
    # Pimont group-scale interval (the one the docs say to report): over the voxels
    # main.py aggregates (not under_sampled, solved, finite variance), empty ones included.
    sm = r.get("summary") or {}
    if sm.get("group_ci_valid"):
        gset = (x["under_sampled"] != 1) & (x["lad_solved"] == 1) & np.isfinite(x["lad_std"])
        t_mean = float((truth_la[gset] / V).mean())
        out["group_n"] = int(gset.sum())
        out["group_mean_est"] = float(sm["group_lad_mean"])
        out["group_mean_est_check"] = float(np.nanmean(x["lad"][gset]))
        out["group_mean_true"] = t_mean
        out["group_ci_lo"] = float(sm["group_lad_ci_lower"])
        out["group_ci_hi"] = float(sm["group_lad_ci_upper"])
        out["group_ci_covers"] = int(out["group_ci_lo"] <= t_mean <= out["group_ci_hi"])
        out["group_ci_halfwidth_pct"] = float(100 * (out["group_ci_hi"] - out["group_ci_lo"])
                                              / 2 / max(out["group_mean_est"], 1e-12))
    filled = (x["lad_filled"] == 1) & veg
    if filled.any():
        e, t = x["lad"][filled], truth_la[filled] / V
        out["filled_n"] = int(filled.sum())
        out["filled_relbias_pct"] = float(100 * (np.nansum(e) / t.sum() - 1))
        out["filled_rmse"] = float(np.sqrt(np.nanmean((e - t) ** 2)))
    return out


# Variants scored alongside a comparison but never allowed to shrink its common set.
SIDE_VARIANTS = ("voxladrt30", "amapvox_asis", "amapvox_nocap", "phytograph_noscreen")
CONFIGS_SCORED = ("beta", "sph", "tri", "fill", "first_beta", "nowood_beta", "gapfill_beta")


def runs_for(split, scene, scan, voxel, config, g):
    """All tool outputs for one comparison cell (same G configuration)."""
    out = {}
    out["phytograph"] = load_phyto(split, scene, scan, voxel, config, g)
    if out["phytograph"] is not None:
        r = out["phytograph"]
        out["phytograph_noscreen"] = dict(r, retained=np.isfinite(r["est"])
                                          & ~(r["extra"]["lad_filled"] == 1))
    if config in ("beta", "sph"):
        out["amapvox"] = load_amapvox(split, scene, scan, voxel, config, g)
        out["voxladrt"] = load_voxladrt(split, scene, scan, voxel, config, g)
        out["voxladrt30"] = load_voxladrt(split, scene, scan, voxel, config, g, screened=True)
    if config == "beta":
        out["amapvox_asis"] = load_amapvox(split, scene, scan, voxel, "beta_asis", g)
        out["amapvox_nocap"] = load_amapvox(split, scene, scan, voxel, "beta_nocap", g)
    if SCENES[scene].wood:
        # AMAPVox has no leaf/wood split: its PAD holds wood too, so it is not scored
        # against leaf truth on the wood scene (PROTOCOL.md).
        for k in ("amapvox", "amapvox_asis", "amapvox_nocap"):
            out.pop(k, None)
    return {k: v for k, v in out.items() if v is not None}


def count_check(split, scene, scan, voxel):
    """Pulses AMAPVox processed (entered its voxel space) against pulses written for
    VoxLAD_RT (entering the grid): the same beams must reach both."""
    a = OUT / "amapvox" / split / f"{scene}__{scan}__v{voxel:g}.json"
    v = run_dir("voxladrt", split, scene, scan) / f"v{voxel:g}" / "trace" / "export.json"
    if not (a.exists() and v.exists()):
        return {}
    proc = json.loads(a.read_text()).get("java_shot_counts", {}).get("processed")
    written = json.loads(v.read_text())["written"]
    return dict(amapvox_shots_processed=proc, voxladrt_pulses_written=written,
                pulse_counts_match=int(proc == written) if proc is not None else np.nan)


def score_split(split: str) -> pd.DataFrame:
    rows = []
    diag = [(s, c) for s in SCENES for c in DIAG_SCANS]
    for scene, scan in matrix() + diag:
        if not (scene_dir(split, scene, scan) / "scans.json").exists():
            continue
        for voxel in (VOXEL_SIZES if scan == "base" else (BASE_VOXEL,)):
            if not (SCENES_DIR / split / f"{scene}__truth.npz").exists():
                continue
            g, la, wa, tg, meta = load_truth(split, scene, voxel)
            V = voxel ** 3
            true_total = float(la.sum())
            for config in CONFIGS_SCORED:
                runs = runs_for(split, scene, scan, voxel, config, g)
                if not runs:
                    continue
                veg = la > 0
                # common set: every compared tool (the screened VoxLAD_RT variant excluded,
                # so its screen does not shrink the set the others are scored on)
                common = veg.copy()
                for k, r in runs.items():
                    if k not in SIDE_VARIANTS:
                        common &= r["retained"]
                for tool, r in runs.items():
                    row = dict(split=split, scene=scene, scan=scan, voxel=voxel, config=config,
                               tool=tool, wood_scene=SCENES[scene].wood)
                    row.update(score_run(r, la, common, V, true_total))
                    if "n_capped" in r:
                        row["n_capped"] = r["n_capped"]
                    if tool == "phytograph":
                        row.update(count_check(split, scene, scan, voxel))
                    own = veg & r["retained"]
                    row.update({f"own_{k}": v for k, v in
                                _vox_metrics(r["est"], la / V, own & np.isfinite(r["est"])).items()})
                    if tool in ("phytograph", "phytograph_noscreen"):
                        row.update(phyto_extras(r, la, tg, V))
                        if SCENES[scene].wood and "wad" in r["extra"]:
                            wad = r["extra"]["wad"]
                            row["wood_est"] = float(np.nansum(np.where(r["retained"], wad, 0)) * V)
                            row["wood_true"] = float(wa.sum())
                    rows.append(row)
    return pd.DataFrame(rows)


def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--split", required=True)
    args = ap.parse_args()
    df = score_split(args.split)
    RESULTS.mkdir(parents=True, exist_ok=True)
    out = RESULTS / f"{args.split}_runs.csv"
    df.to_csv(out, index=False, float_format="%.5g")
    pd.set_option("display.width", 200)
    cols = ["scene", "scan", "voxel", "config", "tool", "total_err_pct", "coverage_pct",
            "vox_n", "vox_relbias_pct", "vox_rmse", "vox_r2", "profile_rrmse_pct"]
    print(df[[c for c in cols if c in df]].to_string(index=False, float_format=lambda x: f"{x:.3g}"))
    print(f"\n-> {out}")


if __name__ == "__main__":
    main()

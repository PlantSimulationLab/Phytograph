"""The QSM results window's numbers, ported from the renderer.

A line-for-line port of ``src/renderer/lib/qsmDistributions.ts`` (what the app's
QSM "View results" window computes from a model already in memory): the
coverage scorecard, the reconstructed DBH, the stem taper, the branch-angle
and coverage histograms, the vertical profile and the per-shoot table. Pinned
to the TypeScript by ``src/shared/qsmSummary.contract.json``.

Coverage is an occlusion diagnostic, not a pass/fail: terrestrial LiDAR sees
one side of each branch, so even a good model has modest raw coverage. Every
coverage figure is weighted by woody volume so the trunk and scaffolds
dominate.
"""
from __future__ import annotations

import math
from typing import Any, Callable, Dict, List, Optional, Sequence

SURF_COV_FULL_TRUST = 0.7
LOW_COVERAGE = 0.1


def _length(c) -> float:
    d = [c["end"][k] - c["start"][k] for k in range(3)]
    return math.sqrt(d[0] * d[0] + d[1] * d[1] + d[2] * d[2])


def _volume(c) -> float:
    return math.pi * c["radius"] * c["radius"] * _length(c)


def _mid_z(c) -> float:
    return (c["start"][2] + c["end"][2]) * 0.5


def _axis(c):
    d = [c["end"][k] - c["start"][k] for k in range(3)]
    n = math.sqrt(d[0] * d[0] + d[1] * d[1] + d[2] * d[2])
    if n < 1e-12:
        return None
    return (d[0] / n, d[1] / n, d[2] / n)


def _base_z(cyls) -> float:
    m = math.inf
    for c in cyls:
        m = min(m, c["start"][2], c["end"][2])
    return m if math.isfinite(m) else 0.0


def _top_z(cyls) -> float:
    m = -math.inf
    for c in cyls:
        m = max(m, c["start"][2], c["end"][2])
    return m if math.isfinite(m) else 0.0


def _low(c) -> bool:
    return c.get("surf_cov") is not None and c["surf_cov"] < LOW_COVERAGE


def _trust(c) -> float:
    if c.get("surf_cov") is None:
        return 0.0
    return min(1.0, max(0.0, c["surf_cov"] / SURF_COV_FULL_TRUST))


def taper_profile(cyls) -> List[Dict[str, Any]]:
    base = _base_z(cyls)
    pts = [{"height_m": _mid_z(c) - base, "diameter_mm": 2 * c["radius"] * 1000,
            "low_coverage": _low(c)} for c in cyls if c["rank"] == 0]
    return sorted(pts, key=lambda p: p["height_m"])   # stable, as Array.sort


def diameter_at_height(cyls, height_m: float) -> Optional[float]:
    prof = taper_profile(cyls)
    if not prof:
        return None
    if height_m < prof[0]["height_m"] or height_m > prof[-1]["height_m"]:
        return None
    for i in range(1, len(prof)):
        a, b = prof[i - 1], prof[i]
        if a["height_m"] <= height_m <= b["height_m"]:
            span = b["height_m"] - a["height_m"]
            if span < 1e-9:
                return a["diameter_mm"]
            t = (height_m - a["height_m"]) / span
            return a["diameter_mm"] + t * (b["diameter_mm"] - a["diameter_mm"])
    return prof[-1]["diameter_mm"]


def _histogram(values: Sequence[float], lo: float, hi: float, n: int) -> Dict[str, Any]:
    width = (hi - lo) / n
    h = {"bin_centers": [lo + (b + 0.5) * width for b in range(n)], "bin_width": width,
         "counts": [0] * n, "total": 0, "excluded": 0}
    for v in values:
        if not math.isfinite(v):
            h["excluded"] += 1
            continue
        b = int(math.floor((v - lo) / width))
        b = min(max(b, 0), n - 1)
        h["counts"][b] += 1
        h["total"] += 1
    return h


def _fork_angle(parent, child) -> Optional[float]:
    pa, ca = (_axis(parent) if parent else None), _axis(child)
    if not pa or not ca:
        return None
    cos = min(1.0, max(0.0, abs(pa[0] * ca[0] + pa[1] * ca[1] + pa[2] * ca[2])))
    return (math.acos(cos) * 180) / math.pi


def branch_angles(cyls, shoots) -> List[float]:
    by_id = {c["cyl_id"]: c for c in cyls}
    out = []
    for s in shoots:
        if s["parent_cyl_id"] < 0 or not s["cylinder_ids"]:
            continue
        parent, child = by_id.get(s["parent_cyl_id"]), by_id.get(s["cylinder_ids"][0])
        if parent is None or child is None:
            continue
        a = _fork_angle(parent, child)
        if a is not None:
            out.append(a)
    return out


def height_profile(cyls, n_bins: int = 20) -> List[Dict[str, float]]:
    base, top = _base_z(cyls), _top_z(cyls)
    span = top - base
    width = span / n_bins if span > 1e-9 else 1.0
    out = [{"height_lo_m": b * width, "height_hi_m": (b + 1) * width,
            "height_mid_m": (b + 0.5) * width, "volume_m3": 0.0, "length_m": 0.0}
           for b in range(n_bins)]
    for c in cyls:
        h = _mid_z(c) - base
        b = int(math.floor(h / width)) if span > 1e-9 else 0
        b = min(max(b, 0), n_bins - 1)
        out[b]["volume_m3"] += _volume(c)
        out[b]["length_m"] += _length(c)
    return out


def _vol_median(cyls, value: Callable[[Any], Optional[float]]) -> float:
    pairs, total = [], 0.0
    for c in cyls:
        v = value(c)
        if v is None:
            continue
        w = _volume(c)
        pairs.append((v, w))
        total += w
    if total <= 0:
        return math.nan
    pairs.sort(key=lambda p: p[0])
    cum = 0.0
    for v, w in pairs:
        cum += w
        if cum >= total / 2:
            return v
    return pairs[-1][0]


def coverage(cyls) -> Dict[str, Any]:
    mad = lambda c: None if c.get("mad") is None else c["mad"] * 1000  # noqa: E731
    total = trust = well = low = 0.0
    for c in cyls:
        v = _volume(c)
        total += v
        trust += v * _trust(c)
        if c.get("surf_cov") is not None and c["surf_cov"] >= SURF_COV_FULL_TRUST:
            well += v
        if _low(c):
            low += v
    mean_trust = trust / total if total > 0 else 0.0
    with_metric = sum(1 for c in cyls if c.get("surf_cov") is not None)
    grade = "high" if mean_trust >= 0.6 else "moderate" if mean_trust >= 0.35 else "low"
    return {
        "vol_median_surf_cov": _vol_median(cyls, lambda c: c.get("surf_cov")),
        "vol_mean_trust": mean_trust,
        "well_covered_vol_frac": well / total if total > 0 else 0.0,
        "vol_median_mad_mm": _vol_median(cyls, mad),
        "low_coverage_vol_frac": low / total if total > 0 else 0.0,
        "metric_coverage_frac": with_metric / len(cyls) if cyls else 0.0,
        "grade": grade,
    }


def shoot_rows(cyls, shoots) -> List[Dict[str, Any]]:
    by_id = {c["cyl_id"]: c for c in cyls}
    rows = []
    for s in shoots:
        sc = [by_id[i] for i in s["cylinder_ids"] if i in by_id]
        if not sc:
            continue
        angle = None
        if s["parent_cyl_id"] >= 0:
            angle = _fork_angle(by_id.get(s["parent_cyl_id"]), sc[0])
        cov = _vol_median(sc, lambda c: c.get("surf_cov"))
        cov = cov if math.isfinite(cov) else None
        rows.append({"shoot_id": s["shoot_id"], "rank": s["rank"],
                     "length_m": sum(_length(c) for c in sc),
                     "base_diameter_mm": 2 * sc[0]["radius"] * 1000,
                     "branch_angle_deg": angle, "child_count": len(s["child_shoot_ids"]),
                     "surf_cov": cov, "low_coverage": cov is not None and cov < LOW_COVERAGE})
    return rows


def summary(cyls, shoots, *, breast_height_m: float = 1.3, angle_bins: int = 18,
            height_bins: int = 20, cov_bins: int = 20, mad_bins: int = 20,
            mad_max_mm: float = 20.0) -> Dict[str, Any]:
    surf = [c["surf_cov"] for c in cyls if c.get("surf_cov") is not None]
    mads = [c["mad"] * 1000 for c in cyls if c.get("mad") is not None]
    cov_h = _histogram(surf, 0.0, 1.0, cov_bins)
    cov_h["excluded"] += len(cyls) - len(surf)
    mad_h = _histogram(mads, 0.0, mad_max_mm, mad_bins)
    mad_h["excluded"] += len(cyls) - len(mads)
    angles = branch_angles(cyls, shoots)
    return {
        "coverage": coverage(cyls),
        "dbh_mm": diameter_at_height(cyls, breast_height_m),
        "breast_height_m": breast_height_m,
        "taper": taper_profile(cyls),
        "branch_angles_deg": angles,
        "branch_angle_histogram": _histogram(angles, 0.0, 90.0, angle_bins),
        "height_profile": height_profile(cyls, height_bins),
        "surf_cov_histogram": cov_h,
        "mad_histogram": mad_h,
        "shoots": shoot_rows(cyls, shoots),
    }

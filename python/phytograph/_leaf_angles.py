"""Leaf angle distributions of a triangle mesh, ported from the renderer.

A port of ``src/renderer/lib/leafAngleDistribution.ts`` (the app's Leaf Angle
Distribution window) and the triangle geometry it uses from
``pointCloudHelpers.ts``: per triangle, its inclination (zenith of the face
normal: 0 deg horizontal leaf, 90 vertical) and azimuth, AREA-WEIGHTED; the
measured G(theta), the area-weighted mean |n . v| with v toward the scanner
that saw the triangle (nadir +Z with no scanner); and least-squares de Wit and
moment-matched Beta (Goel & Strebel) fits. The inclination density is g(theta),
leaf area per unit inclination angle, the convention the de Wit archetypes are
written in (spherical = sin theta). Pinned to the TypeScript by
``src/shared/leafAngles.contract.json``.
"""
from __future__ import annotations

import math
from typing import Any, Dict, Optional, Sequence

import numpy as np

CELL_OUTSIDE = 0xFFFFFFFF
ORGAN_LEAF = 1

DE_WIT_MODELS = ("planophile", "erectophile", "plagiophile", "extremophile", "spherical",
                 "uniform")
# Goel & Strebel (1984) Beta fits to the de Wit forms, (mu, nu): nu pulls toward
# vertical, mu toward horizontal (Helios's convention).
DE_WIT_BETA = {"planophile": (2.770, 1.172), "erectophile": (1.172, 2.770),
               "plagiophile": (3.326, 3.326), "extremophile": (0.433, 0.433),
               "spherical": (1.101, 1.930), "uniform": (1.000, 1.000)}


def _geometry(vertices: np.ndarray, faces: np.ndarray, refs: Optional[np.ndarray]):
    """Per triangle: area, inclination (deg), azimuth (deg, NaN for a
    near-horizontal face), raw normal, its length and centroid."""
    a, b, c = (vertices[faces[:, i]] for i in range(3))
    n = np.cross(b - a, c - a)
    ln = np.sqrt((n * n).sum(axis=1))
    area = 0.5 * ln
    ok = ln >= 1e-20
    safe = np.where(ok, ln, 1.0)
    incl = np.where(ok, np.degrees(np.arccos(np.minimum(1.0, np.abs(n[:, 2] / safe)))), np.nan)
    cen = (a + b + c) / 3.0
    o = n.copy()
    if refs is not None:
        has = np.isfinite(refs).all(axis=1)
        flip = np.where(has, ((refs - cen) * n).sum(axis=1) < 0, n[:, 2] < 0)
    else:
        flip = n[:, 2] < 0
    o[flip] *= -1.0
    h = np.hypot(o[:, 0], o[:, 1])
    az = np.degrees(np.arctan2(o[:, 1], o[:, 0]))
    az = np.where(az < 0, az + 360.0, az)
    az = np.where(ok & (h >= 1e-12), az, np.nan)
    return area, incl, az, n, ln, cen


def _gtheta_terms(n, ln, cen, refs):
    """area * |n . v| per triangle, v toward the scanner (else nadir)."""
    v = np.zeros_like(cen)
    v[:, 2] = 1.0
    if refs is not None:
        has = np.isfinite(refs).all(axis=1)
        d = refs - cen
        dl = np.sqrt((d * d).sum(axis=1))
        use = has & (dl >= 1e-20)
        v[use] = d[use] / dl[use, None]
    safe = np.where(ln >= 1e-20, ln, 1.0)
    proj = np.abs((n * v).sum(axis=1) / safe)
    return 0.5 * ln * proj


def _density(angles, areas, width, bins):
    w = np.zeros(bins)
    keep = np.isfinite(angles) & (areas > 0)
    idx = np.clip(np.floor(angles[keep] / width).astype(np.int64), 0, bins - 1)
    np.add.at(w, idx, areas[keep])
    total = float(areas[keep].sum())
    centers = [(k + 0.5) * width for k in range(bins)]
    dens = (w / (total * width)).tolist() if total > 0 else [0.0] * bins
    return {"bin_centers": centers, "bin_width": width, "density": dens, "total_area": total}


def de_wit_curve(model: str, centers: Sequence[float]) -> list:
    """A de Wit archetype as a per-degree density at ``centers`` (deg)."""
    out = []
    for deg in centers:
        t = math.radians(deg)
        g = {"planophile": 2 / math.pi * (1 + math.cos(2 * t)),
             "erectophile": 2 / math.pi * (1 - math.cos(2 * t)),
             "plagiophile": 2 / math.pi * (1 - math.cos(4 * t)),
             "extremophile": 2 / math.pi * (1 + math.cos(4 * t)),
             "spherical": math.sin(t), "uniform": 2 / math.pi}[model]
        out.append(g * math.pi / 180)
    return out


def fit_de_wit(hist: Dict[str, Any]) -> Optional[Dict[str, Any]]:
    if hist["total_area"] <= 0:
        return None
    d = hist["density"]
    mean = sum(d) / len(d)
    ss_tot = sum((x - mean) ** 2 for x in d) or 1e-30
    scores = []
    for m in DE_WIT_MODELS:
        curve = de_wit_curve(m, hist["bin_centers"])
        sse = sum((x - y) ** 2 for x, y in zip(d, curve))
        scores.append({"model": m, "sse": sse, "r2": 1 - sse / ss_tot})
    scores.sort(key=lambda s: s["sse"])                  # stable, as Array.sort
    return {"best": scores[0]["model"], "scores": scores}


def _lgamma(x: float) -> float:
    """Lanczos (g=7, n=9), as the renderer computes it."""
    c = (0.99999999999980993, 676.5203681218851, -1259.1392167224028, 771.32342877765313,
         -176.61502916214059, 12.507343278686905, -0.13857109526572012,
         9.9843695780195716e-6, 1.5056327351493116e-7)
    if x < 0.5:
        return math.log(math.pi / math.sin(math.pi * x)) - _lgamma(1 - x)
    x -= 1
    a = c[0]
    tmp = x + 7 + 0.5
    for i in range(1, 9):
        a += c[i] / (x + i)
    return 0.5 * math.log(2 * math.pi) + (x + 0.5) * math.log(tmp) - tmp + math.log(a)


def beta_curve(nu: float, mu: float, centers: Sequence[float]) -> list:
    log_b = _lgamma(nu) + _lgamma(mu) - _lgamma(nu + mu)
    out = []
    for deg in centers:
        t = min(1 - 1e-9, max(1e-9, deg / 90))
        out.append(math.exp((nu - 1) * math.log(t) + (mu - 1) * math.log(1 - t) - log_b) / 90)
    return out


def fit_beta(hist: Dict[str, Any]) -> Optional[Dict[str, Any]]:
    if hist["total_area"] <= 0:
        return None
    c, w, d = hist["bin_centers"], hist["bin_width"], hist["density"]
    tbar = sum(dk * w * (ck / 90) for ck, dk in zip(c, d))
    var = sum(dk * w * (ck / 90 - tbar) ** 2 for ck, dk in zip(c, d))
    if var <= 0:
        return None
    tot = tbar * (1 - tbar) / var - 1
    if tot <= 0:
        return None
    nu, mu = tbar * tot, (1 - tbar) * tot
    mean = sum(d) / len(d)
    ss_tot = sum((x - mean) ** 2 for x in d) or 1e-30
    sse = sum((x - y) ** 2 for x, y in zip(d, beta_curve(nu, mu, c)))
    return {"nu": nu, "mu": mu, "mean_inclination_deg": tbar * 90, "sse": sse,
            "r2": 1 - sse / ss_tot}


def distributions(vertices, faces, *, cell_ids=None, scan_ids=None, scan_origins=None,
                  organ_codes=None, by_cell: bool = False, inclination_bins: int = 18,
                  azimuth_bins: int = 36):
    """One distribution for the whole mesh, or ``{cell_id: distribution}``
    over the cells present (triangles outside the grid dropped)."""
    v = np.asarray(vertices, dtype=np.float64).reshape(-1, 3)
    f = np.asarray(faces, dtype=np.int64).reshape(-1, 3)
    keep = np.ones(len(f), dtype=bool)
    if organ_codes is not None and len(organ_codes) == len(f):
        keep &= np.asarray(organ_codes) == ORGAN_LEAF     # a plant's leaves, not its stems
    refs = None
    if scan_ids is not None and scan_origins is not None:
        origins = np.asarray(scan_origins, dtype=np.float64).reshape(-1, 3)
        sid = np.asarray(scan_ids, dtype=np.int64)
        refs = np.full((len(f), 3), np.nan)
        ok = (sid >= 0) & (sid < len(origins))
        refs[ok] = origins[sid[ok]]
    area, incl, az, n, ln, cen = _geometry(v, f, refs)
    gterm = _gtheta_terms(n, ln, cen, refs)

    def one(mask):
        a = np.where(mask, area, 0.0)
        inc = _density(np.where(mask, incl, np.nan), a, 90.0 / inclination_bins,
                       inclination_bins)
        azh = _density(np.where(mask, az, np.nan), a, 360.0 / azimuth_bins, azimuth_bins)
        gm = mask & (ln >= 1e-20)
        g_area = float(area[gm].sum())
        return {"inclination": inc, "azimuth": azh,
                "gtheta": float(gterm[gm].sum()) / g_area if g_area > 0 else None,
                "de_wit": fit_de_wit(inc), "beta": fit_beta(inc)}

    if not by_cell:
        return one(keep)
    if cell_ids is None:
        raise ValueError("by_cell needs per-triangle cell ids (a leaf_triangulate mesh)")
    cid = np.asarray(cell_ids, dtype=np.int64)
    cells = sorted(int(c) for c in np.unique(cid) if c != CELL_OUTSIDE and c >= 0)
    return {c: one(keep & (cid == c)) for c in cells}

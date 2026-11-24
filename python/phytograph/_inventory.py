"""The tree inventory's stand summary and CSV files, ported from the renderer.

A port of ``src/renderer/lib/standSummary.ts`` (the Tree Inventory window's
Stand tab: stems/ha, basal area, QMD, Lorey's height, cover, biomass by Chave
2014, Jenkins 2003 or QSM volume) and the CSV writers of
``src/renderer/lib/treeInventory.ts`` (the tree list, stem curve and batch-QSM
files). Pinned to the TypeScript by ``src/shared/treeInventory.contract.json``:
the CSVs byte for byte.
"""
from __future__ import annotations

import math
import re
from decimal import ROUND_HALF_UP, Decimal
from typing import Any, Dict, Iterable, List, Mapping, Optional, Sequence

JENKINS_GROUPS = {
    "aspen_alder_cottonwood_willow": (-2.2094, 2.3867, 70),
    "soft_maple_birch": (-1.9123, 2.3651, 66),
    "mixed_hardwood": (-2.4800, 2.4835, 56),
    "hard_maple_oak_hickory_beech": (-2.0127, 2.4342, 73),
    "cedar_larch": (-2.0336, 2.2592, 250),
    "douglas_fir": (-2.2304, 2.4435, 210),
    "true_fir_hemlock": (-2.5384, 2.4814, 230),
    "pine": (-2.5356, 2.4349, 180),
    "spruce": (-2.0773, 2.3323, 250),
    "woodland_juniper_oak_mesquite": (-0.7152, 1.7029, 78),
}
BIOMASS_METHODS = ("none", "chave2014", "jenkins2003", "qsm")

TREE_LIST_CSV_HEADER = (
    "scan_name", "tree_id", "species", "status", "label",
    "stem_x", "stem_y", "ground_z",
    "dbh_m", "dbh_rms_m", "dbh_arc_coverage", "dbh_max_gap_deg", "dbh_n_inliers", "dbh_method",
    "breast_height_ref_z",
    "height_m", "lean_deg", "lean_azimuth_deg",
    "crown_base_height_m", "crown_projected_area_m2",
    "crown_diameter_mean_m", "crown_diameter_equiv_m", "crown_max_width_m", "crown_perp_width_m",
    "crown_ellipse_eccentricity", "crown_offset_m", "crown_offset_azimuth_deg",
    "crown_volume_voxel_m3", "basal_area_m2", "slenderness",
    "ground_source", "n_points", "flags",
    "hegyi_index", "n_competitors", "crown_overlap_m2", "crown_overlap_fraction", "edge",
    "qsm_woody_volume_m3", "agb_kg", "agb_method")
STEM_CURVE_CSV_HEADER = ("scan_name", "tree_id", "axial_m", "height_m", "x", "y", "z",
                         "diameter_m", "rms_m", "arc_coverage", "n_points", "ok")
TREE_QSM_CSV_HEADER = (
    "scan_name", "tree_id", "success", "error", "points_in_tree", "points_used", "thin_method",
    "wood_only", "n_cylinders", "n_shoots", "total_woody_volume_m3", "stem_volume_m3",
    "branch_volume_m3", "trunk_diameter_mm", "tcsa_m2", "tree_height_m", "total_length_m",
    "n_scaffolds", "n_shoots_total", "max_rank", "canopy_width_m", "canopy_height_m",
    "fractal_dimension", "fractal_r2")


def fixed(v: Any, digits: int = 4) -> str:
    """``v.toFixed(digits)`` for a finite number, else empty: the exact binary
    value rounded half up, as JavaScript does (Python's format rounds half to
    even)."""
    if isinstance(v, bool) or not isinstance(v, (int, float)) or not math.isfinite(v):
        return ""
    if v == 0:
        return f"{0:.{digits}f}"
    return str(Decimal(float(v)).quantize(Decimal(1).scaleb(-digits), rounding=ROUND_HALF_UP))


def csv_cell(v: Any) -> str:
    s = "" if v is None else str(v)
    return '"' + s.replace('"', '""') + '"' if re.search(r'[",\n]', s) else s


def _rows(header: Sequence[str], rows: Iterable[Sequence[Any]]) -> str:
    return "\n".join(",".join(csv_cell(c) for c in r) for r in [header, *rows]) + "\n"


def _js_bool(v: Any) -> str:
    return "true" if v else "false"


def _js_str(v: Any) -> str:
    """``String(v)`` for the scalars these files hold."""
    if v is None:
        return "null"
    if isinstance(v, bool):
        return _js_bool(v)
    if isinstance(v, float) and v.is_integer():
        return str(int(v))
    return str(v)


def tree_biomass_kg(t: Mapping[str, Any], method: str, wood_density: float,
                    qsm_volume_m3: Optional[float] = None,
                    jenkins_group: str = "mixed_hardwood") -> Optional[float]:
    dbh, h = t.get("dbh_m"), t.get("height_m")
    if method == "jenkins2003":
        if dbh is None or not dbh > 0:
            return None
        b0, b1, _ = JENKINS_GROUPS[jenkins_group]
        return math.exp(b0 + b1 * math.log(dbh * 100))
    if method == "chave2014":
        if dbh is None or h is None or not dbh > 0 or not h > 0:
            return None
        d = dbh * 100
        return 0.0673 * math.pow(wood_density * d * d * h, 0.976)
    if method == "qsm":
        if qsm_volume_m3 is None or not qsm_volume_m3 > 0:
            return None
        return qsm_volume_m3 * wood_density * 1000
    return None


def _histogram(values: List[float], width: float) -> List[Dict[str, float]]:
    if not values or not width > 0:
        return []
    k0 = math.floor(min(values) / width + 1e-9)
    n = math.floor(max(values) / width + 1e-9) - k0 + 1

    def edge(k: int) -> float:       # Math.round(x * 1e9) / 1e9, halves up
        return math.floor((k0 + k) * width * 1e9 + 0.5) / 1e9

    bins = [{"lo": edge(k), "hi": edge(k + 1), "count": 0} for k in range(n)]
    for v in values:
        bins[min(n - 1, max(0, math.floor(v / width + 1e-9) - k0))]["count"] += 1
    return bins


def stand_trees(trees, edits, s) -> List[Mapping[str, Any]]:
    out = []
    for t in trees:
        if t.get("dbh_m") is None or not t["dbh_m"] * 100 >= s["min_dbh_cm"]:
            continue
        if s["exclude_dead"] and (edits.get(t["tree_id"]) or {}).get("status") == "dead":
            continue
        out.append(t)
    return out


def summarize_stand(trees, edits, s, plot_area_m2, crown_union_area_m2, qsm_volumes):
    stand = stand_trees(trees, edits, s)
    entered = s["plot_area_m2"] is not None and s["plot_area_m2"] > 0
    area = s["plot_area_m2"] if entered else (plot_area_m2 if plot_area_m2 and plot_area_m2 > 0
                                              else None)
    per_ha = (lambda x: x / area * 10000) if area else (lambda x: None)
    n = len(stand)
    d = [t["dbh_m"] for t in stand]
    g = [math.pi / 4 * x * x for x in d]
    with_h = [t for t in stand if t.get("height_m") is not None and math.isfinite(t["height_m"])]
    g_h = sum(gi * t["height_m"] for gi, t in zip(g, stand) if t.get("height_m") is not None)
    g_with_h = sum(gi for gi, t in zip(g, stand) if t.get("height_m") is not None)
    biomass, missing, extrap = None, 0, 0
    if s["biomass"] != "none":
        biomass = 0.0
        for t in stand:
            b = tree_biomass_kg(t, s["biomass"], s["wood_density"], qsm_volumes.get(t["tree_id"]),
                                s["jenkins_group"])
            if b is None:
                missing += 1
            else:
                biomass += b
            if s["biomass"] == "jenkins2003" and \
                    (t.get("dbh_m") or 0) * 100 > JENKINS_GROUPS[s["jenkins_group"]][2]:
                extrap += 1
    cover = (min(1.0, crown_union_area_m2 / area)
             if crown_union_area_m2 is not None and area else None)
    return {
        "plot_area_m2": area,
        "plot_area_source": "entered" if entered else ("measured" if area else "none"),
        "n_trees": n, "stems_per_ha": per_ha(n), "basal_area_m2_per_ha": per_ha(sum(g)),
        "qmd_cm": math.sqrt(sum(x * x for x in d) / n) * 100 if n else None,
        "lorey_height_m": g_h / g_with_h if g_with_h > 0 else None,
        "mean_height_m": (sum(t["height_m"] for t in with_h) / len(with_h)) if with_h else None,
        "max_height_m": max(t["height_m"] for t in with_h) if with_h else None,
        "canopy_cover": cover, "biomass_kg": biomass,
        "biomass_mg_per_ha": None if biomass is None else per_ha(biomass / 1000),
        "biomass_trees_missing": missing, "biomass_trees_beyond_equation_range": extrap,
        "dbh_histogram": _histogram([x * 100 for x in d], s["dbh_class_cm"]),
        "height_histogram": _histogram([t["height_m"] for t in with_h], s["height_class_m"]),
    }


def stand_csv(scan_name: str, sm: Dict[str, Any], s: Dict[str, Any]) -> str:
    m = s["biomass"]
    rows = [
        ["scan_name", scan_name, ""],
        ["plot_area", fixed(sm["plot_area_m2"], 2), "m2"],
        ["plot_area_source", sm["plot_area_source"], ""],
        ["min_dbh", fixed(s["min_dbh_cm"], 1), "cm"],
        ["exclude_dead", _js_bool(s["exclude_dead"]), ""],
        ["n_trees", str(sm["n_trees"]), ""],
        ["stems_per_ha", fixed(sm["stems_per_ha"], 1), "1/ha"],
        ["basal_area_per_ha", fixed(sm["basal_area_m2_per_ha"], 3), "m2/ha"],
        ["qmd", fixed(sm["qmd_cm"], 2), "cm"],
        ["lorey_height", fixed(sm["lorey_height_m"], 2), "m"],
        ["mean_height", fixed(sm["mean_height_m"], 2), "m"],
        ["max_height", fixed(sm["max_height_m"], 2), "m"],
        ["canopy_cover", fixed(sm["canopy_cover"], 4), "fraction"],
        ["biomass_method", m, ""],
        ["wood_density", fixed(s["wood_density"], 3) if m in ("chave2014", "qsm") else "", "g/cm3"],
        ["jenkins_group", s["jenkins_group"] if m == "jenkins2003" else "", ""],
        ["biomass", fixed(sm["biomass_kg"], 1), "kg"],
        ["biomass_per_ha", fixed(sm["biomass_mg_per_ha"], 3), "Mg/ha"],
        ["biomass_trees_missing", "" if m == "none" else str(sm["biomass_trees_missing"]), ""],
        ["biomass_trees_beyond_equation_range",
         str(sm["biomass_trees_beyond_equation_range"]) if m == "jenkins2003" else "", ""],
        [],
        ["class", "lo", "hi", "count"],
        *[["dbh_cm", fixed(b["lo"], 1), fixed(b["hi"], 1), str(b["count"])]
          for b in sm["dbh_histogram"]],
        *[["height_m", fixed(b["lo"], 1), fixed(b["hi"], 1), str(b["count"])]
          for b in sm["height_histogram"]],
    ]
    return _rows(("metric", "value", "unit"), rows)


def tree_list_csv(scan_name, trees, edits, qsm_volumes=None, biomass_kg=None,
                  biomass_method: Optional[str] = None) -> str:
    qsm_volumes, biomass_kg = qsm_volumes or {}, biomass_kg or {}
    rows = []
    for t in trees:
        e = edits.get(t["tree_id"]) or {}
        d = t.get("dbh") or None
        base = t.get("stem_base") or [None, None]
        rows.append([
            scan_name, str(t["tree_id"]), e.get("species", ""), e.get("status", ""), e.get("label", ""),
            fixed(base[0]), fixed(base[1]), fixed(t.get("ground_z")),
            fixed(t.get("dbh_m")), fixed((d or {}).get("rms_m")),
            fixed((d or {}).get("arc_coverage"), 3), fixed((d or {}).get("max_gap_deg"), 1),
            str(d["n_inliers"]) if d else "", (d or {}).get("method") or "",
            fixed(t.get("breast_height_ref_z")),
            fixed(t.get("height_m")), fixed(t.get("lean_deg"), 2), fixed(t.get("lean_azimuth_deg"), 1),
            fixed(t.get("crown_base_height_m")), fixed(t.get("crown_projected_area_m2")),
            fixed(t.get("crown_diameter_mean_m")), fixed(t.get("crown_diameter_equiv_m")),
            fixed(t.get("crown_max_width_m")), fixed(t.get("crown_perp_width_m")),
            fixed(t.get("crown_ellipse_eccentricity")), fixed(t.get("crown_offset_m")),
            fixed(t.get("crown_offset_azimuth_deg"), 1),
            fixed(t.get("crown_volume_voxel_m3")), fixed(t.get("basal_area_m2"), 6),
            fixed(t.get("slenderness"), 2),
            t.get("ground_source") or "", _js_str(t.get("n_points")), ";".join(t.get("flags") or []),
            fixed(t.get("hegyi_index")),
            "" if t.get("n_competitors") is None else _js_str(t["n_competitors"]),
            fixed(t.get("crown_overlap_m2")), fixed(t.get("crown_overlap_fraction"), 3),
            "" if t.get("edge") is None else _js_str(t["edge"]),
            fixed(qsm_volumes.get(t["tree_id"]), 5),
            fixed(biomass_kg.get(t["tree_id"]), 2),
            biomass_method if biomass_method and biomass_kg.get(t["tree_id"]) is not None else "",
        ])
    return _rows(TREE_LIST_CSV_HEADER, rows)


def stem_curve_csv(scan_name, rows) -> str:
    srt = sorted(rows, key=lambda r: (r["tree_id"], r["axial_m"]))
    return _rows(STEM_CURVE_CSV_HEADER, [[
        scan_name, str(r["tree_id"]), fixed(r.get("axial_m"), 3), fixed(r.get("height_m"), 3),
        fixed(r.get("x")), fixed(r.get("y")), fixed(r.get("z")), fixed(r.get("diameter_m")),
        fixed(r.get("rms_m")), fixed(r.get("arc_coverage"), 3), _js_str(r.get("n_points")),
        _js_bool(r.get("ok"))] for r in srt])


def tree_qsm_csv(scan_name, records) -> str:
    rows = []
    for r in sorted(records, key=lambda r: r["tree_id"]):
        m = r.get("metrics") or None
        fr = (m or {}).get("fractal") or {}
        rows.append([
            scan_name, str(r["tree_id"]), _js_bool(r.get("success")), r.get("error") or "",
            _js_str(r.get("points_in_tree")), _js_str(r.get("points_used")),
            _js_str(r.get("thin_method")), _js_str(r.get("wood_only")),
            _js_str(r.get("n_cylinders")), _js_str(r.get("n_shoots")),
            fixed((m or {}).get("total_woody_volume_m3"), 6), fixed((m or {}).get("stem_volume_m3"), 6),
            fixed((m or {}).get("branch_volume_m3"), 6), fixed((m or {}).get("trunk_diameter_mm"), 1),
            fixed((m or {}).get("tcsa_m2"), 6), fixed((m or {}).get("tree_height_m"), 3),
            fixed((m or {}).get("total_length_m"), 3),
            _js_str(m["n_scaffolds"]) if m else "", _js_str(m["n_shoots_total"]) if m else "",
            _js_str(m["max_rank"]) if m else "",
            fixed((m or {}).get("canopy_width_m"), 3), fixed((m or {}).get("canopy_height_m"), 3),
            fixed(fr.get("dimension"), 3), fixed(fr.get("r_squared"), 4)])
    return _rows(TREE_QSM_CSV_HEADER, rows)

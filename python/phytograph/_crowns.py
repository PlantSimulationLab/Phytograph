"""The crown table the app writes (a port of ``src/renderer/lib/crownExport.ts``
and the file-name helpers of ``exportObjects.ts``), pinned to the TypeScript by
``src/shared/crownCsv.contract.json``."""
from __future__ import annotations

import re
from typing import Any, List, Optional, Sequence, Tuple

from ._inventory import csv_cell, fixed

CROWN_CSV_HEADER = (
    "scan_name", "tree_instance_id", "shape", "tree_height_m", "crown_volume_m3",
    "crown_center_x", "crown_center_y", "crown_center_z",
    "crown_dim_x_m", "crown_dim_y_m", "crown_dim_z_m",
    "crown_surface_area_m2", "num_points_used", "strictness",
    "param_a_m", "param_b_m", "param_c_m", "param_base_radius_m", "param_height_m",
    "param_alpha_m", "param_alpha_auto", "mesh_vertices", "mesh_triangles", "mesh_file")
_LABEL_EXTENSION = re.compile(r"\.[A-Za-z0-9]{1,8}$")


def _js_round(v: Any) -> str:
    import math
    if isinstance(v, bool) or not isinstance(v, (int, float)) or not math.isfinite(v):
        return ""
    return str(int(math.floor(v + 0.5)))


def _js_str(v: Any) -> str:
    if isinstance(v, bool):
        return "true" if v else "false"
    if isinstance(v, float) and v.is_integer():
        return str(int(v))
    return str(v)


def export_base_name(raw: str) -> str:
    tail = re.split(r"[\\/]", raw.strip())[-1]
    return _LABEL_EXTENSION.sub("", tail).strip()


def object_file_slug(label: str, index: int) -> str:
    raw = _LABEL_EXTENSION.sub("", label.strip())
    slug = re.sub(r"[^A-Za-z0-9._-]+", "_", raw)
    slug = re.sub(r"^[._]+|[._]+$", "", slug)[:64]
    slug = re.sub(r"^[._]+|[._]+$", "", slug)
    return slug or str(index)


def mesh_file_name(base: str, scan_name: str, tree_id: int, ext: str, used: set) -> str:
    suffix = f"tree{tree_id}" if tree_id > 0 else "crown"
    stem = f"{base}_{object_file_slug(scan_name, 0)}_{suffix}"
    cand, n = f"{stem}.{ext}", 2
    while cand.lower() in used:
        cand, n = f"{stem}_{n}.{ext}", n + 1
    used.add(cand.lower())
    return cand


def crown_csv(rows: Sequence[Tuple[str, dict, Optional[str]]], strictness: float) -> str:
    out: List[List[str]] = [list(CROWN_CSV_HEADER)]
    for scan_name, c, mesh_file in rows:
        m, p = c.get("metrics") or {}, c.get("params") or {}
        cen, dims = m.get("crown_center") or [None] * 3, m.get("crown_dims_m") or [None] * 3
        out.append([
            scan_name, str(c.get("tree_instance_id")), str(c.get("shape")),
            fixed(m.get("tree_height_m")), fixed(m.get("crown_volume_m3")),
            fixed(cen[0]), fixed(cen[1]), fixed(cen[2]), fixed(dims[0]), fixed(dims[1]), fixed(dims[2]),
            fixed(m.get("surface_area_m2")), _js_str(m.get("num_points_used")), _js_str(strictness),
            fixed(p.get("a_m")), fixed(p.get("b_m")), fixed(p.get("c_m")),
            fixed(p.get("base_radius_m")), fixed(p.get("height_m")),
            fixed(p.get("alpha_m")), "" if "alpha_auto" not in p else _js_str(p["alpha_auto"]),
            _js_round(m.get("num_vertices")), _js_round(m.get("num_triangles")), mesh_file or ""])
    return "\n".join(",".join(csv_cell(v) for v in r) for r in out) + "\n"

"""The app's QSM tube mesh and its OBJ/PLY files, ported from the renderer.

Ported line for line from ``src/renderer/lib/qsmTube.ts`` (the tube geometry
the viewport draws) and ``src/renderer/lib/qsmExport.ts`` (File → Export QSM as
OBJ or PLY), so a script writes the mesh the user saw. Both sides are pinned by
``src/shared/qsmMesh.contract.json``: vitest asserts the TypeScript output
equals it exactly, pytest that this port matches its structure exactly and its
numbers to rounding (the two languages' ``cos``/``sin``/``acos`` may differ in
the last bit).

Each SHOOT is one continuous tube: a ring of vertices per node, swept along the
shoot's centerline with a rotation-minimizing frame, radius continuous across
joints, no end caps (a shoot overlaps its parent at a fork).

One deliberate difference: the app stores a QSM's leaves in float32 and writes
them at that precision; this port writes them at full precision.
"""
from __future__ import annotations

import math
import re
from decimal import ROUND_HALF_UP, Decimal
from typing import Any, Dict, List, Optional, Sequence, Tuple

Vec3 = Tuple[float, float, float]

MIN_RADIUS = 1e-5
DEFAULT_TEXTURE_TILE_SIZE = 0.25
TUBE_SEGMENTS = 12

RANK_COLOR_HEXES = ["#b08d57", "#e8552d", "#3e9bff", "#2fcf6b", "#b76bff", "#ff5fa8"]
BARK_FALLBACK_HEX = "#8b6f47"
LEAF_GREEN = (0.35, 0.6, 0.25)


# -- number spelling --------------------------------------------------------

def js_num(x: float) -> str:
    """``String(x)`` for a JS number (``1`` not ``1.0``, ``1e-7`` not ``1e-07``)."""
    v = float(x)
    if v != v:
        return "NaN"
    if v in (math.inf, -math.inf):
        return "Infinity" if v > 0 else "-Infinity"
    if v == 0:
        return "0"
    a = abs(v)
    if 1e-4 <= a < 1e16:
        r = repr(v)
        if "e" not in r:
            return r[:-2] if r.endswith(".0") else r
    from .results import _js_number
    return _js_number(v)


_SIX = Decimal("0.000001")


def f6(x: float) -> str:
    """``x.toFixed(6)``: the exact binary value rounded half up (away from
    zero), where Python's ``%.6f`` rounds half to even. Non-finite -> 0."""
    v = float(x)
    if not math.isfinite(v) or v == 0:
        return "0.000000"
    return str(Decimal(v).quantize(_SIX, rounding=ROUND_HALF_UP))


# -- vectors ----------------------------------------------------------------

def _sub(a: Sequence[float], b: Sequence[float]) -> Vec3:
    return (a[0] - b[0], a[1] - b[1], a[2] - b[2])


def _norm(v: Sequence[float]) -> float:
    return math.sqrt(v[0] * v[0] + v[1] * v[1] + v[2] * v[2])


def _cross(a: Sequence[float], b: Sequence[float]) -> Vec3:
    return (a[1] * b[2] - a[2] * b[1], a[2] * b[0] - a[0] * b[2], a[0] * b[1] - a[1] * b[0])


def _normalize(v: Sequence[float]) -> Vec3:
    n = _norm(v)
    if n == 0:
        return (0.0, 0.0, 0.0)
    return (v[0] / n, v[1] / n, v[2] / n)


def _dot(a: Sequence[float], b: Sequence[float]) -> float:
    return a[0] * b[0] + a[1] * b[1] + a[2] * b[2]


def _rotate_about_axis(v: Vec3, axis: Vec3, angle: float) -> Vec3:
    c, s = math.cos(angle), math.sin(angle)
    k = _dot(axis, v) * (1 - c)
    cr = _cross(axis, v)
    return (v[0] * c + cr[0] * s + axis[0] * k,
            v[1] * c + cr[1] * s + axis[1] * k,
            v[2] * c + cr[2] * s + axis[2] * k)


def wraps_for_radius(radius: float, tile_size: float) -> int:
    if not tile_size > 0:
        return 1
    return max(1, _js_round((2 * math.pi * radius) / tile_size))


def _js_round(x: float) -> int:
    """``Math.round``: halves go up (toward +inf), not to even."""
    return int(math.floor(x + 0.5))


# -- polylines and frames ---------------------------------------------------

def build_shoot_polylines(cylinders: Sequence[Dict[str, Any]],
                          shoots: Sequence[Dict[str, Any]]) -> List[Dict[str, Any]]:
    by_id = {c["cyl_id"]: c for c in cylinders}
    out = []
    for s in shoots:
        cyls = [by_id[i] for i in s["cylinder_ids"] if i in by_id]
        if not cyls:
            continue
        nodes: List[Vec3] = [tuple(float(v) for v in cyls[0]["start"])]
        radii = [max(float(cyls[0]["radius"]), MIN_RADIUS)]
        for i in range(1, len(cyls)):
            a, b = cyls[i - 1]["end"], cyls[i]["start"]
            nodes.append(((a[0] + b[0]) * 0.5, (a[1] + b[1]) * 0.5, (a[2] + b[2]) * 0.5))
            radii.append(max(0.5 * (cyls[i - 1]["radius"] + cyls[i]["radius"]), MIN_RADIUS))
        nodes.append(tuple(float(v) for v in cyls[-1]["end"]))
        radii.append(max(float(cyls[-1]["radius"]), MIN_RADIUS))
        out.append({"shoot_id": s["shoot_id"], "rank": s["rank"], "nodes": nodes, "radii": radii})
    return out


def _pick_initial(ax: Vec3) -> Vec3:
    init: Vec3 = (1.0, 0.0, 0.0)
    if abs(_dot(ax, init)) > 0.95:
        init = (0.0, 1.0, 0.0)
    if abs(ax[2]) > 0.95:
        init = (1.0, 0.0, 0.0)
    return _normalize(_cross(ax, init))


def build_tube_frame(nodes: Sequence[Vec3]) -> Tuple[List[Vec3], List[Vec3]]:
    m = len(nodes)
    axial: List[Vec3] = []
    prev_valid: Vec3 = (0.0, 0.0, 1.0)
    for i in range(m):
        if i == 0:
            a = _sub(nodes[1], nodes[0])
        elif i == m - 1:
            a = _sub(nodes[m - 1], nodes[m - 2])
        else:
            f, g = _sub(nodes[i], nodes[i - 1]), _sub(nodes[i + 1], nodes[i])
            a = ((f[0] + g[0]) * 0.5, (f[1] + g[1]) * 0.5, (f[2] + g[2]) * 0.5)
        if _norm(a) < 1e-8:
            a = prev_valid
        else:
            a = _normalize(a)
            prev_valid = a
        axial.append(a)
    radial: List[Vec3] = [_pick_initial(axial[0])]
    for i in range(1, m):
        r = radial[i - 1]
        rot = _cross(axial[i - 1], axial[i])
        if _norm(rot) > 1e-5:
            angle = math.acos(max(-1.0, min(1.0, _dot(axial[i - 1], axial[i]))))
            r = _rotate_about_axis(r, _normalize(rot), angle)
        d = _dot(r, axial[i])
        r = (r[0] - d * axial[i][0], r[1] - d * axial[i][1], r[2] - d * axial[i][2])
        if _norm(r) < 1e-6:
            r = _pick_initial(axial[i])
        radial.append(_normalize(r))
    return axial, radial


def sweep_tube(nodes: Sequence[Vec3], radii: Sequence[float], segments: int,
               tile_size: float = DEFAULT_TEXTURE_TILE_SIZE) -> Optional[Dict[str, Any]]:
    m = len(nodes)
    if m < 2:
        return None
    n = max(3, segments)
    tile = tile_size if tile_size > 0 else DEFAULT_TEXTURE_TILE_SIZE
    axial, radial = build_tube_frame(nodes)
    v_along = [0.0] * m
    arc = 0.0
    for i in range(1, m):
        arc += _norm(_sub(nodes[i], nodes[i - 1]))
        v_along[i] = arc / tile
    positions: List[Vec3] = []
    normals: List[Vec3] = []
    uvs: List[Tuple[float, float]] = []
    for i in range(m):
        orth = _normalize(_cross(radial[i], axial[i]))
        r = radii[i]
        wraps = wraps_for_radius(r, tile)
        for j in range(n + 1):
            theta = (2 * math.pi * j) / n
            c, s = math.cos(theta), math.sin(theta)
            nx = c * radial[i][0] + s * orth[0]
            ny = c * radial[i][1] + s * orth[1]
            nz = c * radial[i][2] + s * orth[2]
            positions.append((nodes[i][0] + r * nx, nodes[i][1] + r * ny,
                              nodes[i][2] + r * nz))
            normals.append((nx, ny, nz))
            uvs.append(((j / n) * wraps, v_along[i]))
    faces = []
    for i in range(m - 1):
        ra, rb = i * (n + 1), (i + 1) * (n + 1)
        for j in range(n):
            a, b, cc, d = ra + j, ra + j + 1, rb + j, rb + j + 1
            faces.append((a, cc, b))
            faces.append((b, cc, d))
    return {"positions": positions, "normals": normals, "uvs": uvs, "faces": faces,
            "ring_stride": n + 1}


def build_qsm_tubes(cylinders, shoots, segments: int = TUBE_SEGMENTS,
                    tile_size: float = DEFAULT_TEXTURE_TILE_SIZE) -> List[Dict[str, Any]]:
    out = []
    for poly in build_shoot_polylines(cylinders, shoots):
        swept = sweep_tube(poly["nodes"], poly["radii"], segments, tile_size)
        if swept is None:
            continue
        out.append({**swept, "shoot_id": poly["shoot_id"], "rank": poly["rank"],
                    "radii": poly["radii"]})
    return out


# -- colors -----------------------------------------------------------------

def hex_to_rgb(hex_: str) -> Tuple[float, float, float]:
    h = hex_.strip().lstrip("#")
    full = h[0] * 2 + h[1] * 2 + h[2] * 2 if len(h) == 3 else h
    if not re.fullmatch(r"[0-9a-fA-F]{6}", full):
        return (0.5, 0.5, 0.5)
    return (int(full[0:2], 16) / 255, int(full[2:4], 16) / 255, int(full[4:6], 16) / 255)


def _hsl_to_rgb(h: float, s: float, lum: float) -> Tuple[float, float, float]:
    hue = math.fmod(math.fmod(h, 1) + 1, 1)
    if s == 0:
        return (lum, lum, lum)
    q = lum * (1 + s) if lum < 0.5 else lum + s - lum * s
    p = 2 * lum - q

    def channel(t: float) -> float:
        if t < 0:
            t += 1
        if t > 1:
            t -= 1
        if t < 1 / 6:
            return p + (q - p) * 6 * t
        if t < 1 / 2:
            return q
        if t < 2 / 3:
            return p + (q - p) * 6 * (2 / 3 - t)
        return p

    return (channel(hue + 1 / 3), channel(hue), channel(hue - 1 / 3))


def srgb_to_linear(c: float) -> float:
    return c * 0.0773993808 if c < 0.04045 else math.pow(c * 0.9478672986 + 0.0521327014, 2.4)


def rank_color_rgb(rank: int) -> Tuple[float, float, float]:
    return hex_to_rgb(RANK_COLOR_HEXES[min(max(rank, 0), len(RANK_COLOR_HEXES) - 1)])


def shoot_color_rgb(shoot_id: int) -> Tuple[float, float, float]:
    hue = math.fmod(shoot_id * 0.61803398875, 1.0)
    red_lift = math.cos(hue * 2 * math.pi) * 0.5 + 0.5
    blue_lift = math.cos((hue - 0.66) * 2 * math.pi) * 0.5 + 0.5
    return _hsl_to_rgb(hue, 0.7, 0.54 + 0.06 * max(red_lift, blue_lift))


# -- file names ---------------------------------------------------------------

def sanitize_stem(name: str, fallback: str = "qsm") -> str:
    """``sanitizeQsmStem`` / ``sanitizeMeshName``: one rule, two fallbacks."""
    cleaned = re.sub(r'[/\\:*?"<>|]', "_", name)
    cleaned = re.sub(r"\s+", "_", cleaned)
    cleaned = re.sub(r"_+", "_", cleaned)
    cleaned = re.sub(r"^[_.]+|[_.]+$", "", cleaned).strip()
    return cleaned or fallback


def image_ext(data: bytes) -> Optional[str]:
    if data[:8] == b"\x89PNG\r\n\x1a\n":
        return ".png"
    if data[:3] == b"\xff\xd8\xff":
        return ".jpg"
    return None


# -- OBJ ---------------------------------------------------------------------

def _materials_for_tubes(tubes, color_mode: str, solid_color: str,
                         bark: Optional[bytes], base: str):
    materials: List[Dict[str, Any]] = []
    of_tube = [0] * len(tubes)
    by_key: Dict[str, int] = {}

    def claim(key: str, make) -> int:
        if key in by_key:
            return by_key[key]
        by_key[key] = len(materials)
        materials.append(make())
        return by_key[key]

    if color_mode == "shoot":
        for i, t in enumerate(tubes):
            of_tube[i] = claim(f"shoot_{t['shoot_id']}", lambda t=t: {
                "name": f"shoot_{t['shoot_id']}", "color": shoot_color_rgb(t["shoot_id"]),
                "linear": True})
    elif color_mode == "color":
        idx = claim("solid", lambda: {"name": "qsm_color", "color": hex_to_rgb(solid_color)})
        of_tube = [idx] * len(tubes)
    elif color_mode == "texture":
        ext = image_ext(bark) if bark else None
        tex = (f"{base}_bark{ext}", bark) if ext else None
        idx = claim("bark", lambda: {"name": "bark",
                                      "color": (1, 1, 1) if tex else hex_to_rgb(BARK_FALLBACK_HEX),
                                      "texture": tex})
        of_tube = [idx] * len(tubes)
    else:
        for i, t in enumerate(tubes):
            of_tube[i] = claim(f"rank_{t['rank']}", lambda t=t: {
                "name": f"rank_{t['rank']}", "color": rank_color_rgb(t["rank"])})
    return materials, of_tube


def _mtl_text(materials: List[Dict[str, Any]]) -> str:
    lines = ["# Material library exported from Phytograph", ""]
    for mat in materials:
        c = mat["color"] if mat.get("linear") else tuple(srgb_to_linear(x) for x in mat["color"])
        lines += [f"newmtl {mat['name']}", f"Ka {f6(c[0])} {f6(c[1])} {f6(c[2])}",
                  f"Kd {f6(c[0])} {f6(c[1])} {f6(c[2])}", "Ks 0.000000 0.000000 0.000000",
                  "d 1.000000", "illum 1"]
        tex = mat.get("texture")
        if tex:
            lines.append(f"map_Kd {tex[0]}")
            if mat.get("alpha"):
                lines.append(f"map_d {tex[0]}")
        lines.append("")
    return "\n".join(lines)


def _leaf_materials(leaves, base: str, used: set) -> List[Dict[str, Any]]:
    """``resolveMaterials`` over a leaf Mesh: unique sanitized names, texture
    files named ``<base>_<material><ext>``, a material with no color taking the
    mean color of its triangles' first vertices."""
    out = []
    for idx, mat in enumerate(leaves.materials):
        name = sanitize_stem(mat.name or f"material_{idx}", f"material_{idx}")
        if name in used:
            k = 2
            while f"{name}_{k}" in used:
                k += 1
            name = f"{name}_{k}"
        used.add(name)
        tex = None
        data = leaves.textures.get(mat.texture) if mat.texture else None
        ext = image_ext(data) if data else None
        if data and ext:
            tex = (f"{base}_{name}{ext}", data)
        tris = ([] if leaves.face_materials is None
                else [int(t) for t in (leaves.face_materials == idx).nonzero()[0]])
        color = tuple(mat.color) if mat.color is not None else None
        if color is None and leaves.colors is not None and tris:
            first = leaves.faces[tris, 0]
            color = tuple(float(x) for x in leaves.colors[first].mean(axis=0))
        out.append({"name": name, "color": color, "alpha": mat.has_alpha, "texture": tex,
                    "tris": tris})
    return out


def obj_bundle(cylinders, shoots, *, base_name: str, color_mode: str = "rank",
               solid_color: str = BARK_FALLBACK_HEX, bark: Optional[bytes] = None,
               tile_size: float = DEFAULT_TEXTURE_TILE_SIZE,
               leaves=None) -> List[Tuple[str, Any]]:
    """``qsmToCylinderMeshObjBundle``: ``[(file name, text or bytes), ...]``,
    the ``.obj`` first, then its ``.mtl`` and any images."""
    base = sanitize_stem(base_name)
    textured = color_mode == "texture"
    tubes = build_qsm_tubes(cylinders, shoots, TUBE_SEGMENTS,
                            tile_size if tile_size and tile_size > 0 else DEFAULT_TEXTURE_TILE_SIZE)
    materials, of_tube = _materials_for_tubes(tubes, color_mode, solid_color, bark, base)
    lines = ["# Phytograph QSM tube mesh",
             "# one continuous tube per shoot (matches the Phytograph viewport)",
             f"# cylinders: {len(cylinders)}  shoots: {len(tubes)}"]
    if materials:
        lines.append(f"mtllib {base}.mtl")
    v_off = vt_off = 0
    for ti, t in enumerate(tubes):
        lines.append(f"o shoot_{t['shoot_id']}_rank_{t['rank']}")
        lines += [f"v {js_num(p[0])} {js_num(p[1])} {js_num(p[2])}" for p in t["positions"]]
        if textured:
            lines += [f"vt {f6(u)} {f6(1 - v)}" for u, v in t["uvs"]]
        lines += [f"vn {js_num(q[0])} {js_num(q[1])} {js_num(q[2])}" for q in t["normals"]]
        mat = materials[of_tube[ti]] if materials else None
        if mat:
            lines.append(f"usemtl {mat['name']}")
        for f in t["faces"]:
            a, b, c = f[0] + 1 + v_off, f[1] + 1 + v_off, f[2] + 1 + v_off
            lines.append(f"f {a}/{a}/{a} {b}/{b}/{b} {c}/{c}/{c}" if textured
                         else f"f {a}//{a} {b}//{b} {c}//{c}")
        v_off += len(t["positions"])
        if textured:
            vt_off += len(t["uvs"])

    if leaves is not None and len(leaves.faces) > 0:
        nv, nt = len(leaves.vertices), len(leaves.faces)
        leaf_mats = _leaf_materials(leaves, base, {m["name"] for m in materials})
        has_uv = leaves.uvs is not None and len(leaves.uvs) == nv
        has_n = leaves.normals is not None and len(leaves.normals) == nv
        lines.append("o leaves")
        lines += [f"v {js_num(p[0])} {js_num(p[1])} {js_num(p[2])}" for p in leaves.vertices]
        if has_uv:
            # Mesh.uvs are already in OBJ's own convention (see Mesh).
            lines += [f"vt {f6(u)} {f6(v)}" for u, v in leaves.uvs]
        if has_n:
            lines += [f"vn {f6(q[0])} {f6(q[1])} {f6(q[2])}" for q in leaves.normals]

        def face(tri: int) -> str:
            parts = []
            for li in leaves.faces[tri]:
                v, vt = int(li) + 1 + v_off, int(li) + 1 + vt_off
                parts.append(f"{v}/{vt}/{v}" if has_uv and has_n else f"{v}/{vt}" if has_uv
                             else f"{v}//{v}" if has_n else f"{v}")
            return "f " + " ".join(parts)

        written = [False] * nt
        for m in leaf_mats:
            tris = [t for t in m["tris"] if 0 <= t < nt and not written[t]]
            if not tris:
                continue
            materials.append({"name": m["name"], "color": m["color"] or LEAF_GREEN,
                              "linear": True, "texture": m["texture"], "alpha": m["alpha"]})
            lines.append(f"usemtl {m['name']}")
            for t in tris:
                written[t] = True
                lines.append(face(t))
        orphans = [t for t in range(nt) if not written[t]]
        if orphans:
            materials.append({"name": "leaf_default", "color": LEAF_GREEN, "linear": True})
            lines.append("usemtl leaf_default")
            lines += [face(t) for t in orphans]

    files: List[Tuple[str, Any]] = [(f"{base}.obj", "\n".join(lines) + "\n")]
    if materials:
        files.append((f"{base}.mtl", _mtl_text(materials)))
        files += [m["texture"] for m in materials if m.get("texture")]
    return files


# -- PLY ---------------------------------------------------------------------

def ply_text(cylinders, shoots) -> str:
    """``qsmToCylinderMeshPly``: ASCII, each face tagged with its shoot's branch
    order and the radius at the ring it starts on."""
    tubes = build_qsm_tubes(cylinders, shoots)
    verts, faces = [], []
    off = 0
    for t in tubes:
        for p, q in zip(t["positions"], t["normals"]):
            verts.append(f"{js_num(p[0])} {js_num(p[1])} {js_num(p[2])} "
                         f"{js_num(q[0])} {js_num(q[1])} {js_num(q[2])}")
        stride, radii = t["ring_stride"], t["radii"]
        order = max(0, min(255, _js_round(t["rank"])))
        for f in t["faces"]:
            ring = min(f) // stride
            r = radii[min(ring, len(radii) - 1)]
            faces.append(f"3 {f[0] + off} {f[1] + off} {f[2] + off} {order} {js_num(r)}")
        off += len(t["positions"])
    header = ["ply", "format ascii 1.0", "comment Phytograph QSM tube mesh",
              "comment one continuous tube per shoot (matches the Phytograph viewport)",
              f"element vertex {len(verts)}", "property float x", "property float y",
              "property float z", "property float nx", "property float ny", "property float nz",
              f"element face {len(faces)}", "property list uchar int vertex_indices",
              "property uchar branch_order", "property float radius", "end_header"]
    return "\n".join(header + verts + faces) + "\n"

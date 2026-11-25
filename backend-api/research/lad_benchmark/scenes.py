"""Scene geometry with exact ground truth.

A scene is a triangle soup of leaves (and, in the second tier, wood) plus the voxel grid
it is scored on. Truth is computed from the very triangles that are ray-traced, so the
reference is exact by construction:

* leaf area per voxel: one-sided area of every leaf triangle clipped to the voxel
  (Sutherland-Hodgman against the six faces), so a leaf straddling a face is split, not
  assigned;
* wood area per voxel: total surface area of the wood triangles, clipped the same way
  (Helios internodes are closed tubes, so this is the full surface, the convention
  Phytograph's WAD uses);
* leaf inclination distribution of the whole scene (area weighted), from which the
  prescribed-G configuration fits a two-parameter beta;
* per-voxel true G(theta): area-weighted mean |n . d| of the voxel's leaves, averaged over
  the directions from each scanner to the voxel center.

Plants come from Helios PlantArchitecture. Their leaves are inserted UNTEXTURED (each leaf
is its tessellated outline, without the alpha mask), so the scanned and the scored area
are the same triangles.
"""
from __future__ import annotations

import math
import sys
from dataclasses import dataclass, field
from typing import Dict, List, Optional, Tuple

import numpy as np

from common import BACKEND, LEAF_W, REPO, Grid, SceneSpec, grid_around

for _p in (str(REPO / "pyhelios"), str(BACKEND)):
    if _p not in sys.path:
        sys.path.insert(0, _p)


@dataclass
class Geometry:
    leaf_tris: np.ndarray                 # (L,3,3) float64
    wood_tris: np.ndarray                 # (W,3,3) float64, may be empty
    grid: Grid
    meta: dict = field(default_factory=dict)

    @property
    def leaf_area(self) -> float:
        return float(tri_area(self.leaf_tris).sum())


def tri_area(t: np.ndarray) -> np.ndarray:
    if len(t) == 0:
        return np.zeros(0)
    return 0.5 * np.linalg.norm(np.cross(t[:, 1] - t[:, 0], t[:, 2] - t[:, 0]), axis=1)


def tri_normal(t: np.ndarray) -> np.ndarray:
    n = np.cross(t[:, 1] - t[:, 0], t[:, 2] - t[:, 0])
    return n / np.maximum(np.linalg.norm(n, axis=1, keepdims=True), 1e-300)


# ---------------------------------------------------------------------------------------
# Leaf boxes
# ---------------------------------------------------------------------------------------

def _dewit_inclination(rng, m: int, dist: str) -> np.ndarray:
    """Leaf inclination (rad from horizontal... i.e. normal zenith) drawn from a de Wit
    distribution by rejection. Spherical is sin(theta_L)."""
    pdfs = {
        "spherical": lambda t: np.sin(t),
        "planophile": lambda t: 2 / np.pi * (1 + np.cos(2 * t)),
        "erectophile": lambda t: 2 / np.pi * (1 - np.cos(2 * t)),
    }
    f = pdfs[dist]
    out = np.empty(0)
    fmax = 1.3
    while len(out) < m:
        t = rng.uniform(0, np.pi / 2, 4 * m)
        keep = rng.uniform(0, fmax, 4 * m) < f(t)
        out = np.r_[out, t[keep]]
    return out[:m]


def _square_leaves(rng, centers: np.ndarray, dist: str, w: float = LEAF_W,
                   facing_az_deg=None, facing_kappa: float = 4.0) -> np.ndarray:
    """Square leaves. ``facing_az_deg`` (math convention, from +x) concentrates the leaf
    normals' azimuth about that direction (von Mises, kappa), either sign."""
    m = len(centers)
    tl = _dewit_inclination(rng, m, dist)
    if facing_az_deg is None:
        az = rng.uniform(0, 2 * np.pi, m)
    else:
        az = np.radians(facing_az_deg) + rng.vonmises(0.0, facing_kappa, m) \
            + np.pi * rng.integers(0, 2, m)
    n = np.column_stack([np.sin(tl) * np.cos(az), np.sin(tl) * np.sin(az), np.cos(tl)])
    a = rng.normal(size=(m, 3))
    u = np.cross(n, a)
    u /= np.linalg.norm(u, axis=1, keepdims=True)
    v = np.cross(n, u)
    u, v = u * w / 2, v * w / 2
    c = centers
    q = np.stack([c - u - v, c + u - v, c + u + v, c - u + v], axis=1)
    return np.concatenate([q[:, [0, 1, 2]], q[:, [0, 2, 3]]])


def build_box(spec: SceneSpec, seed: int) -> Geometry:
    p = spec.params
    rng = np.random.default_rng(seed)
    glo, gsz = p.get("grid", ((-2.0, -2.0, 0.0), (4.0, 4.0, 4.0)))
    grid = Grid(tuple(glo), tuple(gsz))
    blocks = p.get("blocks") or [([-1.0, -1.0, 1.0], [1.0, 1.0, 3.0], p["lad"])]
    tris = []
    w = p.get("leaf_w", LEAF_W)
    for blk in blocks:
        lo, hi, lad = blk[:3]
        dist = blk[3] if len(blk) > 3 else p["dist"]       # a block may set its own
        lo, hi = np.asarray(lo, float), np.asarray(hi, float)
        m = int(round(lad * np.prod(hi - lo) / w ** 2))
        # Leaf centers uniform in the block shrunk by a half leaf, so the leaves stay
        # (almost) inside it and the block's true LAD is close to its nominal value.
        c = rng.uniform(lo + w / 2, hi - w / 2, size=(m, 3))
        tris.append(_square_leaves(rng, c, dist, w, p.get("facing_az_deg"),
                                   p.get("facing_kappa", 4.0)))
    leaf = np.concatenate(tris)
    other = np.zeros((0, 3, 3))
    if p.get("ground"):
        # a flat ground just above the grid floor, in 0.25 m tiles (non-leaf surface)
        x = np.arange(grid.lo[0], grid.hi[0], 0.25)
        y = np.arange(grid.lo[1], grid.hi[1], 0.25)
        z = grid.lo[2] + 0.01
        q = []
        for xi in x:
            for yi in y:
                a, b = [xi, yi, z], [xi + 0.25, yi, z]
                c2, d = [xi + 0.25, yi + 0.25, z], [xi, yi + 0.25, z]
                q += [[a, b, c2], [a, c2, d]]
        other = np.asarray(q, float)
    return Geometry(leaf, other, grid,
                    meta=dict(kind="box", blocks=[[list(b[0]), list(b[1])] + list(b[2:])
                                                  for b in blocks],
                              dist=p.get("dist"), leaf_w=w, seed=seed,
                              facing_az_deg=p.get("facing_az_deg"),
                              ground=bool(p.get("ground"))))


# ---------------------------------------------------------------------------------------
# Helios plants
# ---------------------------------------------------------------------------------------

def _object_tris(ctx, object_ids, drop_back_faces: bool = False):
    """Triangles of the objects' primitives. With ``drop_back_faces``, a primitive that
    coincides with one already kept in the same object (centroid within 0.5 mm, normal
    parallel or antiparallel) is dropped: some Helios leaf prototypes (the olive) build
    each leaf as two coincident patches of opposite winding, front and back face, and a
    leaf's one-sided area must count it once. Returns (tris, n_dropped)."""
    out = []
    dropped = 0
    for oid in object_ids:
        kept_c, kept_n = [], []
        for u in ctx.getObjectPrimitiveUUIDs(int(oid)):
            v = np.array([(q.x, q.y, q.z) for q in ctx.getPrimitiveVertices(int(u))], float)
            if drop_back_faces:
                c = v.mean(axis=0)
                n = np.cross(v[1] - v[0], v[2] - v[0])
                n /= max(np.linalg.norm(n), 1e-300)
                if any(np.linalg.norm(c - kc) < 5e-4 and abs(n @ kn) > 0.999
                       for kc, kn in zip(kept_c, kept_n)):
                    dropped += 1
                    continue
                kept_c.append(c)
                kept_n.append(n)
            out.append(v[[0, 1, 2]])
            if len(v) == 4:
                out.append(v[[0, 2, 3]])
    return np.array(out, float).reshape(-1, 3, 3), dropped


def _plant_tris(model: str, age: float, seed: int, base=(0.0, 0.0, 0.0)):
    from pyhelios import Context, PlantArchitecture
    from pyhelios.wrappers.DataTypes import vec3
    with Context() as ctx:
        ctx.seedRandomGenerator(int(seed))
        with PlantArchitecture(ctx) as pa:
            pa.loadPlantModelFromLibrary(model)
            pid = pa.buildPlantInstanceFromLibrary(base_position=vec3(*base), age=float(age))
            leaf_ids = pa.getPlantLeafObjectIDs(pid)
            wood_ids = pa.getPlantInternodeObjectIDs(pid) + pa.getPlantPetioleObjectIDs(pid)
            leaf, n_back = _object_tris(ctx, leaf_ids, drop_back_faces=True)
            wood, _ = _object_tris(ctx, wood_ids)
    return leaf, wood, n_back


def build_plant(spec: SceneSpec, seed: int) -> Geometry:
    p = spec.params
    if spec.kind == "row":
        leaf, wood = [], []
        n, s = p["n"], p["spacing"]
        n_back = 0
        for i in range(n):
            x = (i - (n - 1) / 2) * s
            l_, w_, b_ = _plant_tris(p["model"], p["age"], seed * 100 + i, base=(x, 0.0, 0.0))
            leaf.append(l_)
            wood.append(w_)
            n_back += b_
        leaf, wood = np.concatenate(leaf), np.concatenate(wood)
    else:
        leaf, wood, n_back = _plant_tris(p["model"], p["age"], seed)
    keep_wood = spec.wood
    allv = np.concatenate([leaf.reshape(-1, 3)] + ([wood.reshape(-1, 3)] if keep_wood else []))
    grid = grid_around(allv.min(0), allv.max(0), z_floor=0.0)
    return Geometry(leaf, wood if keep_wood else np.zeros((0, 3, 3)), grid,
                    meta=dict(kind=spec.kind, model=p["model"], age_days=p["age"], seed=seed,
                              n_plants=p.get("n", 1), wood_kept=keep_wood,
                              back_faces_dropped=int(n_back),
                              wood_area_dropped=float(tri_area(wood).sum()) if not keep_wood else 0.0))


def build_shuffle(spec: SceneSpec, seed: int) -> Geometry:
    """A plant's leaves, each moved rigidly to a uniform random position inside the
    ``cell``-sized cell holding its centroid (orientation kept)."""
    from common import SCENES
    base = build_plant(SCENES[spec.params["base"]], seed)
    cell = spec.params["cell"]
    rng = np.random.default_rng(seed + 1000)
    t = base.leaf_tris.copy()
    c = t.mean(axis=1)
    lo = np.floor(c / cell) * cell
    new_c = lo + rng.uniform(0, cell, size=c.shape)
    t += (new_c - c)[:, None, :]
    return Geometry(t, np.zeros((0, 3, 3)), base.grid,
                    meta=dict(base.meta, kind="shuffle", shuffle_cell=cell,
                              base_scene=spec.params["base"]))


def build_geometry(spec: SceneSpec, seed: int) -> Geometry:
    if spec.kind == "box":
        return build_box(spec, seed)
    if spec.kind == "shuffle":
        return build_shuffle(spec, seed)
    return build_plant(spec, seed)


# ---------------------------------------------------------------------------------------
# Exact truth: clip triangles to voxels
# ---------------------------------------------------------------------------------------

def _clip_poly(poly: np.ndarray, axis: int, value: float, keep_below: bool) -> np.ndarray:
    """Sutherland-Hodgman clip of a planar polygon (k,3) against x[axis] <= value
    (keep_below) or >= value."""
    if len(poly) == 0:
        return poly
    s = poly[:, axis] - value
    if not keep_below:
        s = -s
    inside = s <= 0
    if inside.all():
        return poly
    if not inside.any():
        return poly[:0]
    out = []
    k = len(poly)
    for i in range(k):
        a, b = poly[i], poly[(i + 1) % k]
        sa, sb = s[i], s[(i + 1) % k]
        if sa <= 0:
            out.append(a)
        if (sa <= 0) != (sb <= 0):
            t = sa / (sa - sb)
            out.append(a + t * (b - a))
    return np.array(out) if out else poly[:0]


def _poly_area(poly: np.ndarray) -> float:
    if len(poly) < 3:
        return 0.0
    c = np.zeros(3)
    for i in range(1, len(poly) - 1):
        c += np.cross(poly[i] - poly[0], poly[i + 1] - poly[0])
    return 0.5 * float(np.linalg.norm(c))


def area_per_voxel(tris: np.ndarray, grid: Grid, voxel: float) -> np.ndarray:
    """(nx,ny,nz) array of triangle area clipped to each voxel. Area outside the grid is
    dropped (and reported by the caller via the difference to the total)."""
    nx, ny, nz = grid.dims(voxel)
    out = np.zeros((nx, ny, nz))
    if len(tris) == 0:
        return out
    lo = np.asarray(grid.lo)
    n = np.array([nx, ny, nz])
    rel = (tris - lo) / voxel                         # (T,3,3) in voxel units
    vmin = np.floor(rel.min(axis=1)).astype(np.int64)
    vmax = np.floor(rel.max(axis=1)).astype(np.int64)
    # a vertex exactly on an upper face belongs to the voxel below it
    vmax = np.where((rel.max(axis=1) == vmax) & (vmax > vmin), vmax - 1, vmax)
    area = tri_area(tris)
    same = np.all(vmin == vmax, axis=1)
    inb = np.all((vmin >= 0) & (vmin < n), axis=1)
    fast = same & inb
    np.add.at(out, (vmin[fast, 0], vmin[fast, 1], vmin[fast, 2]), area[fast])
    for t in np.nonzero(~same)[0]:
        lo_i = np.maximum(vmin[t], 0)
        hi_i = np.minimum(vmax[t], n - 1)
        if np.any(hi_i < lo_i):
            continue
        tri = rel[t]
        for i in range(lo_i[0], hi_i[0] + 1):
            px = _clip_poly(_clip_poly(tri, 0, i, False), 0, i + 1, True)
            if len(px) < 3:
                continue
            for j in range(lo_i[1], hi_i[1] + 1):
                py = _clip_poly(_clip_poly(px, 1, j, False), 1, j + 1, True)
                if len(py) < 3:
                    continue
                for k in range(lo_i[2], hi_i[2] + 1):
                    pz = _clip_poly(_clip_poly(py, 2, k, False), 2, k + 1, True)
                    if len(pz) >= 3:
                        out[i, j, k] += _poly_area(pz) * voxel * voxel
    return out


def leaf_inclinations(tris: np.ndarray) -> Tuple[np.ndarray, np.ndarray]:
    """Leaf normal zenith angle in [0, pi/2] (rad) and area weight per triangle."""
    n = tri_normal(tris)
    return np.arccos(np.clip(np.abs(n[:, 2]), 0, 1)), tri_area(tris)


def beta_moments(theta_l: np.ndarray, w: np.ndarray) -> Tuple[float, float]:
    """Goel & Strebel (1984) two-parameter beta (mu, nu) by moments of t = 2 theta_L / pi,
    the convention of Phytograph's GThetaValueSpec(kind="beta") and of AMAPVox's
    computeG(pdf="twoParamBeta"). Checked against both in the benchmark's self-test."""
    t = 2 * theta_l / np.pi
    m = np.average(t, weights=w)
    v = np.average((t - m) ** 2, weights=w)
    s0 = m * (1 - m) / v - 1
    # pdf ~ (1-t)^(mu-1) t^(nu-1): mean of t = nu / (mu + nu)
    nu = m * s0
    mu = (1 - m) * s0
    return float(mu), float(nu)


def true_g_per_voxel(tris: np.ndarray, grid: Grid, voxel: float, scanners) -> np.ndarray:
    """Area-weighted mean |n.d| of the leaves in each voxel (assigned by triangle
    centroid), averaged over the beam directions from each scanner to the voxel center.
    NaN for voxels without leaves."""
    nx, ny, nz = grid.dims(voxel)
    lo = np.asarray(grid.lo)
    cen = tris.mean(axis=1)
    ijk = np.floor((cen - lo) / voxel).astype(np.int64)
    ok = np.all((ijk >= 0) & (ijk < [nx, ny, nz]), axis=1)
    n = tri_normal(tris)[ok]
    a = tri_area(tris)[ok]
    ijk = ijk[ok]
    flat = np.ravel_multi_index(ijk.T, (nx, ny, nz))
    vc = lo + (ijk + 0.5) * voxel
    num = np.zeros(nx * ny * nz)
    for s in scanners:
        d = vc - np.asarray(s, float)
        d /= np.linalg.norm(d, axis=1, keepdims=True)
        num += np.bincount(flat, weights=a * np.abs((n * d).sum(1)), minlength=nx * ny * nz)
    den = np.bincount(flat, weights=a, minlength=nx * ny * nz) * len(scanners)
    with np.errstate(invalid="ignore", divide="ignore"):
        g = num / den
    g[den == 0] = np.nan
    return g.reshape(nx, ny, nz)

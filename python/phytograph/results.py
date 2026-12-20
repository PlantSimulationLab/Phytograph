"""Result types returned by the analysis tools.

Each keeps the backend's full response in ``raw`` (nothing is thrown away) and
exposes the parts a script usually wants as NumPy arrays or plain dicts.
Coordinates are TRUE WORLD coordinates, as everywhere in this API.
"""
from __future__ import annotations

import base64
import csv
import math
import re
import struct
from dataclasses import dataclass, field
from pathlib import Path
from typing import TYPE_CHECKING, Any, Dict, Iterable, List, Optional, Sequence, Tuple, Union

import numpy as np

from ._tools import checked_tool

if TYPE_CHECKING:  # pragma: no cover
    from .backend import Backend

PathLike = Union[str, Path]

# Class codes written by the segmentation tools (backend-api/main.py, denoise.py).
GROUND = 1          # ground_class: ground
NON_GROUND = 2      # ground_class: everything else (plants, structures)
WOOD = 1            # wood_class
LEAF = 2            # wood_class
NOISE_CLEAN = 1     # noise_class
NOISE = 2           # noise_class


def _flatten(d: Dict[str, Any], prefix: str = "") -> Dict[str, Any]:
    """One CSV row from a nested dict: scalars kept, short numeric lists split
    into _0/_1/... (or _x/_y/_z for length 3), nested dicts prefixed."""
    out: Dict[str, Any] = {}
    for k, v in d.items():
        key = f"{prefix}{k}"
        if isinstance(v, dict):
            out.update(_flatten(v, key + "_"))
        elif isinstance(v, (list, tuple)):
            if len(v) == 3 and all(isinstance(x, (int, float)) or x is None for x in v):
                for axis, x in zip("xyz", v):
                    out[f"{key}_{axis}"] = x
            elif len(v) <= 4 and all(isinstance(x, (int, float)) or x is None for x in v):
                for i, x in enumerate(v):
                    out[f"{key}_{i}"] = x
            # longer lists (polygons, per-point data) don't belong in a table row
        else:
            out[key] = v
    return out


def _write_rows(path: PathLike, rows: Iterable[Dict[str, Any]]) -> Path:
    rows = [_flatten(r) for r in rows]
    cols: List[str] = []
    for r in rows:
        cols += [c for c in r if c not in cols]
    p = Path(path).expanduser()
    with open(p, "w", newline="") as f:
        w = csv.DictWriter(f, fieldnames=cols)
        w.writeheader()
        w.writerows(rows)
    return p


def write_npz(path: PathLike, arrays: Dict[str, np.ndarray]) -> Path:
    """Write ``arrays`` as an uncompressed ``.npz`` that ``numpy.load`` reads,
    byte-identical for identical arrays: members in the given order, a fixed
    zip timestamp, no pickles (``numpy.savez`` stamps nothing either on
    today's numpy, but it is not promised). Each member is ``<name>.npy``."""
    import zipfile
    p = Path(path).expanduser()
    with zipfile.ZipFile(p, "w", compression=zipfile.ZIP_STORED) as z:
        for name, arr in arrays.items():
            info = zipfile.ZipInfo(f"{name}.npy", date_time=(1980, 1, 1, 0, 0, 0))
            info.compress_type = zipfile.ZIP_STORED
            info.external_attr = 0o644 << 16
            with z.open(info, "w", force_zip64=True) as f:
                np.lib.format.write_array(f, np.ascontiguousarray(arr), allow_pickle=False)
    return p


# --------------------------------------------------------------------------
@dataclass
class Material:
    """A mesh material: a flat ``color`` (r, g, b in 0-1) and/or a ``texture``
    (a key of :attr:`Mesh.textures`). ``has_alpha``: the texture is a cutout
    (a leaf image), so its transparent pixels are holes."""
    name: str
    color: Optional[Sequence[float]] = None
    texture: Optional[str] = None
    has_alpha: bool = False


@dataclass
class Mesh:
    """A triangle mesh: ``vertices`` (N,3) in world coordinates, ``faces``
    (M,3) vertex indices, optional per-vertex ``normals`` (N,3), ``uvs``
    (N,2, in the convention OBJ files use: v = 0 at the image's bottom) and
    ``colors`` (N,3, 0-1, linear).

    A textured mesh (QSM leaves, a plant) also has ``materials``,
    ``face_materials`` ((M,) index into ``materials`` per face) and
    ``textures`` (image file name -> encoded image bytes, PNG or JPEG);
    :meth:`to_obj` writes them as a ``.mtl`` and image files beside the
    ``.obj``."""
    vertices: np.ndarray
    faces: np.ndarray
    normals: Optional[np.ndarray] = None
    raw: Dict[str, Any] = field(default_factory=dict, repr=False)
    uvs: Optional[np.ndarray] = None
    colors: Optional[np.ndarray] = None
    materials: List[Material] = field(default_factory=list)
    face_materials: Optional[np.ndarray] = None
    textures: Dict[str, bytes] = field(default_factory=dict, repr=False)

    @classmethod
    def _from_frame(cls, meta: Dict[str, Any], bufs: Dict[str, np.ndarray],
                    shift: Optional[np.ndarray] = None) -> "Mesh":
        v = bufs["vertices"].reshape(-1, 3).astype(np.float64)
        if shift is not None:
            v = v + shift
        n = bufs.get("normals")
        return cls(vertices=v, faces=bufs["indices"].reshape(-1, 3).astype(np.int64),
                   normals=None if n is None or n.size != v.size else n.reshape(-1, 3),
                   raw=meta)

    @classmethod
    def _from_textured_json(cls, res: Dict[str, Any]) -> "Mesh":
        """From the JSON shape plants and QSM leaves share (PlantGenerationResponse:
        nested vertex/index lists, ``materials`` + ``material_groups`` of
        triangle indices, base64 ``textures``)."""
        def arr(key: str, dtype) -> np.ndarray:
            a = res.get(key)
            return np.asarray([] if a is None else a, dtype=dtype)

        v = arr("vertices", np.float64).reshape(-1, 3)
        f = arr("indices", np.int64).reshape(-1, 3)

        def per_vertex(key: str, width: int) -> Optional[np.ndarray]:
            a = res.get(key)
            if a is None or len(a) == 0:
                return None
            a = np.array(a, dtype=np.float64)
            return a.reshape(-1, width) if a.size == len(v) * width else None

        mats = [Material(name=m["name"], color=m.get("color"), texture=m.get("texture_name"),
                         has_alpha=bool(m.get("has_alpha"))) for m in res.get("materials") or []]
        face_mat = None
        groups = res.get("material_groups") or []
        if mats and groups:
            index = {m.name: i for i, m in enumerate(mats)}
            face_mat = np.full(len(f), -1, dtype=np.int64)
            for g in groups:
                # First claim wins, as the app's exporter resolves overlapping groups.
                tris = np.asarray(g["triangle_indices"], dtype=np.int64)
                tris = tris[(tris >= 0) & (tris < len(f))]
                tris = tris[face_mat[tris] < 0]
                face_mat[tris] = index[g["material_name"]]
        tex = {name: base64.b64decode(data) for name, data in (res.get("textures") or {}).items()}
        meta = {k: val for k, val in res.items()
                if k not in ("vertices", "indices", "normals", "uv_coordinates", "colors",
                             "textures", "materials", "material_groups")}
        uvs = per_vertex("uv_coordinates", 2)
        if uvs is not None:
            # The backend hands UVs in three.js's flipped-V space (qsm/obj_loader.py);
            # keep them in the convention OBJ files use, as the app writes them.
            uvs[:, 1] = 1.0 - uvs[:, 1]
        return cls(vertices=v, faces=f, normals=per_vertex("normals", 3), raw=meta,
                   uvs=uvs, colors=per_vertex("colors", 3),
                   materials=mats, face_materials=face_mat, textures=tex)

    def transformed(self, matrix: Union[np.ndarray, Sequence[float]]) -> "Mesh":
        """A copy moved by a 4x4 (e.g. :meth:`Backend.register_mesh`'s matrix):
        vertices by the full matrix, normals by its rotation."""
        import copy
        m = np.asarray(matrix, dtype=np.float64).reshape(4, 4)
        out = copy.copy(self)
        out.vertices = self.vertices @ m[:3, :3].T + m[:3, 3]
        if self.normals is not None:
            nrm = self.normals @ np.linalg.inv(m[:3, :3])
            out.normals = nrm / np.maximum(np.linalg.norm(nrm, axis=1, keepdims=True), 1e-300)
        return out

    def leaf_angles(self, *, by_cell: bool = False, inclination_bins: int = 18,
                    azimuth_bins: int = 36) -> Dict[str, Any]:
        """The leaf angle distribution of this mesh, as the app's Leaf Angle
        Distribution window computes it: area-weighted ``inclination`` density
        over 0-90 deg (0 = horizontal leaf; g(theta), so a spherical canopy
        reads sin theta) and ``azimuth`` density over 0-360 deg; ``gtheta``, the
        measured projection coefficient (area-weighted mean |n . v| with v
        toward the scanner that saw each triangle, or nadir with no scanner);
        and the best ``de_wit`` archetype and a moment-matched ``beta`` (nu, mu)
        fit. A plant's stems and fruit are left out when it carries organ codes.

        With ``by_cell=True`` (a :meth:`Backend.leaf_triangulate` mesh), one
        distribution per voxel cell: ``{cell_id: {...}}``."""
        from . import _leaf_angles
        return _leaf_angles.distributions(
            self.vertices, self.faces, cell_ids=getattr(self, "triangle_cell_ids", None),
            scan_ids=getattr(self, "triangle_scan_ids", None),
            scan_origins=getattr(self, "scan_origins", None),
            organ_codes=getattr(self, "organ_codes", None), by_cell=by_cell,
            inclination_bins=inclination_bins, azimuth_bins=azimuth_bins)

    @property
    def area(self) -> float:
        a, b, c = (self.vertices[self.faces[:, i]] for i in range(3))
        return float(0.5 * np.linalg.norm(np.cross(b - a, c - a), axis=1).sum())

    def to_obj(self, path: PathLike) -> Path:
        """Wavefront OBJ. With materials, also writes ``<name>.mtl`` and every
        texture image beside it (keep them together: an ``.obj`` without its
        ``.mtl`` loses its colors). A cutout texture is also its ``map_d``, so
        a leaf comes back leaf-shaped rather than as an opaque rectangle."""
        p = Path(path).expanduser()
        textured = bool(self.materials) and self.face_materials is not None
        uv = self.uvs is not None
        nrm = self.normals is not None
        with open(p, "w") as f:
            f.write("# Phytograph mesh\n")
            if textured:
                f.write(f"mtllib {p.stem}.mtl\n")
            np.savetxt(f, self.vertices, fmt="v %.6f %.6f %.6f")
            if uv:
                np.savetxt(f, self.uvs, fmt="vt %.6f %.6f")
            if nrm:
                np.savetxt(f, self.normals, fmt="vn %.6f %.6f %.6f")
            # a/b/c by kind: v, v/vt, v//vn, v/vt/vn, all sharing the vertex index.
            per = 1 + uv + nrm
            fmt_one = ("%d" if not (uv or nrm) else "%d/%d" if uv and not nrm
                       else "%d//%d" if nrm and not uv else "%d/%d/%d")
            fmt = "f " + " ".join([fmt_one] * 3)
            idx = np.repeat(self.faces + 1, per, axis=1)
            if textured:
                order = np.argsort(self.face_materials, kind="stable")
                fm = self.face_materials[order]
                for mi in np.unique(fm):
                    name = self.materials[mi].name if mi >= 0 else "default"
                    f.write(f"usemtl {name}\n")
                    np.savetxt(f, idx[order][fm == mi], fmt=fmt)
            else:
                np.savetxt(f, idx, fmt=fmt)
        if textured:
            with open(p.with_suffix(".mtl"), "w") as m:
                for mat in self.materials:
                    m.write(f"newmtl {mat.name}\n")
                    r, g, b = mat.color if mat.color is not None else (0.8, 0.8, 0.8)
                    m.write(f"Kd {r:.6f} {g:.6f} {b:.6f}\n")
                    if mat.texture and mat.texture in self.textures:
                        img = Path(mat.texture).name
                        m.write(f"map_Kd {img}\n")
                        if mat.has_alpha:
                            m.write(f"map_d {img}\n")
                    m.write("\n")
            for name, data in self.textures.items():
                (p.parent / Path(name).name).write_bytes(data)
        return p

    def to_ply(self, path: PathLike) -> Path:
        """Binary little-endian PLY (float64 vertices keep world precision)."""
        p = Path(path).expanduser()
        header = ("ply\nformat binary_little_endian 1.0\ncomment Phytograph mesh\n"
                  f"element vertex {len(self.vertices)}\n"
                  "property double x\nproperty double y\nproperty double z\n"
                  f"element face {len(self.faces)}\n"
                  "property list uchar int vertex_indices\nend_header\n")
        faces = np.empty(len(self.faces), dtype=[("n", "u1"), ("i", "<i4", (3,))])
        faces["n"] = 3
        faces["i"] = self.faces
        with open(p, "wb") as f:
            f.write(header.encode("ascii"))
            f.write(np.ascontiguousarray(self.vertices, dtype="<f8").tobytes())
            f.write(faces.tobytes())
        return p


CELL_OUTSIDE = 0xFFFFFFFF   # a triangle outside every voxel of the grid


@dataclass
class LeafMesh(Mesh):
    """The Helios leaf triangulation :meth:`Backend.leaf_triangulate` returns:
    every CANDIDATE triangle (unfiltered), in world coordinates, with each
    triangle's source scan (an index into the scans it was built from) and
    voxel cell (``CELL_OUTSIDE`` beyond the grid).

    The triangles measure leaf ORIENTATION: G(theta) averages their normals,
    weighted by area. Long edges bridge gaps between separate leaves, so the
    candidates are filtered by ``lmax`` (longest edge, m) and aspect ratio.
    ``estimate`` is the backend's suggestion from the edge-length distribution
    (``estimate["lmax"]``, with a confidence ``label`` High/Medium/Low);
    :meth:`filtered` applies it, as the app seeds its filter."""
    triangle_scan_ids: Optional[np.ndarray] = None
    triangle_cell_ids: Optional[np.ndarray] = None
    estimate: Dict[str, Any] = field(default_factory=dict)
    cap_lmax: Optional[float] = None
    cap_aspect: Optional[float] = None
    source_sessions: List[str] = field(default_factory=list, repr=False)
    world_shift: Optional[np.ndarray] = field(default=None, repr=False)
    grid: Optional["Grid"] = None
    scan_origins: Optional[np.ndarray] = field(default=None, repr=False)

    def _metrics(self) -> Tuple[np.ndarray, np.ndarray]:
        a, b, c = (self.vertices[self.faces[:, i]] for i in range(3))
        e = np.stack([np.linalg.norm(b - a, axis=1), np.linalg.norm(c - b, axis=1),
                      np.linalg.norm(c - a, axis=1)], axis=1)
        mx, mn = e.max(axis=1), e.min(axis=1)
        return mx, np.where(mn > 0, mx / np.where(mn > 0, mn, 1.0), 1e9)

    def filter_lmax(self, lmax: Union[float, str, None] = "auto") -> float:
        """The longest-edge cutoff ``filtered(lmax)`` uses: ``"auto"`` is the
        backend's estimate (the candidates' cap when it could not estimate)."""
        if lmax is None or (isinstance(lmax, str) and lmax == "auto"):
            est = self.estimate.get("lmax")
            return float(est if est is not None else (self.cap_lmax or np.inf))
        return float(lmax) if self.cap_lmax is None else min(float(lmax), float(self.cap_lmax))

    def filtered(self, lmax: Union[float, str, None] = "auto",
                 max_aspect_ratio: float = 4.0) -> "LeafMesh":
        """The triangles with longest edge <= ``lmax`` (m; ``"auto"`` = the
        estimate) and aspect ratio <= ``max_aspect_ratio``, as the app's
        Meshes panel filter keeps them."""
        lm = self.filter_lmax(lmax)
        asp = (float(max_aspect_ratio) if self.cap_aspect is None
               else min(float(max_aspect_ratio), float(self.cap_aspect)))
        mx, ar = self._metrics()
        keep = (mx <= lm) & (ar <= asp)
        pick = lambda a: None if a is None else a[keep]  # noqa: E731
        return LeafMesh(vertices=self.vertices, faces=self.faces[keep], normals=self.normals,
                        raw={**self.raw, "filter": {"lmax": lm, "max_aspect_ratio": asp}},
                        triangle_scan_ids=pick(self.triangle_scan_ids),
                        triangle_cell_ids=pick(self.triangle_cell_ids), estimate=self.estimate,
                        cap_lmax=self.cap_lmax, cap_aspect=self.cap_aspect,
                        source_sessions=self.source_sessions, world_shift=self.world_shift,
                        grid=self.grid, scan_origins=self.scan_origins)

    def _reuse_buffers(self, scans: Sequence["Scan"], shift: Sequence[float]):
        """``extractReuseMeshPayload``: in-grid triangles only, their scan ids
        remapped to ``scans``' order, vertices in the clouds' stored frame."""
        n = len(self.faces)
        tri_scan = (self.triangle_scan_ids if self.triangle_scan_ids is not None
                    else np.zeros(n, dtype=np.int64)).astype(np.int64)
        order = {s.cloud.session_id: i for i, s in enumerate(scans)}
        try:
            remap = np.array([order[sid] for sid in self.source_sessions], dtype=np.int64)
        except KeyError:
            raise ValueError("this LeafMesh was built from a cloud that is not among the "
                             "LAD scans; the result would not match the mesh") from None
        keep = np.ones(n, dtype=bool)
        if self.triangle_cell_ids is not None:
            keep &= self.triangle_cell_ids.astype(np.int64) != CELL_OUTSIDE
        if not keep.any():
            raise ValueError("no triangle of this LeafMesh lies inside the grid")
        verts = (self.vertices - np.asarray(shift, dtype=np.float64)).astype(np.float32)
        return [("mesh_vertices", verts.ravel()),
                ("mesh_indices", self.faces[keep].astype(np.uint32).ravel()),
                ("mesh_scan_ids", remap[tri_scan[keep]].astype(np.uint32))]


# --------------------------------------------------------------------------
@dataclass
class DEM:
    """A gridded surface. ``z`` is (ny, nx) with row 0 at the minimum y and NaN
    for void cells; ``origin`` is the world [x, y] of the grid's lower-left
    corner; ``mesh`` is the triangulated surface."""
    z: np.ndarray
    origin: np.ndarray
    cell_size: float
    mesh: Optional[Mesh]
    layers: Dict[str, np.ndarray]
    crs_epsg: Optional[int]
    raw: Dict[str, Any] = field(default_factory=dict, repr=False)
    _backend: Optional["Backend"] = field(default=None, repr=False)

    @property
    def shape(self):
        return self.z.shape

    def xy(self) -> np.ndarray:
        """(ny, nx, 2) world x/y of each cell CENTER."""
        ny, nx = self.z.shape
        xs = self.origin[0] + (np.arange(nx) + 0.5) * self.cell_size
        ys = self.origin[1] + (np.arange(ny) + 0.5) * self.cell_size
        return np.stack(np.meshgrid(xs, ys), axis=-1)

    def to_raster(self, path: PathLike, *, layer: Optional[str] = None,
                  crs_epsg: Optional[int] = None) -> Path:
        """Write GeoTIFF (``.tif``) or ESRI ASCII (``.asc``) — the same writer
        the app's DEM export uses. ``layer`` writes one of :attr:`layers`
        (``hillshade``, ``slope``, ``aspect``, ``density``, ...) instead of the
        surface, as the app writes one file per layer."""
        if self._backend is None:
            raise RuntimeError("this DEM is not attached to a backend")
        p = Path(path).expanduser()
        fmt = {"tif": "tif", "tiff": "tif", "asc": "asc"}.get(p.suffix.lower().lstrip("."))
        if fmt is None:
            raise ValueError("raster path must end in .tif or .asc")
        nodata = -9999.0
        if layer is not None and layer not in self.layers:
            raise ValueError(f"no layer {layer!r}; this DEM has {sorted(self.layers)}")
        values = self.z if layer is None else self.layers[layer]
        grid = np.where(np.isfinite(values), values, nodata)
        res = self._backend.transport.post_json("/api/dem/export-raster", {
            "format": fmt, "grid_z": grid.ravel().tolist(), "nx": int(self.z.shape[1]),
            "ny": int(self.z.shape[0]), "cell_size": float(self.cell_size),
            "origin": [float(self.origin[0]), float(self.origin[1])], "nodata": nodata,
            "crs_epsg": crs_epsg if crs_epsg is not None else self.crs_epsg})
        p.write_bytes(base64.b64decode(res["data_base64"]))
        return p


# --------------------------------------------------------------------------
@dataclass
class Inventory:
    """Per-tree measurements (``trees``: one dict per tree with ``tree_id``,
    ``dbh_m``, ``height_m``, stem base, lean, crown …), the stem curves, and
    stand-level metrics."""
    trees: List[Dict[str, Any]]
    stem_curve: List[Dict[str, Any]]
    stand: Dict[str, Any]
    warnings: List[str]
    raw: Dict[str, Any] = field(default_factory=dict, repr=False)

    def __len__(self) -> int:
        return len(self.trees)

    def to_csv(self, path: PathLike) -> Path:
        """One row per tree; nested values are flattened into columns."""
        return _write_rows(path, self.trees)

    def stem_curve_to_csv(self, path: PathLike) -> Path:
        return _write_rows(path, self.stem_curve)

    # The Tree Inventory window's Stand tab and its CSV exports (ports of
    # standSummary.ts / treeInventory.ts, pinned by
    # src/shared/treeInventory.contract.json). `edits` is the window's per-tree
    # table: {tree_id: {"species": ..., "status": "live"|"dead"|"damaged"|
    # "uncertain", "label": ...}}.

    @staticmethod
    def _stand_settings(min_dbh_cm, plot_area_m2, exclude_dead, dbh_class_cm, height_class_m,
                        biomass, wood_density, jenkins_group) -> Dict[str, Any]:
        from . import _inventory
        if biomass not in _inventory.BIOMASS_METHODS:
            raise ValueError(f"biomass must be one of {_inventory.BIOMASS_METHODS}, not {biomass!r}")
        if jenkins_group not in _inventory.JENKINS_GROUPS:
            raise ValueError(f"jenkins_group must be one of {sorted(_inventory.JENKINS_GROUPS)}")
        return dict(min_dbh_cm=float(min_dbh_cm), plot_area_m2=plot_area_m2,
                    exclude_dead=bool(exclude_dead), dbh_class_cm=float(dbh_class_cm),
                    height_class_m=float(height_class_m), biomass=biomass,
                    wood_density=float(wood_density), jenkins_group=jenkins_group)

    @staticmethod
    def _qsm_volumes(qsms: Optional[Mapping[int, "QSM"]]) -> Dict[int, float]:
        return {int(k): float(q.metrics["total_woody_volume_m3"])
                for k, q in (qsms or {}).items() if q.metrics.get("total_woody_volume_m3")}

    def stand_summary(self, *, min_dbh_cm: float = 5.0, plot_area_m2: Optional[float] = None,
                      exclude_dead: bool = True, dbh_class_cm: float = 5.0,
                      height_class_m: float = 2.0, biomass: str = "none",
                      wood_density: float = 0.5, jenkins_group: str = "mixed_hardwood",
                      qsms: Optional[Mapping[int, "QSM"]] = None,
                      edits: Optional[Mapping[int, Mapping[str, str]]] = None) -> Dict[str, Any]:
        """The stand figures the app's Tree Inventory window shows: stems/ha,
        basal area (m²/ha), QMD (cm), Lorey's height, mean and max height,
        canopy cover, DBH and height class tables, and above-ground biomass.

        Trees below ``min_dbh_cm`` are left out, and dead ones (``edits``)
        with ``exclude_dead``. The area is ``plot_area_m2`` when given, else
        the plot boundary the inventory measured. ``biomass``: ``"chave2014"``
        (pantropical, needs DBH and height and ``wood_density`` in g/cm³),
        ``"jenkins2003"`` (a US species group, ``jenkins_group``; trees past the
        group's data are counted as extrapolated), ``"qsm"`` (woody volume of
        each tree's QSM in ``qsms`` x ``wood_density``), or ``"none"``."""
        from . import _inventory
        s = self._stand_settings(min_dbh_cm, plot_area_m2, exclude_dead, dbh_class_cm,
                                 height_class_m, biomass, wood_density, jenkins_group)
        return _inventory.summarize_stand(self.trees, dict(edits or {}), s,
                                          self.stand.get("plot_area_m2"),
                                          self.stand.get("crown_union_area_m2"),
                                          self._qsm_volumes(qsms))

    def to_stand_csv(self, path: PathLike, *, scan_name: str = "", **settings: Any) -> Path:
        """The app's stand CSV (``<scan>_stand.csv``): a ``metric,value,unit``
        block and the class tables, for the settings of :meth:`stand_summary`
        (pass the same keywords)."""
        from . import _inventory
        qsms, edits = settings.pop("qsms", None), settings.pop("edits", None)
        sm = self.stand_summary(qsms=qsms, edits=edits, **settings)
        s = self._stand_settings(**{**dict(min_dbh_cm=5.0, plot_area_m2=None, exclude_dead=True,
                                           dbh_class_cm=5.0, height_class_m=2.0, biomass="none",
                                           wood_density=0.5, jenkins_group="mixed_hardwood"),
                                    **settings})
        p = Path(path).expanduser()
        p.write_text(_inventory.stand_csv(scan_name, sm, s), encoding="utf-8", newline="\n")
        return p

    def to_tree_list_csv(self, path: PathLike, *, scan_name: str = "",
                         edits: Optional[Mapping[int, Mapping[str, str]]] = None,
                         qsms: Optional[Mapping[int, "QSM"]] = None, biomass: str = "none",
                         wood_density: float = 0.5, jenkins_group: str = "mixed_hardwood",
                         min_dbh_cm: float = 5.0, exclude_dead: bool = True) -> Path:
        """The app's tree list CSV (``<scan>_trees.csv``), byte for byte: one
        row per tree, its edits, the DBH fit, crown and competition columns,
        and each tree's QSM volume and biomass (for the trees the stand
        filter keeps) when ``qsms`` / ``biomass`` are given. :meth:`to_csv` is
        a different, generic file."""
        from . import _inventory
        edits = dict(edits or {})
        vols = self._qsm_volumes(qsms)
        bio = None
        if biomass != "none":
            s = self._stand_settings(min_dbh_cm, None, exclude_dead, 5.0, 2.0, biomass,
                                     wood_density, jenkins_group)
            keep = {t["tree_id"] for t in _inventory.stand_trees(self.trees, edits, s)}
            bio = {t["tree_id"]: (_inventory.tree_biomass_kg(t, biomass, wood_density,
                                                            vols.get(t["tree_id"]), jenkins_group)
                                  if t["tree_id"] in keep else None) for t in self.trees}
        p = Path(path).expanduser()
        p.write_text(_inventory.tree_list_csv(scan_name, self.trees, edits, vols, bio,
                                              biomass if biomass != "none" else None),
                     encoding="utf-8", newline="\n")
        return p

    def to_stem_curve_csv(self, path: PathLike, *, scan_name: str = "") -> Path:
        """The app's stem curve CSV (``<scan>_stem_curve.csv``)."""
        from . import _inventory
        p = Path(path).expanduser()
        p.write_text(_inventory.stem_curve_csv(scan_name, self.stem_curve), encoding="utf-8",
                     newline="\n")
        return p

    @staticmethod
    def to_tree_qsm_csv(path: PathLike, qsms: Mapping[int, "QSM"], *, scan_name: str = "") -> Path:
        """The app's per-tree QSM metrics CSV (``<scan>_qsm_metrics.csv``) from
        :meth:`Cloud.tree_qsms`' result, failed trees included with their error."""
        from . import _inventory
        records = getattr(qsms, "records", None) or [q.raw for q in qsms.values()]
        p = Path(path).expanduser()
        p.write_text(_inventory.tree_qsm_csv(scan_name, records), encoding="utf-8", newline="\n")
        return p


class TreeQSMs(dict):
    """:meth:`Cloud.tree_qsms`' result: ``{tree_id: QSM}`` for the trees that
    succeeded, plus ``records``, every tree's backend record (failures with
    their ``error``), which :meth:`Inventory.to_tree_qsm_csv` writes."""
    records: List[Dict[str, Any]]

    @property
    def failed(self) -> Dict[int, str]:
        return {int(r["tree_id"]): str(r.get("error")) for r in self.records
                if not r.get("success")}


# --------------------------------------------------------------------------
# TreeQSM-layout CSV. Mirrors qsmToCylinderCsv in src/renderer/lib/qsmExport.ts;
# src/shared/qsmTreeqsmCsv.contract.json holds one QSM and its exact text, and
# both writers are tested against it.
TREEQSM_CSV_HEADER = (
    "ID,parentID,branchID,branchOrder,segmentID,parentSegmentID,"
    "startX,startY,startZ,endX,endY,endZ,"
    "axisX,axisY,axisZ,radius,length,surfaceCoverage,meanAbsDeviation")


def _js_number(x: Any) -> str:
    """``String(x)`` for a JS number: the shortest round-trip digits, laid out
    by ECMAScript's Number::toString rules (``1`` not ``1.0``, ``1e-7`` not
    ``1e-07``, ``0.00001`` not ``1e-05``). Non-finite values are empty, as the
    app writes them."""
    from decimal import Decimal

    v = float(x)
    if not np.isfinite(v):
        return ""
    if v == 0:
        return "0"
    sign, digits, exp = Decimal(repr(abs(v))).as_tuple()
    ds = "".join(map(str, digits)).rstrip("0")
    exp += len(digits) - len(ds)
    k, n = len(ds), len(ds) + exp        # value = 0.<ds> x 10^n
    if k <= n <= 21:
        out = ds + "0" * (n - k)
    elif 0 < n <= 21:
        out = ds[:n] + "." + ds[n:]
    elif -6 < n <= 0:
        out = "0." + "0" * (-n) + ds
    else:
        e = n - 1
        mant = ds if k == 1 else ds[0] + "." + ds[1:]
        out = f"{mant}e{'+' if e >= 0 else '-'}{abs(e)}"
    return ("-" if v < 0 else "") + out


def treeqsm_csv(cylinders: Sequence[Dict[str, Any]], shoots: Sequence[Dict[str, Any]]) -> str:
    parent_of_shoot = {s["shoot_id"]: s["parent_shoot_id"] for s in shoots}
    lines = [TREEQSM_CSV_HEADER]
    for c in cylinders:
        start, end = c["start"], c["end"]
        d = [end[0] - start[0], end[1] - start[1], end[2] - start[2]]
        n = math.sqrt(d[0] * d[0] + d[1] * d[1] + d[2] * d[2])   # as Math.sqrt
        axis = [0.0, 0.0, 0.0] if n == 0 else [d[0] / n, d[1] / n, d[2] / n]
        cov, mad = c.get("surf_cov"), c.get("mad")
        lines.append(",".join([
            str(c["cyl_id"]), str(c["parent_id"]),
            str(c["shoot_id"]), str(c["rank"]),
            str(c["shoot_id"]), str(parent_of_shoot.get(c["shoot_id"], -1)),
            *(_js_number(v) for v in (*start, *end, *axis, c["radius"], n)),
            "" if cov is None else _js_number(cov),
            "" if mad is None else _js_number(mad),
        ]))
    return "\n".join(lines) + "\n"


# --------------------------------------------------------------------------
@dataclass
class QSM:
    """A quantitative structure model: ``cylinders`` (one dict each), ``shoots``
    and summary ``metrics`` (height, trunk diameter, woody volume, …)."""
    cylinders: List[Dict[str, Any]]
    shoots: List[Dict[str, Any]]
    metrics: Dict[str, Any]
    tree_id: Optional[int] = None
    raw: Dict[str, Any] = field(default_factory=dict, repr=False)
    _backend: Optional["Backend"] = field(default=None, repr=False, compare=False)

    def __len__(self) -> int:
        return len(self.cylinders)

    @classmethod
    def _from(cls, res: Dict[str, Any], tree_id: Optional[int] = None,
              backend: Optional["Backend"] = None) -> "QSM":
        """From a QSMBuildResponse (a build, an import, or one batch record)."""
        return cls(cylinders=list(res.get("cylinders") or []),
                   shoots=list(res.get("shoots") or []),
                   metrics=dict(res.get("metrics") or {}), tree_id=tree_id, raw=res,
                   _backend=backend)

    def _post(self, path: str, body: Dict[str, Any], what: str) -> Dict[str, Any]:
        if self._backend is None:
            raise RuntimeError(f"{what} needs the backend this QSM came from "
                               "(build or open it with a Backend)")
        res = self._backend.transport.post_json(path, {
            "cylinders": self.cylinders, "shoots": self.shoots, **body})
        if not isinstance(res, dict) or not res.get("success"):
            from .errors import PhytographError
            err = res.get("error") if isinstance(res, dict) else res
            raise PhytographError(f"{what} failed: {err}", detail=res)
        return res

    def phyllotaxis(self) -> Dict[str, Any]:
        """The leaf arrangement read from the branching: ``angle_deg`` (azimuth
        between successive nodes), ``pattern`` (``opposite``, ``spiral``,
        ``decussate`` or ``alternate``), ``leaves_per_node`` and ``confidence``
        (0-1; 0 when no shoot carries several children to read it from). The
        app's Add Leaves dialog pre-fills its fields with this."""
        res = self._post("/api/qsm/phyllotaxis", {}, "phyllotaxis detection")
        return {k: res.get(k) for k in ("angle_deg", "pattern", "leaves_per_node",
                                        "confidence", "n_parents_sampled")}

    @checked_tool()
    def add_leaves(self, *, leaf_spacing: float = 0.05, leaf_pitch_deg: float = 45.0,
                   leaf_size_m: float = 0.08, phyllotaxis_deg: Optional[float] = None,
                   leaves_per_node: Optional[int] = None,
                   builtin_texture_name: Optional[str] = None,
                   texture_path: Optional[PathLike] = None, obj_path: Optional[PathLike] = None,
                   max_leaves: int = 200000) -> "Mesh":
        """Leaves on the terminal shoots, as a textured :class:`Mesh` (world
        coordinates, meters): the app's Add Leaves. Each shoot is leafed on its
        distal stretch, from its outermost child fork to the tip.

        Parameters
        ----------
        leaf_spacing : float
            Distance (m) between leaf nodes along a shoot. Smaller = denser.
        leaf_pitch_deg : float
            Angle of each leaf from the shoot axis (degrees). Match a measured
            leaf-angle distribution afterwards with ``adjust_leaf_angles``.
        leaf_size_m : float
            Leaf length (m).
        phyllotaxis_deg : float, optional
            Azimuth step between successive nodes (degrees; 137.5 = golden-angle
            spiral). ``None`` uses :meth:`phyllotaxis`, as the app pre-fills it.
        leaves_per_node : int, optional
            Leaves at each node. ``None`` uses :meth:`phyllotaxis`.
        builtin_texture_name : str, optional
            One of :meth:`Backend.leaf_textures`. ``None`` (with no
            ``texture_path``/``obj_path``) is ``"AlmondLeaf.png"``, the app's
            first choice.
        texture_path : path, optional
            Your own PNG leaf image (alpha = the leaf's outline). Wins over
            ``builtin_texture_name``.
        obj_path : path, optional
            Your own leaf model (OBJ). Wins over both textures.
        max_leaves : int
            Refuse to place more leaves than this.
        """
        if phyllotaxis_deg is None or leaves_per_node is None:
            ph = self.phyllotaxis()
            phyllotaxis_deg = ph["angle_deg"] if phyllotaxis_deg is None else phyllotaxis_deg
            leaves_per_node = ph["leaves_per_node"] if leaves_per_node is None else leaves_per_node
        body: Dict[str, Any] = {
            "leaf_spacing": float(leaf_spacing), "leaf_pitch_deg": float(leaf_pitch_deg),
            "leaf_size_m": float(leaf_size_m), "phyllotaxis_deg": float(phyllotaxis_deg),
            "leaves_per_node": int(leaves_per_node), "max_leaves": int(max_leaves)}
        if obj_path is not None:
            body["obj_path"] = str(Path(obj_path).expanduser().resolve())
        elif texture_path is not None:
            body["texture_path"] = str(Path(texture_path).expanduser().resolve())
        else:
            body["builtin_texture_name"] = builtin_texture_name or "AlmondLeaf.png"
        res = self._post("/api/qsm/leaves", body, "adding leaves")
        mesh = Mesh._from_textured_json(res)
        # Kept so adjust_leaf_angles re-places exactly these leaves, as the app does.
        mesh.raw["leaves_request"] = body
        return mesh

    def adjust_leaf_angles(self, leaves: "Mesh", triangulation: "LeafMesh", *, seed: int = 0,
                           max_cell_leaves: Optional[int] = 4000) -> "Mesh":
        """``leaves`` (from :meth:`add_leaves`) re-placed, then turned so each
        voxel cell's leaf inclination and azimuth match the distribution the
        scan measured in that cell: the app's Adjust Leaf Angles.
        ``triangulation`` is a leaf-on :meth:`Backend.leaf_triangulate` over
        the tree (filtered as you trust it, e.g. ``.filtered()``), built with a
        grid. ``seed`` makes the random draw reproducible;
        ``max_cell_leaves`` caps the leaves adjusted per cell."""
        req = (leaves.raw or {}).get("leaves_request")
        if req is None:
            raise ValueError("adjust_leaf_angles needs leaves from QSM.add_leaves()")
        if triangulation.grid is None or triangulation.triangle_cell_ids is None:
            raise ValueError("adjust_leaf_angles needs a leaf_triangulate(...) mesh built "
                             "with a grid")
        if self._backend is None:
            raise RuntimeError("adjust_leaf_angles needs the backend this QSM came from")
        # Vertices and scan origins only meet each other (facet orientation,
        # outward reference), so they travel in the mesh's stored frame where
        # they are small; the grid meets the QSM, so it travels in world.
        shift = (np.zeros(3) if triangulation.world_shift is None
                 else np.asarray(triangulation.world_shift, dtype=np.float64))
        g = triangulation.grid
        meta = {**req, "cylinders": self.cylinders, "shoots": self.shoots, "seed": int(seed),
                "max_cell_leaves": max_cell_leaves,
                "grid_for_triangulation": {"center": [float(v) for v in g.center],
                                           "size": [float(v) for v in g.size],
                                           "nx": int(g.n[0]), "ny": int(g.n[1]), "nz": int(g.n[2])}}
        buffers = [("tin_vertices", (triangulation.vertices - shift).astype(np.float64).ravel()),
                   ("tin_indices", triangulation.faces.astype(np.uint32).ravel()),
                   ("tin_cell_ids", triangulation.triangle_cell_ids.astype(np.uint32))]
        if triangulation.triangle_scan_ids is not None:
            buffers.append(("tin_scan_ids", triangulation.triangle_scan_ids.astype(np.uint32)))
        if triangulation.scan_origins is not None:
            buffers.append(("tin_scan_origins",
                            (np.asarray(triangulation.scan_origins) - shift).astype(np.float64).ravel()))
        res = self._backend.transport.post_frame("/api/qsm/adjust-leaf-angles", meta, buffers)
        if not isinstance(res, dict) or not res.get("success"):
            from .errors import PhytographError
            raise PhytographError(f"adjusting leaf angles failed: {res.get('error')}", detail=res)
        mesh = Mesh._from_textured_json(res)
        mesh.raw["leaves_request"] = req
        return mesh

    def summary(self, *, breast_height_m: float = 1.3, angle_bins: int = 18,
                height_bins: int = 20) -> Dict[str, Any]:
        """The numbers the app's QSM results window shows, computed from this
        model (no backend call), as in the app:

        * ``coverage``: how completely the scan saw the wood, volume-weighted so
          the trunk and scaffolds dominate. ``grade`` is ``high`` / ``moderate``
          / ``low`` on ``vol_mean_trust``. An occlusion diagnostic, not a
          pass/fail: ``low`` means the model infers more than it measures
          (add scan positions), not that the fit is wrong.
        * ``dbh_mm``: diameter (mm) interpolated from the trunk taper at
          ``breast_height_m`` above the tree base; ``None`` when the trunk does
          not span that height (never extrapolated).
        * ``taper``: trunk cylinders as ``height_m`` / ``diameter_mm`` /
          ``low_coverage``, base to top.
        * ``branch_angles_deg`` and ``branch_angle_histogram`` (0-90°,
          ``angle_bins`` bins): each shoot's fork angle against its parent.
        * ``height_profile``: woody volume and length in ``height_bins`` bands.
        * ``surf_cov_histogram``, ``mad_histogram`` (mm, 0-20 with overflow).
        * ``shoots``: the per-shoot table (rank, length, base diameter, fork
          angle, child count, volume-weighted coverage).

        ``metrics`` already holds the whole-tree figures and the fractal
        dimension the window also shows."""
        from . import _qsm_summary
        return _qsm_summary.summary(self.cylinders, self.shoots, breast_height_m=breast_height_m,
                                    angle_bins=angle_bins, height_bins=height_bins)

    def to_obj(self, path: PathLike, *, color_mode: str = "rank", color: str = "#8b6f47",
               bark: Optional[Union[str, PathLike, bytes]] = None, tile_size: float = 0.25,
               leaves: Optional["Mesh"] = None) -> Path:
        """The tube mesh the app draws and exports (File → Export QSM → OBJ):
        one continuous, seamless tube per shoot, named ``shoot_<id>_rank_<n>``,
        with smooth normals, world coordinates in meters. Writes a bundle beside
        ``path``: the ``.obj``, its ``.mtl``, and in texture mode the bark image.
        File names come from ``path``'s stem made filesystem-safe (as the app
        does); the ``.obj`` written is returned.

        The mesh carries a radius per NODE (continuous through joints); for the
        fitted cylinders themselves use :meth:`to_treeqsm_csv`.

        Parameters
        ----------
        color_mode : {"rank", "shoot", "color", "texture"}
            The viewer's Color by: one material per shoot rank, one per shoot,
            one flat ``color``, or a ``bark`` image.
        color : str
            Hex color for ``color_mode="color"``.
        bark : str, path or bytes, optional
            ``color_mode="texture"``: a built-in name (:meth:`Backend.bark_textures`),
            your own JPEG/PNG file, or its bytes. ``None`` = ``"AlmondBark.jpg"``,
            the app's default.
        tile_size : float
            Real-world size (m) of one bark tile.
        leaves : Mesh, optional
            Leaves from :meth:`add_leaves`, appended as an ``o leaves`` object
            with their own cutout materials, as the app exports a leafy QSM.
        """
        from . import _qsm_mesh
        modes = ("rank", "shoot", "color", "texture")
        if color_mode not in modes:
            raise ValueError(f"color_mode must be one of {modes}, not {color_mode!r}")
        p = Path(path).expanduser()
        bark_bytes = self._bark_bytes(bark) if color_mode == "texture" else None
        files = _qsm_mesh.obj_bundle(self.cylinders, self.shoots, base_name=p.stem,
                                     color_mode=color_mode, solid_color=color,
                                     bark=bark_bytes, tile_size=tile_size, leaves=leaves)
        p.parent.mkdir(parents=True, exist_ok=True)
        for name, content in files:
            target = p.parent / name
            if isinstance(content, bytes):
                target.write_bytes(content)
            else:
                target.write_text(content, encoding="utf-8", newline="\n")
        return p.parent / files[0][0]

    def _bark_bytes(self, bark: Optional[Union[str, PathLike, bytes]]) -> bytes:
        if isinstance(bark, (bytes, bytearray)):
            return bytes(bark)
        if bark is not None and Path(bark).expanduser().is_file():
            return Path(bark).expanduser().read_bytes()
        name = str(bark) if bark is not None else "AlmondBark.jpg"
        if self._backend is None:
            raise RuntimeError("a built-in bark needs the backend this QSM came from; "
                               "pass bark= as a file path or bytes instead")
        res = self._backend.transport.post_json("/api/qsm/bark-texture", {"builtin_name": name})
        if not isinstance(res, dict) or not res.get("success"):
            from .errors import PhytographError
            err = res.get("error") if isinstance(res, dict) else res
            raise PhytographError(f"bark texture {name!r}: {err}", detail=res)
        return base64.b64decode(res["data_base64"])

    def to_ply(self, path: PathLike) -> Path:
        """The same tube mesh as :meth:`to_obj`, as ASCII PLY with vertex
        normals; each face carries ``branch_order`` (its shoot's rank) and
        ``radius`` (m, at the ring it starts on), for coloring by order in
        CloudCompare or Blender. Leaves are not included."""
        from . import _qsm_mesh
        p = Path(path).expanduser()
        p.write_text(_qsm_mesh.ply_text(self.cylinders, self.shoots), encoding="utf-8",
                     newline="\n")
        return p

    def to_csv(self, path: PathLike) -> Path:
        """One row per cylinder: every field of the cylinder dicts, flattened
        (``start_x`` …). For TreeQSM/SimpleForest/rTwig tools use
        :meth:`to_treeqsm_csv`."""
        return _write_rows(path, self.cylinders)

    def to_treeqsm_csv(self, path: PathLike) -> Path:
        """The cylinder table in the layout the app's File → Export QSM writes
        (TreeQSM/SimpleForest columns, readable by rTwig), byte for byte.

        One row per cylinder, base to tip within each branch, in metres:

        ``ID``, ``parentID``
            Cylinder id and its parent cylinder's id (-1 for the base).
        ``branchID``, ``segmentID``
            Both the cylinder's shoot (Phytograph has one branch notion, the
            continuous shoot, so the two columns are equal).
        ``branchOrder``
            The shoot's rank: trunk 0, +1 per branching.
        ``parentSegmentID``
            The parent shoot (-1 for the trunk).
        ``startX..Z``, ``endX..Z``
            Cylinder axis end points, world coordinates.
        ``axisX..Z``
            Unit axis direction (0, 0, 0 for a zero-length cylinder).
        ``radius``, ``length``
            Metres.
        ``surfaceCoverage``, ``meanAbsDeviation``
            Fit quality: fraction of the surface the points cover, and mean
            absolute distance of points from the surface (m). Empty when the
            radius was not fitted from points.

        ``growthLength`` and ``reverseBranchOrder`` are not written (rTwig
        derives them)."""
        p = Path(path)
        p.write_text(treeqsm_csv(self.cylinders, self.shoots), newline="")
        return p


# --------------------------------------------------------------------------
@dataclass
class Skeleton:
    """A curve skeleton: ``points`` (N,3), ``edges`` (M,2) point indices, and
    per-point ``branch_orders`` / ``diameters`` when computed."""
    points: np.ndarray
    edges: np.ndarray
    branch_orders: Optional[np.ndarray]
    diameters: Optional[np.ndarray]
    total_length: float
    raw: Dict[str, Any] = field(default_factory=dict, repr=False)

    # The app's skeleton exports (Extract Skeleton -> Export), written as it
    # writes them: coordinates to 6 decimals, a missing branch order as 1.

    def _order(self, i: int) -> int:
        bo = self.branch_orders
        return int(bo[i]) if bo is not None and bo[i] else 1

    def to_json(self, path: PathLike) -> Path:
        """``{nodes: [{x, y, z, branchOrder}], edges: [[i, j]], metadata:
        {totalLength, nodeCount, edgeCount, maxBranchOrder}}``, the app's
        skeleton JSON."""
        import json
        nodes = [{"x": float(p[0]), "y": float(p[1]), "z": float(p[2]), "branchOrder": self._order(i)}
                 for i, p in enumerate(self.points)]
        doc = {"nodes": nodes, "edges": self.edges.astype(int).tolist(),
               "metadata": {"totalLength": float(self.total_length), "nodeCount": len(self.points),
                            "edgeCount": len(self.edges),
                            "maxBranchOrder": int(self.raw.get("max_branch_order") or 0)}}
        p = Path(path).expanduser()
        p.write_text(json.dumps(doc, indent=2), encoding="utf-8")
        return p

    def to_ply(self, path: PathLike) -> Path:
        """ASCII PLY: the nodes (with ``branch_order`` when computed) and an
        ``edge`` element of node pairs, as the app writes it."""
        from ._qsm_mesh import f6
        has_bo = self.branch_orders is not None
        lines = ["ply", "format ascii 1.0", f"element vertex {len(self.points)}",
                 "property float x", "property float y", "property float z",
                 *(["property int branch_order"] if has_bo else []),
                 f"element edge {len(self.edges)}", "property int vertex1", "property int vertex2",
                 "end_header"]
        for i, q in enumerate(self.points):
            lines.append(f"{f6(q[0])} {f6(q[1])} {f6(q[2])}" + (f" {self._order(i)}" if has_bo else ""))
        lines += [f"{int(a)} {int(b)}" for a, b in self.edges]
        p = Path(path).expanduser()
        p.write_text("\n".join(lines), encoding="utf-8", newline="\n")
        return p

    def to_obj(self, path: PathLike, *, tubes: bool = False, tube_radius: float = 0.01) -> Path:
        """OBJ: nodes and ``l`` line segments, or with ``tubes`` a 6-sided
        cylinder per edge (radius from the node diameters when computed, else
        ``tube_radius`` m), as the app's "show as cylinders" export."""
        from ._qsm_mesh import f6
        pts = np.asarray(self.points, dtype=np.float64)
        head = [f"{len(pts)} nodes, {len(self.edges)} edges",
                f"Total length: {self.total_length:.4f}m"]
        if not tubes:
            lines = ["# Skeleton exported from Phytograph", *[f"# {h}" for h in head]]
            lines += [f"v {f6(q[0])} {f6(q[1])} {f6(q[2])}" for q in pts]
            lines += [f"l {int(a) + 1} {int(b) + 1}" for a, b in self.edges]
        else:
            lines = ["# Skeleton mesh exported from Phytograph", *[f"# {h}" for h in head],
                     "# Exported as cylinder mesh"]
            seg, count = 6, 0
            dia = self.diameters
            for a, b in self.edges:
                a, b = int(a), int(b)
                if a >= len(pts) or b >= len(pts):
                    continue
                s0, s1 = pts[a], pts[b]
                d = s1 - s0
                length = float(np.sqrt((d * d).sum()))
                if length < 0.0001:
                    continue
                u = d / length
                up = np.array([1.0, 0.0, 0.0]) if abs(u[1]) >= 0.99 else np.array([0.0, 1.0, 0.0])
                p1 = np.cross(u, up)
                p1 /= np.sqrt((p1 * p1).sum())
                p2 = np.cross(u, p1)
                r = (dia[a] + dia[b]) / 4 if dia is not None else tube_radius
                for c in (s0, s1):
                    for j in range(seg):
                        ang = j / seg * math.pi * 2
                        q = c + r * (math.cos(ang) * p1 + math.sin(ang) * p2)
                        lines.append(f"v {f6(q[0])} {f6(q[1])} {f6(q[2])}")
                st = count + 1
                for j in range(seg):
                    j1 = (j + 1) % seg
                    q0, q1, q2, q3 = st + j, st + j1, st + seg + j, st + seg + j1
                    lines += [f"f {q0} {q2} {q1}", f"f {q1} {q2} {q3}"]
                count += seg * 2
        p = Path(path).expanduser()
        p.write_text("\n".join(lines), encoding="utf-8", newline="\n")
        return p


class Crowns(dict):
    """:meth:`Cloud.fit_crown`'s result: the backend's response dict
    (``crowns``, ``warnings``), plus ``meshes`` (one :class:`Mesh` per crown,
    world coordinates) and :meth:`to_csv`, the app's crown table."""
    strictness: float = 0.5

    @property
    def meshes(self) -> List["Mesh"]:
        out = []
        for c in self.get("crowns") or []:
            v = np.asarray(c.get("vertices") or [], dtype=np.float64).reshape(-1, 3)
            f = np.asarray(c.get("triangles") or [], dtype=np.int64).reshape(-1, 3)
            n = np.asarray(c.get("normals") or [], dtype=np.float64).reshape(-1, 3)
            out.append(Mesh(vertices=v, faces=f, normals=n if n.shape == v.shape else None,
                            raw={"tree_instance_id": c.get("tree_instance_id"),
                                 "shape": c.get("shape"), **(c.get("metrics") or {})}))
        return out

    def to_csv(self, path: PathLike, *, scan_name: str = "", mesh_format: str = "obj") -> Path:
        """The app's crown CSV (``crownExport.ts``, byte for byte): one row per
        crown with its metrics and fit parameters. An ``alpha`` crown has no
        parameters (the mesh IS the model), so its mesh is written beside the
        CSV (``mesh_format`` ``obj`` or ``ply``) and named in ``mesh_file``,
        as the app does."""
        from . import _crowns
        if mesh_format not in ("obj", "ply"):
            raise ValueError("mesh_format must be 'obj' or 'ply'")
        p = Path(path).expanduser()
        base = _crowns.export_base_name(p.stem) or "crowns"
        rows, used = [], set()
        for c, mesh in zip(self.get("crowns") or [], self.meshes):
            name = None
            if c.get("shape") == "alpha":
                name = _crowns.mesh_file_name(base, scan_name, int(c.get("tree_instance_id") or 0),
                                              mesh_format, used)
                (mesh.to_obj if mesh_format == "obj" else mesh.to_ply)(p.parent / name)
            rows.append((scan_name, c, name))
        p.write_text(_crowns.crown_csv(rows, self.strictness), encoding="utf-8", newline="\n")
        return p


# --------------------------------------------------------------------------
@dataclass
class Registration:
    """A rigid alignment: ``matrix`` (4x4, world frame) maps the moving cloud
    onto the target. ``fitness``/``rmse`` as reported by the backend."""
    matrix: np.ndarray
    fitness: Optional[float]
    rmse: Optional[float]
    warning: Optional[str]
    raw: Dict[str, Any] = field(default_factory=dict, repr=False)


@dataclass
class MultiRegistration:
    """Several scans registered together (:meth:`Backend.register_scans`).

    ``matrices`` maps each placed cloud's index (in the list you passed) to its
    4x4 world-frame matrix onto the reference; the reference's is the identity.
    ``unresolved`` lists the indices that could not be placed (they were not
    moved). ``validated`` is True only when the scans formed at least one loop
    that was checked: a pose composed around a closed loop must return to its
    start, which a row-shifted (wrong but well-fitting) pose does not.
    ``loops`` gives each loop's ``translation_error`` (m) and
    ``rotation_error`` (deg); ``suspect_pairs`` names pairs a failed loop
    implicates."""
    matrices: Dict[int, np.ndarray]
    reference: int
    unresolved: List[int]
    validated: bool
    loops: List[Dict[str, Any]]
    suspect_pairs: List[List[int]]
    raw: Dict[str, Any] = field(default_factory=dict, repr=False)


@dataclass
class Trajectory:
    """A moving platform's path (drone, vehicle, backpack), in world
    coordinates: ``poses`` is (N, 8) ``t, x, y, z, qx, qy, qz, qw`` with
    Hamilton body-to-world quaternions; ``lever_arm`` (m, body frame) and
    ``boresight_rpy`` (rad) calibrate the scanner on the platform. The LAD
    inversion and backfill join each return's timestamp to it to place the
    beam that fired it. Read one with :meth:`Backend.read_trajectory`."""
    poses: np.ndarray
    lever_arm: Sequence[float] = (0.0, 0.0, 0.0)
    boresight_rpy: Sequence[float] = (0.0, 0.0, 0.0)
    frame: Dict[str, Any] = field(default_factory=dict)
    source_format: str = "pose_csv"
    raw: Dict[str, Any] = field(default_factory=dict, repr=False)

    _KEYS = ("t", "x", "y", "z", "qx", "qy", "qz", "qw")

    @classmethod
    def _from_wire(cls, w: Dict[str, Any]) -> "Trajectory":
        poses = np.array([[float(p[k]) for k in cls._KEYS] for p in w.get("poses") or []],
                         dtype=np.float64).reshape(-1, 8)
        meta = {k: v for k, v in w.items() if k != "poses"}
        return cls(poses=poses, lever_arm=tuple(w.get("lever_arm") or (0.0, 0.0, 0.0)),
                   boresight_rpy=tuple(w.get("boresight_rpy") or (0.0, 0.0, 0.0)),
                   frame=dict(w.get("frame") or {}),
                   source_format=str(w.get("source_format") or "pose_csv"), raw=meta)

    def _wire(self, shift: Sequence[float] = (0.0, 0.0, 0.0)) -> Dict[str, Any]:
        """The PoseStream request shape, positions moved into a cloud's stored
        frame (world minus its shift), as the app sends it."""
        p = np.array(self.poses, dtype=np.float64, copy=True)
        p[:, 1:4] -= np.asarray(shift, dtype=np.float64)
        return {"poses": [dict(zip(self._KEYS, map(float, row))) for row in p],
                "frame": dict(self.frame), "lever_arm": [float(v) for v in self.lever_arm],
                "boresight_rpy": [float(v) for v in self.boresight_rpy],
                "source_format": self.source_format}

    def __len__(self) -> int:
        return len(self.poses)

    @classmethod
    def from_text(cls, text: str, *, euler_in_degrees: Optional[bool] = None) -> "Trajectory":
        """A trajectory from a text file's contents, as the app's Import
        trajectory reads CSV / TXT / TSV / .traj (a port of
        ``parsePoseStreamCsv``, pinned by ``src/shared/poseText.contract.json``).

        Rows are ``t x y z qx qy qz qw`` (Hamilton quaternion) or ``t x y z roll
        pitch yaw`` (intrinsic Z-Y-X), comma or whitespace separated; ``#`` and
        ``//`` lines are comments. An optional header names the columns in any
        order (``Easting Northing Height Time Roll Pitch Yaw``, ``Time [s]``).
        Euler angles are radians unless any exceeds 2*pi, then degrees (HELIOS++
        writes degrees); ``euler_in_degrees`` overrides. Times must increase."""
        return cls._from_wire(_parse_pose_text(text, euler_in_degrees))

    def transformed(self, matrix: Union[np.ndarray, Sequence[float]]) -> "Trajectory":
        """This path moved by a rigid 4x4 (as :meth:`Cloud.transform` or a
        registration moves its cloud): positions by the matrix, attitudes
        pre-multiplied by its rotation, as the app moves a moving scan's path.
        A cloud carries no trajectory of its own, so move yours with it."""
        m = np.asarray(matrix, dtype=np.float64).reshape(4, 4)
        r = m[:3, :3] / np.cbrt(max(np.linalg.det(m[:3, :3]), 1e-300))
        q = _quat_from_rotation(r)
        out = np.array(self.poses, dtype=np.float64, copy=True)
        out[:, 1:4] = out[:, 1:4] @ m[:3, :3].T + m[:3, 3]
        qx, qy, qz, qw = (out[:, k].copy() for k in (4, 5, 6, 7))
        ax, ay, az, aw = q
        out[:, 4] = aw * qx + ax * qw + ay * qz - az * qy
        out[:, 5] = aw * qy - ax * qz + ay * qw + az * qx
        out[:, 6] = aw * qz + ax * qy - ay * qx + az * qw
        out[:, 7] = aw * qw - ax * qx - ay * qy - az * qz
        return Trajectory(poses=out, lever_arm=self.lever_arm, boresight_rpy=self.boresight_rpy,
                          frame=dict(self.frame), source_format=self.source_format, raw=self.raw)


_POSE_FIELDS = {
    **dict.fromkeys(("t", "time", "gpstime", "timestamp", "times"), "t"),
    **dict.fromkeys(("x", "easting", "east", "posx"), "x"),
    **dict.fromkeys(("y", "northing", "north", "posy"), "y"),
    **dict.fromkeys(("z", "height", "altitude", "alt", "elevation", "posz"), "z"),
    "roll": "roll", "pitch": "pitch", "yaw": "yaw", "heading": "yaw",
    "qx": "qx", "qy": "qy", "qz": "qz", "qw": "qw"}


def _quat_from_rpy(roll: float, pitch: float, yaw: float) -> Tuple[float, float, float, float]:
    """``quatFromRpy`` / helios-core ``quat_from_rpy``: (qx, qy, qz, qw)."""
    cr, sr = math.cos(roll * 0.5), math.sin(roll * 0.5)
    cp, sp = math.cos(pitch * 0.5), math.sin(pitch * 0.5)
    cy, sy = math.cos(yaw * 0.5), math.sin(yaw * 0.5)
    return (sr * cp * cy - cr * sp * sy, cr * sp * cy + sr * cp * sy,
            cr * cp * sy - sr * sp * cy, cr * cp * cy + sr * sp * sy)


def _js_number_or_nan(tok: str) -> float:
    """``Number(tok)`` for the tokens a row split yields: JavaScript reads
    ``Infinity`` and hex (``0x1A``) but not ``inf``, ``nan`` or ``1_000``."""
    t = tok.strip()
    if re.fullmatch(r"[+-]?Infinity", t):
        return math.inf if not t.startswith("-") else -math.inf
    if re.fullmatch(r"0[xX][0-9a-fA-F]+", t):
        return float(int(t, 16))
    if "_" in t or re.search(r"(?i)inf|nan", t):
        return math.nan
    try:
        return float(t)
    except ValueError:
        return math.nan


def _parse_pose_text(text: str, euler_in_degrees: Optional[bool]) -> Dict[str, Any]:
    from .errors import PhytographError
    rows: List[List[float]] = []
    cols: Optional[int] = None
    order: Optional[List[int]] = None
    for raw in re.split(r"\r?\n", text):
        line = raw.strip()
        if not line or line.startswith("#") or line.startswith("//"):
            continue
        tokens = [t for t in re.split(r"[,\s]+", line) if t]
        if not rows and cols is None and math.isnan(_js_number_or_nan(tokens[0])):
            head = [t.strip() for t in re.split(r"[,\t]|\s{2,}|\s+",
                                                re.sub(r"\[[^\]]*\]", "", line)) if t.strip()]
            fields = [_POSE_FIELDS.get(re.sub(r"[^a-z0-9]+", "",
                                              re.sub(r"\[.*?\]", "", h), flags=re.I).lower())
                      for h in head]
            base = ["t", "x", "y", "z"]
            for want, n in ((base + ["qx", "qy", "qz", "qw"], 8),
                            (base + ["roll", "pitch", "yaw"], 7)):
                if len(head) == n and all(f in fields for f in want):
                    order = [fields.index(f) for f in want]
                    break
            continue
        nums = [_js_number_or_nan(t) for t in tokens]
        if any(math.isnan(v) for v in nums):
            raise PhytographError(f'Trajectory row has a non-numeric value: "{line}"')
        if order is not None and len(nums) == len(order):
            nums = [nums[i] for i in order]
        if cols is None:
            if len(nums) not in (8, 7):
                raise PhytographError("Trajectory rows must have 7 columns (t x y z roll pitch "
                                      f"yaw) or 8 (t x y z qx qy qz qw); got {len(nums)}.")
            cols = len(nums)
        elif len(nums) != cols:
            raise PhytographError(f"Trajectory rows must all have the same width; expected "
                                  f'{cols} columns, got {len(nums)} in "{line}".')
        rows.append(nums)
    if not rows:
        raise PhytographError("Trajectory file has no data rows.")
    degrees = bool(euler_in_degrees)
    if euler_in_degrees is None and cols == 7:
        degrees = max(max(abs(r[4]), abs(r[5]), abs(r[6])) for r in rows) > 2 * math.pi
    k = math.pi / 180 if degrees else 1.0
    poses = []
    for r in rows:
        if cols == 8:
            q = r[4:8]
            n = math.sqrt(sum(v * v for v in q)) or 1.0
            q = [v / n for v in q]
        else:
            q = list(_quat_from_rpy(r[4] * k, r[5] * k, r[6] * k))
        poses.append({"t": r[0], "x": r[1], "y": r[2], "z": r[3],
                      "qx": q[0], "qy": q[1], "qz": q[2], "qw": q[3]})
    for i in range(1, len(poses)):
        if poses[i]["t"] <= poses[i - 1]["t"]:
            raise PhytographError(
                f"Trajectory times must be strictly increasing; row {i + 1} "
                f"(t={_js(poses[i]['t'])}) is not after row {i} (t={_js(poses[i - 1]['t'])}).")
    return {"poses": poses, "frame": {"crs": None, "up_axis": "z", "body_convention": "FLU",
                                      "time_ref": None},
            "lever_arm": [0.0, 0.0, 0.0], "boresight_rpy": [0.0, 0.0, 0.0],
            "source_format": "pose_csv"}


def _js(x: float) -> str:
    return _js_number(x)


def _quat_from_rotation(r: np.ndarray) -> Tuple[float, float, float, float]:
    """(x, y, z, w) of a proper rotation matrix."""
    t = np.trace(r)
    if t > 0:
        k = 0.5 / np.sqrt(t + 1.0)
        return ((r[2, 1] - r[1, 2]) * k, (r[0, 2] - r[2, 0]) * k, (r[1, 0] - r[0, 1]) * k,
                0.25 / k)
    i = int(np.argmax(np.diag(r)))
    j, kk = (i + 1) % 3, (i + 2) % 3
    sq = np.sqrt(1.0 + r[i, i] - r[j, j] - r[kk, kk]) * 2
    v = [0.0, 0.0, 0.0]
    v[i] = 0.25 * sq
    v[j] = (r[j, i] + r[i, j]) / sq
    v[kk] = (r[kk, i] + r[i, kk]) / sq
    return (v[0], v[1], v[2], (r[kk, j] - r[j, kk]) / sq)


# --------------------------------------------------------------------------
@dataclass
class Scan:
    """One scanner position for :meth:`Backend.lad`: a cloud plus the scan
    geometry its beams were fired with (the app reads these from a Helios scan
    XML or the scanner's metadata).

    ``n_theta``/``n_phi`` are the zenith/azimuth sample counts over
    ``theta=(min, max)`` and ``phi=(min, max)`` degrees. ``origin`` is in world
    coordinates, like every other position in this API. ``beam_exit_diameter``
    is in meters and ``beam_divergence`` in milliradians.

    A moving-platform scan carries its ``trajectory`` (:class:`Trajectory`);
    ``origin`` is then only a fallback (the first pose's position). The tilt
    and heading (degrees) are the static head's residuals, used only by
    :meth:`Cloud.backfill_misses` on a scan with neither timestamps nor
    row/column indices."""
    cloud: Any
    origin: Sequence[float]
    n_theta: Optional[int] = None
    n_phi: Optional[int] = None
    theta: Sequence[float] = (0.0, 180.0)
    phi: Sequence[float] = (0.0, 360.0)
    return_type: str = "single"
    beam_exit_diameter: Optional[float] = None
    beam_divergence: Optional[float] = None
    trajectory: Optional[Trajectory] = None
    tilt_roll_deg: float = 0.0
    tilt_pitch_deg: float = 0.0
    azimuth_offset_deg: float = 0.0

    @classmethod
    def from_cloud(cls, cloud: Any, **overrides: Any) -> "Scan":
        """The scan geometry the file carried, as the app reads it at import:
        the scanner's current position (:attr:`Cloud.scanner_origin`, which
        follows registration) and, when the format records them (E57, PTX),
        the angular sweep and grid. Anything else is left at the defaults;
        pass any field to override it, e.g. ``return_type="multi"``."""
        sp = dict(cloud.import_info.get("scan_params") or {})
        origin = cloud.scanner_origin
        if origin is None and sp.get("origin") is not None:
            origin = sp["origin"]
        if origin is None and "origin" not in overrides:
            raise ValueError(f"{cloud.name!r} carries no scanner position; pass origin=")
        kw: Dict[str, Any] = {"cloud": cloud, "origin": None if origin is None else
                              [float(v) for v in origin]}
        for k in ("n_theta", "n_phi"):
            if isinstance(sp.get(k), (int, float)):
                kw[k] = int(sp[k])
        if all(isinstance(sp.get(k), (int, float)) for k in ("theta_min", "theta_max")):
            kw["theta"] = (float(sp["theta_min"]), float(sp["theta_max"]))
        if all(isinstance(sp.get(k), (int, float)) for k in ("phi_min", "phi_max")):
            kw["phi"] = (float(sp["phi_min"]), float(sp["phi_max"]))
        for k in ("tilt_roll_deg", "tilt_pitch_deg", "azimuth_offset_deg"):
            if isinstance(sp.get(k), (int, float)):
                kw[k] = float(sp[k])
        if isinstance(sp.get("trajectory"), dict) and sp["trajectory"].get("poses"):
            # A file that describes a moving platform (per-pulse beam origins in a
            # LAS): its reconstructed path, with the static tilt zeroed as the app
            # does for a moving scan.
            kw["trajectory"] = Trajectory._from_wire(sp["trajectory"])
            kw.update(tilt_roll_deg=0.0, tilt_pitch_deg=0.0, azimuth_offset_deg=0.0)
        kw.update(overrides)
        return cls(**kw)

    def _entry(self, shift: Sequence[float] = (0.0, 0.0, 0.0)) -> Dict[str, Any]:
        # The inversion runs on the session's STORED positions (world_shift
        # subtracted), so the origin has to be in that frame too.
        origin = np.asarray(self.origin, dtype=np.float64) - np.asarray(shift, dtype=np.float64)
        e: Dict[str, Any] = {"session_id": self.cloud.session_id,
                             "label": self.cloud.name,
                             "origin": [float(v) for v in origin],
                             "theta_min": float(self.theta[0]), "theta_max": float(self.theta[1]),
                             "phi_min": float(self.phi[0]), "phi_max": float(self.phi[1]),
                             "return_type": self.return_type}
        for k in ("n_theta", "n_phi", "beam_exit_diameter", "beam_divergence"):
            v = getattr(self, k)
            if v is not None:
                e[k] = v
        if self.trajectory is not None:
            e["trajectory"] = self.trajectory._wire(shift)
        return e


@dataclass
class Grid:
    """The LAD voxel grid: world ``center`` and full ``size`` [x, y, z], and the
    number of voxels along each axis. ``rotation`` is degrees about Z."""
    center: Sequence[float]
    size: Sequence[float]
    n: Sequence[int] = (1, 1, 1)
    rotation: float = 0.0
    column_offsets: Optional[Sequence[float]] = None
    kept_columns: Optional[Sequence[bool]] = None

    def _body(self, shift: Sequence[float] = (0.0, 0.0, 0.0)) -> Dict[str, Any]:
        # World center -> the scans' stored frame (see Scan._entry). Column
        # offsets are relative z, so they need no shift.
        center = np.asarray(self.center, dtype=np.float64) - np.asarray(shift, dtype=np.float64)
        b: Dict[str, Any] = {"center": [float(v) for v in center],
                             "size": [float(v) for v in self.size],
                             "nx": int(self.n[0]), "ny": int(self.n[1]), "nz": int(self.n[2]),
                             "rotation": float(self.rotation)}
        if self.column_offsets is not None:
            b["column_offsets"] = [float(v) for v in self.column_offsets]
        if self.kept_columns is not None:
            b["kept_columns"] = [bool(v) for v in self.kept_columns]
        return b

    @property
    def snapped(self) -> bool:
        """Whether the columns follow the ground (:meth:`Backend.snap_grid`)."""
        return bool(self.column_offsets)

    def _envelope(self) -> "Grid":
        """``triangulationGridEnvelope``: the flat box holding every displaced
        column of a snapped grid, which the triangulation crops to."""
        if not self.snapped:
            return self
        offs = [o for i, o in enumerate(self.column_offsets)
                if not (self.kept_columns is not None and self.kept_columns[i] is False)]
        if not offs:
            return self
        cz, sz = float(self.center[2]), float(self.size[2])
        lo, hi = (cz - sz / 2) + min(offs), (cz + sz / 2) + max(offs)
        return Grid(center=[float(self.center[0]), float(self.center[1]), (lo + hi) / 2],
                    size=[float(self.size[0]), float(self.size[1]), hi - lo], n=self.n,
                    rotation=self.rotation)

    @classmethod
    def fit(cls, clouds: Sequence[Any], n: Sequence[int] = (1, 1, 1)) -> "Grid":
        """A grid around the clouds' real returns (sky/miss points excluded),
        padded 2% of the largest span (at least 1 cm) on every side so edge
        points are not clipped, as the app's Fit to scans does. ``n`` is the
        voxel count per axis."""
        lo = np.full(3, np.inf)
        hi = np.full(3, -np.inf)
        for c in clouds:
            for k, axis in enumerate("xyz"):
                st = c.stats(axis)
                lo[k], hi[k] = min(lo[k], st["min"]), max(hi[k], st["max"])
        if not np.all(np.isfinite(lo)):
            raise ValueError("Grid.fit needs clouds with points")
        eps = max(float((hi - lo).max()) * 0.02, 0.01)
        return cls(center=((lo + hi) / 2).tolist(), size=(hi - lo + 2 * eps).tolist(),
                   n=tuple(int(v) for v in n))


@dataclass
class LADResult:
    """Leaf area density per voxel. ``lad`` is (nx, ny, nz) in m²/m³ (NaN where
    a voxel was not solved); ``cells`` keeps every per-voxel record (G(θ), beam
    and hit counts, confidence intervals, …). Cell centers, ``grid_center`` and
    ``bounds`` in ``raw`` are world coordinates."""
    lad: np.ndarray
    total_leaf_area: Optional[float]
    cells: List[Dict[str, Any]]
    warnings: List[str]
    raw: Dict[str, Any] = field(default_factory=dict, repr=False)
    crs_epsg: Optional[int] = None
    _backend: Optional["Backend"] = field(default=None, repr=False, compare=False)
    #: ``lad(multireturn_correction=True)``: first-return LAD / kappa, (nx, ny, nz),
    #: NaN where first returns could not resolve a voxel; None when not requested or
    #: refused (see :attr:`correction`).
    lad_corrected: Optional[np.ndarray] = None
    #: ``lad(multireturn_correction=True)``: ``applied``, ``kappa``,
    #: ``kappa_rel_halfwidth``, ``kappa_voxels``, ``closed_pulse_share``,
    #: ``detection_floor``, ``total_leaf_area_corrected`` (and the uncorrected total
    #: over the same voxels), ``notes``, or ``reason`` when not applied.
    correction: Optional[Dict[str, Any]] = None

    def _cell_size(self) -> List[float]:
        n = [int(self.raw["nx"]), int(self.raw["ny"]), int(self.raw["nz"])]
        size = self.raw.get("grid_size")
        if size:
            return [float(size[k]) / n[k] for k in range(3)]
        return list(self.cells[0]["size"]) if self.cells else [1.0, 1.0, 1.0]

    @staticmethod
    def _measured(c: Dict[str, Any]) -> bool:
        return (c.get("lad_solved") is not False and c.get("under_sampled") is not True
                and c.get("lad_filled") is not True)

    def profile(self) -> Dict[str, Any]:
        """The app's LAD Profile window: per height ``levels`` (mean and std LAD,
        leaf area, LAI contribution, measured/occluded/filled counts) and the
        bulk ``lai`` (leaf area / ground area). Occluded and filled voxels are
        left out of LAI and of the means, as the app and the summary export
        count them (src/shared/ladLai.contract.json); ``lai_with_filled``
        adds the filled ones back. ``wai``/``pai`` appear when the result has
        a leaf/wood split."""
        nx, ny, nz = (max(1, int(self.raw[k])) for k in ("nx", "ny", "nz"))
        per = nx * ny
        dx, dy, dz = self._cell_size()
        z = lambda: [0.0] * nz  # noqa: E731
        s_lad, s_sq, s_area, s_h = z(), z(), z(), z()
        n_meas, n_vox, n_occ, n_fill = z(), z(), z(), z()
        filled_area = wood = 0.0
        saw_wood = False
        for c in self.cells:
            k = min(max(0, int(c.get("index", 0)) // per), nz - 1)
            n_vox[k] += 1
            s_h[k] += float(c["center"][2])
            if c.get("lad_filled") is True:
                n_fill[k] += 1
                filled_area += float(c.get("leaf_area") or 0.0)
            if not self._measured(c):
                n_occ[k] += 1
                continue
            lad = float(c.get("lad") or 0.0)
            n_meas[k] += 1
            s_lad[k] += lad
            s_sq[k] += lad * lad
            s_area[k] += float(c.get("leaf_area") or 0.0)
            if c.get("wood_area") is not None:
                wood += float(c["wood_area"])
                saw_wood = True
        ground = dx * nx * dy * ny
        z0 = float((self.raw.get("bounds") or [[0, 0, 0]])[0][2])
        levels = []
        for k in range(nz):
            m = n_meas[k]
            mean = s_lad[k] / m if m else 0.0
            levels.append({
                "level": k,
                "height": s_h[k] / n_vox[k] if n_vox[k] else z0 + (k + 0.5) * dz,
                "thickness": dz, "mean_lad": mean,
                "std_lad": math.sqrt(max(0.0, s_sq[k] / m - mean * mean)) if m else 0.0,
                "leaf_area": s_area[k], "lai_contribution": s_area[k] / ground if ground else 0.0,
                "voxel_count": int(n_vox[k]), "measured_count": int(m),
                "occluded_count": int(n_occ[k]), "filled_count": int(n_fill[k])})
        leaf = sum(s_area)
        out = {"levels": levels, "lai": leaf / ground if ground else 0.0, "leaf_area": leaf,
               "ground_area": ground, "filled_leaf_area": filled_area,
               "lai_with_filled": (leaf + filled_area) / ground if ground else 0.0,
               "occluded_count": int(sum(n_occ)), "total_count": len(self.cells),
               "terrain_follow": bool(self.raw.get("terrain_follow"))}
        if saw_wood:
            out.update(wood_area=wood, wai=wood / ground if ground else 0.0,
                       pai=(leaf + wood) / ground if ground else 0.0)
        return out

    _EXPORT_FORMATS = ("csv", "tif", "vox", "txt")

    def export(self, folder: PathLike, *, format: str = "csv",
               variables: Sequence[str] = ("lad",)) -> List[Path]:
        """Write the voxel grid into ``folder`` as the app's LAD export does:
        ``csv`` (one row per voxel, ``lad_voxels.csv``), ``tif`` (one GeoTIFF
        per variable, ``lad_<variable>.tif``; refused for a rotated or
        ground-snapped grid, which is not a raster), ``vox`` (AMAPVox) or
        ``txt`` (the summary, the one file that reports LAI). ``variables``
        picks the raster bands: ``lad``, ``leaf_area``, ``gtheta``,
        ``hit_count``, ``beam_count``, ``lad_std``, ``lad_filled``, ... (and
        ``wad``, ``pad``, ``wood_area`` with a leaf/wood split). Occluded voxels
        are NoData. Returns the files written."""
        fmt = format.lower()
        if fmt not in self._EXPORT_FORMATS:
            raise ValueError(f"format must be one of {self._EXPORT_FORMATS}, not {format!r}")
        if self._backend is None:
            raise RuntimeError("export needs the backend this result came from")
        dest = Path(folder).expanduser().resolve()
        dest.mkdir(parents=True, exist_ok=True)
        keys = ("center", "size", "lad", "leaf_area", "gtheta", "hit_count", "beam_count",
                "relative_density_index", "mean_path_length", "path_length_total",
                "under_sampled", "lad_filled", "lad_variance", "lad_std", "ci_valid",
                "leaf_area_ci_lower", "leaf_area_ci_upper", "wad", "wood_area", "pad",
                "wood_fraction", "wood_hit_count", "leaf_hit_count", "wood_gtheta",
                "lad_first", "lad_corrected")
        cells = [{**{k: c.get(k) for k in keys if c.get(k) is not None},
                  "solved": c.get("lad_solved") is not False} for c in self.cells]
        bounds = self.raw.get("bounds") or [[0.0, 0.0, 0.0]]
        res = self._backend.transport.post_json("/api/lad/export", {
            "format": fmt, "cells": cells, "nx": int(self.raw["nx"]), "ny": int(self.raw["ny"]),
            "nz": int(self.raw["nz"]), "origin": [float(v) for v in bounds[0]],
            "cell_size": self._cell_size(), "variables": list(variables),
            "grid_rotation": float(self.raw.get("grid_rotation") or 0.0),
            "terrain_follow": bool(self.raw.get("terrain_follow")),
            "crs_epsg": self.crs_epsg, "dest_dir": str(dest)})
        return [Path(f["path"]) for f in (res or {}).get("files") or []]

    @classmethod
    def _from(cls, res: Dict[str, Any],
              shift: Sequence[float] = (0.0, 0.0, 0.0)) -> "LADResult":
        # The backend reports positions in the frame it inverted in, the scans'
        # stored one; hand them back in world coordinates.
        s = np.asarray(shift, dtype=np.float64)
        if np.any(s != 0.0):
            res = dict(res)
            res["cells"] = [dict(c, center=(np.asarray(c["center"], dtype=np.float64) + s).tolist())
                            if c.get("center") is not None else c for c in res.get("cells", [])]
            res["grid_center"] = (np.asarray(res["grid_center"], dtype=np.float64) + s).tolist()
            if res.get("bounds"):
                res["bounds"] = [(np.asarray(b, dtype=np.float64) + s).tolist()
                                 for b in res["bounds"]]
        nx, ny, nz = int(res["nx"]), int(res["ny"]), int(res["nz"])
        lad = np.full((nx, ny, nz), np.nan)
        # Place each voxel by its CENTER rather than by assuming Helios's index
        # order: undo the grid's rotation about Z, then bin into the lattice.
        center = np.asarray(res["grid_center"], dtype=float)
        size = np.asarray(res["grid_size"], dtype=float)
        theta = -np.radians(float(res.get("grid_rotation") or 0.0))
        rot = np.array([[np.cos(theta), -np.sin(theta)], [np.sin(theta), np.cos(theta)]])
        step = size / np.array([nx, ny, nz])
        corr = res.get("multireturn_correction")
        lad_c = np.full((nx, ny, nz), np.nan) if corr and corr.get("applied") else None
        for cell in res.get("cells", []):
            if not cell.get("lad_solved", True) or cell.get("lad") is None:
                continue
            d = np.asarray(cell["center"], dtype=float) - center
            d[:2] = rot @ d[:2]
            ijk = np.floor((d + size / 2) / step).astype(int)
            ijk = np.clip(ijk, 0, [nx - 1, ny - 1, nz - 1])
            lad[tuple(ijk)] = float(cell["lad"])
            if lad_c is not None and cell.get("lad_corrected") is not None:
                lad_c[tuple(ijk)] = float(cell["lad_corrected"])
        return cls(lad=lad, total_leaf_area=res.get("total_leaf_area"),
                   cells=list(res.get("cells", [])), warnings=list(res.get("warnings") or []),
                   raw=res, lad_corrected=lad_c, correction=corr)

    def to_csv(self, path: PathLike) -> Path:
        """One row per voxel."""
        return _write_rows(path, self.cells)

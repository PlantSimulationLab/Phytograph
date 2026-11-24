"""Result types returned by the analysis tools.

Each keeps the backend's full response in ``raw`` (nothing is thrown away) and
exposes the parts a script usually wants as NumPy arrays or plain dicts.
Coordinates are TRUE WORLD coordinates, as everywhere in this API.
"""
from __future__ import annotations

import base64
import csv
import math
import struct
from dataclasses import dataclass, field
from pathlib import Path
from typing import TYPE_CHECKING, Any, Dict, Iterable, List, Optional, Sequence, Union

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
        v = np.asarray(res.get("vertices") or [], dtype=np.float64).reshape(-1, 3)
        f = np.asarray(res.get("indices") or [], dtype=np.int64).reshape(-1, 3)

        def per_vertex(key: str, width: int) -> Optional[np.ndarray]:
            a = res.get(key)
            if not a:
                return None
            a = np.asarray(a, dtype=np.float64)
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

    def to_raster(self, path: PathLike, *, crs_epsg: Optional[int] = None) -> Path:
        """Write GeoTIFF (``.tif``) or ESRI ASCII (``.asc``) — the same writer
        the app's DEM export uses."""
        if self._backend is None:
            raise RuntimeError("this DEM is not attached to a backend")
        p = Path(path).expanduser()
        fmt = {"tif": "tif", "tiff": "tif", "asc": "asc"}.get(p.suffix.lower().lstrip("."))
        if fmt is None:
            raise ValueError("raster path must end in .tif or .asc")
        nodata = -9999.0
        grid = np.where(np.isfinite(self.z), self.z, nodata)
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
        return Mesh._from_textured_json(res)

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


# --------------------------------------------------------------------------
@dataclass
class Scan:
    """One scanner position for :meth:`Backend.lad`: a cloud plus the scan
    geometry its beams were fired with (the app reads these from a Helios scan
    XML or the scanner's metadata).

    ``n_theta``/``n_phi`` are the zenith/azimuth sample counts over
    ``theta=(min, max)`` and ``phi=(min, max)`` degrees. ``origin`` is in world
    coordinates, like every other position in this API."""
    cloud: Any
    origin: Sequence[float]
    n_theta: Optional[int] = None
    n_phi: Optional[int] = None
    theta: Sequence[float] = (0.0, 180.0)
    phi: Sequence[float] = (0.0, 360.0)
    return_type: str = "single"
    beam_exit_diameter: Optional[float] = None
    beam_divergence: Optional[float] = None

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
        kw.update(overrides)
        return cls(**kw)

    def _entry(self, shift: Sequence[float] = (0.0, 0.0, 0.0)) -> Dict[str, Any]:
        # The inversion runs on the session's STORED positions (world_shift
        # subtracted), so the origin has to be in that frame too.
        origin = np.asarray(self.origin, dtype=np.float64) - np.asarray(shift, dtype=np.float64)
        e: Dict[str, Any] = {"session_id": self.cloud.session_id,
                             "origin": [float(v) for v in origin],
                             "theta_min": float(self.theta[0]), "theta_max": float(self.theta[1]),
                             "phi_min": float(self.phi[0]), "phi_max": float(self.phi[1]),
                             "return_type": self.return_type}
        for k in ("n_theta", "n_phi", "beam_exit_diameter", "beam_divergence"):
            v = getattr(self, k)
            if v is not None:
                e[k] = v
        return e


@dataclass
class Grid:
    """The LAD voxel grid: world ``center`` and full ``size`` [x, y, z], and the
    number of voxels along each axis. ``rotation`` is degrees about Z."""
    center: Sequence[float]
    size: Sequence[float]
    n: Sequence[int] = (1, 1, 1)
    rotation: float = 0.0

    def _body(self, shift: Sequence[float] = (0.0, 0.0, 0.0)) -> Dict[str, Any]:
        # World center -> the scans' stored frame (see Scan._entry).
        center = np.asarray(self.center, dtype=np.float64) - np.asarray(shift, dtype=np.float64)
        return {"center": [float(v) for v in center], "size": [float(v) for v in self.size],
                "nx": int(self.n[0]), "ny": int(self.n[1]), "nz": int(self.n[2]),
                "rotation": float(self.rotation)}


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
        for cell in res.get("cells", []):
            if not cell.get("lad_solved", True) or cell.get("lad") is None:
                continue
            d = np.asarray(cell["center"], dtype=float) - center
            d[:2] = rot @ d[:2]
            ijk = np.floor((d + size / 2) / step).astype(int)
            ijk = np.clip(ijk, 0, [nx - 1, ny - 1, nz - 1])
            lad[tuple(ijk)] = float(cell["lad"])
        return cls(lad=lad, total_leaf_area=res.get("total_leaf_area"),
                   cells=list(res.get("cells", [])), warnings=list(res.get("warnings") or []),
                   raw=res)

    def to_csv(self, path: PathLike) -> Path:
        """One row per voxel."""
        return _write_rows(path, self.cells)

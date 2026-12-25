"""`Cloud`: a handle on one backend cloud session."""
from __future__ import annotations

import io
from pathlib import Path
from typing import TYPE_CHECKING, Any, Dict, Iterable, List, Mapping, Optional, Sequence, Tuple, Union

import numpy as np

from ._tools import body_for, checked_tool
from .errors import PhytographError

if TYPE_CHECKING:  # pragma: no cover
    from .backend import Backend
    from .results import DEM, QSM, Inventory, Mesh, Registration, Skeleton

PathLike = Union[str, Path]
# A scalar filter: (lo, hi) inclusive range, or a list/set of class ids.
FieldFilter = Union[Tuple[float, float], Sequence[int], set]

_EXPORT_FORMATS = {".las": "las", ".laz": "laz", ".xyz": "xyz", ".txt": "txt",
                   ".csv": "csv", ".ply": "ply", ".pcd": "pcd", ".asc": "asc", ".pts": "pts",
                   ".obj": "obj"}


_LOCATION_STATS = ("min", "max", "mean", "median", "p1", "p5", "p25", "p75", "p95", "p99")


def rescale_stats(st: Dict[str, Any], *, scale: float = 1.0, offset: float = 0.0) -> Dict[str, Any]:
    """A /stats payload measured in the stored representation, as the API
    reports values: ``value * scale + offset`` for every location statistic
    and histogram edge, ``std * scale``. Intensity is stored on the LAS
    0-65535 scale and coordinates with ``world_shift`` subtracted."""
    if scale == 1.0 and offset == 0.0:
        return st
    st = dict(st)
    for k in _LOCATION_STATS:
        if isinstance(st.get(k), (int, float)):
            st[k] = st[k] * scale + offset
    if isinstance(st.get("std"), (int, float)):
        st["std"] = st["std"] * scale
    h = st.get("histogram")
    if isinstance(h, dict) and h.get("bin_edges"):
        st["histogram"] = {**h, "bin_edges": [e * scale + offset for e in h["bin_edges"]]}
    return st


def _encode_keys(keys: np.ndarray) -> str:
    """int32 (i, j, k) voxel keys as the backend's voxel_set region takes them."""
    import base64
    return base64.b64encode(np.ascontiguousarray(keys, dtype="<i4").tobytes()).decode("ascii")


class Cloud:
    """A point cloud living in the backend as an in-RAM session.

    Coordinates are TRUE WORLD coordinates everywhere in this API — what you
    pass to :meth:`crop` and :meth:`transform`, and what :meth:`to_numpy` and
    :meth:`export` give back. (The backend stores positions with an import-time
    ``world_shift`` subtracted for float precision; this class converts.)

    Sky/miss points (rays that hit nothing) are excluded from every read and
    compute by default, as in the app. :meth:`to_numpy` includes them with
    ``include_misses=True``; :meth:`export` always writes them, so a round trip
    keeps everything that was imported.

    ``intensity`` is 0-1 everywhere in this API (reads and filters alike).
    """

    def __init__(self, backend: "Backend", session_id: str, *, info: Optional[Dict[str, Any]] = None,
                 name: Optional[str] = None):
        self._be = backend
        self.session_id = session_id
        self.name = name or session_id[:8]
        self._import_info = info or {}
        self._info: Optional[Dict[str, Any]] = None

    # -- introspection -----------------------------------------------------
    def info(self, refresh: bool = True) -> Dict[str, Any]:
        """Counts, columns and frame. See ``GET /api/cloud/session/{id}/info``."""
        if refresh or self._info is None:
            self._info = self._t.get_json(f"/api/cloud/session/{self.session_id}/info")
        return self._info

    @property
    def import_info(self) -> Dict[str, Any]:
        """What the backend reported at import (robust extent, point spacing,
        detected misses, warnings …). Empty for a handle made from an id."""
        return dict(self._import_info)

    @property
    def world_shift(self) -> np.ndarray:
        shift = self.info(refresh=False).get("world_shift")
        return np.zeros(3) if shift is None else np.asarray(shift, dtype=np.float64)

    @property
    def scanner_origin(self) -> Optional[np.ndarray]:
        """Where the scanner stands, in world coordinates: from the file (an
        E57 pose, a PTX block, a PCD viewpoint) or ``open(origin=...)``, and
        moved with the cloud by :meth:`transform` and registration. ``None``
        for a cloud with no scanner geometry."""
        o = self.info().get("scanner_origin")
        return None if o is None else np.asarray(o, dtype=np.float64)

    @property
    def columns(self) -> List[str]:
        """Per-point scalar columns readable with :meth:`column` and usable in
        ``where=`` filters (``intensity``, ``timestamp``, ``ground_class``, …)."""
        return list(self.info().get("columns", []))

    def __len__(self) -> int:
        """Points every compute tool sees: live (not deleted) hits."""
        return int(self.info()["hit_count"])

    def __repr__(self) -> str:
        try:
            n = len(self)
        except Exception:  # noqa: BLE001
            n = "?"
        return f"<phytograph.Cloud {self.name!r} {n} points session={self.session_id[:8]}>"

    # -- reading -----------------------------------------------------------
    def to_numpy(self, *, include_misses: bool = False, fields: Optional[Iterable[str]] = None,
                 colors: bool = True) -> Dict[str, np.ndarray]:
        """The live points as arrays: ``positions`` (N,3) float64 world
        coordinates, plus ``colors`` (N,3, 0-1) and ``intensity`` (0-1) when
        present, and each scalar column under its name — all row-aligned.

        A scalar column comes back in the type its source file declared (a PLY
        ``int`` is int32, a LAS ``double`` float64), else int32 for whole
        numbers, so the same column has the same dtype from every file.

        ``fields`` limits the scalar columns returned (``[]`` for none)."""
        params: Dict[str, Any] = {"include_misses": include_misses, "colors": colors}
        if fields is not None:
            names = list(fields)
            if names:
                params["fields"] = ",".join(names)
            else:
                params["extras"] = False
        resp = self._t.get_bytes(f"/api/cloud/session/{self.session_id}/arrays", **params)
        with np.load(io.BytesIO(resp.content), allow_pickle=False) as z:
            return {k: z[k] for k in z.files}

    @property
    def positions(self) -> np.ndarray:
        """(N,3) float64 world coordinates of the live hits."""
        return self.to_numpy(fields=[], colors=False)["positions"]

    def column(self, name: str, *, include_misses: bool = False) -> np.ndarray:
        """One scalar column, row-aligned with :attr:`positions`."""
        return self.to_numpy(fields=[name], colors=False, include_misses=include_misses)[name]

    # -- editing (in place; returns self for chaining) -----------------------
    def _session_region(self, lo: Sequence[float], hi: Sequence[float]) -> Dict[str, List[float]]:
        s = self.world_shift
        lo_a, hi_a = np.asarray(lo, float) - s, np.asarray(hi, float) - s
        if lo_a.shape != (3,) or hi_a.shape != (3,):
            raise ValueError("box corners must be [x, y, z]")
        return {"min": np.minimum(lo_a, hi_a).tolist(), "max": np.maximum(lo_a, hi_a).tolist()}

    # The backend filters intensity on its stored LAS uint16 scale; reads hand it
    # back as 0-1. Filters take 0-1 too, so one number means one thing.
    _INTENSITY_SCALE = 65535.0

    @classmethod
    def _scalar_filters(cls, where: Optional[Mapping[str, FieldFilter]]) -> List[Dict[str, Any]]:
        out = []
        for slug, cond in (where or {}).items():
            scale = cls._INTENSITY_SCALE if slug == "intensity" else 1.0
            if isinstance(cond, tuple) and len(cond) == 2:
                lo, hi = cond
                f: Dict[str, Any] = {"slug": slug}
                if lo is not None:
                    f["min"] = float(lo) * scale
                if hi is not None:
                    f["max"] = float(hi) * scale
                out.append(f)
            elif slug == "intensity":
                raise ValueError("filter intensity with a (lo, hi) range in 0-1, not class values")
            else:
                out.append({"slug": slug, "values": [int(v) for v in cond]})
        return out

    def _predicate(self, box: Optional[Tuple[Sequence[float], Sequence[float]]], invert: bool,
                   where: Optional[Mapping[str, FieldFilter]]) -> Dict[str, Any]:
        body: Dict[str, Any] = {}
        if box is not None:
            body["region"] = {"kind": "box", **self._session_region(*box), "invert": bool(invert)}
        elif invert:
            raise ValueError("invert applies to a box")
        filters = self._scalar_filters(where)
        if filters:
            body["scalar_filters"] = filters
        if not body:
            raise ValueError("give a box and/or `where` filters")
        return body

    def crop(self, min: Sequence[float], max: Sequence[float], *, invert: bool = False) -> "Cloud":
        """Keep the points inside the world-coordinate box (outside, if
        ``invert``); delete the rest."""
        return self.filter(box=(min, max), invert=invert)

    def filter(self, *, box: Optional[Tuple[Sequence[float], Sequence[float]]] = None,
               invert: bool = False, where: Optional[Mapping[str, FieldFilter]] = None) -> "Cloud":
        """Keep points passing the box AND every ``where`` filter; delete the rest.

        ``where={"intensity": (0.2, None), "ground_class": [1]}`` keeps intensity
        ≥ 0.2 among class-1 points (a tuple is an inclusive range, ``None`` an
        open end; a list is a set of class ids)."""
        body = self._predicate(box, invert, where)
        # A script has no octree to look at: skip the PotreeConverter rebuild.
        body["rebuild"] = False
        res = self._t.post_stream(f"/api/cloud/session/{self.session_id}/filter", body)
        self._info = None
        if isinstance(res, dict) and res.get("point_count") == 0 and not res.get("rebuilt", True):
            raise PhytographError("filter would remove every point; the cloud is unchanged",
                                  detail=res)
        return self

    def extract(self, *, box: Optional[Tuple[Sequence[float], Sequence[float]]] = None,
                invert: bool = False, where: Optional[Mapping[str, FieldFilter]] = None,
                name: Optional[str] = None) -> Optional["Cloud"]:
        """A NEW cloud of the selected points; this one is unchanged. ``None``
        when nothing is selected."""
        body = self._predicate(box, invert, where)
        res = self._t.post_json(f"/api/cloud/session/{self.session_id}/extract", body)
        child = (res or {}).get("extracted")
        if not child:
            return None
        return Cloud(self._be, child["session_id"], info=child, name=name or f"{self.name}-extract")

    def split(self, column: str, *, exclude: Optional[Iterable[int]] = (0,),
              include_misses: bool = False) -> Dict[int, "Cloud"]:
        """One new cloud per distinct value of an integer ``column`` (e.g.
        ``tree_instance`` → one cloud per tree). Values in ``exclude`` are
        skipped (default 0 = unassigned/ground/miss). This cloud is unchanged."""
        body: Dict[str, Any] = {"slug": column, "include_misses": include_misses}
        if exclude is not None:
            body["exclude_values"] = [int(v) for v in exclude]
        res = self._t.post_stream(f"/api/cloud/session/{self.session_id}/extract_by_column", body)
        if isinstance(res, dict) and res.get("error"):
            raise PhytographError(f"split by {column!r} failed: {res['error']}", detail=res)
        out: Dict[int, Cloud] = {}
        for child in (res or {}).get("children", []):
            v = int(child["value"])
            out[v] = Cloud(self._be, child["session_id"], info=child, name=f"{self.name}-{column}-{v}")
        return out

    def transform(self, matrix: Union[np.ndarray, Sequence[float]]) -> "Cloud":
        """Apply a 4x4 affine (rigid or rigid+scale, positive determinant) in
        world coordinates, in place."""
        m = np.asarray(matrix, dtype=np.float64)
        if m.shape == (16,):
            m = m.reshape(4, 4)
        if m.shape != (4, 4):
            raise ValueError("matrix must be 4x4 (or 16 row-major floats)")
        # "none": move the geometry and build nothing — a script never looks at
        # the octree, and "pose" falls back to a full reconvert once a filter
        # has left the octree stale.
        self._t.post_json(f"/api/cloud/session/{self.session_id}/transform",
                          {"matrix": m.ravel().tolist(), "octree_mode": "none"})
        self._info = None
        return self

    def translate(self, dx: float, dy: float, dz: float) -> "Cloud":
        m = np.eye(4)
        m[:3, 3] = (dx, dy, dz)
        return self.transform(m)

    _RESAMPLE_BY_MODE = {"random": ("fraction",), "voxel": ("voxel_size",)}

    @checked_tool(method_arg="mode", by_method=_RESAMPLE_BY_MODE)
    def resample(self, *, mode: str, fraction: Optional[float] = None,
                 voxel_size: Optional[float] = None, seed: int = 0,
                 dry_run: bool = False) -> Dict[str, Any]:
        """Thin this cloud in place, as the app's Resample does: the dropped
        points are deleted for good (like :meth:`filter`, it is committed and
        :meth:`undo_deletes` does not reach past it; :meth:`copy` first to
        keep the full cloud). Sky/miss points are never dropped. Returns
        ``hits_before`` / ``hits_after``.

        Parameters
        ----------
        mode : {"random", "voxel"}
            ``random`` keeps a seeded uniform ``fraction`` of the points;
            ``voxel`` keeps one real point per ``voxel_size`` cube (the one
            nearest its center), which also evens out density.
        fraction : float
            ``random``: share of points kept, in (0, 1].
        voxel_size : float
            ``voxel``: cube edge (m).
        seed : int
            ``random``: the same seed keeps the same points.
        dry_run : bool
            Report the counts without changing anything.
        """
        if mode == "random" and fraction is None:
            raise ValueError("resample(mode='random') needs fraction=")
        if mode == "voxel" and voxel_size is None:
            raise ValueError("resample(mode='voxel') needs voxel_size=")
        body = {"mode": mode, "seed": int(seed), "dry_run": bool(dry_run), **body_for(
            self._RESAMPLE_BY_MODE, mode, dict(fraction=fraction, voxel_size=voxel_size))}
        res = self._t.post_json(f"/api/cloud/session/{self.session_id}/resample", body)
        self._info = None
        return res

    def copy(self, name: Optional[str] = None) -> "Cloud":
        """An independent NEW cloud with this one's live points and every
        column; later edits to either leave the other alone."""
        res = self._t.post_json(f"/api/cloud/session/{self.session_id}/duplicate", {})
        child = (res or {}).get("duplicate") or {}
        if "session_id" not in child:
            raise PhytographError(f"copy failed: {res}", detail=res)
        return Cloud(self._be, child["session_id"], info=child, name=name or f"{self.name}-copy")

    def split_off(self, *, box: Optional[Tuple[Sequence[float], Sequence[float]]] = None,
                  invert: bool = False, where: Optional[Mapping[str, FieldFilter]] = None,
                  name: Optional[str] = None) -> Optional["Cloud"]:
        """Keep the points passing ``box``/``where`` (as in :meth:`filter`) on
        this cloud and MOVE the rest into a new cloud, returned: the app's
        Segment mode of Crop and Filter, which keeps both halves. ``None`` when
        nothing is left over."""
        body = self._predicate(box, invert, where)
        res = self._t.post_json(f"/api/cloud/session/{self.session_id}/split", body)
        self._info = None
        left = (res or {}).get("leftover")
        if not left:
            return None
        return Cloud(self._be, left["session_id"], info=left, name=name or f"{self.name}-rest")

    def delete(self, *, box: Optional[Tuple[Sequence[float], Sequence[float]]] = None,
               spheres: Optional[Sequence[Tuple[Sequence[float], float]]] = None,
               slab: Optional[Mapping[str, Any]] = None, invert: bool = False) -> Dict[str, Any]:
        """Delete the points INSIDE a world-coordinate region (outside, with
        ``invert``); :meth:`undo_deletes` restores them. Give exactly one of:

        box : (min, max)
            Two [x, y, z] corners.
        spheres : [(center, radius), ...]
            A union of balls, as the app's label brush paints.
        slab : mapping
            A vertical slab, as the app's cross-section draws it:
            ``{"a": [x, y], "b": [x, y], "depth": m}`` (the centerline and the
            thickness), optionally ``"z_min"``, ``"z_max"``, ``"offset"`` (m
            the slab is stepped along its normal).

        Undoable with :meth:`undo_deletes`. Returns the backend's counts.
        """
        region = self._world_region("delete", box=box, spheres=spheres, slab=slab)
        region["invert"] = bool(invert)
        res = self._t.post_json(f"/api/cloud/session/{self.session_id}/delete_region",
                                {"region": region})
        self._info = None
        return res

    def _world_region(self, what: str, *, box=None, spheres=None, slab=None,
                      region: Optional[Mapping[str, Any]] = None) -> Dict[str, Any]:
        """One world-coordinate region in the backend's stored-frame shape: a
        box, a sphere union, a slab, or a region :meth:`pick_segment` returned
        (already in the stored frame)."""
        given = [r for r in (box, spheres, slab, region) if r is not None]
        if len(given) != 1:
            raise ValueError(f"{what}() takes exactly one region: box=, spheres=, slab=" +
                             (" or region=" if what == "label" else ""))
        if region is not None:
            return dict(region)
        sh = self.world_shift
        if box is not None:
            return {"kind": "box", **self._session_region(*box)}
        if spheres is not None:
            spheres = list(spheres)
            return {"kind": "spheres_union",
                    "centers": [(np.asarray(c, dtype=float) - sh).tolist() for c, _ in spheres],
                    "radii": [float(r) for _, r in spheres]}
        unknown = set(slab) - {"a", "b", "depth", "z_min", "z_max", "offset"}
        if unknown:
            raise ValueError(f"slab= does not take {sorted(unknown)}")
        z_min, z_max = slab.get("z_min"), slab.get("z_max")
        # Unbounded in z unless given (JSON has no infinity).
        return {"kind": "slab", "depth": float(slab["depth"]),
                "a": (np.asarray(slab["a"], dtype=float)[:2] - sh[:2]).tolist(),
                "b": (np.asarray(slab["b"], dtype=float)[:2] - sh[:2]).tolist(),
                "offset": float(slab.get("offset", 0.0)),
                "zMin": -1e12 if z_min is None else float(z_min) - sh[2],
                "zMax": 1e12 if z_max is None else float(z_max) - sh[2]}

    # -- labels ----------------------------------------------------------------
    #
    # The app's Label Points and the Tree Segmentation panel's Refine. A label
    # column holds whole-number classes; strokes repaint them in place (undoable
    # with undo_labels). Points are never deleted.

    def label(self, to_class: int, *, column: str = "manual_class", label: Optional[str] = None,
              box=None, spheres=None, slab=None, region: Optional[Mapping[str, Any]] = None,
              from_classes: Optional[Iterable[int]] = None,
              exclude_classes: Optional[Iterable[int]] = None,
              invert: bool = False) -> Dict[str, Any]:
        """Paint ``to_class`` into ``column`` for the points inside a region, as
        a Label Points stroke does. The column is created on first use (its
        display name ``label``). Give one region: ``box``, ``spheres``,
        ``slab`` (as in :meth:`delete`) or ``region`` from
        :meth:`pick_segment`. ``from_classes`` repaints only points currently
        in those classes (a ``leaf -> wood`` correction cannot spill onto the
        ground); ``exclude_classes`` are never changed. Returns the column's
        class counts after the stroke."""
        import uuid
        r = self._world_region("label", box=box, spheres=spheres, slab=slab, region=region)
        r["invert"] = bool(invert)
        stroke: Dict[str, Any] = {"region": r, "to_class": int(to_class),
                                  "stroke_id": uuid.uuid4().hex}
        if from_classes is not None:
            stroke["from_classes"] = [int(c) for c in from_classes]
        if exclude_classes is not None:
            stroke["exclude_classes"] = [int(c) for c in exclude_classes]
        return self._strokes(column, [stroke], label)

    def _strokes(self, column: str, strokes: List[Dict[str, Any]],
                 label: Optional[str] = None) -> Dict[str, Any]:
        body: Dict[str, Any] = {"slug": column, "strokes": strokes}
        if label is not None:
            body["label"] = label
        elif column == "tree_instance":
            body["label"] = "Tree instance"
        res = self._t.post_json(f"/api/cloud/session/{self.session_id}/label_region", body)
        self._info = None
        return res

    def pick_segment(self, seed: Sequence[float], *, mode: str = "pieces",
                     size: Optional[float] = None, grow: bool = False,
                     max_angle: float = 20.0) -> Dict[str, Any]:
        """The Label Points click-to-pick: the piece of the cloud at ``seed``
        (a world point), as a region to pass to :meth:`label`. ``mode``
        ``"pieces"`` cuts the cloud into surface patches, ``"connected"`` into
        connected bodies; ``size`` (m) is their scale (``None`` from the point
        spacing); ``grow`` extends across neighbors whose normals differ by
        less than ``max_angle`` degrees. Read-only. The result carries
        ``points`` (how many it selects) and ``region``."""
        res = self._t.post_json(f"/api/cloud/session/{self.session_id}/segment_pick", {
            "seed": (np.asarray(seed, dtype=float) - self.world_shift).tolist(), "mode": mode,
            "size": size, "grow": bool(grow), "max_angle": float(max_angle)})
        return res

    def label_counts(self, column: str = "manual_class") -> Dict[str, Any]:
        """Points per class in a label column (live points only)."""
        return self._t.get_json(f"/api/cloud/session/{self.session_id}/label_summary",
                                slug=column)

    def unlabeled_clusters(self, column: str = "manual_class") -> Dict[str, Any]:
        """Where the column's still-unlabeled points gather (biggest first), with
        world ``center``/``min``/``max`` per cluster: what is left to label."""
        res = self._t.get_json(f"/api/cloud/session/{self.session_id}/unlabeled_clusters",
                               slug=column)
        sh = self.world_shift
        for c in res.get("clusters") or []:
            for k in ("center", "min", "max"):
                if c.get(k) is not None:
                    c[k] = (np.asarray(c[k], dtype=float) + sh).tolist()
        return res

    def label_extent(self, column: str, value: int) -> Dict[str, Any]:
        """How many points carry class ``value`` and their world bounding box."""
        res = self._t.get_json(f"/api/cloud/session/{self.session_id}/label_extent",
                               slug=column, value=int(value))
        if res.get("count"):
            sh = self.world_shift
            res["min"] = (np.asarray(res["min"], dtype=float) + sh).tolist()
            res["max"] = (np.asarray(res["max"], dtype=float) + sh).tolist()
        return res

    def undo_labels(self, column: str = "manual_class", keep: int = 0) -> Dict[str, Any]:
        """Undo :meth:`label` strokes on ``column``: keep the first ``keep`` and
        roll back the rest (``0``: back to before the first)."""
        res = self._t.post_json(f"/api/cloud/session/{self.session_id}/reset_label_edits",
                                {"slug": column, "edit_count": int(keep)})
        self._info = None
        return res

    # -- refining a tree segmentation ------------------------------------------

    def _renumber_trees(self, column: str) -> int:
        """``compactLabels``: tree ids made contiguous 1..K in ascending order of
        the old id (0 stays 0). Relabeling in ascending order is safe: each id
        moves down or stays, onto a slot the ids below it have already left."""
        ids = np.unique(np.rint(self.column(column)).astype(np.int64))
        ids = ids[ids > 0]
        everything = {"kind": "box", "min": [-1e12] * 3, "max": [1e12] * 3}
        strokes = [{"region": everything, "to_class": int(new), "from_classes": [int(old)],
                    "stroke_id": f"renumber-{old}-{new}"}
                   for new, old in enumerate(ids, start=1) if new != old]
        if strokes:
            self._strokes(column, strokes)
        return len(ids)

    def merge_trees(self, ids: Iterable[int], *, column: str = "tree_instance") -> int:
        """Merge two or more trees of a segmentation into one (the smallest id),
        then renumber 1..K as the app's Refine -> Merge does. Returns K."""
        group = sorted({int(round(i)) for i in ids if int(round(i)) > 0})
        if len(group) >= 2:
            everything = {"kind": "box", "min": [-1e12] * 3, "max": [1e12] * 3}
            self._strokes(column, [{"region": everything, "to_class": group[0],
                                    "from_classes": group[1:], "stroke_id": "merge"}])
        return self._renumber_trees(column)

    def split_tree(self, tree_id: int, *, max_gap: float = 0.65,
                   column: str = "tree_instance") -> int:
        """Split one tree into its pieces separated by more than ``max_gap`` (m),
        as the app's Refine -> Split does (a voxel union-find at that size; the
        first piece keeps the id, the others become new trees), then renumber
        1..K. ``max_gap`` is the segmentation's ``max_outlier_gap`` (0.65 m by
        default): "how far apart is too far to be one tree". Returns K."""
        from collections import deque
        tid = int(round(tree_id))
        arrays = self.to_numpy(fields=[column], colors=False)
        pts = arrays["positions"] - self.world_shift          # the stored frame
        lab = np.rint(arrays[column]).astype(np.int64)
        res = max(float(max_gap), 1e-6)
        mine = lab == tid
        if not mine.any():
            raise ValueError(f"no points carry {column} {tid}")
        vox = np.floor(pts[mine] / res).astype(np.int64)
        keys, inverse = np.unique(vox, axis=0, return_inverse=True)
        index = {tuple(k): i for i, k in enumerate(keys)}
        comp = np.full(len(keys), -1, dtype=np.int64)
        offsets = [(dx, dy, dz) for dx in (-1, 0, 1) for dy in (-1, 0, 1) for dz in (-1, 0, 1)
                   if (dx, dy, dz) != (0, 0, 0)]
        n = 0
        for start in range(len(keys)):
            if comp[start] >= 0:
                continue
            comp[start] = n
            todo = deque([start])
            while todo:
                k = keys[todo.popleft()]
                for d in offsets:
                    j = index.get((k[0] + d[0], k[1] + d[1], k[2] + d[2]))
                    if j is not None and comp[j] < 0:
                        comp[j] = n
                        todo.append(j)
            n += 1
        if n <= 1:
            return self._renumber_trees(column)
        # The app numbers pieces by first appearance; the piece holding the
        # tree's first point keeps the id.
        first = comp[inverse[0]]
        order = [first] + [c for c in range(n) if c != first]
        next_id = int(lab.max())
        strokes = []
        for c in order[1:]:
            next_id += 1
            ks = keys[comp == c]
            for lo in range(0, len(ks), 4_000_000):
                strokes.append({"region": {"kind": "voxel_set", "voxel": res,
                                           "origin": [0.0, 0.0, 0.0],
                                           "keys": _encode_keys(ks[lo:lo + 4_000_000])},
                                "to_class": next_id, "from_classes": [tid],
                                "stroke_id": f"split-{tid}-{c}-{lo}"})
        self._strokes(column, strokes)
        return self._renumber_trees(column)

    def undo_deletes(self, keep: int = 0) -> Dict[str, Any]:
        """Undo :meth:`delete` calls: keep the first ``keep`` of them since the
        last committed edit and restore the rest; ``0`` restores every point
        they deleted. :meth:`filter`, :meth:`crop`, :meth:`split_off` and
        :meth:`resample` are committed: undo never reaches past them."""
        res = self._t.post_json(f"/api/cloud/session/{self.session_id}/reset_edits",
                                {"edit_count": int(keep)})
        self._info = None
        return res

    # -- scalar fields ---------------------------------------------------------
    #
    # The app's Scalar Fields panel. Expressions see x, y, z in the cloud's
    # STORED frame (world minus world_shift); with no shift that is world.

    def fields(self) -> List[Dict[str, Any]]:
        """The scalar fields an expression may use or :meth:`rename_field` may
        edit, each with its ``slug``, ``label`` and whether it is editable."""
        res = self._t.get_json(f"/api/cloud/session/{self.session_id}/scalar_fields")
        return list(res.get("fields") or [])

    def stats(self, column: str, *, bins: Optional[int] = None) -> Dict[str, Any]:
        """Statistics of one column over the live real returns (no sky/miss
        points): count, min, max, mean, std, median, percentiles and a
        histogram. ``x``, ``y``, ``z`` are reported in world coordinates and
        ``intensity`` in 0-1, as everywhere in this API."""
        params = {} if bins is None else {"bins": int(bins)}
        res = self._t.get_json(
            f"/api/cloud/session/{self.session_id}/scalar_fields/{column}/stats", **params)
        axis = {"x": 0, "y": 1, "z": 2}.get(column)
        return rescale_stats(dict(res.get("stats") or {}),
                             scale=1.0 / self._INTENSITY_SCALE if column == "intensity" else 1.0,
                             offset=float(self.world_shift[axis]) if axis is not None else 0.0)

    def compute_field(self, column: str, expression: str, *, label: Optional[str] = None,
                      overwrite: bool = False) -> Dict[str, Any]:
        """A new column from an expression over existing ones, as the app's
        Scalar Fields panel computes it, e.g.
        ``compute_field("ndvi", "(nir - red) / (nir + red)")``. See
        :meth:`fields` for the names, functions and constants available.
        ``x``, ``y``, ``z`` are in the stored frame (world minus
        ``world_shift``) and ``intensity`` on its stored 0-65535 scale.
        Returns the new column's statistics."""
        res = self._t.post_json(f"/api/cloud/session/{self.session_id}/scalar_fields/compute", {
            "expression": expression, "slug": column, "label": label,
            "overwrite": bool(overwrite), "defer_octree": True})
        self._info = None
        return res

    def _manage_field(self, action: str, column: str, new: Optional[str] = None,
                      label: Optional[str] = None) -> Dict[str, Any]:
        res = self._t.post_json(f"/api/cloud/session/{self.session_id}/scalar_fields/manage", {
            "action": action, "slug": column, "new_slug": new, "new_label": label,
            "defer_octree": True})
        self._info = None
        return res

    def rename_field(self, column: str, new: str, *, label: Optional[str] = None) -> Dict[str, Any]:
        """Rename a column (and optionally its display label)."""
        return self._manage_field("rename", column, new, label)

    def copy_field(self, column: str, new: str, *, label: Optional[str] = None) -> Dict[str, Any]:
        """Duplicate a column under a new name."""
        return self._manage_field("duplicate", column, new, label)

    def delete_field(self, column: str) -> Dict[str, Any]:
        """Remove a column from this cloud."""
        return self._manage_field("delete", column)

    def backfill_misses(self, scan: Optional["Scan"] = None) -> Dict[str, Any]:
        """Recover the sky/miss points LAD needs (the beams that hit nothing)
        for a scan that dropped them, as the app's Backfill Misses does. They
        are reconstructed from the scan's raster (per-hit timestamps or
        row/column indices) and kept beside the hits; nothing else changes.
        Run it on the scan as captured, before cropping.

        ``scan`` gives the geometry (:class:`~phytograph.Scan` for THIS cloud);
        ``None`` uses :meth:`Scan.from_cloud`. For a scan from a moving platform
        the scanner's rotation is followed instead (experimental): it needs
        full-precision pulse times and one rotating beam, and raises with the
        reason when the scan does not fit. A flight that looks down at the
        ground needs no misses for ``lad()``. Returns ``miss_count``, what was
        restored and ``warnings``."""
        from .results import Scan
        scan = scan if scan is not None else Scan.from_cloud(self)
        if scan.cloud is not self and getattr(scan.cloud, "session_id", None) != self.session_id:
            raise ValueError("backfill_misses(scan=) must describe this cloud")
        sh = self.world_shift
        body: Dict[str, Any] = {
            "origin": (np.asarray(scan.origin, dtype=np.float64) - sh).tolist(),
            "origin_known": True,
            "theta_min": float(scan.theta[0]), "theta_max": float(scan.theta[1]),
            "phi_min": float(scan.phi[0]), "phi_max": float(scan.phi[1]),
            "tilt_roll_deg": float(scan.tilt_roll_deg), "tilt_pitch_deg": float(scan.tilt_pitch_deg),
            "azimuth_offset_deg": float(scan.azimuth_offset_deg)}
        for k in ("n_theta", "n_phi", "beam_exit_diameter", "beam_divergence"):
            if getattr(scan, k) is not None:
                body[k] = getattr(scan, k)
        if scan.trajectory is not None:
            body["trajectory"] = scan.trajectory._wire(sh)
        res = self._t.post_stream(f"/api/cloud/session/{self.session_id}/backfill-misses", body)
        self._info = None
        if not isinstance(res, dict) or res.get("error"):
            err = res.get("error") if isinstance(res, dict) else res
            raise PhytographError(f"backfill failed: {err}", detail=res)
        return res

    def distance_to(self, mesh: "Mesh") -> Dict[str, Any]:
        """Cloud-to-mesh distance, as the app's Cloud-to-Mesh Distance computes
        it: per-point distances to the surface summarized as mean, RMSE,
        median, percentiles, max, and the share of points within coverage
        bands (fractions of the bounding-box diagonal). Sky/miss points are
        left out."""
        res = self._t.post_stream("/api/c2m/distance", {
            "source": self._source(), "mesh_vertex_origin": [0.0, 0.0, 0.0]}, [
            ("mesh_vertices", np.asarray(mesh.vertices, dtype=np.float64).ravel()),
            ("mesh_indices", np.asarray(mesh.faces, dtype=np.uint32).ravel())])
        if not isinstance(res, dict) or res.get("success") is False:
            err = res.get("error") if isinstance(res, dict) else res
            raise PhytographError(f"cloud-to-mesh distance failed: {err}", detail=res)
        return res

    def set_column(self, name: str, values: "np.ndarray", *, label: Optional[str] = None) -> "Cloud":
        """Write ``values`` as the per-point column ``name`` on THIS cloud: one
        value per live point, in the order :meth:`to_numpy` returns them, so a
        column read, changed in NumPy and written back lines up. Overwrites a
        column of that name. Deleted and sky/miss points get 0. Integers and
        float64 keep their type. Tools and ``where=`` filters can use it at
        once (e.g. your own labels, then ``extract(where={name: [1]})``)."""
        import io
        v = np.asarray(values)
        buf = io.BytesIO()
        np.savez(buf, values=v)
        params = {"slug": name}
        if label is not None:
            params["label"] = label
        self._t.post_bytes(f"/api/cloud/session/{self.session_id}/set_column", buf.getvalue(),
                           params=params)
        self._info = None
        return self

    def normals_status(self) -> Dict[str, Any]:
        """Whether this cloud has normals (``has_normals``) and whether an edit
        since they were computed made them ``stale``, as the app's Compute
        Normals button reads it."""
        return self._t.get_json(f"/api/cloud/session/{self.session_id}/normals_status")

    # -- analysis tools ------------------------------------------------------
    #
    # Each writes its per-point result as a COLUMN on this cloud (as in the app)
    # and returns a summary. Parameters you leave out take the app's defaults:
    # for ground, DEM and tree segmentation those are seeded from this cloud's
    # extent exactly as the app's panels seed them (see `defaults()`).
    # Sky/miss points are never fed to any tool here except LAD.

    def defaults(self) -> Dict[str, Any]:
        """Extent-seeded parameters for ``ground``, ``dem`` and ``trees``, as
        the app would pre-fill its panels for this cloud, plus the measured
        ``robust_extent`` and ``point_spacing``."""
        return self._t.get_json(f"/api/cloud/session/{self.session_id}/defaults")

    def _post_tool(self, tool: str, body: Dict[str, Any], *, stream: bool = False) -> Any:
        path = f"/api/cloud/session/{self.session_id}/{tool}"
        try:
            res = self._t.post_stream(path, body) if stream else self._t.post_json(path, body)
        finally:
            # Also when a warnings filter turned the response's warning into an
            # error: the tool has run by then and the cloud has its result.
            self._info = None
        if isinstance(res, dict) and res.get("success") is False:
            raise PhytographError(f"{tool} failed: {res.get('error')}", detail=res)
        return res

    @staticmethod
    def _given(**kw: Any) -> Dict[str, Any]:
        return {k: v for k, v in kw.items() if v is not None}

    def compute_normals(self, *, k: Optional[int] = None, radius: Optional[float] = None,
                        orientation: Optional[str] = None,
                        viewpoint: Optional[Sequence[float]] = None) -> Dict[str, Any]:
        """Per-point normals → columns ``nx, ny, nz, curvature, verticality``.
        ``orientation``: ``"origin"`` (toward the scanner/viewpoint, default),
        ``"up"``, … as in the app."""
        body = self._given(k=k, radius=radius, orientation=orientation,
                           viewpoint=None if viewpoint is None else [float(v) for v in viewpoint])
        return self._post_tool("compute_normals", {**body, "defer_octree": True})

    def segment_ground(self, *, cloth_resolution: Optional[float] = None,
                       class_threshold: Optional[float] = None, rigidness: Optional[int] = None,
                       slope_smooth: Optional[bool] = None, iterations: Optional[int] = None,
                       auto_class_threshold: bool = False) -> Dict[str, Any]:
        """Cloth-simulation ground filter → column ``ground_class``
        (:data:`phytograph.GROUND` = 1, :data:`phytograph.NON_GROUND` = 2).
        ``auto_class_threshold=True`` measures the tolerance from the data."""
        seeded = self.defaults()["ground"]
        body = {**seeded, **self._given(cloth_resolution=cloth_resolution,
                                        class_threshold=class_threshold, rigidness=rigidness,
                                        slope_smooth=slope_smooth, iterations=iterations)}
        body["auto_class_threshold"] = bool(auto_class_threshold)
        return self._post_tool("segment_ground", {**body, "defer_octree": True})

    def dem(self, *, cell_size: Optional[float] = None, surface: str = "dtm",
            method: str = "tin", fill_voids: bool = False, add_height_column: bool = False,
            ground_percentile: Optional[float] = None,
            bbox: Optional[Sequence[float]] = None) -> "DEM":
        """A terrain (``surface="dtm"``), surface (``"dsm"``) or canopy height
        (``"chm"``, height above the terrain) model, using ``ground_class`` when
        present (ground is segmented first otherwise). A CHM is built by the
        backend as the app builds it; it is not the difference of a DSM and a
        DTM grid.
        ``add_height_column=True`` also writes ``height_above_ground``.
        ``bbox`` ([minx, miny, maxx, maxy], world coordinates) sets the grid;
        points outside it are ignored."""
        from .results import DEM, Mesh
        body: Dict[str, Any] = {
            "cell_size": cell_size if cell_size is not None else self.defaults()["dem"]["cell_size"],
            "surface_type": surface, "method": method, "fill_voids": fill_voids,
            "add_height_column": add_height_column}
        if ground_percentile is not None:
            body["ground_percentile"] = float(ground_percentile)
        if bbox is not None:
            s = self.world_shift
            b = [float(v) for v in bbox]
            body["bbox"] = [b[0] - s[0], b[1] - s[1], b[2] - s[0], b[3] - s[1]]
        meta, bufs = self._post_tool("dem", body, stream=True)
        if not meta.get("success", True):
            raise PhytographError(f"dem failed: {meta.get('error')}", detail=meta)
        shift = np.asarray(meta.get("world_shift") or [0.0, 0.0, 0.0], dtype=np.float64)
        nx, ny = int(meta["grid_nx"]), int(meta["grid_ny"])
        z = bufs["grid_z"].astype(np.float64).reshape(ny, nx) + shift[2]
        layers = {k[len("layer_grid_"):]: v.astype(np.float64).reshape(ny, nx)
                  for k, v in bufs.items() if k.startswith("layer_grid_")}
        mesh = Mesh._from_frame(meta, bufs, shift) if "vertices" in bufs else None
        return DEM(z=z, origin=np.asarray(meta["grid_origin"], dtype=np.float64) + shift[:2],
                   cell_size=float(meta["grid_cell"]), mesh=mesh, layers=layers,
                   crs_epsg=self.info(refresh=False).get("crs_epsg"), raw=meta, _backend=self._be)

    def detect_stems(self, *, band_min_m: Optional[float] = None, band_max_m: Optional[float] = None,
                     max_diameter_m: Optional[float] = None, details: bool = False):
        """Trunk positions found in the breast-height layer, as (N,3) world
        points — usable as ``seeds`` for :meth:`segment_trees`. Needs the
        ``height_above_ground`` column: run ``dem(add_height_column=True)``
        first. ``details=True`` returns one dict per stem instead, with its
        world ``position``, fitted ``radius_m``, ``n_inliers``,
        ``arc_coverage`` and the other fields the app shows."""
        res = self._t.post_json(f"/api/cloud/session/{self.session_id}/detect_stems",
                                self._given(band_min_m=band_min_m, band_max_m=band_max_m,
                                            max_diameter_m=max_diameter_m))
        seeds = res.get("seeds") or []
        pts = [[s["x"], s["y"], s["z"]] if isinstance(s, dict) else s for s in seeds]
        # The backend reports seeds in the session's stored frame (world_shift
        # subtracted), where the app's viewer uses them; this API is world.
        world = np.asarray(pts, dtype=np.float64).reshape(-1, 3) + self.world_shift
        if not details:
            return world
        return [{**({k: v for k, v in s.items() if k not in ("x", "y", "z")}
                    if isinstance(s, dict) else {}), "position": w.tolist()}
                for s, w in zip(seeds, world)]

    # The keywords each method uses on its own; keywords in no entry apply to
    # every method. Checked by `checked_tool` and pinned against the backend's
    # request models by backend-api/tests/test_scripting_client_signatures.py.
    _TREES_BY_METHOD = {
        "treeiso": ("reg_strength1", "min_nn1", "decimate_res1", "reg_strength2", "min_nn2",
                    "decimate_res2", "max_gap", "rel_height_length_ratio", "vertical_weight",
                    "min_nn3", "score_candidate_thresh", "init_stem_rel_length_thresh",
                    "max_outlier_gap"),
        "chm": ("chm_cell", "chm_min_height", "chm_crown_scale"),
    }

    @checked_tool(method_arg="method", by_method=_TREES_BY_METHOD)
    def segment_trees(self, *, method: str = "treeiso", seeds: Optional[np.ndarray] = None,
                      reg_strength1: float = 1.0, min_nn1: int = 5,
                      decimate_res1: Optional[float] = None,
                      reg_strength2: float = 15.0, min_nn2: int = 20,
                      decimate_res2: Optional[float] = None, max_gap: Optional[float] = None,
                      rel_height_length_ratio: float = 0.5, vertical_weight: float = 0.5,
                      min_nn3: int = 20, score_candidate_thresh: float = 0.7,
                      init_stem_rel_length_thresh: float = 1.5,
                      max_outlier_gap: Optional[float] = None,
                      tiling: str = "auto", tile_buffer_m: float = 10.0,
                      chm_cell: Optional[float] = None, chm_min_height: float = 2.0,
                      chm_crown_scale: float = 2.5) -> Dict[str, Any]:
        """Individual trees → column ``tree_instance`` (0 = ground or unassigned).

        Run :meth:`segment_ground` first; ground points are left out. Re-running
        renumbers the trees.

        Parameters
        ----------
        method : {"treeiso", "chm"}
            ``treeiso`` for terrestrial or mobile scans with visible trunks;
            ``chm`` (canopy-height watershed) for airborne scans or closed canopy.
        seeds : (N, 3) array, optional
            World points, one per tree, e.g. from :meth:`detect_stems`. Each seed
            yields one tree. Seeds can join segments but cannot split them.
        reg_strength1, min_nn1, decimate_res1 : TreeIso stage 1 (fine clustering)
            ``decimate_res1`` (m) is the stage-1 voxel; ``None`` seeds it from
            the cloud's extent as the app does (0.05 m on a small plot).
        reg_strength2, min_nn2, decimate_res2 : TreeIso stage 2 (segment merging)
            Raise ``reg_strength2`` when a tree comes back in pieces.
            ``decimate_res2`` (m): ``None`` seeds it from the extent (0.1 m).
        max_gap : float, optional
            Largest void (m) a limb may cross to rejoin its tree. ``None`` seeds
            it from the extent (2.0 m on a small plot). Lower it (after
            ``max_outlier_gap``) when trees merge.
        rel_height_length_ratio, vertical_weight, min_nn3, score_candidate_thresh,
        init_stem_rel_length_thresh : TreeIso stage 3 (stem candidates)
            Defaults are Xi & Hopkinson (2022).
        max_outlier_gap : float, optional
            Distance (m) beyond which a body is split off its instance as another
            tree. Must stay BELOW ``max_gap`` or nothing separates. ``None`` =
            0.65 m clamped to ``max_gap``. Lower it first when trees merge.
        tiling : {"auto", "on", "off"}
            Tile large plots; ``auto`` tiles above the voxel guideline.
        tile_buffer_m : float
            Tile overlap (m); must exceed any crown's reach.
        chm_cell : float, optional
            CHM cell (m); ``None`` = ``chm_crown_scale / 12``.
        chm_min_height : float
            Canopy lower than this (m) is not a tree.
        chm_crown_scale : float
            Roughly the width (m) of the SMALLER crowns, not the trunk spacing.
            Err low: too large merges neighboring crowns.
        """
        body: Dict[str, Any] = {"method": method}
        if method == "treeiso":
            body.update(self.defaults()["trees"])
        body.update(body_for(self._TREES_BY_METHOD, method, dict(
            reg_strength1=reg_strength1, min_nn1=min_nn1, decimate_res1=decimate_res1,
            reg_strength2=reg_strength2, min_nn2=min_nn2, decimate_res2=decimate_res2,
            max_gap=max_gap, rel_height_length_ratio=rel_height_length_ratio,
            vertical_weight=vertical_weight, min_nn3=min_nn3,
            score_candidate_thresh=score_candidate_thresh,
            init_stem_rel_length_thresh=init_stem_rel_length_thresh,
            max_outlier_gap=max_outlier_gap, tiling=tiling, tile_buffer_m=tile_buffer_m,
            chm_cell=chm_cell, chm_min_height=chm_min_height, chm_crown_scale=chm_crown_scale)))
        if seeds is not None:
            # World in, stored frame out: TreeIso matches seeds against the
            # session's stored positions.
            body["seed_points"] = (np.asarray(seeds, dtype=float).reshape(-1, 3)
                                   - self.world_shift).tolist()
        return self._post_tool("segment_trees", body)

    _WOOD_GEOMETRIC = ("k_min", "k_max", "k_step", "wood_bias", "reg_k", "reg_iters",
                       "min_speckle", "branch_grow_sph", "voxel_size", "scalar_slug",
                       "reflectance_weight_max")
    _WOOD_BY_METHOD = {
        "sota": _WOOD_GEOMETRIC,
        "connectivity": _WOOD_GEOMETRIC + ("backbone_support",),
        "geometric": _WOOD_GEOMETRIC,
        "ml": ("model_id",),
    }

    @checked_tool(method_arg="method", by_method=_WOOD_BY_METHOD)
    def segment_wood(self, *, method: str = "sota", model_id: Optional[str] = None,
                     wood_bias: float = 0.6, k_min: int = 10, k_max: int = 100, k_step: int = 10,
                     reg_k: int = 20, reg_iters: int = 3, min_speckle: int = 0,
                     branch_grow_sph: float = 0.02, voxel_size: float = 0.0,
                     backbone_support: float = 0.0, scalar_slug: Optional[str] = None,
                     reflectance_weight_max: float = 0.4) -> Dict[str, Any]:
        """Wood/leaf separation → column ``wood_class`` (:data:`WOOD` = 1,
        :data:`LEAF` = 2). Run it before any QSM or skeleton, and before thinning.

        Parameters
        ----------
        method : {"sota", "connectivity", "geometric", "ml"}
            ``ml`` is the app's default and the most accurate (wood IoU ~0.80 vs
            ~0.61 for ``sota``). ``sota`` and ``connectivity`` root at the lowest
            points, so remove the ground first; ``geometric`` when the ground
            cannot be removed cleanly; ``connectivity`` keeps twigs, which a QSM
            wants.
        model_id : str, optional
            ``ml`` only: which trained model; ``None`` = the bundled default.
        wood_bias : float
            Wood-vs-leaf sensitivity. LOWER calls more points wood.
        k_min, k_max, k_step : int
            Neighborhood sizes searched for each point's local shape.
        reg_k, reg_iters : int
            Label smoothing: neighbors and passes. More passes = smoother labels.
        min_speckle : int
            Wood clusters smaller than this many points become leaf (0 = keep all).
        branch_grow_sph : float
            Reach (m) for growing branches from the wood backbone.
        voxel_size : float
            > 0 classifies a voxel-thinned copy and propagates labels back (m);
            for very large clouds. 0 = every point.
        backbone_support : float
            ``connectivity`` only: support floor of the backbone; 0 = automatic.
        scalar_slug : str, optional
            Column used as the reflectance assist (default ``reflectance``, then
            ``intensity``, when present).
        reflectance_weight_max : float
            Cap on the reflectance assist's weight; 0 turns it off.
        """
        body = {"method": method, **body_for(self._WOOD_BY_METHOD, method, dict(
            model_id=model_id, wood_bias=wood_bias, k_min=k_min, k_max=k_max, k_step=k_step,
            reg_k=reg_k, reg_iters=reg_iters, min_speckle=min_speckle,
            branch_grow_sph=branch_grow_sph, voxel_size=voxel_size,
            backbone_support=backbone_support, scalar_slug=scalar_slug,
            reflectance_weight_max=reflectance_weight_max))}
        return self._post_tool("segment_wood", {**body, "defer_octree": True})

    def segment_organs(self, *, units: str = "auto", model_id: Optional[str] = None) -> Dict[str, Any]:
        """Plant organ segmentation (ML) → columns ``plant_organ``, ``leaflet_id``."""
        return self._post_tool("segment_organs", self._given(units=units, model_id=model_id))

    _DENOISE_BY_METHOD = {
        "ror": ("radius", "nb_points"),
        "voxel_count": ("voxel", "min_points"),
        "sor": ("nb_neighbors", "std_ratio"),
    }

    @checked_tool(method_arg="method", by_method=_DENOISE_BY_METHOD)
    def denoise(self, *, method: str = "ror", radius: Optional[float] = None,
                nb_points: Optional[int] = None, voxel: Optional[float] = None,
                min_points: Optional[int] = None, nb_neighbors: Optional[int] = None,
                std_ratio: Optional[float] = None) -> Dict[str, Any]:
        """Flag outliers → column ``noise_class`` (:data:`NOISE` = 2). Points are
        not deleted; follow with ``filter(where={"noise_class": [pg.NOISE_CLEAN]})``.

        Every parameter left as ``None`` is derived from the cloud's own point
        spacing. Real scanner noise is 0.1-3% of points.

        Parameters
        ----------
        method : {"ror", "voxel_count", "sor"}
            ``ror`` (radius outlier removal) per scan, before registering.
            ``sor`` (statistical) removes more on every pass, so run it once.
            ``voxel_count`` flags points in sparsely occupied voxels.
        radius : float, optional
            ``ror``: neighbor search radius (m). Larger flags less.
        nb_points : int, optional
            ``ror``: neighbors a point needs inside ``radius``. More flags more.
        voxel : float, optional
            ``voxel_count``: voxel size (m).
        min_points : int, optional
            ``voxel_count``: points a voxel needs to be kept. More flags more.
        nb_neighbors : int, optional
            ``sor``: neighbors in the mean-distance statistic.
        std_ratio : float, optional
            ``sor``: standard deviations beyond which a point is noise (4.0 when
            ``None``). Lower flags more.
        """
        return self._post_tool("denoise", {"method": method, **body_for(
            self._DENOISE_BY_METHOD, method, dict(
                radius=radius, nb_points=nb_points, voxel=voxel, min_points=min_points,
                nb_neighbors=nb_neighbors, std_ratio=std_ratio))})

    @checked_tool()
    def tree_inventory(self, *, breast_height_m: float = 1.3, fit_method: str = "ransac",
                       slice_thickness_m: Optional[float] = None,
                       inlier_distance_m: Optional[float] = None,
                       stem_curve_step_m: Optional[float] = None,
                       voxel_size_m: Optional[float] = None, crown_gap_m: Optional[float] = None,
                       tree_ids: Optional[Iterable[int]] = None, min_points: int = 50,
                       competition_radius_m: float = 6.0) -> "Inventory":
        """DBH, height, stem curve, crown and stand metrics for every tree in
        ``tree_instance`` (run :meth:`segment_trees` first, and the DEM with
        ``add_height_column=True`` so heights are above the ground).

        Read each tree's ``flags``: ``partial_arc`` is normal for one scan;
        ``few_points`` and ``high_residual`` mean a doubtful DBH; ``no_stem``
        means merged or occluded.

        Parameters
        ----------
        breast_height_m : float
            Height of the DBH slice (m). US convention is 1.37.
        fit_method : {"ransac", "hough"}
            Circle fit for the stem slices.
        slice_thickness_m : float, optional
            Thickness of each stem slice (m); ``None`` = 0.10. Thicker slices
            take more points but blur taper and lean.
        inlier_distance_m : float, optional
            Circle-fit inlier band (m); ``None`` = 0.02.
        stem_curve_step_m : float, optional
            Vertical step of the stem curve (m); ``None`` = 0.5.
        voxel_size_m : float, optional
            Voxel for crown volume (m); ``None`` = 0.10.
        crown_gap_m : float, optional
            Vertical gap (m) that separates the crown from the stem below it;
            ``None`` = 1.0.
        tree_ids : iterable of int, optional
            Measure only these ``tree_instance`` ids; ``None`` = every tree.
        min_points : int
            Trees with fewer points are skipped (and counted).
        competition_radius_m : float
            Search radius (m) of Hegyi's competition index.
        """
        from .results import Inventory
        body = Cloud._given(
            breast_height_m=breast_height_m, fit_method=fit_method,
            slice_thickness_m=slice_thickness_m, inlier_distance_m=inlier_distance_m,
            stem_curve_step_m=stem_curve_step_m, voxel_size_m=voxel_size_m,
            crown_gap_m=crown_gap_m, min_points=min_points,
            competition_radius_m=competition_radius_m,
            tree_ids=None if tree_ids is None else [int(t) for t in tree_ids])
        res = self._post_tool("tree_inventory", body, stream=True)
        return Inventory(trees=list(res.get("trees") or []), stem_curve=list(res.get("stem_curve") or []),
                         stand=dict(res.get("stand") or {}), warnings=list(res.get("warnings") or []),
                         raw=res)

    @checked_tool()
    def tree_qsms(self, *, tree_ids: Optional[Iterable[int]] = None,
                  max_points_per_tree: int = 60000, thin_seed: int = 0, wood_only: bool = True,
                  include_models: bool = True, twig_radius_mm: float = 1.5,
                  w_growthlength: float = 1.0, w_area: float = 0.0, w_colinear: float = 0.0,
                  axis_termination: bool = True, fork_symmetry: float = 0.75) -> Dict[int, "QSM"]:
        """One QSM per segmented tree, ``{tree_id: QSM}``.

        A tree whose QSM fails is left out of the result and named in a
        :class:`~phytograph.advisories.QSMFailedWarning` with the backend's
        reason; count those (other warnings, such as a missing wood column, are
        not failures).

        Parameters
        ----------
        tree_ids : iterable of int, optional
            Only these ``tree_instance`` ids; ``None`` = every tree.
        max_points_per_tree : int
            A larger tree is thinned to this many points first, by the same rule
            as :meth:`qsm` (a seeded uniform subsample), so a tree's batch QSM is
            its single-tree QSM.
        thin_seed : int
            Seed of that subsample.
        wood_only : bool
            Use only ``wood_class == WOOD`` points when the column exists.
        include_models : bool
            Return each tree's cylinders; ``False`` returns metrics only.
        twig_radius_mm, w_growthlength, w_area, w_colinear, axis_termination, fork_symmetry
            As in :meth:`qsm`.
        """
        from .results import QSM
        body = Cloud._given(
            max_points_per_tree=max_points_per_tree, thin_seed=thin_seed, wood_only=wood_only,
            include_models=include_models, twig_radius_mm=twig_radius_mm,
            w_growthlength=w_growthlength, w_area=w_area, w_colinear=w_colinear,
            axis_termination=axis_termination, fork_symmetry=fork_symmetry,
            tree_ids=None if tree_ids is None else [int(t) for t in tree_ids])
        from .results import TreeQSMs
        res = self._post_tool("tree_qsm", body, stream=True)
        out = TreeQSMs()
        out.records = list(res.get("results") or [])
        for r in res.get("results") or []:
            if not r.get("success"):
                import warnings
                from .advisories import QSMFailedWarning
                warnings.warn(f"QSM failed for tree {r.get('tree_id')}: {r.get('error')}",
                              QSMFailedWarning, stacklevel=3)  # past checked_tool
                continue
            out[int(r["tree_id"])] = QSM._from(r, tree_id=int(r["tree_id"]), backend=self._be)
        return out

    def _sources(self, also: Optional[Iterable["Cloud"]],
                 max_points: Optional[int] = None) -> Dict[str, Any]:
        """``{"source": ...}`` for this cloud alone, or ``{"sources": [...]}``
        with ``also`` fused in (read in world coordinates and concatenated)."""
        if also is None:
            return {"source": self._source(max_points)}
        others = list(also)
        for c in others:
            if not isinstance(c, Cloud):
                raise TypeError(f"also= takes Cloud objects, not {type(c).__name__}")
            if c._be is not self._be:
                raise ValueError("also= clouds must live in the same Backend")
        if any(c.session_id == self.session_id for c in others):
            raise ValueError("also= repeats this cloud")
        return {"sources": [c._source(max_points) for c in [self, *others]]}

    def _source(self, max_points: Optional[int] = None) -> Dict[str, Any]:
        src: Dict[str, Any] = {"session_id": self.session_id}
        if max_points is not None:
            if int(max_points) < 1:
                raise ValueError("max_points must be a positive number of points")
            # A row stride on the backend (`PointSource.max_points`), exactly
            # how the app thins a QSM, skeleton or triangulation input.
            src["max_points"] = int(max_points)
        return src

    @checked_tool()
    def qsm(self, *, also: Optional[Iterable["Cloud"]] = None,
            max_points: Optional[int] = 60_000, thin_seed: int = 0,
            twig_radius_mm: float = 1.5,
            w_growthlength: float = 1.0, w_area: float = 0.0, w_colinear: float = 0.0,
            axis_termination: bool = True, fork_symmetry: float = 0.75) -> "QSM":
        """A QSM of this whole cloud as ONE tree (cylinders + metrics).

        Separate wood first; leaves are fitted as spurious branches.
        ``metrics["trunk_diameter_mm"]`` is in mm, cylinder ``radius`` in m.
        ``recipes.tree_qsm`` does the whole sequence (ground off, wood, thin).

        Parameters
        ----------
        also : iterable of Cloud, optional
            Other scans of the SAME tree, fused with this one into one QSM (the
            app's "One QSM from all scans"). Register them first: the points are
            concatenated in world coordinates as they stand. Each scan fills in
            wood the others could not see, which improves one-sided radii. The
            fused cloud is thinned once, after merging.
        max_points : int, optional
            Thin the input on the backend to at most this many points by a seeded
            uniform subsample: the one rule the app, the batch QSM and this client
            share, so the same cloud gives the same QSM everywhere. 60 000 is the
            shared default (on the Demol harvest trees as accurate as 120 000 at
            ~60% of the time). ``None`` uses every point; the backend refuses
            above 3 000 000 after thinning, or 20 000 000 to read.
        thin_seed : int
            Seed of that subsample (the result's ``raw["thin_seed"]``).
        twig_radius_mm : float
            Measured twig radius (mm) the radius taper is anchored to at the
            tips. 1.5 is the average over rTwig's 37 tree genera (0.5 to 4.23);
            it sets most of the fine-wood volume, so set the species' own.
        w_growthlength, w_area, w_colinear : float
            Weights of the rule choosing which child continues an axis (growth
            length, area, colinearity). The validated default is (1, 0, 0).
        axis_termination : bool
            Let an axis end at a codominant fork (a headed tree's trunk stops at
            the head).
        fork_symmetry : float
            Sibling-radius ratio at which a fork counts as codominant. 0.6-0.7
            for open-center trees, 0.85-0.95 for a central leader. A trunk
            running up a scaffold means lower it; a leader cut short means
            raise it.
        """
        from .results import QSM
        if max_points is not None and int(max_points) < 1:
            raise ValueError("max_points must be a positive number of points")
        res = self._t.post_stream("/api/qsm/build", {
            **self._sources(also),
            "max_points": None if max_points is None else int(max_points),
            "thin_seed": int(thin_seed), "twig_radius_mm": twig_radius_mm,
            "w_growthlength": w_growthlength, "w_area": w_area, "w_colinear": w_colinear,
            "axis_termination": axis_termination, "fork_symmetry": fork_symmetry})
        if not res.get("success"):
            raise PhytographError(f"qsm failed: {res.get('error')}", detail=res)
        return QSM._from(res, backend=self._be)

    @checked_tool()
    def skeleton(self, *, max_points: Optional[int] = None, search_radius: float = 0.05,
                 threshold_filter: int = 30,
                 max_neighbors: int = 20, root_threshold: float = 0.02,
                 quantization_levels: int = 60, use_nonlinear_quantization: bool = True,
                 use_proportion_filter: bool = True, proportion_threshold: float = 0.1,
                 remove_outliers: bool = True, outlier_nb_neighbors: int = 20,
                 outlier_std_ratio: float = 2.0, smooth_skeleton: bool = True,
                 smoothing_iterations: int = 2) -> "Skeleton":
        """A curve skeleton of this cloud (one tree or plant). Separate wood
        first. ``branch_orders`` are Strahler orders counted from the tips, not
        QSM ranks.

        Parameters
        ----------
        max_points : int, optional
            Thin the input on the backend to at most this many points by keeping
            every n-th row, as the app does: it passes 20 000. ``None`` uses every
            point.
        search_radius : float
            Neighbor radius (m) of the graph. 0 = automatic from the point
            spacing (the app's default). Raise it when branches are missing.
        threshold_filter : int
            Minimum points per block (the app uses 5). Raise it to remove
            spurs; lower it when branches are missing.
        max_neighbors : int
            Neighbors per point in the graph.
        root_threshold : float
            Height (m) above the lowest point that counts as the root.
        quantization_levels : int
            Number of geodesic-distance bands. More = finer skeleton.
        use_nonlinear_quantization : bool
            Square-root banding, for more detail in the branches.
        use_proportion_filter, proportion_threshold
            Drop child blocks smaller than this fraction of their parent.
        remove_outliers, outlier_nb_neighbors, outlier_std_ratio
            Statistical outlier removal before building the graph.
        smooth_skeleton, smoothing_iterations
            Laplacian smoothing passes of the result.
        """
        from .results import Skeleton
        res = self._t.post_json("/api/skeleton/extract", {"source": self._source(max_points), **dict(
            search_radius=search_radius, threshold_filter=threshold_filter,
            max_neighbors=max_neighbors, root_threshold=root_threshold,
            quantization_levels=quantization_levels,
            use_nonlinear_quantization=use_nonlinear_quantization,
            use_proportion_filter=use_proportion_filter,
            proportion_threshold=proportion_threshold, remove_outliers=remove_outliers,
            outlier_nb_neighbors=outlier_nb_neighbors, outlier_std_ratio=outlier_std_ratio,
            smooth_skeleton=smooth_skeleton, smoothing_iterations=smoothing_iterations)})
        if not res.get("success"):
            raise PhytographError(f"skeleton failed: {res.get('error')}", detail=res)
        pts = np.asarray(res.get("skeleton_points") or [], dtype=np.float64).reshape(-1, 3)
        edges = np.asarray(res.get("skeleton_edges") or [], dtype=np.int64).reshape(-1, 2)
        bo, dia = res.get("branch_orders"), res.get("diameters")
        return Skeleton(points=pts, edges=edges,
                        branch_orders=None if bo is None else np.asarray(bo),
                        diameters=None if dia is None else np.asarray(dia, dtype=float),
                        total_length=float(res.get("total_length") or 0.0), raw=res)

    _NORMALS = ("estimate_normals", "normal_radius", "normal_max_nn")
    _MESH_BY_METHOD = {
        "ball_pivoting": ("radii",) + _NORMALS,
        "poisson": ("depth",) + _NORMALS,
        "alpha_shape": ("alpha",),
        "delaunay": (),
    }

    @checked_tool(method_arg="method", by_method=_MESH_BY_METHOD)
    def triangulate(self, *, method: str = "ball_pivoting",
                    also: Optional[Iterable["Cloud"]] = None, max_points: Optional[int] = None,
                    radii: Optional[Sequence[float]] = None, depth: int = 8,
                    alpha: Optional[float] = None, estimate_normals: bool = True,
                    normal_radius: float = 0.1, normal_max_nn: int = 30) -> "Mesh":
        """A surface mesh of this cloud.

        Parameters
        ----------
        method : {"ball_pivoting", "poisson", "alpha_shape", "delaunay"}
            ``delaunay`` is 2.5-D (a height field, for terrain).
        also : iterable of Cloud, optional
            Other clouds meshed together with this one (the app's multi-scan
            triangulation), concatenated in world coordinates. Register them
            first.
        max_points : int, optional
            Thin the input on the backend to at most this many points by keeping
            every n-th row, as the app's point-limit setting does. ``None`` uses
            every point. With ``also``, the cap applies to the merged cloud.
        radii : sequence of float, optional
            ``ball_pivoting``: ball radii (m); ``None`` = from the point spacing.
            Larger closes bigger holes but bridges gaps that should stay open.
        depth : int
            ``poisson``: octree depth. Higher = more detail and memory.
        alpha : float, optional
            ``alpha_shape``: radius (m); ``None`` = automatic. Smaller follows
            concavities more tightly and can fragment.
        estimate_normals, normal_radius, normal_max_nn
            ``ball_pivoting``/``poisson``: normal estimation radius (m) and
            neighbor cap.
        """
        from .results import Mesh
        body = {**self._sources(also, max_points), "method": method, **body_for(
            self._MESH_BY_METHOD, method, dict(
                radii=None if radii is None else [float(r) for r in radii], depth=depth,
                alpha=alpha, estimate_normals=estimate_normals, normal_radius=normal_radius,
                normal_max_nn=normal_max_nn))}
        meta, bufs = self._t.post_stream("/api/triangulate", body)
        if not meta.get("success", True):
            raise PhytographError(f"triangulate failed: {meta.get('error')}", detail=meta)
        # Vertices arrive as float32 relative to `vertex_origin`; adding it back in
        # float64 keeps a georeferenced mesh's world coordinates sub-millimetre.
        origin = meta.get("vertex_origin")
        return Mesh._from_frame(
            meta, bufs, None if origin is None else np.asarray(origin, dtype=np.float64))

    _CROWN_BY_SHAPE = {"ellipsoid": (), "prism": (), "cone": (), "alpha": ("alpha",)}

    @checked_tool(method_arg="shape", by_method=_CROWN_BY_SHAPE)
    def fit_crown(self, shape: str = "ellipsoid", *, strictness: float = 0.5,
                  use_leaf_only: bool = False, tree_instance_ids: Optional[Iterable[int]] = None,
                  ground_baseline: str = "min_z", alpha: Optional[float] = None) -> Dict[str, Any]:
        """Fit a crown envelope per tree, or to the whole cloud; returns the
        backend's crowns with their volume and area metrics.

        Parameters
        ----------
        shape : {"ellipsoid", "prism", "cone", "alpha"}
            Envelope shape.
        strictness : float
            0-1 fuzzy trim of outlying crown points. Higher trims more.
        use_leaf_only : bool
            Fit only ``wood_class == LEAF`` points.
        tree_instance_ids : iterable of int, optional
            Fit these ``tree_instance`` ids; ``None`` = the whole cloud as one tree.
        ground_baseline : {"min_z", "ground_class"}
            Where the crown's height is measured from.
        alpha : float, optional
            ``alpha`` shape only: radius (m); ``None`` = automatic.
        """
        body = {"source": self._source(), "shape": shape, **body_for(
            self._CROWN_BY_SHAPE, shape, dict(
                strictness=strictness, use_leaf_only=use_leaf_only,
                ground_baseline=ground_baseline, alpha=alpha,
                tree_instance_ids=None if tree_instance_ids is None
                else [int(t) for t in tree_instance_ids]))}
        from .results import Crowns
        res = self._t.post_stream("/api/fit/crown", body)
        if isinstance(res, dict) and res.get("success") is False:
            raise PhytographError(f"crown fit failed: {res.get('error')}", detail=res)
        out = Crowns(res)
        out.strictness = strictness
        return out

    _REGISTER_BY_METHOD = {
        "icp": ("max_correspondence_distance", "max_iterations", "rmse_threshold",
                "init_transform"),
        "global": ("scene_type", "scene_type_confirmed", "anchor_method", "estimator",
                   "yaw_prior_deg", "yaw_search_deg", "prefer_refine_with_prior", "voxel_size",
                   "refine_icp", "confidence_threshold"),
    }

    @checked_tool(method_arg="method", by_method=_REGISTER_BY_METHOD)
    def register_to(self, target: "Cloud", *, method: str = "icp", apply: bool = True,
                    max_correspondence_distance: Optional[float] = None,
                    max_iterations: Optional[int] = None, rmse_threshold: Optional[float] = None,
                    init_transform: Optional[Union[np.ndarray, Sequence[float]]] = None,
                    scene_type: str = "agriculture", scene_type_confirmed: bool = False,
                    anchor_method: str = "crown", estimator: str = "correlation",
                    yaw_prior_deg: Optional[float] = None, yaw_search_deg: float = 30.0,
                    prefer_refine_with_prior: bool = False, voxel_size: Optional[float] = None,
                    refine_icp: bool = True, confidence_threshold: float = 0.3) -> "Registration":
        """Align this cloud onto ``target``; with ``apply=True`` (default) this
        cloud is moved. The 4x4 matrix is returned either way.

        Never trust ``fitness``; judge by RMSE against the cloud's size (well
        under 1%). A zero error can mean no overlap.

        Parameters
        ----------
        method : {"icp", "global"}
            ``global`` searches with no initial pose, then polishes with ICP;
            ``icp`` refines a pose already within ~10 cm and a few degrees.
        apply : bool
            Move this cloud by the result.
        max_correspondence_distance : float, optional
            ``icp``: how far off (m) the initial pose may be; ``None`` = from
            the cloud. A reach setting, not a precision one.
        max_iterations, rmse_threshold : optional
            ``icp``: per-level limits; ``None`` = the module's defaults.
        init_transform : (4, 4) array or 16 floats, optional
            ``icp``: starting pose, in the frame of the returned matrix.
        scene_type : {"agriculture", "natural", "urban"}
            ``global``: ``urban`` uses a different algorithm (surface features
            instead of per-plant anchors). On a built scene pass ``urban`` or
            ``scene_type_confirmed=True``.
        scene_type_confirmed : bool
            ``global``: keep ``scene_type`` even when the geometry disagrees
            (otherwise the call raises asking you to choose).
        anchor_method : {"crown", "trunk", "chm"}
            ``global``: what each plant is reduced to before matching. ``crown``
            for aerial or hidden trunks, ``trunk`` for terrestrial woody scans,
            ``chm`` when segmentation is unreliable.
        estimator : {"correlation", "ransac_fpfh", "fgr"}
            ``global``: how anchors (or, for ``urban``, surfaces) are matched.
        yaw_prior_deg : float, optional
            ``global``: the scanner's recorded heading difference (deg). Narrows
            the yaw search; ``None`` searches the full circle (trust it less).
        yaw_search_deg : float
            ``global``: half-width (deg) of the search around the prior.
        prefer_refine_with_prior : bool
            ``global``: skip the coarse search when a prior is given (worse on
            near-symmetric orchards; off by default).
        voxel_size : float, optional
            ``global``: feature scale (m); ``None`` = from the extent.
        refine_icp : bool
            ``global``: polish the coarse pose with ICP before returning.
        confidence_threshold : float
            ``global``: below this fitness the answer is flagged not confident.
        """
        from .results import Registration
        path = {"icp": "/api/c2c/icp-register", "global": "/api/c2c/global-register"}[method]
        if init_transform is not None:
            init_transform = [float(v) for v in np.asarray(init_transform, dtype=float).reshape(16)]
        res = self._t.post_stream(path, {
            "target_source": target._source(), "source_source": self._source(),
            **body_for(self._REGISTER_BY_METHOD, method, dict(
                max_correspondence_distance=max_correspondence_distance,
                max_iterations=max_iterations, rmse_threshold=rmse_threshold,
                init_transform=init_transform, scene_type=scene_type,
                scene_type_confirmed=scene_type_confirmed, anchor_method=anchor_method,
                estimator=estimator, yaw_prior_deg=yaw_prior_deg, yaw_search_deg=yaw_search_deg,
                prefer_refine_with_prior=prefer_refine_with_prior, voxel_size=voxel_size,
                refine_icp=refine_icp, confidence_threshold=confidence_threshold))})
        if not res.get("success"):
            raise PhytographError(f"registration failed: {res.get('error') or res}", detail=res)
        if res.get("needs_scene_confirmation"):
            # A success with no matrix: the geometry disagrees with scene_type
            # strongly enough to run a different algorithm, and the app stops
            # to ask. A script has to answer up front.
            raise PhytographError(
                f"registration stopped to confirm the scene type: {res.get('scene_message')} "
                f"Pass scene_type={res.get('observed_scene_type')!r}, or "
                f"scene_type_confirmed=True to keep {res.get('chosen_scene_type')!r}.", detail=res)
        m = np.asarray(res["transformation_matrix"], dtype=np.float64).reshape(4, 4)
        if apply:
            self.transform(m)
        return Registration(matrix=m, fitness=res.get("fitness"), rmse=res.get("rmse"),
                            warning=res.get("quality_warning") or res.get("warning"), raw=res)

    # -- writing -----------------------------------------------------------
    def export(self, path: PathLike, *, format: Optional[str] = None,
               columns: Optional[Sequence[str]] = None,
               classification_column: Optional[str] = None,
               text_header: bool = True,
               las_scale: Optional[float] = None,
               class_palettes: Optional[Mapping[str, Any]] = None) -> Dict[str, Any]:
        """Write the cloud to ``path`` (LAS/LAZ/XYZ/TXT/CSV/PLY/PCD/ASC/PTS/OBJ,
        from the suffix unless ``format`` is given; E57 and PTX through
        :meth:`Backend.export_scans`). Every column is written by default;
        ``columns`` picks and orders them (e.g. ``["x","y","z","ground_class"]``).

        LAS/LAZ store coordinates on a grid. By default it is the grid the
        points are already on (a cloud read from a 1 mm LAS re-exports exactly),
        else 10 µm, so nothing is lost. ``las_scale`` (meters) chooses a coarser
        grid for a smaller file, e.g. ``0.001``. Integer columns are written as
        integers, in the type the source file declared.

        Returns the backend's summary (point count, format, …)."""
        p = Path(path).expanduser().resolve()
        fmt = (format or _EXPORT_FORMATS.get(p.suffix.lower()) or "").lower()
        if not fmt:
            raise ValueError(f"can't tell the format from {p.name!r}; pass format=")
        body: Dict[str, Any] = {"source": {"session_id": self.session_id}, "format": fmt,
                                "dest_path": str(p), "filename": p.name,
                                "text_header": text_header}
        if columns is not None:
            body["columns"] = list(columns)
        if classification_column is not None:
            body["classification_column"] = classification_column
        if class_palettes is not None:
            # {column: {"classes": [{"value": 1, "label": "wood", "color": "#8b5a2b"}]}}:
            # LAS gets the classification lookup and Phytograph's palette record,
            # so the app shows the class names on re-import.
            body["class_palettes"] = {k: dict(v) for k, v in class_palettes.items()}
        if las_scale is not None:
            if not las_scale > 0:
                raise ValueError("las_scale must be a positive number of meters")
            body["las_scale"] = float(las_scale)
        res = self._t.post_stream("/api/pointcloud/export", body)
        if isinstance(res, dict) and res.get("success") is False:
            raise PhytographError(f"export failed: {res.get('error')}", detail=res)
        return res  # type: ignore[return-value]

    def to_npz(self, path: PathLike) -> Path:
        """Write the live points as an ``.npz`` a harness reads with numpy
        alone, never parsing a point-cloud format:

        * ``xyz``: (N, 3) float64 world coordinates, meters;
        * ``colors`` (N, 3, 0-1) and ``intensity`` (N, 0-1) when present;
        * one (N,) array per scalar column, under the name :attr:`columns`
          lists (``ground_class``, ``tree_instance``, a file's own
          ``Scalar_field_3`` ...), in the type :meth:`to_numpy` gives (an
          ASCII file's extra columns are float32, labels included).

        Row i of every array is the same point. Sky/miss points are left out,
        as from every tool. The same points always give the same bytes."""
        from .results import write_npz
        arrays = self.to_numpy()
        pts = arrays.pop("positions")
        if "xyz" in arrays:
            raise ValueError("this cloud has a column named 'xyz', which the .npz "
                             "reserves for the coordinates")
        return write_npz(path, {"xyz": np.asarray(pts, dtype=np.float64),
                                **{k: arrays[k] for k in sorted(arrays)}})

    # -- lifetime ----------------------------------------------------------
    def close(self) -> None:
        """Free the session's memory in the backend."""
        self._t.delete(f"/api/cloud/session/{self.session_id}")

    def __enter__(self) -> "Cloud":
        return self

    def __exit__(self, *exc: Any) -> None:
        self.close()

    @property
    def _t(self):
        return self._be.transport

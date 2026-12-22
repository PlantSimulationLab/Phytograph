"""Recipes: the operation sequences an expert runs the same way every time.

Each tool on :class:`~phytograph.Cloud` does one thing. Getting a sane answer
out of a scan usually takes several of them in a fixed order, with settings the
app's panels choose for you and checks the app shows as a toast. A recipe is
that sequence written down once, so a script - or an agent - does not have to
rediscover it:

* the ORDER (ground before DEM before stem seeds before tree segmentation …);
* the settings where the API's default differs from the app's (ground
  tolerance measured from the scan, wood by the ML model);
* the CHECK the app would show, raised as :class:`RecipeError` when the result
  is not usable and recorded as an advisory when it is usable but suspect.

Every recipe returns a :class:`RecipeRecord` naming what it ran, with which
parameters, on which package and backend version, and what each step reported.
Keep it beside the outputs: it is the provenance of the numbers.

The knowledge behind these choices is in ``.agents/skills/phytograph/SKILL.md`` (shipped
in the wheel, see :func:`phytograph.skills_dir`) and in the user guide's
workflow pages.
"""
from __future__ import annotations

import functools
import warnings
from dataclasses import asdict, dataclass, field, replace
from pathlib import Path
from typing import TYPE_CHECKING, Any, Callable, Dict, Iterable, List, Optional, Tuple, Union

import numpy as np

from ._version import __version__
from .advisories import RESPONSE_FIELDS, Advisory, PhytographWarning, response_warnings
from .errors import PhytographError
from .results import GROUND, NOISE_CLEAN, NON_GROUND, WOOD

if TYPE_CHECKING:  # pragma: no cover
    from .cloud import Cloud
    from .results import DEM, QSM, Inventory, Registration

__all__ = ["RecipeError", "RecipeRecord", "Step", "clean", "ground_and_heights", "plot_trees",
           "plot_inventory", "tree_qsm", "tree_qsms", "register_pair", "herbaceous_organs"]

PathLike = Union[str, Path]

# Real scanner noise is 0.1-3% of points (docs: clean-point-cloud). The app asks
# before deleting more than 20%; a script has nobody to ask, so it refuses.
NOISE_ADVISORY_FRACTION = 0.03
NOISE_REFUSE_FRACTION = 0.20
# Every QSM path thins to 60 000 points by the same seeded uniform subsample,
# on the backend (QSMBuildRequest.max_points; backend-api/qsm/thin.py). The
# recipe draws that same subsample itself (`_thin`, the identical draw), so it
# knows exactly which points were fitted and can export them; the backend's
# own thinning is then a no-op.
QSM_POINTS = 60_000
# A QSM radius whose surface coverage is below this leans on the taper model:
# the test for a backend that does not say which radii it measured.
QSM_INFERRED_RADIUS_COVERAGE = 0.7
# qsm.inferred_radius fires when more than this share of the wood's VOLUME has
# a radius from the taper model (the backend's `radius_inferred_volume_fraction`).
QSM_INFERRED_RADIUS_VOLUME = 0.5
# qsm.twig_radius fires when halving the twig radius would change the total
# woody volume by more than this share (the backend's `twig_volume_change_half`).
QSM_TWIG_VOLUME_CHANGE = 0.10
# ICP is good when its RMSE is well under 1% of the cloud's size (docs: register-compare).
REGISTRATION_RMSE_FRACTION = 0.01
# segment_organs' plausible plant size, in meters (docs: segment-organs).
ORGAN_PLANT_SIZE_M = (0.02, 5.0)


class RecipeError(PhytographError):
    """A recipe's result failed the check an expert would apply; ``detail``
    holds the record so far."""


@dataclass
class Step:
    """One tool call: its name, the parameters it was given, and what it reported."""
    op: str
    params: Dict[str, Any]
    summary: Dict[str, Any] = field(default_factory=dict)


@dataclass
class RecipeRecord:
    """What a recipe ran. ``advisories`` are results that passed the checks
    but deserve a look (the app would show them as a warning toast), each a
    ``{"code", "message", "step"}`` dict; codes are listed in
    :data:`phytograph.advisories.ADVISORIES`."""
    recipe: str
    params: Dict[str, Any]
    phytograph_version: str
    backend_version: Optional[str]
    input: Dict[str, Any]
    # The engine build (phytograph.engine_identity()); its ``key`` changes
    # whenever the native code does. None for an attached backend.
    engine: Optional[Dict[str, Any]] = None
    steps: List[Step] = field(default_factory=list)
    advisories: List[Dict[str, Any]] = field(default_factory=list)

    def to_dict(self) -> Dict[str, Any]:
        return _jsonable(asdict(self))

    def _step(self, op: str, params: Dict[str, Any], res: Any = None) -> Any:
        self.steps.append(Step(op, dict(params), _summary(res)))
        for code, message in _advisories(res, op):
            self._advise(code, message, op)
        return res

    def _advise(self, code: str, message: str, step: Optional[str] = None) -> None:
        a = Advisory(code, message, step).to_dict()
        if a not in self.advisories:
            self.advisories.append(a)

    def _fail(self, message: str) -> "RecipeError":
        return RecipeError(f"{self.recipe}: {message}", detail=self.to_dict())


def _start(recipe: str, cloud: "Cloud", params: Dict[str, Any]) -> RecipeRecord:
    info = cloud.import_info
    return RecipeRecord(
        recipe=recipe, params=dict(params), phytograph_version=__version__,
        backend_version=getattr(cloud._be, "version", None),
        engine=getattr(cloud._be, "identity", None),
        input={"name": cloud.name, "session_id": cloud.session_id, "points": len(cloud),
               "source_path": info.get("source_path") or info.get("file_path")})


# Response fields that carry an advisory, and the code each maps to: the
# same table the client warns from (advisories.RESPONSE_FIELDS).
_ADVISORY_KEYS = {k: cls.code for k, cls in RESPONSE_FIELDS.items()}


def _advisories(res: Any, step: Optional[str] = None) -> List[Tuple[str, str]]:
    return [(cls.code, text) for cls, text in response_warnings(res, step)]


def _absorb(advisories: List[Dict[str, Any]], found: List[Dict[str, Any]],
            step: Optional[str] = None) -> None:
    """Add advisories captured from warnings to a record's list, skipping any
    whose message is already there. Every tool call warns for the warning
    fields of its response, and a step records the same fields from that
    response under its own name (or a recipe re-words a tool's warning under a
    code of its own), so the warning is the same event a second time.
    ``step`` replaces a captured warning's own step when given."""
    seen = {a["message"] for a in advisories}
    for a in found:
        if a["message"] in seen:
            continue
        seen.add(a["message"])
        advisories.append(a if step is None else {**a, "step": step})


def _records_warnings(fn: Callable) -> Callable:
    """Capture the warnings raised while a recipe runs into its record (and
    still show them): a :class:`PhytographWarning` under its own code, any
    other as ``python.warning``. A recipe that fails carries them in the
    :class:`RecipeError`'s record too."""
    @functools.wraps(fn)
    def wrapper(*args: Any, **kwargs: Any) -> Any:
        error: Optional[RecipeError] = None
        with warnings.catch_warnings(record=True) as caught:
            warnings.simplefilter("always")
            try:
                out = fn(*args, **kwargs)
            except RecipeError as e:
                error = e
        # Re-emit only after leaving the block: inside it, each re-emitted
        # warning would be appended to `caught` while it is being iterated.
        caught = list(caught)
        found = _warning_advisories(caught)
        _reemit(caught)
        if error is not None:
            if isinstance(error.detail, dict):
                _absorb(error.detail.setdefault("advisories", []), found)
            raise error
        rec = out[-1] if isinstance(out, tuple) else out
        _absorb(rec.advisories, found)
        return out
    return wrapper


def _warning_advisories(caught) -> List[Dict[str, Any]]:
    out = []
    for w in caught:
        # Deprecations describe code, not results (and, in one-shot mode, the
        # engine's own run in this process); they are shown but not recorded.
        if _is_deprecation(w.category):
            continue
        if isinstance(w.message, PhytographWarning):
            a = Advisory(w.category.code, w.message.text, w.message.step)
        elif issubclass(w.category, PhytographWarning):
            a = Advisory(w.category.code, str(w.message))
        else:
            a = Advisory("python.warning", f"{w.category.__name__}: {w.message}")
        if a.to_dict() not in out:
            out.append(a.to_dict())
    return out


def _is_deprecation(category: type) -> bool:
    """A deprecation by type or by name: some libraries derive theirs from
    ``UserWarning`` (``StarletteDeprecationWarning`` in some starlette
    releases), so the builtin classes alone miss them."""
    if issubclass(category, (DeprecationWarning, PendingDeprecationWarning)):
        return True
    return any(c.__name__.endswith("DeprecationWarning") for c in category.__mro__)


def _reemit(caught) -> None:
    for w in caught:
        warnings.warn_explicit(w.message, w.category, w.filename, w.lineno, source=w.source)


# --------------------------------------------------------------------------
# Recipes
# --------------------------------------------------------------------------
@_records_warnings
def clean(cloud: "Cloud", *, method: str = "ror", max_flagged: float = NOISE_REFUSE_FRACTION,
          **params: Any) -> RecipeRecord:
    """Flag outliers and delete them, in place. Run it PER SCAN, before
    registering or merging: density differs between scan positions.

    ``ror`` (isolated points) is the safe default; ``sor`` grows more
    aggressive with every pass, so never run it twice. Refuses (cloud
    unchanged) when more than ``max_flagged`` of the points would go: that is
    a wrong radius, not noise."""
    rec = _start("clean", cloud, {"method": method, "max_flagged": max_flagged, **params})
    n = len(cloud)
    rec._step("denoise", {"method": method, **params}, cloud.denoise(method=method, **params))
    flagged = n - int(np.count_nonzero(cloud.column("noise_class") == NOISE_CLEAN))
    frac = flagged / max(n, 1)
    rec.steps[-1].summary["flagged_fraction"] = frac
    if frac > max_flagged:
        raise rec._fail(f"{frac:.1%} of points flagged as noise (limit {max_flagged:.0%}); real "
                        "scanner noise is 0.1-3%. The radius or neighbor count is wrong for this "
                        "cloud's spacing; leave them unset to have them measured.")
    if frac > NOISE_ADVISORY_FRACTION:
        rec._advise("clean.noise_fraction_high", f"{frac:.1%} flagged, above the usual 0.1-3%",
                    "denoise")
    if flagged:
        cloud.filter(where={"noise_class": [NOISE_CLEAN]})
        rec._step("filter", {"where": {"noise_class": [NOISE_CLEAN]}}, {"points": len(cloud)})
    return rec


@_records_warnings
def ground_and_heights(cloud: "Cloud", *, cell_size: Optional[float] = None,
                       fill_voids: bool = False,
                       **ground_params: Any) -> Tuple["DEM", RecipeRecord]:
    """``ground_class`` and ``height_above_ground`` on the cloud, and the DTM.

    The ground tolerance is measured from the scan (``auto_class_threshold``),
    as the app does by default and the bare API does not: a tolerance seeded
    from the plot's WIDTH leaves flat ground labeled non-ground in patches
    when the ground band is tens of centimeters thick. ``fill_voids=True`` for
    closed canopy where little ground is seen."""
    params = {"auto_class_threshold": True, **ground_params}
    rec = _start("ground_and_heights", cloud, {"cell_size": cell_size, "fill_voids": fill_voids,
                                               **params})
    rec._step("segment_ground", params, cloud.segment_ground(**params))
    g = cloud.column("ground_class")
    n_ground = int(np.count_nonzero(g == GROUND))
    rec.steps[-1].summary["ground_fraction"] = n_ground / max(len(g), 1)
    if n_ground == 0:
        raise rec._fail("no point was labeled ground. Crop people, tripods and buildings out "
                        "first; on a single potted plant, crop the pot instead of using this.")
    if not np.any(g == NON_GROUND):
        raise rec._fail("every point was labeled ground: the cloth reached the canopy top. "
                        "Try rigidness=3, slope_smooth=False, or a coarser cloth_resolution.")
    dem = cloud.dem(cell_size=cell_size, surface="dtm", fill_voids=fill_voids,
                    add_height_column=True)
    finite = float(np.isfinite(dem.z).mean())
    rec._step("dem", {"cell_size": dem.cell_size, "surface": "dtm", "fill_voids": fill_voids,
                      "add_height_column": True},
              {"grid": list(dem.z.shape), "finite_fraction": finite})
    if finite < 0.5:
        rec._advise("ground.dem_sparse", f"only {finite:.0%} of DEM cells have ground; "
                    "consider fill_voids=True", "dem")
    return dem, rec


@_records_warnings
def plot_trees(cloud: "Cloud", *, seeds: Optional[np.ndarray] = None, use_stem_seeds: bool = True,
               method: str = "treeiso", **tree_params: Any) -> Tuple[int, RecipeRecord]:
    """Individual trees in a plot → ``tree_instance``. Ground and heights
    first, then stem seeds from the breast-height layer (``use_stem_seeds``;
    treat them as a draft - posts get seeded, hidden stems are missed), then
    segmentation. Returns the number of trees found.

    ``method="chm"`` for airborne or closed canopy where trunks are not seen.
    A "more than one trunk" advisory means trees merged and the count is a
    MINIMUM: lower ``max_outlier_gap`` first, then ``max_gap``."""
    rec = _start("plot_trees", cloud, {"use_stem_seeds": use_stem_seeds, "method": method,
                                       **tree_params})
    if "height_above_ground" not in cloud.columns or "ground_class" not in cloud.columns:
        _, sub = ground_and_heights(cloud)
        _merge(rec, sub)
    if seeds is None and use_stem_seeds and method == "treeiso":
        seeds = cloud.detect_stems()
        rec._step("detect_stems", {}, {"seeds": len(seeds)})
    body = dict(tree_params)
    rec._step("segment_trees", {"method": method, "seeds": None if seeds is None else len(seeds),
                                **body},
              cloud.segment_trees(method=method, seeds=seeds, **body))
    ids = np.unique(cloud.column("tree_instance"))
    n = int(np.count_nonzero(ids > 0))
    rec.steps[-1].summary["trees"] = n
    if n == 0:
        raise rec._fail("no tree was segmented. Check ground_class is right and the scan "
                        "reaches the trunks; for airborne data use method='chm'.")
    return n, rec


@_records_warnings
def plot_inventory(cloud: "Cloud", *, breast_height_m: float = 1.3,
                   **inventory_params: Any) -> Tuple["Inventory", RecipeRecord]:
    """DBH, height and crown per tree. Segments the trees first unless
    ``tree_instance`` already exists (re-segmenting renumbers them). Counts
    each tree flag (``partial_arc`` is normal for one scan; ``no_stem`` means
    merged or occluded) into the record."""
    rec = _start("plot_inventory", cloud, {"breast_height_m": breast_height_m,
                                           **inventory_params})
    if "tree_instance" not in cloud.columns:
        _, sub = plot_trees(cloud)
        _merge(rec, sub)
    elif "height_above_ground" not in cloud.columns:
        _, sub = ground_and_heights(cloud)
        _merge(rec, sub)
    inv = cloud.tree_inventory(breast_height_m=breast_height_m, **inventory_params)
    flags: Dict[str, int] = {}
    for t in inv.trees:
        for f in t.get("flags") or []:
            flags[f] = flags.get(f, 0) + 1
    rec._step("tree_inventory", {"breast_height_m": breast_height_m, **inventory_params},
              {"trees": len(inv), "flags": flags})
    for w in inv.warnings:
        rec._advise("inventory.tool_warning", str(w), "tree_inventory")
    if len(inv) == 0:
        raise rec._fail("the inventory measured no tree")
    if flags.get("no_stem"):
        rec._advise("inventory.no_stem", f"{flags['no_stem']} tree(s) with no stem fitted "
                    "(merged or occluded)", "tree_inventory")
    return inv, rec


@_records_warnings
def tree_qsm(cloud: "Cloud", *, remove_ground: bool = True, wood_method: Optional[str] = "ml",
             max_points: int = QSM_POINTS, seed: int = 0,
             twig_radius_mm: float = 4.23, w_growthlength: float = 1.0, w_area: float = 0.0,
             w_colinear: float = 0.0, axis_termination: bool = True,
             fork_symmetry: float = 0.75,
             points_path: Optional[PathLike] = None) -> Tuple["QSM", RecipeRecord]:
    """A QSM of ONE tree. Leaf-off trees are what QSMs are for: leaves are
    fitted as spurious branches, which is why the wood is kept first.

    ``cloud`` is not modified: ground and leaf are removed on extracted
    copies. Wood is separated with the ML model (wood IoU ~0.80, the app's
    default) rather than the API's ``sota`` default (~0.61); ``wood_method=None``
    skips it for a cloud that is already wood. The tree is thinned to
    ``max_points`` as the app does, deterministically from ``seed``.

    ``fork_symmetry`` (default 0.75): 0.6-0.7 for open-center trees,
    0.85-0.95 for a central leader. ``twig_radius_mm`` (4.23) anchors the
    radius taper. The returned QSM's ``metrics['trunk_diameter_mm']`` is in mm
    while cylinder ``radius`` is in m. The QSM keywords (``twig_radius_mm``,
    ``w_growthlength``, ``w_area``, ``w_colinear``, ``axis_termination``,
    ``fork_symmetry``) are :meth:`Cloud.qsm`'s, with its defaults.

    ``points_path``: also write the exact points the QSM was fitted to (after
    ground removal, wood extraction and thinning) as an ``.npz``, in the
    layout of :meth:`Cloud.to_npz`, written just before the fit."""
    qsm_params = {"twig_radius_mm": twig_radius_mm, "w_growthlength": w_growthlength,
                  "w_area": w_area, "w_colinear": w_colinear,
                  "axis_termination": axis_termination, "fork_symmetry": fork_symmetry}
    params: Dict[str, Any] = {"remove_ground": remove_ground, "wood_method": wood_method,
                              "max_points": max_points, "seed": seed, **qsm_params}
    if points_path is not None:
        params["points_path"] = str(points_path)
    rec = _start("tree_qsm", cloud, params)
    q = _fit_one_tree(rec, cloud, remove_ground=remove_ground, wood_method=wood_method,
                      max_points=max_points, seed=seed, qsm_params=qsm_params,
                      points_path=points_path)
    return q, rec


def _fit_one_tree(rec: RecipeRecord, cloud: "Cloud", *, remove_ground: bool,
                  wood_method: Optional[str], max_points: int, seed: int,
                  qsm_params: Dict[str, Any], points_path: Optional[PathLike]) -> "QSM":
    """`tree_qsm`'s steps on one tree, recorded in ``rec``; ``cloud`` untouched."""
    owned: List["Cloud"] = []
    try:
        work = cloud
        if remove_ground:
            # segment_ground writes ground_class; do it on a copy so the
            # caller's cloud is untouched, as documented.
            work = _copy(rec, work, owned)
            gp = {"auto_class_threshold": True}
            rec._step("segment_ground", gp, work.segment_ground(**gp))
            work = _extract(rec, work, {"ground_class": [NON_GROUND]}, "non-ground", owned)
        if wood_method is not None:
            rec._step("segment_wood", {"method": wood_method},
                      work.segment_wood(method=wood_method))
            work = _extract(rec, work, {"wood_class": [WOOD]}, "wood", owned)
        if len(work) > max_points:
            work = _thin(rec, work, max_points, seed, owned)
        if points_path is not None:
            written = work.to_npz(points_path)
            rec._step("export_points", {"path": str(written)}, {"points": len(work)})
        try:
            # Already thinned above (the same draw the backend would make), so
            # the backend must not thin again: with max_points above 60 000 its
            # default would cut the tree a second time.
            q = work.qsm(max_points=None, **qsm_params)
        except PhytographError as e:
            # The builder ran and refused this input (`success: false`): an
            # unusable result, like the zero-cylinder case below.
            if isinstance(e.detail, dict) and e.detail.get("success") is False:
                raise rec._fail(f"the QSM could not be built: {e.detail.get('error')}") from None
            raise
        inferred, inferred_vol, inferred_by_rank = _inferred_radius(q)
        # .get: a backend from before the topology report leaves them out.
        joined = int(q.raw.get("basal_stems_joined") or 0)
        dropped = int(q.raw.get("fragments_dropped") or 0)
        codominant = list(q.raw.get("codominant_forks") or [])
        rec._step("qsm", qsm_params, {"cylinders": len(q), "inferred_radius_fraction": inferred,
                                      "inferred_radius_volume_fraction": inferred_vol,
                                      **{f"inferred_radius_volume_fraction_{_RANK_KEYS[r]}": f
                                         for r, f in inferred_by_rank.items()},
                                      "twig_volume_change_half": q.raw.get("twig_volume_change_half"),
                                      "twig_volume_change_double": q.raw.get("twig_volume_change_double"),
                                      "points_used": q.raw.get("points_used"),
                                      "tree_height_m": q.metrics.get("tree_height_m"),
                                      "trunk_diameter_mm": q.metrics.get("trunk_diameter_mm"),
                                      "basal_stems_joined": joined,
                                      "fragments_dropped": dropped,
                                      "codominant_forks": len(codominant)})
        if len(q) == 0:
            raise rec._fail("no cylinder was fitted: the crown is disconnected from the base "
                            "(over-cropped trunk, over-thinned, or a single view).")
        if joined:
            rec._advise("qsm.basal_stems_joined",
                        f"the tree divides at its base: {joined} stem(s) besides the trunk "
                        "separate within the first level set above the lowest points and "
                        "are order-1 shoots attached to the trunk's base cylinder (the "
                        "QSM's one root); check the base for ground or a neighbor", "qsm")
        if codominant:
            rec._advise("qsm.codominant_fork", _codominant_message(codominant), "qsm")
        if dropped:
            pts_dropped = int(q.raw.get("fragment_points_dropped") or 0)
            largest = float(q.raw.get("largest_fragment_m") or 0.0)
            rec._advise("qsm.fragments_dropped",
                        f"{dropped} piece(s) of the cloud ({pts_dropped} points, the largest "
                        f"{largest:.2f} m across) could not be connected to the tree's base "
                        "and are not in the QSM: a gap wider than the bridge distance "
                        "(occlusion or over-thinning), or not part of this tree", "qsm")
        message = _inferred_radius_advisory(inferred, inferred_vol, inferred_by_rank)
        if message:
            rec._advise("qsm.inferred_radius", message, "qsm")
        message = _twig_radius_advisory(qsm_params.get("twig_radius_mm"),
                                        q.raw.get("twig_volume_change_half"),
                                        q.raw.get("twig_volume_change_double"))
        if message:
            rec._advise("qsm.twig_radius", message, "qsm")
        return q
    finally:
        for c in owned:
            c.close()


# Step-summary suffixes for the per-rank inferred shares (ranks past 2 pooled).
_RANK_KEYS = ("trunk", "rank1", "rank2plus")


def _inferred_radius(q: "QSM") -> Tuple[float, Optional[float], Dict[int, float]]:
    """(share of cylinders, share of volume, {rank: share of that rank's volume})
    whose radius comes from the taper model. Volume and ranks need a backend
    that says which radii it measured; without one the share of cylinders is
    the surface-coverage test and the rest is (None, {}). Ranks past 2 are
    pooled as rank 2."""
    cnt = q.raw.get("radius_inferred_fraction")
    vol = q.raw.get("radius_inferred_volume_fraction")
    if cnt is None or vol is None:
        cov = np.array([c.get("surf_cov", np.nan) for c in q.cylinders], dtype=float)
        return (float(np.mean(cov < QSM_INFERRED_RADIUS_COVERAGE)) if len(cov) else 0.0), None, {}
    pooled: Dict[int, List[float]] = {}
    for r in q.raw.get("radius_inferred_by_rank") or []:
        acc = pooled.setdefault(min(int(r["rank"]), 2), [0.0, 0.0])
        acc[0] += r["volume_fraction"] * r["inferred_volume_fraction"]
        acc[1] += r["volume_fraction"]
    by_rank = {k: (a / b if b > 0 else 0.0) for k, (a, b) in sorted(pooled.items())}
    return float(cnt), float(vol), by_rank


def _inferred_radius_advisory(count: float, volume: Optional[float],
                              by_rank: Dict[int, float]) -> Optional[str]:
    """The qsm.inferred_radius message, or None when it does not apply: more
    than QSM_INFERRED_RADIUS_VOLUME of the wood's VOLUME inferred, or, from a
    backend that does not say which radii it measured, more than half the
    cylinders under the coverage test. By count alone a large tree reads as a
    guess whatever its trunk: most of its cylinders are crown twigs nobody could
    measure at 60 000 points."""
    if volume is None:
        if count <= 0.5:
            return None
        return (f"{count:.0%} of cylinder radii have surface coverage under "
                f"{QSM_INFERRED_RADIUS_COVERAGE} and come from the taper model, not the points")
    if volume <= QSM_INFERRED_RADIUS_VOLUME:
        return None
    ranks = ", ".join(f"{('trunk', 'rank 1', 'rank 2+')[r]} {f:.0%}" for r, f in by_rank.items())
    return (f"{volume:.0%} of the wood's volume ({count:.0%} of cylinders) has radii from "
            f"the taper model, not the points (share of each rank's volume inferred: {ranks}); "
            "a radius is measured where its cylinder's own fit stands on at least 8 points "
            "in the radial band")


def _twig_radius_advisory(twig_mm: Optional[float], half: Optional[float],
                          double: Optional[float]) -> Optional[str]:
    """The qsm.twig_radius message, or None when it does not apply: halving the
    twig radius would change the total woody volume by no more than
    QSM_TWIG_VOLUME_CHANGE, or the backend does not report it. Every twig the
    scan resolves gets at least the twig radius, a per-species setting the scan
    cannot measure, so on a fine-branched tree or a dense cloud it sets much of
    the volume."""
    if half is None or double is None or abs(half) <= QSM_TWIG_VOLUME_CHANGE:
        return None
    used = f"{twig_mm:g} mm" if twig_mm is not None else "the default"
    return (f"the total woody volume rests on the twig radius ({used}): at half of it the "
            f"total would be {abs(half):.0%} {'lower' if half < 0 else 'higher'}, at double "
            f"{abs(double):.0%} {'higher' if double > 0 else 'lower'}. The scan cannot measure "
            "twig radius; set your species' value (rTwig lists values by genus)")


def _codominant_message(forks: List[Dict[str, Any]]) -> str:
    """One sentence per codominant fork on the trunk, base first."""
    parts = []
    for f in sorted(forks, key=lambda f: f.get("height_m", 0.0)):
        where = (f"{f['height_m']:.2f} m above the base, at "
                 f"({f['x']:.2f}, {f['y']:.2f}, {f['z']:.2f})")
        if f.get("trunk") == "ends":
            parts.append(f"the trunk ends {where}, where it divides into {f['arms']} "
                         "near-equal stems, each an order-1 shoot")
        else:
            parts.append(f"{where} the trunk meets {f['arms']} near-equal stems and "
                         "continues along the one that carries its axis farthest")
    return ("; ".join(parts) + " (no stem clearly thicker or longer: check the picture "
            "if which stem is the trunk matters; fork_symmetry moves where it ends)")


# The file `tree_qsms` writes per tree into `points_dir`.
TREE_POINTS_NAME = "tree_{tree_id}_fitted.npz"


@_records_warnings
def tree_qsms(cloud: "Cloud", *, tree_ids: Optional[Iterable[int]] = None,
              wood_method: Optional[str] = "ml", max_points: int = QSM_POINTS, seed: int = 0,
              twig_radius_mm: float = 4.23, w_growthlength: float = 1.0, w_area: float = 0.0,
              w_colinear: float = 0.0, axis_termination: bool = True,
              fork_symmetry: float = 0.75,
              points_dir: Optional[PathLike] = None) -> Tuple[Dict[int, "QSM"], RecipeRecord]:
    """One QSM per tree of a plot, ``{tree_id: QSM}``: :func:`tree_qsm`'s
    steps on each ``tree_instance`` in turn (wood kept with ``wood_method``,
    thinned to ``max_points`` from ``seed``, then :meth:`Cloud.qsm`). The
    trees are segmented first (:func:`plot_trees`, which adds its columns to
    ``cloud``) unless ``tree_instance`` exists; ground is not in any tree.

    Unlike :meth:`Cloud.tree_qsms`, which thins inside the engine, every
    tree's fitted points are known: ``points_dir`` writes them, one
    ``tree_<id>_fitted.npz`` per tree in the layout of :meth:`Cloud.to_npz`.

    A tree whose QSM fails its check is left out with a ``qsm.tree_failed``
    advisory and its reason in the last step's ``failed``; the recipe fails
    only when every tree does. ``tree_ids`` limits the trees (each must
    exist). The QSM keywords are :meth:`Cloud.qsm`'s."""
    tree_ids = None if tree_ids is None else [int(t) for t in tree_ids]   # read once
    qsm_params = {"twig_radius_mm": twig_radius_mm, "w_growthlength": w_growthlength,
                  "w_area": w_area, "w_colinear": w_colinear,
                  "axis_termination": axis_termination, "fork_symmetry": fork_symmetry}
    params: Dict[str, Any] = {"tree_ids": tree_ids,
                              "wood_method": wood_method, "max_points": max_points,
                              "seed": seed, **qsm_params}
    if points_dir is not None:
        params["points_dir"] = str(points_dir)
    rec = _start("tree_qsms", cloud, params)
    if "tree_instance" not in cloud.columns:
        _, sub = plot_trees(cloud)
        _merge(rec, sub)
    present = sorted(int(t) for t in np.unique(cloud.column("tree_instance")) if t > 0)
    if tree_ids is None:
        ids = present
    else:
        ids = sorted({int(t) for t in tree_ids})
        missing = sorted(set(ids) - set(present))
        if missing:
            raise rec._fail(f"tree id(s) {missing} are not in tree_instance; it holds "
                            f"{present[:20]}{' ...' if len(present) > 20 else ''}")
    if not ids:
        raise rec._fail("tree_instance holds no tree (every point is 0)")
    out: Dict[int, "QSM"] = {}
    failed: Dict[str, str] = {}
    for tid in ids:
        sub = RecipeRecord(recipe=f"tree_{tid}", params={}, phytograph_version=__version__,
                           backend_version=rec.backend_version, input={})
        # One tree's session at a time: the engine caps live sessions.
        tree = cloud.extract(where={"tree_instance": [tid]}, name=f"{cloud.name}-tree-{tid}")
        try:
            if tree is None or len(tree) == 0:
                raise sub._fail("no points")
            sub._step("extract", {"where": {"tree_instance": [tid]}}, {"points": len(tree)})
            path = (None if points_dir is None
                    else Path(points_dir) / TREE_POINTS_NAME.format(tree_id=tid))
            q = _fit_one_tree(sub, tree, remove_ground=False, wood_method=wood_method,
                              max_points=max_points, seed=seed, qsm_params=qsm_params,
                              points_path=path)
            out[tid] = replace(q, tree_id=tid)
        except RecipeError as e:
            failed[str(tid)] = str(e).split(": ", 1)[-1]
            rec._advise("qsm.tree_failed", f"tree {tid}: {failed[str(tid)]}", f"tree_{tid}")
        finally:
            if tree is not None:
                tree.close()
            # Name the tree in each of its advisories' step ("tree_3.qsm"): two
            # trees with the same advisory and message would otherwise merge
            # into one entry that says neither which tree nor how many.
            sub.advisories = [{**a, "step": f"tree_{tid}.{a['step']}" if a.get("step")
                               else f"tree_{tid}"} for a in sub.advisories]
            _merge(rec, sub)
    rec.steps.append(Step("tree_qsms", qsm_params, {"trees": len(out), "failed": failed}))
    if not out:
        raise rec._fail(f"no tree's QSM could be built: {failed}")
    return out, rec


@_records_warnings
def register_pair(moving: "Cloud", target: "Cloud", *, global_first: bool = True,
                  max_rmse_fraction: float = REGISTRATION_RMSE_FRACTION,
                  scene_type: str = "agriculture",
                  **icp_params: Any) -> Tuple["Registration", RecipeRecord]:
    """Move ``moving`` onto ``target``: a global search (no initial pose
    needed), then ICP. Judged by RMSE against the target's size - never by
    ``fitness``, which reads ~100% on a wrong alignment - and refused, with
    ``moving`` put back, when RMSE exceeds ``max_rmse_fraction`` of it.

    A "fits almost as well" advisory on a planted scene means a row-shifted
    pose may have won; the fix is a third overlapping scan, not a parameter."""
    rec = _start("register_pair", moving, {"global_first": global_first,
                                           "max_rmse_fraction": max_rmse_fraction,
                                           "scene_type": scene_type, **icp_params})
    total = np.eye(4)
    if global_first:
        g = moving.register_to(target, method="global", scene_type=scene_type)
        rec._step("register_global", {"scene_type": scene_type},
                  {"fitness": g.fitness, "rmse": g.rmse, "warning": g.warning})
        total = g.matrix @ total
    reg = moving.register_to(target, method="icp", **icp_params)
    rec._step("register_icp", icp_params, {"fitness": reg.fitness, "rmse": reg.rmse,
                                           "warning": reg.warning})
    total = reg.matrix @ total
    size = _diagonal(target)
    frac = (reg.rmse or 0.0) / size if size > 0 else float("inf")
    rec.steps[-1].summary["rmse_fraction"] = frac
    if reg.rmse is None or frac > max_rmse_fraction:
        moving.transform(np.linalg.inv(total))
        raise rec._fail(f"ICP RMSE {reg.rmse} is {frac:.2%} of the target's size (limit "
                        f"{max_rmse_fraction:.0%}); the clouds were not aligned and 'moving' was "
                        "put back. Crop to the overlap, or give an initial pose.")
    if reg.rmse == 0:
        rec._advise("registration.zero_rmse", "zero RMSE can mean no overlap at all",
                    "register_icp")
    # The matrix that took `moving` from where it started to where it is now.
    return _with_matrix(reg, total), rec


@_records_warnings
def herbaceous_organs(cloud: "Cloud", *, model_id: Optional[str] = None) -> RecipeRecord:
    """``plant_organ`` (1 soil, 2 stem, 3 leaf) and ``leaflet_id`` on ONE
    herbaceous dicot plant scanned at about 3 mm spacing or finer, soil or pot
    left in. Not for trees, grasses or cereals.

    Passes ``units="m"`` because an imported cloud is already in meters; the
    backend's ``auto`` reads anything over 30 units across as millimeters and
    cannot tell mm from cm between 30 and 300. Refuses a plant outside
    2 cm-5 m: that is a unit error at import (``source_units=``)."""
    rec = _start("herbaceous_organs", cloud, {"model_id": model_id})
    size = _diagonal(cloud)
    lo, hi = ORGAN_PLANT_SIZE_M
    if not lo <= size <= hi:
        raise rec._fail(f"the cloud is {size:.3g} m across, outside {lo}-{hi} m for one plant; "
                        "re-import with source_units='mm' or 'cm' if the file is not in meters.")
    params = {"units": "m", **({"model_id": model_id} if model_id else {})}
    rec._step("segment_organs", params, cloud.segment_organs(**params))
    organ = cloud.column("plant_organ")
    counts = {int(k): int(v) for k, v in zip(*np.unique(organ, return_counts=True))}
    leaflets = int(np.count_nonzero(np.unique(cloud.column("leaflet_id")) > 0))
    rec.steps[-1].summary.update({"organ_counts": counts, "leaflets": leaflets})
    if not counts.get(3):
        raise rec._fail("no leaf point was found; check the plant is a dicot and the spacing "
                        "is about 3 mm or finer")
    return rec


# --------------------------------------------------------------------------
# helpers
# --------------------------------------------------------------------------
def _extract(rec: RecipeRecord, cloud: "Cloud", where: Dict[str, Any], what: str,
             owned: List["Cloud"]) -> "Cloud":
    child = cloud.extract(where=where, name=f"{cloud.name}-{what}")
    if child is None or len(child) == 0:
        raise rec._fail(f"no {what} points remain after {where}")
    owned.append(child)
    rec._step("extract", {"where": where}, {"points": len(child)})
    return child


def _copy(rec: RecipeRecord, cloud: "Cloud", owned: List["Cloud"]) -> "Cloud":
    p = cloud.positions
    pad = max(1.0, _diagonal(cloud))
    child = cloud.extract(box=(p.min(0) - pad, p.max(0) + pad), name=f"{cloud.name}-copy")
    if child is None or len(child) != len(cloud):
        raise rec._fail("could not copy the input cloud")
    owned.append(child)
    rec._step("copy", {}, {"points": len(child)})
    return child


def _thin(rec: RecipeRecord, cloud: "Cloud", n: int, seed: int, owned: List["Cloud"]) -> "Cloud":
    """A seeded uniform subsample, as a new cloud carrying every column of the
    old one. Uniform rather than voxel: the QSM's own skeleton handles density,
    and this is reproducible exactly."""
    arrays = cloud.to_numpy()
    pts = arrays.pop("positions")
    keep = np.sort(np.random.default_rng(seed).choice(len(pts), size=n, replace=False))
    builtin = {k: arrays.pop(k)[keep] for k in ("colors", "intensity", "timestamp") if k in arrays}
    child = cloud._be.from_numpy(pts[keep], **builtin,
                                 columns={k: v[keep] for k, v in arrays.items()} or None,
                                 name=f"{cloud.name}-thin")
    owned.append(child)
    rec._step("thin", {"to": n, "seed": seed, "from": len(pts)}, {"points": len(child)})
    return child


def _diagonal(cloud: "Cloud") -> float:
    p = cloud.positions
    return float(np.linalg.norm(p.max(0) - p.min(0))) if len(p) else 0.0


def _with_matrix(reg: "Registration", m: np.ndarray) -> "Registration":
    return replace(reg, matrix=m)


def _merge(rec: RecipeRecord, sub: RecipeRecord) -> None:
    rec.steps.extend(Step(f"{sub.recipe}.{s.op}", s.params, s.summary) for s in sub.steps)
    for a in sub.advisories:
        if a not in rec.advisories:
            rec.advisories.append(a)




def _summary(res: Any) -> Dict[str, Any]:
    """The scalar fields of a response (counts, flags, timings): a per-point
    payload is a list or array and never enters the record."""
    if not isinstance(res, dict):
        return {}
    return {k: v for k, v in res.items()
            if k not in _ADVISORY_KEYS
            and isinstance(v, (int, float, str, bool, type(None)))}


def _jsonable(x: Any) -> Any:
    if isinstance(x, dict):
        return {str(k): _jsonable(v) for k, v in x.items()}
    if isinstance(x, (list, tuple)):
        return [_jsonable(v) for v in x]
    if isinstance(x, np.generic):
        return x.item()
    if isinstance(x, np.ndarray):
        return x.tolist()
    return x

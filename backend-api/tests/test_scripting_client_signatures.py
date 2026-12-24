"""The Python scripting client's tool signatures match the backend's request models.

The request models ignore keys they do not know, so a client keyword the model
lacks would be dropped in silence, and a client default that differs from the
model's would make the API disagree with itself. The client
(`python/phytograph`) spells every tool's parameters out so an agent can read
them from `help()`; this file pins each one against the model it is sent to:

* every client keyword is a field of the model;
* every concrete client default equals the model's default (``None`` in the
  client means "the backend decides", which the docstring states);
* every model field is exposed, or listed in EXCLUDED with the reason;
* every keyword is described in the docstring;
* the client's per-method keyword table names only real methods.
"""
from __future__ import annotations

import inspect
import sys
from pathlib import Path

import pytest

import main

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "python"))
import phytograph as pg  # noqa: E402

# Fields every tool leaves out on purpose.
_INPUT = {
    "points": "inline input; the client always sends its session",
    "source": "the client sends its own session",
    "sources": "aggregate input from several clouds: app only",
    "ground_class": "ignored on the session route (reads the ground_class column)",
    "reflectance": "inline input; session clouds re-read the scalar (scalar_slug)",
}

# (client callable, backend model, keywords that map to other request keys,
#  model fields deliberately not exposed -> reason)
TOOLS = [
    (pg.Cloud.segment_trees, main.SessionTreeSegmentRequest, {"seeds": "seed_points"}, {
        **_INPUT,
        "acknowledge_cost": "sent by the transport's cost gate (Backend(confirm_costly=...))",
    }),
    (pg.Cloud.segment_wood, main.SessionWoodSegmentRequest, {}, {
        **_INPUT, "defer_octree": "always True: a script never renders the octree",
    }),
    (pg.Cloud.denoise, main.SessionDenoiseRequest, {}, {}),
    (pg.Cloud.tree_inventory, main.TreeInventoryRequest, {}, {}),
    (pg.Cloud.tree_qsms, main.TreeQSMRequest, {}, {}),
    (pg.Cloud.qsm, main.QSMBuildRequest, {"also": "sources"}, {
        **{k: v for k, v in _INPUT.items() if k != "sources"},
        "point_part_sizes": "splits inline `points` by scan; the client sends `sources`",
        "point_part_names": "goes with point_part_sizes",
    }),
    (pg.Cloud.skeleton, main.SkeletonRequest, {"max_points": "source.max_points"}, {
        **_INPUT, "dominant_axis": "legacy, unused by the algorithm",
    }),
    (pg.Cloud.triangulate, main.TriangulationRequest,
     {"max_points": "source.max_points", "also": "sources"}, {
        **{k: v for k, v in _INPUT.items() if k != "sources"},
        "crop_box": "frame-sensitive app feature (crop to the LAD grid); use Cloud.extract(box=)",
        "crop_box_rotation_deg": "goes with crop_box",
        "grid": "pins the mesh to a LAD grid for reuse: app only",
        "frame_origin": "the renderer's stored-frame choice; the client adds the returned "
                        "vertex_origin back in float64, so any frame gives world coordinates",
    }),
    (pg.QSM.add_leaves, main.QSMLeavesRequest, {}, {
        "cylinders": "from this QSM", "shoots": "from this QSM",
    }),
    (pg.Cloud.resample, main.SessionResampleRequest, {}, {}),
    (pg.Backend.register_scans, main.MultiScanRegisterRequest, {}, {
        "scans": "positional `clouds`", "scan_points": "inline input",
    }),
    (pg.Cloud.fit_crown, main.CrownFitRequest, {}, {"source": "the client sends its session"}),
    (pg.Cloud.register_to, main.CloudToCloudICPRequest, {}, {
        "target_points": "inline input", "source_points": "inline input",
        "target_source": "from `target`", "source_source": "this cloud",
    }),
    (pg.Cloud.register_to, main.GlobalRegisterRequest, {}, {
        "target_points": "inline input", "source_points": "inline input",
        "target_source": "from `target`", "source_source": "this cloud",
    }),
    (pg.Backend.lad, main.LADComputeRequest, {}, {
        "scans": "positional `scans` (pg.Scan)", "grid": "positional `grid` (pg.Grid)",
        "theta_min": "request-level fallback; every pg.Scan sends its own theta/phi",
        "theta_max": "request-level fallback; every pg.Scan sends its own theta/phi",
        "phi_min": "request-level fallback; every pg.Scan sends its own theta/phi",
        "phi_max": "request-level fallback; every pg.Scan sends its own theta/phi",
        "new_triangulation": "sent by lmax='auto' on a run too large for the mesh to come back",
    }),
]

# Keywords that steer the client itself and are never request fields.
# `mesh` (Backend.lad) is a reused triangulation, sent as the PHB1 frame's
# buffers rather than a request field.
CLIENT_ONLY = {"self", "method", "apply", "target", "scans", "grid", "shape", "clouds", "mesh"}

# register_to talks to two models; each keyword belongs to one of them.
_SPLIT = {main.CloudToCloudICPRequest: "icp", main.GlobalRegisterRequest: "global"}


def _ids(t):
    return f"{t[0].__qualname__}->{t[1].__name__}"


def _field(model, name):
    """The pydantic field a (possibly dotted) request key names: ``source.x``
    is field ``x`` of the model's ``source`` (a PointSource)."""
    if "." not in name:
        return model.model_fields.get(name)
    head, rest = name.split(".", 1)
    if head not in model.model_fields:
        return None
    from typing import get_args
    ann = model.model_fields[head].annotation
    sub = next((a for a in (ann, *get_args(ann)) if hasattr(a, "model_fields")), None)
    return None if sub is None else _field(sub, rest)


def _keywords(fn, model):
    sig = inspect.signature(fn)
    names = [n for n in sig.parameters if n not in CLIENT_ONLY]
    if model in _SPLIT:
        by = fn._tool_by_method
        names = [n for n in names if n in by[_SPLIT[model]]]
    return sig, names


@pytest.mark.parametrize("tool", TOOLS, ids=_ids)
def test_every_client_keyword_is_a_model_field_with_the_same_default(tool):
    fn, model, renamed, _ = tool
    sig, names = _keywords(fn, model)
    for n in names:
        field = renamed.get(n, n)
        f = _field(model, field)
        assert f is not None, f"{fn.__qualname__}({n}=) is not a field of {model.__name__}"
        client_default = sig.parameters[n].default
        if client_default is None:
            continue    # the backend (or the cloud's extent) decides; docstring says what
        if client_default is inspect.Parameter.empty:
            assert f.is_required(), (f"{fn.__qualname__}({n}) is required but "
                                     f"{model.__name__}.{field} has a default")
            continue
        assert client_default == f.default, (
            f"{fn.__qualname__}({n}={client_default!r}) but {model.__name__}.{field} "
            f"defaults to {f.default!r}")


@pytest.mark.parametrize("tool", TOOLS, ids=_ids)
def test_every_model_field_is_exposed_or_excluded_with_a_reason(tool):
    fn, model, renamed, excluded = tool
    _, names = _keywords(fn, model)
    exposed = {renamed.get(n, n) for n in names if "." not in renamed.get(n, n)}
    missing = set(model.model_fields) - exposed - set(excluded) - {"method", "shape"}
    assert not missing, (f"{model.__name__} fields {sorted(missing)} are neither "
                         f"keywords of {fn.__qualname__} nor EXCLUDED with a reason")
    stale = set(excluded) - set(model.model_fields) - set(_INPUT)
    assert not stale, f"EXCLUDED names {sorted(stale)}, which {model.__name__} no longer has"


# The `source` a session tool sends is a PointSource, whose fields excluding
# `source` above would otherwise hide (that is how the app's `max_points`
# thinning went missing from the client).
_POINT_SOURCE_EXCLUDED = {
    "session_id": "the client's own session",
    "source_path": "file input; the client always sends its session",
    "ascii_format": "file input",
    "allow_file_source": "file input",
    "translation": "inline/flat-cloud offset; a session is already placed",
    "want_colors": "geometry-only tools",
    "want_extras": "geometry-only tools",
    "include_misses": "misses are never fed to these tools",
}
_POINT_SOURCE_TOOLS = [pg.Cloud.qsm, pg.Cloud.skeleton, pg.Cloud.triangulate]
# Per-tool PointSource fields a tool leaves out on purpose.
_POINT_SOURCE_EXCLUDED_BY_TOOL = {
    pg.Cloud.qsm: {"max_points": "QSMBuildRequest.max_points thins once, after the "
                                 "sources are merged (qsm/thin.py)"},
}


@pytest.mark.parametrize("fn", _POINT_SOURCE_TOOLS, ids=lambda f: f.__qualname__)
def test_every_point_source_field_is_exposed_or_excluded(fn):
    renamed = next(t[2] for t in TOOLS if t[0] is fn)
    exposed = {v.split(".", 1)[1] for v in renamed.values() if v.startswith("source.")}
    missing = (set(main.PointSource.model_fields) - exposed - set(_POINT_SOURCE_EXCLUDED)
               - set(_POINT_SOURCE_EXCLUDED_BY_TOOL.get(fn, {})))
    assert not missing, (f"PointSource fields {sorted(missing)} are neither keywords of "
                         f"{fn.__qualname__} nor in _POINT_SOURCE_EXCLUDED with a reason")
    stale = set(_POINT_SOURCE_EXCLUDED) - set(main.PointSource.model_fields)
    assert not stale, f"_POINT_SOURCE_EXCLUDED names {sorted(stale)}, which PointSource lacks"


@pytest.mark.parametrize("fn", sorted({t[0] for t in TOOLS}, key=lambda f: f.__qualname__),
                         ids=lambda f: f.__qualname__)
def test_every_keyword_is_documented(fn):
    doc = inspect.getdoc(fn) or ""
    for n in inspect.signature(fn).parameters:
        if n in ("self",):
            continue
        assert n in doc, f"{fn.__qualname__} does not describe `{n}` in its docstring"


def test_the_method_tables_name_real_methods():
    from typing import get_args
    by = pg.Cloud.segment_wood._tool_by_method
    assert set(by) == set(get_args(main.WoodSegmentationRequest.model_fields["method"].annotation))
    by = pg.Cloud.segment_trees._tool_by_method
    assert set(by) == set(get_args(main.TreeSegmentationRequest.model_fields["method"].annotation))
    assert set(by["chm"]) == set(main._CHM_PARAM_FIELDS)
    import denoise
    assert tuple(pg.Cloud.denoise._tool_by_method) == denoise.METHODS
    # denoise's own table of which method reads which parameter.
    for m, keys in pg.Cloud.denoise._tool_by_method.items():
        full = main.SessionDenoiseRequest(method=m, **{k: 1 for k in
                                                       main.SessionDenoiseRequest.model_fields
                                                       if k != "method"})
        assert set(full.criterion_params()) == set(keys), m
    assert set(pg.Cloud.register_to._tool_by_method["global"]) <= set(
        main.GlobalRegisterRequest.model_fields)
    assert set(pg.Cloud.register_to._tool_by_method["icp"]) <= set(
        main.CloudToCloudICPRequest.model_fields)


def test_scene_types_and_estimators_in_the_docstring_are_the_backends():
    doc = inspect.getdoc(pg.Cloud.register_to)
    for v in (*main._SCENE_TYPES, *main._GLOBAL_ESTIMATORS):
        assert f'"{v}"' in doc, v

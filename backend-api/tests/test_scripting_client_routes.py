"""Every backend route is either called by the Python scripting client, planned
for it, or excluded from it with a reason.

The goal is that every workflow in the app can run from `import phytograph`, so
a new endpoint must not go unwrapped by default: adding a route fails here until
someone decides which list it belongs in. The client is scanned as source
(literal route strings, plus the `{tool}` names passed to `Cloud._post_tool`),
so this also catches a client call to a route that does not exist.

When you wrap a PLANNED route, delete its entry; the test fails while a route
is both called and still listed.
"""
from __future__ import annotations

import re
from pathlib import Path

from fastapi.routing import APIRoute

import main

CLIENT = Path(__file__).resolve().parents[2] / "python" / "phytograph"

# Not needed by a script, ever.
EXCLUDED = {
    "/": "root banner",
    "/api/token-check": "the supervisor's token probe; the client mints its own token",
    "/api/cloud/session/{}/commit_labels": "display only: rebuilds the label octree",
    "/api/cloud/session/{}/rebuild_octree": "display only; a script never renders",
    "/api/pointcloud/import": "the renderer's upload import; sessions come from create",
    "/api/pointcloud/import_by_path": "the renderer's flat-cloud import; sessions come from create",
    "/api/pointcloud/denoise": "inline-points twin of the session denoise",
    "/api/segment/ground": "inline-points twin of the session tool",
    "/api/segment/wood": "inline-points twin of the session tool",
    "/api/segment/organs": "inline-points twin of the session tool",
    "/api/segment/trees": "inline-points twin of the session tool",
    "/api/dem": "inline-points twin of the session DEM",
    "/api/cloud/session/{}/column/{}": "the renderer's per-column octree colors; /arrays serves scripts",
    "/api/cloud/session/{}/column_rows": "the renderer's row lookup; /arrays serves scripts",
    "/api/plant/sessions": "debug listing with no caller",
    "/api/plant/generate/stream": "SSE twin of /api/plant/generate, which the client will use",
    "/api/project/scene": "stages the renderer's scene document for a save",
    "/api/project/scene/{}": "reads the renderer's scene document after an open",
    "/api/fit": "phytorch curve fitting: no app workflow calls it",
    "/api/fit/custom": "phytorch curve fitting: no app workflow calls it",
    "/api/fit/prospect": "phytorch PROSPECT inversion: no app workflow calls it",
    "/api/models": "phytorch model list: no app workflow calls it",
    "/api/latex": "phytorch equation rendering: no app workflow calls it",
    "/api/export": "phytorch fit export: no app workflow calls it",
}

# Wanted, not yet wrapped. Phases refer to PYTHON_API_PLAN.md.
PLANNED = {
    # Phase 1: QSM end to end
    # Phase 2: multi-scan foundation
    "/api/cloud/session/{}/bake": "phase 2: Cloud.compact, once bake can compact without a PotreeConverter run",
    # Phase 3: LAD end to end
    # Phase 4: plot products
    "/api/cloud/session/{}/label_region": "phase 4: Cloud.label, merge_trees, split_tree",
    "/api/cloud/session/{}/segment_pick": "phase 4: Cloud.pick_segment",
    "/api/cloud/session/{}/label_summary": "phase 4: Cloud.label_counts",
    "/api/cloud/session/{}/unlabeled_clusters": "phase 4: Cloud.unlabeled_clusters",
    "/api/cloud/session/{}/label_extent": "phase 4: Cloud.label_extent",
    "/api/cloud/session/{}/reset_label_edits": "phase 4: Cloud.undo_labels",
    "/api/ml/models": "phase 4: be.ml_models",
    "/api/ml/device": "phase 4: be.ml_device",
    "/api/ml/models/import": "phase 4: be.import_ml_model",
    "/api/ml/models/{}": "phase 4: be.delete_ml_model",
    "/api/scan/export-xml": "phase 4: be.export_scans",
    "/api/mesh/import": "phase 4: be.open_mesh",
    "/api/c2m/distance": "phase 4: Cloud.distance_to",
    "/api/c2m/icp-register": "phase 4: Mesh.register_to(cloud)",
    "/api/m2m/icp-register": "phase 4: Mesh.register_to(mesh)",
    # Phase 5: simulation
    "/api/plant/models": "phase 5: be.plant_models",
    "/api/plant/generate": "phase 5: be.generate_plant",
    "/api/plant/canopy/generate": "phase 5: be.generate_canopy",
    "/api/plant/session/create": "phase 5: Plant growth session",
    "/api/plant/session/{}": "phase 5: Plant growth session",
    "/api/plant/session/{}/advance": "phase 5: Plant.grow",
    "/api/plant/morph": "phase 5: Plant.morph",
    "/api/plant/morph/parse": "phase 5: Plant.morph_params",
    "/api/lidar/scan": "phase 5: be.simulate_scan",
    "/api/device-info": "phase 5: be.device_info",
    "/api/runtime": "phase 5: be.runtime",
    # Phase 6: projects and RIEGL
    "/api/project/open": "phase 6: be.open_project",
    "/api/project/save": "phase 6: be.save_project (if wanted)",
    "/api/riegl/status": "phase 6: be.riegl_status",
    "/api/riegl/image/build": "phase 6: be.build_riegl_image",
    "/api/riegl/project/inspect": "phase 6: be.open_riegl",
    "/api/riegl/project/extract": "phase 6: be.open_riegl",
}

_PARAM = re.compile(r"\{[^}]*\}")


def _norm(path: str) -> str:
    return _PARAM.sub("{}", path)


def _app_routes() -> set:
    return {_norm(r.path) for r in main.app.routes if isinstance(r, APIRoute)}


def _client_routes() -> set:
    text = "\n".join(p.read_text(encoding="utf-8") for p in sorted(CLIENT.rglob("*.py")))
    found = {_norm(m) for m in re.findall(r"[\"']((?:/api/|/health|/version)[^\"'\s]*)[\"']", text)}
    tools = set(re.findall(r"_post_tool\(\s*\"([a-z_]+)\"", text))
    generic = "/api/cloud/session/{}/{}"
    if generic in found:
        found.discard(generic)
        found |= {f"/api/cloud/session/{{}}/{t}" for t in tools}
    return found


def test_every_client_call_names_a_real_route():
    missing = _client_routes() - _app_routes()
    assert not missing, f"the client calls routes the backend does not have: {sorted(missing)}"


def test_every_route_is_called_planned_or_excluded():
    unaccounted = _app_routes() - _client_routes() - set(PLANNED) - set(EXCLUDED)
    assert not unaccounted, (
        f"routes the scripting client neither calls nor lists: {sorted(unaccounted)}. "
        "Wrap it, or add it to PLANNED (with its phase) or EXCLUDED (with the reason).")


def test_the_lists_are_current_and_disjoint():
    app, called = _app_routes(), _client_routes()
    assert not set(PLANNED) & set(EXCLUDED)
    stale = (set(PLANNED) | set(EXCLUDED)) - app
    assert not stale, f"listed routes the backend no longer has: {sorted(stale)}"
    done = called & set(PLANNED)
    assert not done, f"wrapped now, so delete from PLANNED: {sorted(done)}"
    wrong = called & set(EXCLUDED)
    assert not wrong, f"called by the client but EXCLUDED: {sorted(wrong)}"


def test_the_clients_unit_table_and_shift_threshold_are_the_backends():
    """The client resolves open(world_shift="auto") itself from the preview's
    suggestion, which is in the file's units, so it carries a copy of the
    unit table and of the threshold past which the app shifts."""
    import sys
    sys.path.insert(0, str(CLIENT.parent))
    from phytograph import backend as client
    assert client.UNIT_TO_METERS == main._UNIT_TO_METERS
    assert client.SHIFT_THRESHOLD_M == main._SHIFT_SUGGEST_THRESHOLD

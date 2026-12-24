"""A run too large for the app to hold its mesh triangulates inside LAD (`lad_mesh`). It
must give the result the app's own route gives: triangulate with no limits through
/api/triangulate/helios, filter by Lmax and aspect ratio in the app, send the kept
triangles back with the LAD request. `_app_route` is that route.
"""
import time

import numpy as np
import pytest

import lad_mesh
import lad_scan_store
import main
from tests import test_lad
from tests.lad_streamed_cloud import differences

pytest.importorskip("pyhelios")

ORIGIN = [-5.0, 0.0, 0.5]
RASTER = dict(n_theta=2600, n_phi=5200, theta_min=0, theta_max=180, phi_min=0, phi_max=360)


@pytest.fixture(scope="module")
def cubes():
    single, multi = np.loadtxt(test_lad._FIXTURE_XYZ), np.loadtxt(test_lad._MULTI_XYZ)
    n = len(multi)
    return {
        "single": (single[:, :3], {"is_miss": single[:, 3]}, None),
        # Its misses are parked at a kilometer, unflagged.
        "multi": (multi[:, :3], {"target_index": multi[:, 4], "target_count": multi[:, 5],
                                 "is_miss": (np.linalg.norm(multi[:, :3], axis=1) > 100).astype(float)},
                  multi[:, 3]),
        "n": n}


@pytest.fixture
def sessions():
    made = []

    def add(name, cube, rows=None, deleted=None, extra=None, times=None):
        xyz, columns, t = cube
        rows = np.arange(len(xyz)) if rows is None else rows
        t = t if times is None else times
        columns = {**columns, **(extra or {})}
        sess = main.CloudSession(
            session_id=name, source_path="", ascii_format="", column_plan=None,
            positions=xyz[rows].copy(), colors=None, intensity=None,
            extras={k: np.asarray(v, np.float32)[rows] for k, v in columns.items()},
            extra_dims_meta=[], timestamps=None if t is None else t[rows].copy(),
            deleted=np.zeros(len(rows), bool) if deleted is None else deleted[rows],
            deleted_history=[], octree_cache_id=None, created_at=time.time())
        with main._cloud_session_lock:
            main._cloud_sessions[name] = sess
        made.append(name)
        return main.HeliosScanEntry(session_id=name, origin=ORIGIN, label=name, **RASTER)
    yield add
    with main._cloud_session_lock:
        for name in made:
            main._cloud_sessions.pop(name, None)


def _request(scans, grid=None, **over):
    return main.LADComputeRequest(**{
        "scans": scans, "min_voxel_hits": 1, "grid": main.HeliosGrid(**{
            "center": [0, 0, 0.5], "size": [1, 1, 1], "nx": 2, "ny": 2, "nz": 2, **(grid or {})}),
        **over})


def _app_route(request, lmax=None, max_aspect_ratio=4.0):
    """buildHeliosTriangulationRequest, computeTriangleMetrics, applyTriangleFilter and
    extractReuseMeshPayload, in that order. Returns (result, Lmax, triangles sent)."""
    g = request.grid
    center, size = lad_mesh.GridBox(g.center, g.size, (g.nx, g.ny, g.nz), g.rotation,
                                    g.column_offsets, g.kept_columns).envelope()
    snapped = g.column_offsets is not None
    tri = main._do_helios_computation(main.HeliosTriangulationRequest(
        scans=request.scans, lmax=1e9, max_aspect_ratio=1e9, frame_origin=[0, 0, 0],
        grid=main.HeliosGrid(center=center, size=size, nx=g.nx, ny=g.ny, nz=g.nz,
                             rotation=g.rotation),
        **({"bin_grid": g} if snapped else {})))
    assert tri["success"], tri.get("error")
    verts = np.asarray(tri["vertices"], np.float64).reshape(-1, 3).astype(np.float32)
    index = np.asarray(tri["triangles"]).reshape(-1, 3)
    v = verts[index].astype(np.float64)
    e = np.stack([np.sqrt(((v[:, i] - v[:, j]) ** 2).sum(1)) for i, j in ((0, 1), (1, 2), (0, 2))])
    aspect = np.full(len(v), 1e9)
    np.divide(e.max(0), e.min(0), out=aspect, where=e.min(0) > 0)
    lmax = tri["estimate"]["lmax"] if lmax is None else lmax
    keep = (e.max(0).astype(np.float32) <= lmax) & (aspect.astype(np.float32) <= max_aspect_ratio)
    keep &= np.asarray(tri["triangle_cell_ids"]) >= 0
    out = main._do_lad_computation(
        request.model_copy(update={"lmax": lmax, "max_aspect_ratio": max_aspect_ratio}),
        reuse_mesh=(verts, index[keep].astype(np.uint32),
                    np.asarray(tri["triangle_scan_ids"])[keep].astype(np.int32)))
    return out, lmax, int(keep.sum())


def _both_routes(request, lmax=None, max_aspect_ratio=4.0):
    app, used, sent = _app_route(request, lmax, max_aspect_ratio)
    inside = main._do_lad_computation(request.model_copy(update={
        "new_triangulation": main.LADNewTriangulation(lmax=lmax, max_aspect_ratio=max_aspect_ratio)}))
    assert app["success"] and inside["success"], (app.get("error"), inside.get("error"))
    report = inside.pop("new_triangulation")
    assert app.pop("new_triangulation") is None
    assert report["lmax"] == used and report["triangles"] == sent > 50
    assert report["lmax_estimated"] is (lmax is None)
    # The app warns of these itself, from the triangulation it gets back.
    estimate = report["estimate"]
    own = [w for w in inside["warnings"]
           if w == estimate["merged_message"] or w.startswith("The Lmax estimate (")]
    assert len(own) == estimate["merged"] + (lmax is None and estimate["label"] == "Low")
    inside["warnings"] = [w for w in inside["warnings"] if w not in own]
    found = differences(app, inside)
    assert not found, f"{len(found)} differences, first: {found[:5]}"
    assert sum(c["lad"] > 0 for c in inside["cells"]) >= len(inside["cells"]) / 2
    return inside, report


@pytest.mark.parametrize("rows", [997, None])
@pytest.mark.parametrize("over", [{}, dict(gtheta_estimator="own_beam")], ids=["liad", "own-beam"])
@pytest.mark.parametrize("kind", ["single", "multi"])
def test_same_result_as_the_app_route(cubes, sessions, monkeypatch, kind, over, rows):
    if rows:
        monkeypatch.setattr(lad_scan_store, "CHUNK_ROWS", rows)
    out, _ = _both_routes(_request([sessions("a", cubes[kind])], **over))
    assert out["is_multi_return"] is (kind == "multi")


@pytest.mark.parametrize("lmax,aspect", [(0.04, 10.0), (0.15, 4.0)])
@pytest.mark.parametrize("kind", ["single", "multi"])
def test_an_lmax_set_by_hand(cubes, sessions, kind, lmax, aspect):
    _both_routes(_request([sessions("a", cubes[kind])]), lmax, aspect)


@pytest.mark.parametrize("grid", [
    dict(rotation=30.0), dict(column_offsets=[0.0, 0.05, 0.1, -0.05]),
    dict(column_offsets=[0.0, 0.3, 0.1, 0.0], kept_columns=[True, False, True, True]),
], ids=["rotated", "terrain-following", "dropped-column"])
def test_grids(cubes, sessions, grid):
    _both_routes(_request([sessions("a", cubes["multi"])], grid))


def test_several_scans_out_of_order(cubes, sessions):
    """Each scan gets its own cloud: Helios shares its multi-return filter within one."""
    order = np.random.default_rng(0).permutation(cubes["n"])
    pulse = np.unique(cubes["multi"][2][order], return_inverse=True)[1]
    scans = [sessions(f"s{k}", cubes["multi"], order[pulse % 3 == k]) for k in range(3)]
    _both_routes(_request(scans))


def test_deleted_points_and_wood(cubes, sessions):
    rng = np.random.default_rng(1)
    xyz = cubes["multi"][0]
    wood = np.where(rng.random(len(xyz)) < 0.3, main.WOOD_CLASS_WOOD, main.WOOD_CLASS_LEAF)
    out, _ = _both_routes(_request([sessions(
        "a", cubes["multi"], deleted=rng.random(len(xyz)) < 0.1,
        extra={main.WOOD_CLASS_SLUG: np.where(cubes["multi"][1]["is_miss"] == 0, wood, 0)})]))
    assert out["has_wood_classification"]


def test_rounded_timestamps_triangulate_as_single_return(cubes, sessions):
    t = np.floor(cubes["multi"][2] / np.ptp(cubes["multi"][2]) * 300)
    out, _ = _both_routes(_request([sessions("a", cubes["multi"], times=t)]))
    assert any("timestamps" in w for w in out["warnings"])


# ---- the size check ----------------------------------------------------------------------

def test_size_counts_what_is_triangulated(cubes, sessions, monkeypatch):
    grid = main.HeliosGrid(center=[0, 0, 0.5], size=[1, 1, 1], nx=1, ny=1, nz=1)

    def size(*scans):
        return main.lad_mesh_size(main.LADMeshSizeRequest(scans=list(scans), grid=grid))
    xyz, columns, _t = cubes["multi"]
    inside = lad_mesh.GridBox([0, 0, 0.5], [1, 1, 1], (1, 1, 1)).cells(xyz) >= 0
    first = columns["target_index"] == columns["target_index"].min()
    assert 0 < (inside & first).sum() < inside.sum()
    a, b = sessions("a", cubes["multi"]), sessions("b", cubes["single"])
    out = size(a)
    assert out.returns == (inside & first).sum() and not out.too_large
    assert out.limit == 6_000_000
    monkeypatch.setenv("PHYTOGRAPH_LAD_MESH_MAX_RETURNS", str(out.returns))
    assert not size(a).too_large and size(a, b).too_large


def test_size_check_names_a_scan_that_is_gone():
    with pytest.raises(main.HTTPException) as exc:
        main.lad_mesh_size(main.LADMeshSizeRequest(
            scans=[main.HeliosScanEntry(session_id="gone", origin=ORIGIN)],
            grid=main.HeliosGrid(center=[0, 0, 0], size=[1, 1, 1], nx=1, ny=1, nz=1)))
    assert exc.value.status_code == 400


# ---- refusals ----------------------------------------------------------------------------

def test_no_triangle_kept_is_an_error(cubes, sessions):
    out = main._do_lad_computation(_request([sessions("a", cubes["single"])]).model_copy(
        update={"new_triangulation": main.LADNewTriangulation(lmax=1e-6)}))
    assert not out["success"] and "No triangles generated" in out["error"]


def test_a_scan_too_large_to_triangulate_is_named(cubes, sessions):
    from pyhelios import LiDARCloud

    class Small(LiDARCloud):
        def __init__(self):
            super().__init__()
            self.setMaxTriangulationMemory(2**20)
    import pyhelios
    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(pyhelios, "LiDARCloud", Small)
        out = main._do_lad_computation(_request(
            [sessions("a", cubes["single"]), sessions("North row", cubes["single"])]).model_copy(
                update={"new_triangulation": main.LADNewTriangulation()}))
    assert not out["success"] and out["error"].startswith("Scan 'a' has ")

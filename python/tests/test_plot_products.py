"""Phase 4 of the scripting plan: refining a tree segmentation, labeling
points, and the plot products the app writes. Against a real backend; calls
that take or return coordinates also run under a large world_shift."""
from __future__ import annotations

import numpy as np
import pytest

import phytograph as pg
from conftest import E2E_FIXTURES, LARGE_SHIFT, in_both_frames

VIEW1 = E2E_FIXTURES / "tree-view1.xyz"


def _segmented(backend, forest_plot, shift=None):
    c = backend.open(forest_plot, world_shift=shift)
    c.segment_ground(auto_class_threshold=True)
    c.dem(add_height_column=True)
    c.segment_trees(seeds=c.detect_stems())
    return c


def _counts(c, column="tree_instance"):
    t = np.rint(c.column(column)).astype(int)
    ids, n = np.unique(t[t > 0], return_counts=True)
    return dict(zip(ids.tolist(), n.tolist()))


def test_merge_trees_then_renumber(backend, forest_plot):
    with _segmented(backend, forest_plot) as c:
        before = _counts(c)
        assert len(before) == 3
        a, b, other = sorted(before)
        k = c.merge_trees([a, other])
        after = _counts(c)
        assert k == 2 and sorted(after) == [1, 2]                  # contiguous 1..K
        assert sorted(after.values()) == sorted([before[a] + before[other], before[b]])
        assert c.merge_trees([1]) == 2                              # fewer than two: renumber only


def _pieces(points, gap):
    """An independent count of the pieces the app's split finds: occupied
    voxels of edge `gap`, joined when they touch (26-connected)."""
    import scipy.sparse as sp
    from scipy.sparse.csgraph import connected_components
    from scipy.spatial import cKDTree
    v = np.unique(np.floor(points / gap).astype(np.int64), axis=0)
    pairs = cKDTree(v).query_pairs(np.sqrt(3) + 1e-9, output_type="ndarray")
    g = sp.coo_matrix((np.ones(len(pairs)), (pairs[:, 0], pairs[:, 1])), shape=(len(v),) * 2)
    return connected_components(g, directed=False)[0]


def test_split_tree_by_gaps(backend, forest_plot):
    """Two trees merged by hand come apart again at their gap: the app's
    Refine -> Split, written back through voxel strokes that touch only the
    tree being split. A tree that is itself in pieces at that gap splits into
    exactly as many trees as an independent count finds."""
    def run(c):
        c.segment_ground(auto_class_threshold=True)
        c.dem(add_height_column=True)
        c.segment_trees(seeds=c.detect_stems())
        before = sorted(_counts(c).values())
        c.merge_trees([2, 3])
        assert len(_counts(c)) == 2
        k = c.split_tree(2, max_gap=0.65)
        after = sorted(_counts(c).values())
        a = c.to_numpy(fields=["tree_instance"], colors=False)
        t1 = a["positions"][np.rint(a["tree_instance"]) == 1]
        n1 = _pieces(t1 - c.world_shift, 0.65)
        k_all = c.split_tree(1, max_gap=0.65)
        return k, after, before, n1, k_all

    (k0, after0, before0, n1, kall0), (k1, after1, _, _, kall1) = \
        in_both_frames(backend, forest_plot, run)
    assert k0 == 3 and after0 == before0                          # back where it started
    assert kall0 == 3 + (n1 - 1)                                  # tree 1 in n1 pieces
    assert (k1, after1, kall1) == (k0, after0, kall0)


def test_label_points_world_regions_pick_and_undo(backend):
    def run(c):
        p = c.positions
        mid = float(np.median(p[:, 2]))
        lo, hi = p.min(0) - 1, p.max(0) + 1
        res = c.label(2, box=(lo, [hi[0], hi[1], mid]), label="Lower half")
        assert "manual_class" in c.columns
        lab = c.column("manual_class")
        np.testing.assert_array_equal(lab == 2, p[:, 2] <= mid)
        # A sphere repaints only class 2 into 3 (the From-class gate).
        center = p[np.argmin(p[:, 2])]
        c.label(3, spheres=[(center, 0.05)], from_classes=[2])
        lab = c.column("manual_class")
        near = np.linalg.norm(p - center, axis=1) <= 0.05
        assert (lab[near] == 3).all() and (lab[~near & (p[:, 2] <= mid)] == 2).all()
        ext = c.label_extent("manual_class", 3)
        assert ext["count"] == int(near.sum())
        np.testing.assert_allclose(ext["min"], p[near].min(0), atol=1e-6)
        clusters = c.unlabeled_clusters()["clusters"]
        assert clusters and clusters[0]["center"][2] > mid
        picked = c.pick_segment(p[-1])
        assert picked["points"] > 0
        c.label(5, region=picked["region"])
        assert (c.column("manual_class") == 5).sum() == picked["points"]
        counts = c.label_counts()
        c.undo_labels(keep=1)                    # back to the first stroke only
        lab = c.column("manual_class")
        assert set(np.unique(lab).tolist()) <= {0, 2}
        return int((lab == 2).sum()), ext["count"], picked["points"], counts

    (n0, e0, k0, _), (n1, e1, k1, _) = in_both_frames(backend, VIEW1, run)
    assert (n0, e0, k0) == (n1, e1, k1)


def test_crowns_meshes_and_the_crown_table(backend, tmp_path):
    def run(c):
        crowns = c.fit_crown("alpha")
        assert isinstance(crowns, dict) and crowns["crowns"]          # still the response dict
        m = crowns.meshes[0]
        return m.vertices.mean(0), len(m.faces), crowns

    (v0, f0, _), (v1, f1, crowns) = in_both_frames(backend, VIEW1, run)
    np.testing.assert_allclose(v1, v0, atol=1e-6)                     # world, either frame
    assert f1 == f0 > 0
    out = crowns.to_csv(tmp_path / "crowns.csv", scan_name="tree view")
    lines = out.read_text().splitlines()
    assert lines[0].startswith("scan_name,tree_instance_id,shape") and len(lines) == 2
    mesh_file = lines[1].split(",")[-1]
    assert mesh_file == "crowns_tree_view_crown.obj" and (tmp_path / mesh_file).exists()


def test_skeleton_exports(backend, tmp_path):
    import json as _json
    with backend.open(E2E_FIXTURES / "tree.xyz") as t:
        sk = t.skeleton(search_radius=0, threshold_filter=5)
    doc = _json.loads(sk.to_json(tmp_path / "s.json").read_text())
    assert doc["metadata"]["nodeCount"] == len(sk.points) == len(doc["nodes"])
    assert doc["metadata"]["edgeCount"] == len(sk.edges)
    assert doc["nodes"][0]["x"] == pytest.approx(sk.points[0, 0])
    ply = sk.to_ply(tmp_path / "s.ply").read_text().splitlines()
    assert ply[2] == f"element vertex {len(sk.points)}" and "end_header" in ply
    obj = sk.to_obj(tmp_path / "s.obj").read_text().splitlines()
    assert sum(ln.startswith("v ") for ln in obj) == len(sk.points)
    assert sum(ln.startswith("l ") for ln in obj) == len(sk.edges)
    tubes = sk.to_obj(tmp_path / "t.obj", tubes=True).read_text().splitlines()
    n_v = sum(ln.startswith("v ") for ln in tubes)
    assert n_v % 12 == 0 and sum(ln.startswith("f ") for ln in tubes) == n_v


def test_dem_layer_rasters_and_stem_details(backend, forest_plot, tmp_path):
    with backend.open(forest_plot) as c:
        c.segment_ground(auto_class_threshold=True)
        dem = c.dem(cell_size=0.5, add_height_column=True)
        assert dem.layers, "the DEM carries no layers"
        layer = sorted(dem.layers)[0]
        a = dem.to_raster(tmp_path / "z.asc")
        b = dem.to_raster(tmp_path / "l.asc", layer=layer)
        assert a.read_text() != b.read_text()
        with pytest.raises(ValueError, match="no layer"):
            dem.to_raster(tmp_path / "x.asc", layer="nonsense")
        stems = c.detect_stems(details=True)
        assert len(stems) == 3 and all(0.05 < s["radius_m"] < 0.5 for s in stems)
        np.testing.assert_allclose([s["position"] for s in stems], c.detect_stems(), atol=1e-9)


def test_ml_models_are_listed_with_their_ids(backend):
    models = backend.ml_models()
    assert models and all("id" in m and "task" in m for m in models)
    wood = backend.ml_models(task=models[0]["task"])
    assert wood and all(m["task"] == models[0]["task"] for m in wood)
    assert any(m.get("is_default") for m in models)
    assert backend.ml_device()["device"] in ("cuda", "mps", "cpu")
    with pytest.raises(pg.PhytographError):
        backend.delete_ml_model(next(m["id"] for m in models if m.get("is_default")))


def test_export_scans_round_trips_e57_ptx_and_the_xml_bundle(backend, tmp_path):
    """E57 and PTX keep the scanner pose; a re-import puts the scanner and the
    points back where they were, shifted or not."""
    from conftest import write_ptx
    ptx = write_ptx(tmp_path / "one.ptx", [((10.0, 20.0, 1.5), None)])
    for shift in (None, LARGE_SHIFT):
        with backend.open(ptx, world_shift=shift) as c:
            scan = pg.Scan.from_cloud(c)
            want = np.sort(c.positions, axis=0)
            for fmt in ("e57", "ptx"):
                files = backend.export_scans([scan], tmp_path / f"{fmt}-{shift is None}",
                                             format=fmt, base_name="out", labels=["s1"])
                assert [f.suffix for f in files] == [f".{fmt}"] and files[0].exists()
                with backend.open(files[0]) as back:
                    np.testing.assert_allclose(back.scanner_origin, [10.0, 20.0, 1.5], atol=1e-3)
                    np.testing.assert_allclose(np.sort(back.positions, axis=0), want, atol=1e-3)
    with backend.open(ptx) as c:
        files = backend.export_scans([pg.Scan.from_cloud(c)], tmp_path / "xml", write_xml=True,
                                     base_name="bundle", labels=["s1"])
        names = sorted(f.name for f in files)
        assert names[0].endswith(".xml") and any(n.endswith(".xyz") for n in names)
        xml = (tmp_path / "xml" / names[0]).read_text()
        assert "<origin>" in xml and "10" in xml.split("<origin>")[1].split("</origin>")[0]


def test_export_writes_class_names_into_las(backend, tmp_path):
    with backend.open(VIEW1) as c:
        c.label(1, box=([-10, -10, -10], [10, 10, 1]))
        out = tmp_path / "labels.las"
        c.export(out, class_palettes={"manual_class": {"classes": [
            {"value": 0, "label": "unlabeled", "color": "#888888"},
            {"value": 1, "label": "trunk", "color": "#8b5a2b"}]}})
        # The LAS classification lookup and Phytograph's palette record name it.
        assert out.read_bytes().count(b"trunk") >= 2


def test_open_mesh_obj_ply_stl_and_axes(backend):
    quad = backend.open_mesh(E2E_FIXTURES / "quad.obj")
    assert len(quad.faces) == 2 and quad.materials and quad.textures and quad.uvs is not None
    ply = backend.open_mesh(E2E_FIXTURES / "cube-mesh.ply")
    stl = backend.open_mesh(E2E_FIXTURES / "cube-mesh-binary.stl")
    assert len(ply.faces) == len(stl.faces) == 12
    np.testing.assert_allclose(np.ptp(stl.vertices, axis=0), np.ptp(ply.vertices, axis=0), rtol=1e-5)
    # A Y-up file (Blender's OBJ default) rotated onto Z up: its +Y becomes +Z.
    yup = backend.open_mesh(E2E_FIXTURES / "tall-block.ply", up="Y", forward="-Z")
    zup = backend.open_mesh(E2E_FIXTURES / "tall-block.ply")
    np.testing.assert_allclose(np.ptp(yup.vertices, axis=0)[2], np.ptp(zup.vertices, axis=0)[1],
                               rtol=1e-6)
    with pytest.raises(ValueError, match="differ"):
        backend.open_mesh(E2E_FIXTURES / "cube-mesh.ply", up="Z", forward="-Z")


def _surface_points(mesh, n, offset, rng):
    """Points spread over a mesh's faces (by area), pushed `offset` m along each
    face's normal."""
    a, b, c = (mesh.vertices[mesh.faces[:, i]] for i in range(3))
    nrm = np.cross(b - a, c - a)
    area = 0.5 * np.linalg.norm(nrm, axis=1)
    f = rng.choice(len(area), size=n, p=area / area.sum())
    u, v = rng.random(n), rng.random(n)
    flip = u + v > 1
    u[flip], v[flip] = 1 - u[flip], 1 - v[flip]
    pts = a[f] + u[:, None] * (b[f] - a[f]) + v[:, None] * (c[f] - a[f])
    return pts + offset * nrm[f] / np.linalg.norm(nrm[f], axis=1)[:, None]


def test_cloud_to_mesh_distance_and_mesh_registration(backend):
    """Points 5 mm off a cube's faces read a 5 mm distance; a moved copy of the
    cube is put back onto the points and onto the unmoved cube. At UTM world
    coordinates too (cloud auto-shifted, mesh in world)."""
    cube = backend.open_mesh(E2E_FIXTURES / "cube-mesh.ply")
    rng = np.random.default_rng(5)
    surf = _surface_points(cube, 20000, 0.005, rng)
    out = []
    for offset in (np.zeros(3), np.array([612345.0, 4271234.0, 85.0])):
        mesh = cube.transformed(np.r_[np.c_[np.eye(3), offset], [[0, 0, 0, 1]]])
        with backend.from_numpy(surf + offset) as c:
            d = c.distance_to(mesh)
            m = np.eye(4)
            m[:3, 3] = [0.03, -0.02, 0.01]
            moved = mesh.transformed(m)
            to_cloud = backend.register_mesh(moved, c)
            to_mesh = backend.register_mesh(moved, mesh)
            out.append((d["mean_distance"],
                        np.abs(moved.transformed(to_cloud.matrix).vertices - mesh.vertices).max(),
                        np.abs(moved.transformed(to_mesh.matrix).vertices - mesh.vertices).max()))
    for mean, e_cloud, e_mesh in out:
        assert mean == pytest.approx(0.005, abs=5e-4)
        assert e_cloud < 0.01 and e_mesh < 1e-3
    assert out[1][0] == pytest.approx(out[0][0], abs=1e-5)


def test_set_column_writes_a_scripts_array_back(backend):
    """A column computed in NumPy lands on the same cloud, row for row, keeps
    its type, and works in filters; a wrong length is refused."""
    with backend.open(E2E_FIXTURES / "lad-leafcube" / "leafcube.xyz",
                      ascii_format="x y z is_miss") as c:
        p = c.positions
        n_rows = c.info()["row_count"]
        assert n_rows > len(p)                                  # misses present
        h = np.round(p[:, 2] - p[:, 2].min(), 9)                # float64 heights
        c.set_column("my_height", h, label="My height")
        np.testing.assert_array_equal(c.column("my_height"), h)
        assert c.column("my_height").dtype == np.float64
        top = (p[:, 2] > np.median(p[:, 2])).astype(np.int32)
        c.set_column("top", top)
        with c.extract(where={"top": [1]}) as upper:
            assert len(upper) == int(top.sum())
        with pytest.raises(pg.PhytographError, match="live points"):
            c.set_column("bad", np.zeros(len(p) - 1))
        with pytest.raises(pg.PhytographError, match="not allowed"):
            c.set_column("classification", top)

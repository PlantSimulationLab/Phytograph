"""The Build QSM workflow from Python, beyond one cloud: fusing scans of one
tree, re-importing a QSM, its mesh exports, and leaves (docs/workflows/build-qsm.md,
add-leaves.md). Against a real backend."""
from __future__ import annotations

import numpy as np
import pytest

from conftest import E2E_FIXTURES, in_both_frames

# Two registered views of one tree (450 points each) and the tree they make
# together; the app's aggregate-QSM E2E (qsm-batch.spec.ts) uses the same pair.
VIEW1 = E2E_FIXTURES / "tree-view1.xyz"
VIEW2 = E2E_FIXTURES / "tree-view2.xyz"
TREE = E2E_FIXTURES / "tree.xyz"


def test_qsm_fuses_scans_of_one_tree(backend):
    """`also=` is the app's "One QSM from all scans": every point of every scan
    is read, and the fused model is the whole tree's, not one view's."""
    with backend.open(VIEW1) as a, backend.open(VIEW2) as b, backend.open(TREE) as tree:
        n_ab = len(a) + len(b)
        one = a.qsm(max_points=None)
        fused = a.qsm(also=[b], max_points=None)
        whole = tree.qsm(max_points=None)
    assert fused.raw["points_read"] == n_ab == 900
    assert len(fused) == len(whole) > len(one)
    assert fused.metrics["tree_height_m"] == pytest.approx(whole.metrics["tree_height_m"], abs=0.01)
    assert fused.metrics["trunk_diameter_mm"] == pytest.approx(
        whole.metrics["trunk_diameter_mm"], rel=0.05)


def test_fusing_scans_reports_world_coordinates(backend):
    def run(a):
        with backend.open(VIEW2, world_shift=a.world_shift.tolist()) as b:
            q = a.qsm(also=[b], max_points=None)
        return np.asarray(q.cylinders[0]["start"]), q.metrics["tree_height_m"], len(q)

    (p0, h0, n0), (p1, h1, n1) = in_both_frames(backend, VIEW1, run)
    np.testing.assert_allclose(p1, p0, atol=0.005)
    assert h1 == pytest.approx(h0, abs=0.005) and n1 == n0


def test_also_refuses_repeating_the_cloud(backend):
    with backend.open(VIEW1) as tree:
        with pytest.raises(ValueError, match="repeats"):
            tree.qsm(also=[tree])
        with pytest.raises(TypeError, match="Cloud objects"):
            tree.qsm(also=["not a cloud"])


def test_a_qsm_round_trips_through_its_csv(backend, tmp_path):
    """File → Export QSM (CSV) and back, as the app does it: the same cylinders,
    shoots and ranks, and the recomputed metrics equal the original ones."""
    with backend.open(TREE) as tree:
        q = tree.qsm(max_points=None)
    path = q.to_treeqsm_csv(tmp_path / "tree_qsm.csv")
    back = backend.open_qsm(path)
    assert len(back) == len(q)
    key = lambda c: (round(c["start"][2], 6), round(c["start"][0], 6))  # noqa: E731
    for c0, c1 in zip(sorted(q.cylinders, key=key), sorted(back.cylinders, key=key)):
        np.testing.assert_allclose(c1["start"], c0["start"], atol=1e-6)
        np.testing.assert_allclose(c1["end"], c0["end"], atol=1e-6)
        assert c1["radius"] == pytest.approx(c0["radius"], abs=1e-9)
    assert sorted(s["rank"] for s in back.shoots) == sorted(s["rank"] for s in q.shoots)
    for k in ("tree_height_m", "total_woody_volume_m3", "trunk_diameter_mm"):
        assert back.metrics[k] == pytest.approx(q.metrics[k], rel=1e-6), k


def test_open_qsm_reads_another_tools_csv(backend):
    """A SimpleForest/TreeQSM-family CSV written elsewhere (the app's import
    fixture)."""
    q = backend.open_qsm(E2E_FIXTURES / "qsm-cylinders.csv")
    assert len(q) > 0 and q.metrics["tree_height_m"] > 0
    with pytest.raises(Exception, match="not found"):
        backend.open_qsm(E2E_FIXTURES / "no-such-qsm.csv")


def test_leaves_on_a_qsm_are_a_textured_mesh_on_its_shoots(backend, tmp_path):
    """Add Leaves as the app does it: phyllotaxis read from the branching, the
    first curated texture, leaves placed on the shoots in world coordinates."""
    assert "AlmondLeaf.png" in backend.leaf_textures()
    assert "AppleBark.jpg" in backend.bark_textures()
    with backend.open(TREE) as tree:
        q = tree.qsm(max_points=None)
    ph = q.phyllotaxis()
    assert ph["pattern"] in ("opposite", "spiral", "decussate", "alternate")
    assert 0.0 <= ph["confidence"] <= 1.0

    leaves = q.add_leaves(leaf_spacing=0.05, leaf_size_m=0.06)
    n = leaves.raw["leaf_count"]
    assert n > 10 and len(leaves.faces) == leaves.raw["triangle_count"] > 0
    assert leaves.uvs is not None and leaves.uvs.shape == (len(leaves.vertices), 2)
    assert [m.texture for m in leaves.materials] == ["AlmondLeaf.png"]
    assert leaves.materials[0].has_alpha
    assert (leaves.face_materials == 0).all()
    assert leaves.textures["AlmondLeaf.png"][:8] == b"\x89PNG\r\n\x1a\n"
    # On the tree: within a leaf length of the wood's bounding box.
    ends = np.array([c[k] for c in q.cylinders for k in ("start", "end")])
    lo, hi = ends.min(0) - 0.07, ends.max(0) + 0.07
    assert ((leaves.vertices >= lo) & (leaves.vertices <= hi)).all()

    # Denser spacing places more leaves; an explicit phyllotaxis is used as given.
    denser = q.add_leaves(leaf_spacing=0.025, leaf_size_m=0.06, phyllotaxis_deg=90,
                          leaves_per_node=2)
    assert denser.raw["leaf_count"] > n

    obj = leaves.to_obj(tmp_path / "leaves.obj")
    text = obj.read_text()
    assert "mtllib leaves.mtl" in text and "usemtl " in text and "\nvt " in text
    mtl = (tmp_path / "leaves.mtl").read_text()
    assert "map_Kd AlmondLeaf.png" in mtl and "map_d AlmondLeaf.png" in mtl
    assert (tmp_path / "AlmondLeaf.png").read_bytes() == leaves.textures["AlmondLeaf.png"]
    faces = [ln for ln in text.splitlines() if ln.startswith("f ")]
    assert len(faces) == len(leaves.faces) and faces[0].count("/") == 6   # v/vt/vn


def test_add_leaves_rejects_a_misspelled_keyword(backend):
    with backend.open(TREE) as tree:
        q = tree.qsm(max_points=None)
    with pytest.raises(TypeError, match="leaf_spacing"):
        q.add_leaves(leaf_spaceing=0.1)


def test_a_leafy_textured_qsm_exports_as_the_app_bundles_it(backend, tmp_path):
    """File → Export QSM → OBJ in Texture mode with leaves: the tube mesh, the
    built-in bark the app defaults to, and the leaves with their own cutout
    material, all referenced from one .mtl."""
    with backend.open(TREE) as tree:
        q = tree.qsm(max_points=None)
    leaves = q.add_leaves(leaf_size_m=0.06)
    obj = q.to_obj(tmp_path / "tree.obj", color_mode="texture", leaves=leaves)
    names = sorted(p.name for p in tmp_path.iterdir())
    assert names[:3] == ["tree.mtl", "tree.obj", "tree_bark.jpg"]
    leaf_images = [n for n in names if n.endswith(".png")]
    assert len(leaf_images) == 1 and leaf_images[0].startswith("tree_")
    text = obj.read_text()
    shoots = [ln for ln in text.splitlines() if ln.startswith("o shoot_")]
    assert len(shoots) == len({c["shoot_id"] for c in q.cylinders})
    assert text.count("\no leaves\n") == 1
    mtl = (tmp_path / "tree.mtl").read_text()
    assert "map_Kd tree_bark.jpg" in mtl and f"map_d {leaf_images[0]}" in mtl
    assert (tmp_path / "tree_bark.jpg").read_bytes()[:3] == b"\xff\xd8\xff"
    # Every vertex the tube mesh writes sits within a radius of its cylinders.
    v = np.array([[float(t) for t in ln.split()[1:]] for ln in text.splitlines()
                  if ln.startswith("v ")])
    ends = np.array([c[k] for c in q.cylinders for k in ("start", "end")])
    lo, hi = ends.min(0) - 0.1, ends.max(0) + 0.1
    assert ((v >= lo) & (v <= hi)).all()
    ply = q.to_ply(tmp_path / "tree.ply")
    assert "property uchar branch_order" in ply.read_text()

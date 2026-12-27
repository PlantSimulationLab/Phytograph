"""Row ids in session octrees, and columns shown by row lookup ("overlay").

Every session octree carries each point's session row (`_OCTREE_ROW_ATTRS`), so
a tool that only ADDS a column — ground and wood/leaf segmentation — no longer
rebuilds the octree to show it: the renderer looks each tile point's value up
in the session column (`/column/{slug}`). These tests pin the backend half:

  * the row ids decode to exactly the session rows of the octree's points,
    every hit once, also after a compacting bake renumbers the rows;
  * segmentation registers the column as an overlay and converts nothing;
  * the column endpoint serves the values in row order, guarded by a token;
  * any later rebuild bakes the column in and drops it from the overlay;
  * a split can draw its children from an overlay column, converting nothing.
"""
import json
from pathlib import Path

import numpy as np
import pytest

import main
from tests.binframe import decode_streamed_json


def _converter_available() -> bool:
    try:
        main._resolve_potree_converter_path()
        return True
    except Exception:
        return False


pytestmark = pytest.mark.skipif(
    not _converter_available(),
    reason="PotreeConverter binary not found; build it via npm run build:potree-converter",
)


@pytest.fixture
def cache_root(tmp_path, monkeypatch) -> Path:
    root = tmp_path / "octree_cache"
    monkeypatch.setenv("PHYTOGRAPH_OCTREE_CACHE_ROOT", str(root))
    return root


@pytest.fixture
def ground_scene(tmp_path) -> Path:
    """A flat 30x30 ground grid plus a raised blob: CSF separates them."""
    rows = [f"{i * 0.05:.4f} {j * 0.05:.4f} 0.0" for i in range(30) for j in range(30)]
    rows += [f"{0.5 + i * 0.01:.4f} 0.5 {0.3 + i * 0.01:.4f}" for i in range(40)]
    f = tmp_path / "ground.xyz"
    f.write_text("\n".join(rows) + "\n")
    return f


def _create(client, path) -> dict:
    return decode_streamed_json(client.post(
        "/api/cloud/session/create", json={"source_path": str(path), "ascii_format": "x y z"},
    ).content)


def _octree_rows(cache_root: Path, cid: str):
    """(rows, positions) of every point stored in an octree, decoded from octree.bin."""
    md = json.loads((cache_root / cid / "metadata.json").read_text())
    off, layout = 0, {}
    for a in md["attributes"]:
        layout[a["name"]] = (off, a["size"])
        off += a["size"]
    raw = np.fromfile(cache_root / cid / "octree.bin", dtype=np.uint8)
    rec = raw[: (raw.size // off) * off].reshape(-1, off)

    def u16(name):
        o, _ = layout[name]
        return rec[:, o:o + 2].copy().view("<u2").ravel().astype(np.int64)

    rows = u16("__row_hi") * 65536 + u16("__row_lo")
    pos = rec[:, 0:12].copy().view("<i4").reshape(-1, 3) * np.array(md["scale"]) + np.array(md["offset"])
    return rows, pos


def test_octree_row_ids_name_each_point_s_session_row(client, cache_root, ground_scene):
    created = _create(client, ground_scene)
    sess = main._cloud_sessions[created["session_id"]]
    rows, pos = _octree_rows(cache_root, created["cache_id"])
    # Every row exactly once, and each stored point IS that row's point (to the
    # octree's 1 mm quantization).
    assert np.array_equal(np.sort(rows), np.arange(len(sess.positions)))
    assert np.abs(pos - np.asarray(sess.positions)[rows]).max() < 2e-3
    # An index, not a field: no attribute list offers it.
    assert not {a["name"] for a in created["attributes"]} & set(main._OCTREE_ROW_ATTRS)
    assert created["row_ids"] is True


def test_a_compacting_bake_writes_the_rows_after_compaction(client, cache_root, ground_scene):
    sid = _create(client, ground_scene)["session_id"]
    res = client.post(f"/api/cloud/session/{sid}/delete_region", json={"region": {
        "kind": "box", "min": [-1, -1, -1], "max": [0.52, 2, 2], "invert": False}})
    assert res.status_code == 200, res.text
    baked = decode_streamed_json(client.post(f"/api/cloud/session/{sid}/bake").content)
    sess = main._cloud_sessions[sid]
    assert not sess.deleted.any()
    rows, pos = _octree_rows(cache_root, baked["cache_id"])
    assert np.array_equal(np.sort(rows), np.arange(len(sess.positions)))
    assert np.abs(pos - np.asarray(sess.positions)[rows]).max() < 2e-3


def _count_conversions(monkeypatch) -> list:
    calls: list = []
    orig = main._run_potree_converter
    monkeypatch.setattr(main, "_run_potree_converter",
                        lambda *a, **k: (calls.append(1), orig(*a, **k))[1])
    return calls


def test_ground_segmentation_shows_its_column_without_a_rebuild(
        client, cache_root, ground_scene, monkeypatch):
    created = _create(client, ground_scene)
    sid, cid = created["session_id"], created["cache_id"]
    conversions = _count_conversions(monkeypatch)

    res = client.post(f"/api/cloud/session/{sid}/segment_ground", json={"cloth_resolution": 0.1})
    assert res.status_code == 200, res.text
    body = res.json()
    assert conversions == []
    # The same octree, still current, now with the column as an overlay.
    assert body["cache_id"] == cid and body["octree_stale"] is False
    sess = main._cloud_sessions[sid]
    assert sess.octree_cache_id == cid
    [ov] = body["overlay_columns"]
    assert ov["slug"] == "ground_class" and ov["session_id"] == sid
    assert ov["token"] == sess.column_tokens["ground_class"]
    assert (ov["min"], ov["max"]) == (1.0, 2.0)

    # The values, in session row order, in the column's own (1-byte) type.
    col = client.get(f"/api/cloud/session/{sid}/column/ground_class", params={"token": ov["token"]})
    assert col.status_code == 200, col.text
    assert col.headers["X-Column-Dtype"] == "uint8"
    vals = np.frombuffer(col.content, dtype="<u1")
    assert np.array_equal(vals, np.asarray(sess.extras["ground_class"]))
    # Each tile point's value is the session column at its row: the lookup the
    # renderer does. Ground points (z = 0) read ground, the blob reads plant.
    rows, pos = _octree_rows(cache_root, cid)
    looked_up = vals[rows]
    assert set(looked_up[pos[:, 2] < 0.01].tolist()) == {main.GROUND_CLASS_GROUND}
    assert set(looked_up[pos[:, 2] > 0.25].tolist()) == {2}

    # A rerun replaces the column: the old token now says so.
    client.post(f"/api/cloud/session/{sid}/segment_ground", json={"cloth_resolution": 0.1})
    stale = client.get(f"/api/cloud/session/{sid}/column/ground_class", params={"token": ov["token"]})
    assert stale.status_code == 409
    assert client.get(f"/api/cloud/session/{sid}/column/nope").status_code == 404


def test_a_rebuild_bakes_the_overlay_column_in(client, cache_root, ground_scene):
    sid = _create(client, ground_scene)["session_id"]
    client.post(f"/api/cloud/session/{sid}/segment_ground", json={"cloth_resolution": 0.1})
    assert set(main._cloud_sessions[sid].overlay_columns) == {"ground_class"}
    out = decode_streamed_json(client.post(f"/api/cloud/session/{sid}/rebuild_octree", json={}).content)
    assert "ground_class" in {a["name"] for a in out["attributes"]}
    assert out["overlay_columns"] == []
    assert main._cloud_sessions[sid].overlay_columns == {}


def test_an_octree_without_row_ids_still_rebuilds(client, cache_root, ground_scene, monkeypatch):
    """An octree built before row ids existed (a cache or project from an older
    version) cannot show a column by lookup, so the tool rebuilds as before."""
    created = _create(client, ground_scene)
    sid = created["session_id"]
    monkeypatch.setattr(main, "_octree_has_row_ids", lambda root, cid: False)
    body = client.post(f"/api/cloud/session/{sid}/segment_ground",
                       json={"cloth_resolution": 0.1}).json()
    assert body["cache_id"] != created["cache_id"]
    assert "ground_class" in {a["name"] for a in body["attributes"]}
    assert body["overlay_columns"] == []


def test_a_split_draws_its_children_from_an_overlay_column_converting_nothing(
        client, cache_root, ground_scene, monkeypatch):
    created = _create(client, ground_scene)
    sid, cid = created["session_id"], created["cache_id"]
    client.post(f"/api/cloud/session/{sid}/segment_ground",
                json={"cloth_resolution": 0.1, "defer_octree": True})
    conversions = _count_conversions(monkeypatch)
    body = decode_streamed_json(client.post(
        f"/api/cloud/session/{sid}/extract_by_column",
        json={"slug": "ground_class", "include_misses": True,
              "rebuild_parent": True, "build_children": False}).content)
    assert conversions == []
    assert body["parent"]["cache_id"] == cid
    sess = main._cloud_sessions[sid]
    ground = int((np.asarray(sess.extras["ground_class"]) == 1).sum())
    assert [c["point_count"] for c in body["children"]] == [ground, len(sess.positions) - ground]
    for c in body["children"]:
        assert c["drawn_from_parent"] is True and c["cache_id"] == cid
        # The mask looks the class up in the PARENT's session: tile rows are
        # the parent's rows, not the child's.
        [ov] = c["overlay_columns"]
        assert ov["session_id"] == sid and ov["slug"] == "ground_class"


# ---- every tool that only adds a column ----------------------------------- #
#
# Each was a full PotreeConverter run just so the renderer could see one new
# column. Each now goes through `_show_new_columns`: the same octree back, the
# column in `overlay_columns`, its values servable by row.

def _assert_shown_by_row(client, sid, cid, body, slugs, conversions):
    assert conversions == [], f"{slugs} rebuilt the octree"
    assert body["cache_id"] == cid
    shown = {o["slug"]: o for o in body["overlay_columns"]}
    sess = main._cloud_sessions[sid]
    for slug in slugs:
        assert slug in shown, (slug, list(shown))
        col = client.get(f"/api/cloud/session/{sid}/column/{slug}",
                         params={"token": shown[slug]["token"]})
        assert col.status_code == 200, col.text
        vals = np.frombuffer(col.content, dtype=np.dtype(col.headers["X-Column-Dtype"]).newbyteorder("<"))
        assert np.array_equal(vals, np.asarray(sess.extras[slug]))


def test_height_above_ground_is_shown_without_a_rebuild(client, cache_root, ground_scene, monkeypatch):
    from tests.binframe import decode_bin_frame
    created = _create(client, ground_scene)
    sid, cid = created["session_id"], created["cache_id"]
    client.post(f"/api/cloud/session/{sid}/segment_ground", json={"cloth_resolution": 0.1})
    conversions = _count_conversions(monkeypatch)
    res = client.post(f"/api/cloud/session/{sid}/dem", json={
        "surface_type": "dtm", "auto_segment_ground": False, "cell_size": 0.1,
        "method": "tin", "add_height_column": True})
    assert res.status_code == 200, res.text
    meta, _ = decode_bin_frame(res.content)
    assert meta.get("success", True), meta
    _assert_shown_by_row(client, sid, cid, meta, ["height_above_ground"], conversions)
    hag = np.asarray(main._cloud_sessions[sid].extras["height_above_ground"])
    assert np.abs(hag[:900]).max() < 0.05 and hag[900:].max() > 0.25   # ground flat, blob raised


def test_tree_segmentation_is_shown_without_a_rebuild(client, cache_root, ground_scene, monkeypatch):
    created = _create(client, ground_scene)
    sid, cid = created["session_id"], created["cache_id"]
    conversions = _count_conversions(monkeypatch)
    res = client.post(f"/api/cloud/session/{sid}/segment_trees",
                      json={"method": "chm", "chm_crown_scale": 0.2})
    assert res.status_code == 200, res.text
    _assert_shown_by_row(client, sid, cid, res.json(), ["tree_instance"], conversions)


def test_a_computed_field_is_shown_without_a_rebuild(client, cache_root, ground_scene, monkeypatch):
    created = _create(client, ground_scene)
    sid, cid = created["session_id"], created["cache_id"]
    conversions = _count_conversions(monkeypatch)
    res = client.post(f"/api/cloud/session/{sid}/scalar_fields/compute", json={
        "expression": "z * 2", "slug": "z2", "acknowledge_cost": True})
    assert res.status_code == 200, res.text
    body = res.json()
    assert "octree_deferred" not in body
    _assert_shown_by_row(client, sid, cid, body, ["z2"], conversions)
    sess = main._cloud_sessions[sid]
    assert np.allclose(np.asarray(sess.extras["z2"]), 2 * np.asarray(sess.positions)[:, 2], atol=1e-5)


def test_managing_an_overlay_field_needs_no_rebuild(client, cache_root, ground_scene, monkeypatch):
    created = _create(client, ground_scene)
    sid, cid = created["session_id"], created["cache_id"]
    client.post(f"/api/cloud/session/{sid}/scalar_fields/compute", json={
        "expression": "z * 2", "slug": "z2", "acknowledge_cost": True})
    sess = main._cloud_sessions[sid]
    token = sess.column_tokens["z2"]
    conversions = _count_conversions(monkeypatch)

    def manage(**body):
        res = client.post(f"/api/cloud/session/{sid}/scalar_fields/manage", json=body)
        assert res.status_code == 200, res.text
        return res.json()

    # Duplicate: a new column, shown by row.
    dup = manage(action="duplicate", slug="z2", new_slug="z2b")
    _assert_shown_by_row(client, sid, cid, dup, ["z2", "z2b"], conversions)
    # Rename: same values under a new name, so the token travels with it.
    ren = manage(action="rename", slug="z2", new_slug="twice_z")
    assert {o["slug"] for o in ren["overlay_columns"]} == {"twice_z", "z2b"}
    assert sess.column_tokens["twice_z"] == token and "z2" not in sess.column_tokens
    # Delete: dropped from the overlay; nothing in the octree to hide.
    gone = manage(action="delete", slug="twice_z")
    assert {o["slug"] for o in gone["overlay_columns"]} == {"z2b"}
    assert conversions == [] and gone["cache_id"] == cid


def test_committing_labels_needs_no_rebuild(client, cache_root, ground_scene, monkeypatch):
    created = _create(client, ground_scene)
    sid, cid = created["session_id"], created["cache_id"]
    slug = main.MANUAL_CLASS_SLUG
    res = client.post(f"/api/cloud/session/{sid}/label_region", json={"strokes": [{
        "region": {"kind": "box", "min": [-1, -1, 0.2], "max": [2, 2, 2], "invert": False},
        "to_class": 3, "stroke_id": "s1"}]})
    assert res.status_code == 200, res.text
    sess = main._cloud_sessions[sid]
    before = sess.column_tokens.get(slug)
    conversions = _count_conversions(monkeypatch)
    body = decode_streamed_json(client.post(f"/api/cloud/session/{sid}/commit_labels",
                                            json={"slug": slug}).content)
    _assert_shown_by_row(client, sid, cid, body, [slug], conversions)
    # Strokes write in place; the commit is what tells a reader to refetch.
    assert sess.column_tokens[slug] != before
    labels = np.asarray(sess.extras[slug])
    assert set(labels[900:].tolist()) == {3}


# ---- normals: too big to fetch whole, fetched per tile -------------------- #

def test_normals_are_shown_without_a_rebuild_and_fetched_per_tile(
        client, cache_root, ground_scene, monkeypatch):
    """Five float32 columns: 915 MB on the 45.7 M-point scan, which no renderer
    can hold, so a column past `_overlay_whole_max_bytes` is marked `tile` and
    served by row (`/column_rows`) for each tile as it loads. Pinned with the
    threshold lowered so this fixture's columns count as big."""
    monkeypatch.setenv("PHYTOGRAPH_OVERLAY_WHOLE_MAX_MB", "0.001")
    created = _create(client, ground_scene)
    sid, cid = created["session_id"], created["cache_id"]
    conversions = _count_conversions(monkeypatch)
    res = client.post(f"/api/cloud/session/{sid}/compute_normals",
                      json={"k": 8, "orientation": "origin", "acknowledge_cost": True})
    assert res.status_code == 200, res.text
    body = res.json()
    assert conversions == [] and body["cache_id"] == cid
    slugs = ["nx", "ny", "nz", "curvature", "verticality"]
    shown = {o["slug"]: o for o in body["overlay_columns"]}
    assert set(shown) == set(slugs)
    assert all(o["fetch"] == "tile" for o in shown.values())

    # One tile's rows, as its __row_lo/__row_hi decode: every column at once.
    rows, _pos = _octree_rows(cache_root, cid)
    tile = rows[:137].astype("<u4")
    sess = main._cloud_sessions[sid]
    out = client.post(f"/api/cloud/session/{sid}/column_rows",
                      params={"slugs": ",".join(slugs),
                              "tokens": ",".join(shown[s]["token"] for s in slugs)},
                      content=tile.tobytes(),
                      headers={"Content-Type": "application/octet-stream"})
    assert out.status_code == 200, out.text
    vals = np.frombuffer(out.content, dtype="<f4").reshape(len(slugs), tile.size)
    for i, slug in enumerate(slugs):
        assert np.array_equal(vals[i], np.asarray(sess.extras[slug], dtype=np.float32)[tile])
    # Unit normals, as a sanity check on what was served.
    assert np.allclose(np.linalg.norm(vals[:3], axis=0), 1.0, atol=1e-4)

    # A stale token, an unknown column and a row past the end are refused.
    def rows_req(slug_list, toks, body_rows):
        return client.post(f"/api/cloud/session/{sid}/column_rows",
                           params={"slugs": ",".join(slug_list), "tokens": ",".join(toks)},
                           content=np.asarray(body_rows, dtype="<u4").tobytes())
    assert rows_req(["nx"], ["stale"], [0]).status_code == 409
    assert rows_req(["nope"], ["x"], [0]).status_code == 404
    assert rows_req(["nx"], [shown["nx"]["token"]], [len(sess.positions)]).status_code == 400


def test_a_small_column_is_still_fetched_whole(client, cache_root, ground_scene):
    sid = _create(client, ground_scene)["session_id"]
    body = client.post(f"/api/cloud/session/{sid}/segment_ground",
                       json={"cloth_resolution": 0.1}).json()
    [ov] = body["overlay_columns"]
    assert ov["fetch"] == "whole"


def test_applying_deletions_to_a_split_parent_retires_its_children_s_lookups(
        client, cache_root, ground_scene):
    """The children are drawn from the parent's octree, looking their class up in the
    parent's column by row number. Applying the parent's deletions renumbers its rows
    but kept the column's token, so once a reopened project fetched it again each
    child was drawn from other points: half plants in the ground cloud."""
    sid = _create(client, ground_scene)["session_id"]
    seg = decode_streamed_json(client.post(f"/api/cloud/session/{sid}/segment_ground", json={
        "cloth_resolution": 0.1, "class_threshold": 0.05}).content)
    split = decode_streamed_json(client.post(f"/api/cloud/session/{sid}/extract_by_column", json={
        "slug": "ground_class", "exclude_values": [], "build_children": False}).content)
    child = split["children"][0]
    ref, = [c for c in child["overlay_columns"] if c["slug"] == "ground_class"]
    assert child["drawn_from_parent"] and ref["session_id"] == sid

    def fetch(token):
        whole = client.get(f"/api/cloud/session/{sid}/column/ground_class", params={"token": token})
        rows = client.post(f"/api/cloud/session/{sid}/column_rows", content=np.array(
            [0, 1, 2], "<u4").tobytes(), params={"slugs": "ground_class", "tokens": token})
        return whole.status_code, rows.status_code

    assert fetch(ref["token"]) == (200, 200)
    # Nothing deleted: the rows stay where they are, and so does the token.
    decode_streamed_json(client.post(f"/api/cloud/session/{sid}/bake").content)
    assert main._cloud_sessions[sid].column_tokens["ground_class"] == ref["token"]

    before = np.array(main._cloud_sessions[sid].extras["ground_class"])
    x = np.median(main._cloud_sessions[sid].positions[:, 0])
    client.post(f"/api/cloud/session/{sid}/delete_region", json={"region": {
        "kind": "box", "min": [-1e6, -1e6, -1e6], "max": [float(x), 1e6, 1e6]}})
    decode_streamed_json(client.post(f"/api/cloud/session/{sid}/bake").content)
    after = main._cloud_sessions[sid]
    assert 0 < len(after.positions) < len(before)
    assert not np.array_equal(after.extras["ground_class"], before[:len(after.positions)])
    assert fetch(ref["token"]) == (409, 409)
    # The parent's own display still resolves its columns.
    assert client.get(f"/api/cloud/session/{sid}/column/ground_class",
                      params={"token": after.column_tokens["ground_class"]}).status_code == 200
    assert all(after.column_tokens[s] == t for s, t in after.overlay_columns.items())

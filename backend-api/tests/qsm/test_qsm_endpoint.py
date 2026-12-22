"""Phase F: /api/qsm/build endpoint integration test.

Drives the REAL FastAPI app (via the session `client` TestClient -- no mocks) with
a deterministic synthetic cloud sampled from a known tree, and asserts CONCRETE
correctness on the response: schema-valid cylinders + shoots, exactly one rank-0
trunk shoot, ranks present, parent links consistent, and metrics in plausible
ranges that track the known geometry. Per CLAUDE.md this exercises the live
backend end-to-end (the same code path a packaged build runs).
"""

from __future__ import annotations

import json
import struct

import numpy as np
import pytest

from qsm.validation.synthetic import sample_cloud, simple_tree


def _decode_qsm_response(content: bytes) -> dict:
    """/api/qsm/build streams per-stage PHP1 progress markers ahead of the JSON
    result (so the renderer can show a progress bar). Mirror the renderer's
    parseProgressMarkers: skip leading `PHP1<uint32 len><payload>` markers and any
    4-byte whitespace keepalives, then JSON-parse whatever remains."""
    off = 0
    n = len(content)
    while off < n:
        if content[off:off + 4] == b"PHP1":
            (length,) = struct.unpack_from("<I", content, off + 4)
            off += 8 + length
        elif content[off:off + 4] == b"    ":  # whitespace keepalive
            off += 4
        else:
            break
    return json.loads(content[off:].decode("utf-8"))


def build_qsm(client, payload: dict) -> dict:
    """POST /api/qsm/build and return the decoded result dict, draining the
    streamed progress markers. Use everywhere instead of `.post(...).json()`."""
    resp = client.post("/api/qsm/build", json=payload)
    assert resp.status_code == 200
    return _decode_qsm_response(resp.content)


@pytest.fixture(scope="module")
def cloud_points() -> list[list[float]]:
    """A dense, low-noise cloud sampled from the known simple_tree. Committable
    (generated in-process, deterministic seed), and exercises the real pipeline."""
    gt = simple_tree()
    cloud = sample_cloud(gt, seed=7, points_per_m2=12000, noise_sigma=0.0006)
    return cloud.tolist()


def test_build_qsm_returns_valid_schema(client, cloud_points):
    body = build_qsm(client, {"points": cloud_points})
    assert body["success"] is True, body.get("error")
    assert body["n_cylinders"] > 0
    assert body["n_shoots"] > 0
    assert body["points_used"] == len(cloud_points)
    assert len(body["cylinders"]) == body["n_cylinders"]
    assert len(body["shoots"]) == body["n_shoots"]


def test_build_qsm_headline_shoot_rank(client, cloud_points):
    """The headline feature: continuous shoots classified by rank. Exactly one
    rank-0 (trunk) shoot, at least one rank-1 (scaffold), and every cylinder
    carries a rank/shoot id."""
    body = build_qsm(client, {"points": cloud_points})
    shoots = body["shoots"]
    rank0 = [s for s in shoots if s["rank"] == 0]
    assert len(rank0) == 1, f"expected one trunk shoot, got {len(rank0)}"
    assert any(s["rank"] == 1 for s in shoots), "no scaffold (rank-1) shoot"
    for c in body["cylinders"]:
        assert c["rank"] >= 0
        assert c["shoot_id"] >= 0


@pytest.fixture(scope="module")
def headed_cloud() -> list[list[float]]:
    """A cloud of the HEADED tree (short determinate trunk -> codominant
    scaffolds), for the axis-termination behavior."""
    from qsm.validation.synthetic import headed_tree

    gt = headed_tree(n_scaffolds=3)
    return sample_cloud(gt, seed=13, points_per_m2=12000, noise_sigma=0.0006).tolist()


def test_axis_termination_ends_the_trunk_at_the_head(client, headed_cloud):
    """END-TO-END through the real endpoint: on a headed tree the rank-0 shoot
    must STOP at the head rather than being traced up one scaffold.

    Asserted as a comparison against the same endpoint with axis_termination
    off, so it measures the feature rather than a fixture constant.
    """
    off = build_qsm(client, {"points": headed_cloud, "axis_termination": False})
    on = build_qsm(client, {"points": headed_cloud, "axis_termination": True})
    assert off["success"] and on["success"]

    def rank0_top(body):
        return max(c["end"][2] for c in body["cylinders"] if c["rank"] == 0)

    assert rank0_top(on) < rank0_top(off) - 0.3, (
        f"rank-0 top {rank0_top(on):.2f} should be well below the un-terminated "
        f"{rank0_top(off):.2f} -- the trunk should end at the head"
    )
    assert len([s for s in on["shoots"] if s["rank"] == 0]) == 1
    assert len([s for s in on["shoots"] if s["rank"] == 1]) >= 2, (
        "both arms of the head should become rank-1 scaffolds"
    )


def test_fork_symmetry_knob_changes_the_result(client, headed_cloud):
    """The exposed control must actually move the ANSWER -- a fully-wired knob
    read by nothing has shipped in this repo before, so assert on the result and
    not merely that the field is accepted.

    Note the bar has to exceed 1.0 to be unreachable: this fixture's reconstructed
    head is very nearly symmetric (r2/r1 > 0.99), which is the point of the
    fixture. A 0.99 bar still terminates it.
    """
    strict = build_qsm(client, {"points": headed_cloud, "fork_symmetry": 1.5})
    default = build_qsm(client, {"points": headed_cloud})
    top_strict = max(c["end"][2] for c in strict["cylinders"] if c["rank"] == 0)
    top_default = max(c["end"][2] for c in default["cylinders"] if c["rank"] == 0)
    assert top_strict > top_default + 0.3, (
        f"fork_symmetry had no effect: {top_strict:.2f} vs {top_default:.2f}"
    )


def test_build_qsm_reports_the_inferred_radius_by_volume(client, cloud_points):
    """Which radii the points measured is on every cylinder, and the share the
    taper model supplied comes back by cylinder count, by volume and per rank,
    consistent with those flags; on this well-scanned tree the trunk's radius
    is measured, not a guess."""
    body = build_qsm(client, {"points": cloud_points})
    cyls = body["cylinders"]
    assert all(isinstance(c["radius_measured"], bool) for c in cyls)
    vol = np.array([np.pi * c["radius"] ** 2 * np.linalg.norm(np.subtract(c["end"], c["start"]))
                    for c in cyls])
    inferred = np.array([not c["radius_measured"] for c in cyls])
    assert body["radius_inferred_fraction"] == pytest.approx(inferred.mean())
    assert body["radius_inferred_volume_fraction"] == pytest.approx(vol[inferred].sum() / vol.sum())
    ranks = {r["rank"]: r for r in body["radius_inferred_by_rank"]}
    assert sum(r["cylinders"] for r in ranks.values()) == len(cyls)
    assert sum(r["volume_fraction"] for r in ranks.values()) == pytest.approx(1.0)
    assert ranks[0]["inferred_volume_fraction"] < 0.5


def test_build_qsm_reports_how_much_the_volume_rests_on_the_twig_radius(client, cloud_points):
    """The change in total volume at half and at double the twig radius comes back
    with every build. It is the same pipeline with only the twig radius changed,
    so builds at half and at twice the twig radius must read the reported
    changes. No sign is promised: a smaller twig radius steepens the taper
    between anchors, so wood base-ward of them thickens while the twigs thin.
    On this well-scanned tree the anchors hold the taper, so either change moves
    the volume well under the 10% at which qsm.twig_radius speaks up."""
    body = build_qsm(client, {"points": cloud_points, "twig_radius_mm": 3.0})
    v = body["metrics"]["total_woody_volume_m3"]
    for twig, key in ((1.5, "twig_volume_change_half"), (6.0, "twig_volume_change_double")):
        other = build_qsm(client, {"points": cloud_points, "twig_radius_mm": twig})
        assert other["metrics"]["total_woody_volume_m3"] / v - 1.0 == pytest.approx(body[key], abs=1e-9)
    assert abs(body["twig_volume_change_half"]) < 0.05
    assert abs(body["twig_volume_change_double"]) < 0.05


def test_build_qsm_topology_consistent(client, cloud_points):
    """Parent links are valid: exactly one root cylinder (parent -1), and every
    other parent_id references an existing cylinder."""
    body = build_qsm(client, {"points": cloud_points})
    ids = {c["cyl_id"] for c in body["cylinders"]}
    roots = [c for c in body["cylinders"] if c["parent_id"] == -1]
    assert len(roots) == 1, f"expected one root cylinder, got {len(roots)}"
    for c in body["cylinders"]:
        if c["parent_id"] != -1:
            assert c["parent_id"] in ids
    assert sum(s["parent_shoot_id"] == -1 for s in body["shoots"]) == 1
    # One clean trunk: nothing joined at the base, nothing left out.
    assert body["basal_stems_joined"] == 0
    assert body["fragments_dropped"] == 0 and body["fragment_points_dropped"] == 0


def test_build_qsm_metrics_plausible(client, cloud_points):
    """Metrics track the known simple_tree geometry: trunk ~100mm diameter, height
    ~2 m, positive woody volume split into stem + branch, ~3 scaffolds."""
    body = build_qsm(client, {"points": cloud_points})
    m = body["metrics"]
    assert m is not None
    assert 70.0 < m["trunk_diameter_mm"] < 120.0, m["trunk_diameter_mm"]
    assert 1.5 < m["tree_height_m"] < 3.5, m["tree_height_m"]
    assert m["total_woody_volume_m3"] > 0
    assert m["stem_volume_m3"] > 0 and m["branch_volume_m3"] > 0
    assert m["total_woody_volume_m3"] == pytest.approx(
        m["stem_volume_m3"] + m["branch_volume_m3"], rel=1e-6
    )
    # 3 true scaffolds; allow +-1 for the whorl over-extension edge case.
    assert abs(m["n_scaffolds"] - 3) <= 1, m["n_scaffolds"]
    # Per-rank diameters present and tapering.
    by_rank = {pr["rank"]: pr for pr in m["per_rank"]}
    assert by_rank[0]["mean_diameter_mm"] > by_rank[1]["mean_diameter_mm"]
    # Box-counting dimension of a branched tree: more than a stick, less than
    # a surface, fitted over at least the minimum number of octaves.
    f = m["fractal"]
    assert f is not None
    assert 1.0 < f["dimension"] < 2.0, f["dimension"]
    assert 0.9 < f["r_squared"] <= 1.0, f["r_squared"]
    assert f["local_slope_min"] <= f["dimension"] <= f["local_slope_max"]
    assert len(f["box_sizes_m"]) == len(f["box_counts"]) >= 4


def test_build_qsm_radii_corrected_and_quality_populated(client, cloud_points):
    """Cylinders carry fitted radii + SurfCov (Phase D/E ran): radii are in a
    sane range and most cylinders report a coverage value."""
    body = build_qsm(client, {"points": cloud_points})
    radii = [c["radius"] for c in body["cylinders"]]
    assert all(0.0005 < r < 0.2 for r in radii), (min(radii), max(radii))
    with_cov = [c for c in body["cylinders"] if c["surf_cov"] is not None]
    assert len(with_cov) > 0.5 * len(body["cylinders"])
    assert all(0.0 <= c["surf_cov"] <= 1.0 for c in with_cov)


def _write_xyz(path, pts) -> str:
    """Write an [N,3] array to a plain XYZ file and return its path."""
    arr = np.asarray(pts, dtype=np.float64)
    np.savetxt(path, arr, fmt="%.6f")
    return str(path)


def test_build_qsm_aggregate_sources_fuses_one_tree(client, cloud_points, tmp_path, make_file_session):
    """Aggregate mode: two file `sources` (two halves of ONE tree, the multi-view
    case) fuse into a SINGLE QSM whose points_used equals the combined count and
    whose structure matches a single-cloud build (one trunk, scaffolds present).

    This exercises the `sources` server-side read+concatenate path that octree
    clouds depend on (their display points are empty client-side)."""
    pts = np.asarray(cloud_points, dtype=np.float64)
    half = len(pts) // 2
    a = _write_xyz(tmp_path / "view_a.xyz", pts[:half])
    b = _write_xyz(tmp_path / "view_b.xyz", pts[half:])

    body = build_qsm(client, {"sources": [{"session_id": make_file_session(a)}, {"session_id": make_file_session(b)}]})
    assert body["success"] is True, body.get("error")
    # Every point from BOTH files was used — nothing dropped.
    assert body["points_used"] == len(pts)
    # One fused tree: exactly one rank-0 trunk shoot, at least one scaffold.
    rank0 = [s for s in body["shoots"] if s["rank"] == 0]
    assert len(rank0) == 1, f"expected one trunk shoot, got {len(rank0)}"
    assert any(s["rank"] == 1 for s in body["shoots"]), "no scaffold shoot"
    assert body["n_cylinders"] > 0


def test_build_qsm_aggregate_sources_plus_inline_points(client, cloud_points, tmp_path, make_file_session):
    """A mixed selection (one file `source` + one flat cloud's inline `points`)
    fuses both: points_used is the sum, proving inline points aren't dropped when
    `sources` is also present."""
    pts = np.asarray(cloud_points, dtype=np.float64)
    half = len(pts) // 2
    a = _write_xyz(tmp_path / "octree_view.xyz", pts[:half])
    inline = pts[half:].tolist()

    body = build_qsm(client, {"sources": [{"session_id": make_file_session(a)}], "points": inline})
    assert body["success"] is True, body.get("error")
    assert body["points_used"] == len(pts)


def test_build_qsm_aggregate_refuses_two_separate_trees(client, cloud_points, tmp_path, make_file_session):
    """Fusing two SEPARATE trees used to return success: the skeleton roots on
    the largest connected piece, so the QSM modeled one tree and the other was
    silently left out (and the result was named after the first scan). The
    build must fail instead, naming the scan it could not reach and saying to
    build one QSM per scan."""
    pts = np.asarray(cloud_points, dtype=np.float64)
    # tree_a is the sparser scan, so tree_b, the same tree 5 m to the side, is
    # the LARGER piece: the skeleton keeps it and drops tree_a, the FIRST scan,
    # which is the mislabeled case users saw.
    a = _write_xyz(tmp_path / "tree_a.xyz", pts[::2])
    b = _write_xyz(tmp_path / "tree_b.xyz", pts + np.array([5.0, 0.0, 0.0]))

    body = build_qsm(client, {"sources": [{"session_id": make_file_session(a)},
                                          {"session_id": make_file_session(b)}],
                              "max_points": None})
    assert body["success"] is False
    assert "tree_a (0% reached)" in body["error"], body["error"]
    assert "tree_b" not in body["error"], body["error"]
    assert "one QSM per scan" in body["error"]
    assert body["cylinders"] == []


def test_build_qsm_aggregate_refuses_separate_inline_clouds(client, cloud_points):
    """The same check for clouds the renderer holds (no session): they arrive
    concatenated in `points`, and `point_part_sizes` / `point_part_names` say
    where each starts. Before these existed, inline clouds were one anonymous
    part and a fusion of separate trees still dropped one silently."""
    pts = np.asarray(cloud_points, dtype=np.float64)
    a = pts[::2]
    b = pts + np.array([5.0, 0.0, 0.0])
    body = build_qsm(client, {"points": np.vstack([a, b]).tolist(),
                              "point_part_sizes": [len(a), len(b)],
                              "point_part_names": ["flat_a", "flat_b"],
                              "max_points": None})
    assert body["success"] is False
    assert "flat_a (0% reached)" in body["error"], body["error"]
    assert "flat_b" not in body["error"], body["error"]


def test_build_qsm_aggregate_inline_parts_of_one_tree_fuse(client, cloud_points, tmp_path, make_file_session):
    """Inline parts that are views of ONE tree, mixed with a session source,
    still fuse: every point is used and nothing is refused."""
    pts = np.asarray(cloud_points, dtype=np.float64)
    third = len(pts) // 3
    src = _write_xyz(tmp_path / "view_src.xyz", pts[:third])
    inline = pts[third:]
    sizes = [len(inline) // 2, len(inline) - len(inline) // 2]
    body = build_qsm(client, {"sources": [{"session_id": make_file_session(src)}],
                              "points": inline.tolist(),
                              "point_part_sizes": sizes,
                              "point_part_names": ["flat_1", "flat_2"],
                              "max_points": None})
    assert body["success"] is True, body.get("error")
    assert body["points_used"] == len(pts)


def test_build_qsm_rejects_part_sizes_that_do_not_add_up(client, cloud_points):
    body = build_qsm(client, {"points": cloud_points[:100], "point_part_sizes": [40, 50]})
    assert body["success"] is False
    assert "adds up to 90" in body["error"] and "100 points" in body["error"]


def test_build_qsm_single_source_with_two_trees_is_not_refused(client, cloud_points, tmp_path, make_file_session):
    """The fused-scan check is about SCANS that do not meet. One scan holding
    two trees is a single source and still builds, as before."""
    pts = np.asarray(cloud_points, dtype=np.float64)
    both = _write_xyz(tmp_path / "two_trees.xyz", np.vstack([pts, pts + np.array([5.0, 0.0, 0.0])]))
    body = build_qsm(client, {"source": {"session_id": make_file_session(both)}, "max_points": None})
    assert body["success"] is True, body.get("error")


def test_build_qsm_too_few_points(client):
    body = build_qsm(client, {"points": [[0, 0, 0], [0, 0, 1]]})
    assert body["success"] is False
    assert "50 points" in body["error"]


def test_build_qsm_ignores_debris_below_the_tree(client, cloud_points):
    """A stray patch of unremoved ground below and beside the tree must not
    become the skeleton root. Rooting at the GLOBAL minimum z let an 18-point
    patch 3 m off and 0.4 m under a real pistachio's trunk base own the whole
    root set: Dijkstra reached only the patch and the QSM came back empty (and
    was reported as a success)."""
    pts = np.asarray(cloud_points)
    clean = build_qsm(client, {"points": cloud_points})
    lo = pts[np.argmin(pts[:, 2])]
    rng = np.random.default_rng(0)
    patch = lo + np.array([3.0, 0.0, -0.4]) + rng.uniform(-0.01, 0.01, size=(18, 3))
    body = build_qsm(client, {"points": np.vstack([pts, patch]).tolist()})
    assert body["success"] is True, body.get("error")
    # Same tree, same skeleton. Not exact: _density samples points by index
    # stride, so appending the patch shifts the sample (measured 204 vs 205).
    assert clean["n_cylinders"] > 10
    assert abs(body["n_cylinders"] - clean["n_cylinders"]) <= 0.05 * clean["n_cylinders"]
    # The patch is left out (it is not connected to the base), but a 2 cm speck
    # is not a missing branch, so it is not reported as dropped wood.
    assert body["fragments_dropped"] == 0
    assert sum(c["parent_id"] == -1 for c in body["cylinders"]) == 1


def test_build_qsm_with_no_cylinders_is_a_failure(client):
    """A skeleton that collapses to one node used to return success=True with
    zero cylinders -- an empty QSM and no error. It must say it failed and why."""
    rng = np.random.default_rng(1)
    blob = rng.uniform(-0.002, 0.002, size=(80, 3))
    body = build_qsm(client, {"points": blob.tolist()})
    assert body["success"] is False
    assert body["n_cylinders"] == 0
    assert "No cylinders" in body["error"] and "80" in body["error"]


def test_build_qsm_twig_radius_option(client, cloud_points):
    """The twig_radius_mm option flows through (a larger anchor yields >= total
    woody volume, since low-coverage tips lean on the larger-anchored taper)."""
    small = build_qsm(client, {"points": cloud_points, "twig_radius_mm": 2.0})
    large = build_qsm(client, {"points": cloud_points, "twig_radius_mm": 10.0})
    assert small["success"] and large["success"]
    assert (
        large["metrics"]["total_woody_volume_m3"]
        >= small["metrics"]["total_woody_volume_m3"]
    )


# ==================== QSM LEAF ENDPOINTS (Phase 1) ====================
# Drive /api/qsm/leaves and /api/qsm/phyllotaxis against the REAL app. The QSM
# topology is built once from the live /api/qsm/build response, then round-tripped
# back into the leaf endpoints exactly as the renderer does.

@pytest.fixture(scope="module")
def built_qsm(client, cloud_points):
    body = build_qsm(client, {"points": cloud_points})
    assert body["success"] is True, body.get("error")
    return {"cylinders": body["cylinders"], "shoots": body["shoots"]}


def test_phyllotaxis_endpoint_returns_canonical_angle(client, built_qsm):
    resp = client.post("/api/qsm/phyllotaxis", json=built_qsm)
    assert resp.status_code == 200
    body = resp.json()
    assert body["success"] is True, body.get("error")
    assert body["angle_deg"] in (180.0, 137.5, 144.0, 150.0, 90.0)
    assert body["pattern"] in ("opposite", "spiral", "decussate", "alternate")
    assert body["leaves_per_node"] >= 1
    assert 0.0 <= body["confidence"] <= 1.0


def test_leaves_endpoint_builtin_texture(client, built_qsm):
    req = {
        **built_qsm,
        "leaf_spacing": 0.08,
        "leaf_pitch_deg": 45.0,
        "leaf_size_m": 0.06,
        "phyllotaxis_deg": 137.5,
        "leaves_per_node": 1,
        "builtin_texture_name": "AlmondLeaf.png",
    }
    resp = client.post("/api/qsm/leaves", json=req)
    assert resp.status_code == 200
    body = resp.json()
    assert body["success"] is True, body.get("error")
    assert body["leaf_count"] > 0
    assert body["triangle_count"] > 0
    assert body["vertex_count"] == body["triangle_count"] * 3  # non-indexed quads
    # One textured leaf material with alpha cutout, and the PNG travels along.
    assert body["materials"] and body["materials"][0]["has_alpha"] is True
    assert "AlmondLeaf.png" in (body["textures"] or {})
    assert len(body["uv_coordinates"]) == body["vertex_count"]


def test_leaves_endpoint_rejects_unknown_builtin(client, built_qsm):
    req = {**built_qsm, "builtin_texture_name": "SoybeanLeaf.png"}
    resp = client.post("/api/qsm/leaves", json=req)
    body = resp.json()
    assert body["success"] is False
    assert "Unknown builtin leaf texture" in body["error"]


def test_leaves_endpoint_requires_texture(client, built_qsm):
    resp = client.post("/api/qsm/leaves", json=built_qsm)
    body = resp.json()
    assert body["success"] is False
    assert "No leaf texture" in body["error"]


def test_leaf_textures_endpoint_lists_curated(client):
    resp = client.get("/api/qsm/leaf-textures")
    assert resp.status_code == 200
    textures = resp.json()["textures"]
    assert "AlmondLeaf.png" in textures
    assert "SoybeanLeaf.png" not in textures  # crop leaf excluded from the curated set


# ==================== QSM ADJUST-LEAF-ANGLES ENDPOINT (Phase 2) ====================
# Build a QSM -> place leaves -> adjust their angles to an injected per-cell target
# and to a synthetic triangulation, asserting the inclination shifts toward target.

import math as _math
import numpy as _np


def _leaf_request(built_qsm):
    return {
        **built_qsm,
        "leaf_spacing": 0.06,
        "leaf_size_m": 0.05,
        "phyllotaxis_deg": 137.5,
        "leaves_per_node": 1,
        "builtin_texture_name": "AlmondLeaf.png",
    }


def _covering_grid(cylinders):
    pts = _np.array([c["start"] for c in cylinders] + [c["end"] for c in cylinders])
    lo = pts.min(0) - 0.2
    hi = pts.max(0) + 0.2
    return {"center": ((lo + hi) / 2).tolist(), "size": (hi - lo).tolist(),
            "nx": 1, "ny": 1, "nz": 1}


def _mean_leaf_inclination(resp):
    """Mean inclination (deg) of leaf normals from a leaf response (quad mesh:
    6 verts per leaf, constant normal)."""
    n = _np.array(resp["normals"])
    zs = []
    for i in range(0, len(n), 6):
        nn = n[i] / (_np.linalg.norm(n[i]) + 1e-12)
        zs.append(_math.degrees(_math.acos(min(1.0, abs(nn[2])))))
    return float(_np.mean(zs))


def test_adjust_leaf_angles_with_cell_targets(client, built_qsm):
    leaf_req = _leaf_request(built_qsm)
    placed = client.post("/api/qsm/leaves", json=leaf_req).json()
    assert placed["success"], placed.get("error")

    adj_req = {
        **leaf_req,
        "grid": _covering_grid(built_qsm["cylinders"]),
        "cell_targets": [{"cell_id": 0, "beta_mu": 1.0, "beta_nu": 8.0,
                          "ecc": 0.0, "phi0_deg": 0.0, "n_measured": 100}],
        "seed": 1,
    }
    resp = client.post("/api/qsm/adjust-leaf-angles", json=adj_req)
    assert resp.status_code == 200
    body = resp.json()
    assert body["success"], body.get("error")
    assert body["leaf_count"] == placed["leaf_count"]      # count preserved
    assert body["triangle_count"] > 0
    # Erectophile target (sampler mean ~80 deg) pulls the inclination up from the
    # phyllotaxis default.
    before = _mean_leaf_inclination(placed)
    after = _mean_leaf_inclination(body)
    assert after > before + 5.0
    assert after > 65.0


def test_adjust_leaf_angles_with_triangulation(client, built_qsm):
    from qsm import leaf_angles as _A
    leaf_req = _leaf_request(built_qsm)
    placed = client.post("/api/qsm/leaves", json=leaf_req).json()
    grid = _covering_grid(built_qsm["cylinders"])
    center = _np.array(grid["center"])

    # Synthetic near-vertical (erectophile) triangulation in cell 0.
    rng = _np.random.default_rng(0)
    verts = []
    tris = []
    cids = []
    for _ in range(400):
        zen = float(_np.clip(rng.normal(82, 5), 0, 90))
        az = rng.uniform(0, 360)
        nrm = _A.sphere2cart(1.0, _math.pi / 2 - _math.radians(zen), _math.radians(az))
        t1 = _A._orthonormal_axis(nrm)
        t2 = _np.cross(nrm, t1)
        i0 = len(verts)
        verts += [center.tolist(), (center + 0.01 * t1).tolist(), (center + 0.01 * t2).tolist()]
        tris += [i0, i0 + 1, i0 + 2]
        cids.append(0)

    adj_req = {
        **leaf_req,
        "triangulation": {"vertices": list(_np.array(verts).ravel()),
                          "indices": tris, "triangle_cell_ids": cids, "grid": grid},
        "seed": 2,
    }
    body = client.post("/api/qsm/adjust-leaf-angles", json=adj_req).json()
    assert body["success"], body.get("error")
    after = _mean_leaf_inclination(body)
    before = _mean_leaf_inclination(placed)
    assert after > before + 5.0  # shifted toward the measured ~82 deg distribution


def test_adjust_leaf_angles_requires_a_target(client, built_qsm):
    body = client.post("/api/qsm/adjust-leaf-angles", json=_leaf_request(built_qsm)).json()
    assert body["success"] is False
    assert "triangulation or precomputed cell_targets" in body["error"]


# ==================== /api/qsm/import (CSV round trip) ====================
# The inverse of the renderer's CSV export. The property under test is that a QSM
# built by /api/qsm/build, exported to CSV, and re-imported comes back IDENTICAL --
# same cylinders, same shoot topology, same metrics panel numbers.


def _response_to_csv(body: dict) -> str:
    """Serialize a QSMBuildResponse exactly as qsmToCylinderCsv does
    (src/renderer/lib/qsmExport.ts) -- same header, column order, and null
    handling, so this exercises the real on-disk contract."""
    import math

    header = (
        "ID,parentID,branchID,branchOrder,segmentID,parentSegmentID,"
        "startX,startY,startZ,endX,endY,endZ,"
        "axisX,axisY,axisZ,radius,length,surfaceCoverage,meanAbsDeviation"
    )
    parent_of_shoot = {s["shoot_id"]: s["parent_shoot_id"] for s in body["shoots"]}
    lines = [header]
    for c in body["cylinders"]:
        d = [c["end"][i] - c["start"][i] for i in range(3)]
        n = math.sqrt(sum(v * v for v in d))
        axis = [v / n for v in d] if n > 0 else [0.0, 0.0, 0.0]
        lines.append(",".join([
            str(c["cyl_id"]), str(c["parent_id"]), str(c["shoot_id"]), str(c["rank"]),
            str(c["shoot_id"]), str(parent_of_shoot.get(c["shoot_id"], -1)),
            *(repr(float(v)) for v in c["start"]),
            *(repr(float(v)) for v in c["end"]),
            *(repr(float(v)) for v in axis),
            repr(float(c["radius"])), repr(n),
            "" if c["surf_cov"] is None else repr(float(c["surf_cov"])),
            "" if c["mad"] is None else repr(float(c["mad"])),
        ]))
    return "\n".join(lines) + "\n"


@pytest.fixture(scope="module")
def exported_csv(client, cloud_points, tmp_path_factory) -> tuple[dict, str]:
    """Build a real QSM through the live pipeline and write its CSV export."""
    body = build_qsm(client, {"points": cloud_points})
    assert body["success"] is True, body.get("error")
    path = tmp_path_factory.mktemp("qsm") / "tree.csv"
    path.write_text(_response_to_csv(body), encoding="utf-8")
    return body, str(path)


def test_import_qsm_round_trips_a_built_qsm(client, exported_csv):
    """Export -> import returns the same model, cylinder for cylinder."""
    built, csv_path = exported_csv
    body = client.post("/api/qsm/import", json={"path": csv_path}).json()

    assert body["success"] is True
    assert body["n_cylinders"] == built["n_cylinders"]
    assert body["n_shoots"] == built["n_shoots"]

    for got, want in zip(body["cylinders"], built["cylinders"]):
        assert got["cyl_id"] == want["cyl_id"]
        assert got["parent_id"] == want["parent_id"]
        assert got["shoot_id"] == want["shoot_id"]
        assert got["rank"] == want["rank"]
        assert got["radius"] == pytest.approx(want["radius"], abs=1e-12)
        for axis in range(3):
            assert got["start"][axis] == pytest.approx(want["start"][axis], abs=1e-9)
            assert got["end"][axis] == pytest.approx(want["end"][axis], abs=1e-9)


def test_import_qsm_round_trips_shoot_topology(client, exported_csv):
    """Shoot ids, ranks, base->tip ordering and parent links all survive."""
    built, csv_path = exported_csv
    body = client.post("/api/qsm/import", json={"path": csv_path}).json()

    got_shoots = {s["shoot_id"]: s for s in body["shoots"]}
    for want in built["shoots"]:
        got = got_shoots[want["shoot_id"]]
        assert got["rank"] == want["rank"]
        assert got["cylinder_ids"] == want["cylinder_ids"]
        assert got["parent_shoot_id"] == want["parent_shoot_id"]
        assert got["parent_cyl_id"] == want["parent_cyl_id"]
        assert sorted(got["child_shoot_ids"]) == sorted(want["child_shoot_ids"])


def test_import_qsm_recomputes_identical_metrics(client, exported_csv):
    """Metrics aren't in the CSV, but they're a pure function of the model, so the
    results panel must show the same numbers after a re-import."""
    built, csv_path = exported_csv
    body = client.post("/api/qsm/import", json={"path": csv_path}).json()

    want, got = built["metrics"], body["metrics"]
    assert got is not None
    for field, value in want.items():
        if field in ("per_rank", "fractal"):
            continue
        assert got[field] == pytest.approx(value, rel=1e-9), field

    assert want["fractal"] is not None
    assert got["fractal"]["box_counts"] == want["fractal"]["box_counts"]
    for field in ("dimension", "r_squared", "local_slope_min", "local_slope_max"):
        assert got["fractal"][field] == pytest.approx(want["fractal"][field], rel=1e-9), field

    assert len(got["per_rank"]) == len(want["per_rank"])
    for g, w in zip(got["per_rank"], want["per_rank"]):
        for field, value in w.items():
            if value is None:
                assert g[field] is None
            else:
                assert g[field] == pytest.approx(value, rel=1e-9), field


def test_import_qsm_missing_file_404(client, tmp_path):
    resp = client.post("/api/qsm/import", json={"path": str(tmp_path / "nope.csv")})
    assert resp.status_code == 404


def test_import_qsm_wrong_extension_400(client, tmp_path):
    path = tmp_path / "cloud.txt"
    path.write_text("x,y,z\n1,2,3\n", encoding="utf-8")
    resp = client.post("/api/qsm/import", json={"path": str(path)})
    assert resp.status_code == 400
    assert "csv" in resp.json()["detail"].lower()


def test_import_qsm_point_cloud_csv_400(client, tmp_path):
    """A point-cloud CSV is the realistic wrong-file case; it must fail with a
    readable message rather than a 500."""
    path = tmp_path / "cloud.csv"
    path.write_text("x,y,z,intensity\n1.0,2.0,3.0,120\n", encoding="utf-8")
    resp = client.post("/api/qsm/import", json={"path": str(path)})
    assert resp.status_code == 400
    assert "missing required column" in resp.json()["detail"]


def test_import_qsm_malformed_csv_400(client, tmp_path):
    path = tmp_path / "bad.csv"
    path.write_text(
        "ID,parentID,branchID,branchOrder,startX,startY,startZ,endX,endY,endZ,radius\n"
        "0,-1,0,0,0,0,0,0,0,1,thick\n",
        encoding="utf-8",
    )
    resp = client.post("/api/qsm/import", json={"path": str(path)})
    assert resp.status_code == 400
    assert "radius" in resp.json()["detail"]


# ── Guards: the point cap and real cancelability ────────────────────────────
#
# /api/qsm/build ran the same extract_skeleton as /api/skeleton/extract but had
# none of its protections: no cap (measured 38 s / 2.6 GB at 2 M points) and no
# cancel token, so the reporter's should_cancel() was hard-wired False, every
# _cancel_checkpoint was a no-op, and no run_id ever reached the client -- the
# panel's Cancel could not address the run at all.

def test_build_refuses_a_cloud_past_the_skeleton_point_cap(client, monkeypatch):
    """Refuse up front rather than commit the user to minutes of compute."""
    import main
    monkeypatch.setattr(main, "_SKELETON_MAX_POINTS", 500)
    rng = np.random.default_rng(0)
    body = build_qsm(client, {"points": rng.random((600, 3)).tolist()})
    assert body["success"] is False
    assert "exceeds" in body["error"] and "600" in body["error"]


def test_build_emits_a_run_id_the_cancel_endpoint_can_address(client, cloud_points):
    """The run_id rides the first PHP1 marker; without the token trio there was
    none, so /api/cancel/{run_id} had no way to name this run."""
    resp = client.post("/api/qsm/build", json={"points": cloud_points})
    assert resp.status_code == 200
    run_ids = []
    off, content = 0, resp.content
    while off < len(content):
        if content[off:off + 4] == b"PHP1":
            (length,) = struct.unpack_from("<I", content, off + 4)
            marker = json.loads(content[off + 8:off + 8 + length].decode("utf-8"))
            if marker.get("run_id"):
                run_ids.append(marker["run_id"])
            off += 8 + length
        elif content[off:off + 4] == b"    ":
            off += 4
        else:
            break
    assert run_ids, "no run_id in any progress marker; the run is uncancelable"


def test_a_canceled_run_stops_at_a_checkpoint(client, cloud_points, monkeypatch):
    """Cancel must actually unwind, not run to completion and discard the result.
    Fire the event as soon as the build asks for it, then assert the stream ends
    in a `canceled` marker rather than a QSM."""
    import main
    real = main._new_cancel_token

    def _prefired():
        run_id, ev = real()
        ev.set()
        return run_id, ev

    monkeypatch.setattr(main, "_new_cancel_token", _prefired)
    resp = client.post("/api/qsm/build", json={"points": cloud_points})
    assert resp.status_code == 200
    assert b"canceled" in resp.content, "the cancel was not honored"


# ── The binary transport for the triangulation ───────────────────────────────
#
# `isLeafAngleSourceMesh` restricts this tool to Helios triangulations, i.e.
# full-resolution meshes — the response cap calls 12M triangles "a
# full-resolution tree". Boxing those into JSON numbers is a body around a
# gigabyte, at or past V8's max string length, so the renderer threw inside
# JSON.stringify before the request was ever sent. The mesh now rides a PHB1
# frame, the same transport the LAD reuse-mesh path uses.

def _encode_leaf_angle_frame(meta: dict, *, vertices, indices, cell_ids,
                             scan_ids=None, scan_origins=None) -> bytes:
    """Mirror the renderer's encodeBinaryFrame for this endpoint."""
    bufs = [("tin_vertices", _np.asarray(vertices, dtype=_np.float32)),
            ("tin_indices", _np.asarray(indices, dtype=_np.uint32)),
            ("tin_cell_ids", _np.asarray(cell_ids, dtype=_np.uint32))]
    if scan_ids is not None:
        bufs.append(("tin_scan_ids", _np.asarray(scan_ids, dtype=_np.uint32)))
    if scan_origins is not None:
        bufs.append(("tin_scan_origins", _np.asarray(scan_origins, dtype=_np.float32)))
    header = json.dumps({
        "meta": meta,
        "buffers": [{"name": n, "dtype": "f32" if a.dtype == _np.float32 else "u32",
                     "length": int(a.size)} for n, a in bufs],
    }).encode("utf-8")
    header += b" " * ((4 - len(header) % 4) % 4)
    out = b"PHB1" + struct.pack("<I", len(header)) + header
    for _, a in bufs:
        out += a.tobytes()
    return out


def _erectophile_triangulation(grid):
    """The same synthetic mesh the JSON test builds, as flat arrays."""
    from qsm import leaf_angles as _A
    center = _np.array(grid["center"])
    rng = _np.random.default_rng(0)
    verts, tris, cids = [], [], []
    for _ in range(400):
        zen = float(_np.clip(rng.normal(82, 5), 0, 90))
        az = rng.uniform(0, 360)
        nrm = _A.sphere2cart(1.0, _math.pi / 2 - _math.radians(zen), _math.radians(az))
        t1 = _A._orthonormal_axis(nrm)
        t2 = _np.cross(nrm, t1)
        i0 = len(verts)
        verts += [center.tolist(), (center + 0.01 * t1).tolist(), (center + 0.01 * t2).tolist()]
        tris += [i0, i0 + 1, i0 + 2]
        cids.append(0)
    return _np.array(verts).ravel(), tris, cids


def test_adjust_leaf_angles_accepts_a_binary_frame(client, built_qsm):
    leaf_req = _leaf_request(built_qsm)
    placed = client.post("/api/qsm/leaves", json=leaf_req).json()
    grid = _covering_grid(built_qsm["cylinders"])
    verts, tris, cids = _erectophile_triangulation(grid)

    frame = _encode_leaf_angle_frame(
        {**leaf_req, "seed": 2, "grid_for_triangulation": grid},
        vertices=verts, indices=tris, cell_ids=cids)
    resp = client.post("/api/qsm/adjust-leaf-angles", content=frame,
                       headers={"Content-Type": "application/octet-stream"})
    assert resp.status_code == 200, resp.text
    body = resp.json()
    assert body["success"], body.get("error")
    assert _mean_leaf_inclination(body) > _mean_leaf_inclination(placed) + 5.0


def test_binary_and_json_transports_agree(client, built_qsm):
    """The transport must not change the answer -- that is the whole claim."""
    leaf_req = _leaf_request(built_qsm)
    grid = _covering_grid(built_qsm["cylinders"])
    verts, tris, cids = _erectophile_triangulation(grid)

    via_json = client.post("/api/qsm/adjust-leaf-angles", json={
        **leaf_req, "seed": 7,
        "triangulation": {"vertices": list(verts), "indices": tris,
                          "triangle_cell_ids": cids, "grid": grid},
    }).json()
    frame = _encode_leaf_angle_frame(
        {**leaf_req, "seed": 7, "grid_for_triangulation": grid},
        vertices=verts, indices=tris, cell_ids=cids)
    via_bin = client.post("/api/qsm/adjust-leaf-angles", content=frame,
                          headers={"Content-Type": "application/octet-stream"}).json()

    assert via_json["success"] and via_bin["success"]
    assert via_bin["leaf_count"] == via_json["leaf_count"]
    assert via_bin["triangle_count"] == via_json["triangle_count"]
    # float32 on the wire vs float64 in JSON, on a mesh whose vertices are
    # ~0.01 m apart: the derived angles must still agree closely.
    assert _mean_leaf_inclination(via_bin) == pytest.approx(
        _mean_leaf_inclination(via_json), abs=1.0)


def test_binary_frame_maps_the_outside_grid_sentinel(client, built_qsm):
    """A u32 0xffffffff and a signed -1 must select the same triangles.

    Half the mesh is in cell 0 and half is outside, so a sentinel that leaked
    into the measurement would change what cell 0 fits. Note this holds for two
    independent reasons -- the decoder normalizes 0xffffffff to -1, AND
    `compute_cell_targets` filters both spellings -- so it pins the OUTCOME
    rather than either mechanism; removing just one of them keeps it green.
    """
    leaf_req = _leaf_request(built_qsm)
    grid = _covering_grid(built_qsm["cylinders"])
    verts, tris, cids = _erectophile_triangulation(grid)
    half = len(cids) // 2
    u32_cids = [0] * half + [0xFFFFFFFF] * (len(cids) - half)
    signed_cids = [0] * half + [-1] * (len(cids) - half)

    frame = _encode_leaf_angle_frame(
        {**leaf_req, "seed": 3, "grid_for_triangulation": grid},
        vertices=verts, indices=tris, cell_ids=u32_cids)
    via_bin = client.post("/api/qsm/adjust-leaf-angles", content=frame,
                          headers={"Content-Type": "application/octet-stream"}).json()
    via_json = client.post("/api/qsm/adjust-leaf-angles", json={
        **leaf_req, "seed": 3,
        "triangulation": {"vertices": list(verts), "indices": tris,
                          "triangle_cell_ids": signed_cids, "grid": grid},
    }).json()

    assert via_bin["success"], via_bin.get("error")
    assert via_json["success"], via_json.get("error")
    assert _mean_leaf_inclination(via_bin) == pytest.approx(
        _mean_leaf_inclination(via_json), abs=1.0)

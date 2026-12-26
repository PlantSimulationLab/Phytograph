"""ICP registration + cloud-to-mesh distance workers and their streaming pill.

Two things changed when the alignment tools gained a cancelable progress pill:
  1. Each endpoint's body moved into a plain worker (`_do_c2c_icp`, `_do_m2m_icp`,
     `_do_c2m_icp`, `_do_c2m_distance`) taking an optional `progress` reporter, and
     the route became a `_bin_frame_streaming_response` wrapper (PHP1 markers +
     JSON tail) instead of a plain JSON handler.
  2. `run_icp_until_convergence` now polls the reporter's cancel Event between
     20-iteration batches and raises ScanCanceled.

These tests assert the real behavior, not the absence of errors:
  * the extracted workers still produce a correct rigid transform that reduces a
    known centroid offset (the refactor didn't change the math);
  * a reporter whose run is canceled makes the ICP loop raise ScanCanceled
    between batches rather than running to convergence;
  * the endpoint streams the run_id up front and the JSON result as the tail,
    and a canceled worker yields a terminal `canceled` marker instead.
"""

import json
import queue
import threading

import numpy as np
import pytest

import main


def _cube_cloud(n_side: int = 8) -> np.ndarray:
    """A dense-ish solid cube of points, side 1.0 centered at origin. ICP needs
    real 3-D structure (a flat sheet is under-constrained for point-to-plane)."""
    g = np.linspace(-0.5, 0.5, n_side)
    xs, ys, zs = np.meshgrid(g, g, g)
    return np.column_stack([xs.ravel(), ys.ravel(), zs.ravel()]).astype(np.float64)


def _cube_mesh():
    """An asymmetric box (2×1×0.5) as (vertices flat, indices flat) for the
    mesh-side workers. Asymmetry removes the rotational ambiguity a perfect cube
    has (a cube maps onto itself under 90° turns), so ICP has one correct pose."""
    v = np.array([
        [-1.0, -0.5, -0.25], [1.0, -0.5, -0.25], [1.0, 0.5, -0.25], [-1.0, 0.5, -0.25],
        [-1.0, -0.5, 0.25], [1.0, -0.5, 0.25], [1.0, 0.5, 0.25], [-1.0, 0.5, 0.25],
    ], dtype=np.float64)
    tris = np.array([
        [0, 1, 2], [0, 2, 3], [4, 6, 5], [4, 7, 6],
        [0, 4, 5], [0, 5, 1], [1, 5, 6], [1, 6, 2],
        [2, 6, 7], [2, 7, 3], [3, 7, 4], [3, 4, 0],
    ], dtype=np.int32)
    return v.ravel().tolist(), tris.ravel().tolist()


# ---- Worker correctness (the extraction refactor preserved the math) --------

def test_c2c_worker_recovers_known_offset():
    """A source cloud offset from the target by a known translation is aligned
    back onto it: the returned matrix's translation must roughly cancel the
    offset, and fitness must be high. Direct call, progress=None (no streaming)."""
    target = _cube_cloud()
    offset = np.array([0.4, -0.25, 0.15])
    source = target + offset

    req = main.CloudToCloudICPRequest(
        target_points=target.ravel().tolist(),
        source_points=source.ravel().tolist(),
    )
    result = main._do_c2c_icp(req, progress=None)

    assert result["success"] is True, result.get("error")
    m = np.array(result["transformation_matrix"], dtype=np.float64).reshape(4, 4)
    # Apply the recovered transform to the (offset) source centroid; it should
    # land near the target centroid.
    src_centroid = source.mean(axis=0)
    moved = m @ np.array([*src_centroid, 1.0])
    tgt_centroid = target.mean(axis=0)
    residual = np.linalg.norm(moved[:3] - tgt_centroid)
    assert residual < 0.05, f"centroid residual {residual:.4f} too large"
    assert result["fitness"] > 0.9


def _orchard_view(scanner, n=60_000):
    """One terrestrial scan of a small orchard: uneven ground whose returns thin
    out with range, and the sides of the trunks facing `scanner`."""
    rng = np.random.default_rng(int(scanner[0] * 10) + 7)
    r = 1.5 * np.exp(rng.random(n // 2) * np.log(40 / 1.5))
    a = rng.random(n // 2) * 2 * np.pi
    x, y = scanner[0] + r * np.cos(a), scanner[1] + r * np.sin(a)
    ground = np.column_stack([x, y, 0.05 * np.sin(0.7 * x) + 0.05 * np.cos(0.5 * y)])
    gx, gy = np.meshgrid(np.arange(-20, 25, 5.0), np.arange(-20, 25, 5.0))
    trunks = np.column_stack([gx.ravel(), gy.ravel()])
    trunks = trunks + np.random.default_rng(3).normal(0, 0.3, trunks.shape)
    d = np.linalg.norm(trunks - scanner, axis=1)
    trunks, d = trunks[d > 1], d[d > 1]
    t = trunks[rng.choice(len(trunks), n // 2, p=(1 / d) / (1 / d).sum())]
    face = np.arctan2(scanner[1] - t[:, 1], scanner[0] - t[:, 0]) + rng.uniform(-1.5, 1.5, n // 2)
    stems = np.column_stack([t[:, 0] + 0.1 * np.cos(face), t[:, 1] + 0.1 * np.sin(face),
                             rng.random(n // 2) * 2.5])
    return np.vstack([ground, stems]) + rng.normal(0, 0.002, (2 * (n // 2), 3))


def _displacement(result, points):
    m = np.array(result["transformation_matrix"]).reshape(4, 4)
    return float(np.median(np.linalg.norm(points @ m[:3, :3].T + m[:3, 3] - points, axis=1)))


def test_c2c_leaves_registered_scans_from_two_positions_where_they_are():
    """Align Clouds polishes a pair that is already lined up. It used to start by
    matching medians, and a terrestrial scan's median is beside its own tripod:
    two registered positions 10 m apart came back 9 m off with fitness 0.7 and no
    warning (12-14 m on real UC Davis scans; on two GrapeX pairs the pose 24-27 m
    off even scored the HIGHER overlap, so the two starts must not compete on it)."""
    target, source = _orchard_view((1.0, 2.0)), _orchard_view((11.0, 2.0))
    # The trap itself, so the scene cannot stop exercising it.
    assert np.linalg.norm(np.median(target, axis=0) - np.median(source, axis=0)) > 5.0
    result = main._c2c_align(target, source)
    assert _displacement(result, source) < 0.05
    assert result["quality_warning"] is None

    # ...and it does polish: a 10 cm nudge is taken back out.
    nudged = source + [0.08, -0.06, 0.02]
    result = main._c2c_align(target, nudged)
    m = np.array(result["transformation_matrix"]).reshape(4, 4)
    back = nudged @ m[:3, :3].T + m[:3, 3]
    assert np.median(np.linalg.norm(back - source, axis=1)) < 0.05


def test_c2c_falls_back_to_centers_only_when_nothing_overlaps_and_says_so():
    target = _orchard_view((1.0, 2.0), n=20_000)
    source = target + [300.0, 50.0, 4.0]
    result = main._c2c_align(target, source)
    np.testing.assert_allclose(result["translation"], [-300.0, -50.0, -4.0], atol=0.02)
    assert "did not overlap" in result["quality_warning"]

    # A caller's own starting pose is never replaced by a guess.
    result = main._c2c_align(target, source, init_transform=np.eye(4))
    assert result["fitness"] == 0.0
    np.testing.assert_allclose(result["translation"], [0.0, 0.0, 0.0], atol=1e-9)
    assert "no overlapping points" in result["quality_warning"]


def test_m2m_worker_recovers_known_offset():
    verts, tris = _cube_mesh()
    offset = np.array([0.3, 0.2, -0.2])
    src_verts = (np.array(verts).reshape(-1, 3) + offset).ravel().tolist()

    req = main.MeshToMeshICPRequest(
        target_vertices=verts, target_indices=tris,
        source_vertices=src_verts, source_indices=tris,
    )
    result = main._do_m2m_icp(req, progress=None)
    assert result["success"] is True, result.get("error")
    # The recovered transform must roughly cancel the known offset: the source
    # centroid, moved by the matrix, lands near the target centroid. (Fitness —
    # the fraction of sampled points inside max_corr_dist — is a poor signal on
    # a coarse 8-vertex cube; the residual is the meaningful correctness check.)
    m = np.array(result["transformation_matrix"], dtype=np.float64).reshape(4, 4)
    src_centroid = np.array(verts).reshape(-1, 3).mean(axis=0) + offset
    tgt_centroid = np.array(verts).reshape(-1, 3).mean(axis=0)
    moved = m @ np.array([*src_centroid, 1.0])
    residual = np.linalg.norm(moved[:3] - tgt_centroid)
    # The offset was ~0.41; the recovered residual must be a small fraction of it
    # (floored by the surface-sampling spacing on a coarse 8-vertex box, not
    # by a registration error).
    assert residual < 0.15, f"residual {residual:.4f} vs offset {np.linalg.norm(offset):.4f}"


def _lumpy_mesh():
    """A closed surface with NO rotational symmetry, as (vertices Nx3, tris Mx3):
    a sphere stretched unequally along each axis with one off-axis bump. Away
    from its own centroid and the origin, like a real scan."""
    o3d = main.open3d_warmup.get_open3d()
    sphere = o3d.geometry.TriangleMesh.create_sphere(radius=1.0, resolution=24)
    v = np.asarray(sphere.vertices).copy()
    bump = np.exp(-np.sum((v - np.array([0.6, 0.6, 0.5])) ** 2, axis=1) / 0.15)
    v = v * (1.0 + 0.6 * bump)[:, None] * np.array([1.6, 1.0, 0.7])
    return v + np.array([40.0, 30.0, -300.0]), np.asarray(sphere.triangles).copy()


def _rotation_angle_deg(R: np.ndarray) -> float:
    return float(np.degrees(np.arccos(np.clip((np.trace(R) - 1.0) / 2.0, -1.0, 1.0))))


def test_m2m_worker_recovers_a_quarter_turn():
    """Two scans of one object 90 degrees apart must come back together.

    ICP alone cannot do this: from a single start it slides to the nearest
    wrong pose and reports ~0.9 fitness for it. `_m2m_orientation_search` is
    what recovers the turn, and this fails without it."""
    from scipy.spatial.transform import Rotation
    verts, tris = _lumpy_mesh()
    R = Rotation.from_rotvec(np.radians(90.0) * np.array([1.0, 2.0, 2.0]) / 3.0).as_matrix()
    center = verts.mean(axis=0)
    src = (verts - center) @ R.T + center + np.array([0.2, -0.1, 0.15])

    req = main.MeshToMeshICPRequest(
        target_vertices=verts.ravel().tolist(), target_indices=tris.ravel().tolist(),
        source_vertices=src.ravel().tolist(), source_indices=tris.ravel().tolist(),
    )
    result = main._do_m2m_icp(req, progress=None)
    assert result["success"] is True, result.get("error")
    m = np.array(result["transformation_matrix"], dtype=np.float64).reshape(4, 4)
    # The recovered rotation undoes the applied one...
    assert _rotation_angle_deg(m[:3, :3] @ R) < 3.0
    # ...and every vertex returns to where it started (the object is ~3 across).
    back = src @ m[:3, :3].T + m[:3, 3]
    assert np.abs(back - verts).max() < 0.1


def test_m2m_orientation_search_leaves_an_aligned_symmetric_mesh_alone():
    """A box fits itself equally well turned 180 degrees. The search must not
    flip a mesh that already sits on its target just because a rotated start
    scores the same -- that is what `_M2M_ORIENTATION_MARGIN` is for."""
    verts, tris = _cube_mesh()
    src = (np.array(verts).reshape(-1, 3) + np.array([0.05, 0.0, 0.0])).ravel().tolist()
    req = main.MeshToMeshICPRequest(
        target_vertices=verts, target_indices=tris,
        source_vertices=src, source_indices=tris,
    )
    result = main._do_m2m_icp(req, progress=None)
    assert result["success"] is True, result.get("error")
    m = np.array(result["transformation_matrix"], dtype=np.float64).reshape(4, 4)
    assert _rotation_angle_deg(m[:3, :3]) < 20.0


def _c2m_cylinder_case():
    """The structured cylinder of tests/e2e/fixtures/tiny.xyz (5 rings of 12
    points, r=0.3, h=1.5), its ball-pivoted mesh, and a known 0.15 m X offset.
    Regular rings (not a random draw) are what lets ball pivoting mesh a
    60-point cloud cleanly, so this exercises the real path."""
    ring = np.arange(12) * (2 * np.pi / 12)
    cloud = np.array([
        [0.3 * np.cos(t), 0.3 * np.sin(t), z]
        for z in np.linspace(0.0, 1.5, 5)
        for t in ring
    ])
    tri = main._do_open3d_triangulation(
        main.TriangulationRequest(method="ball_pivoting", points=cloud.tolist())
    )
    verts = np.asarray(tri["vertices"], dtype=np.float64).reshape(-1, 3)
    tris = np.asarray(tri["triangles"], dtype=np.int32).reshape(-1, 3)
    offset = np.array([0.15, 0.0, 0.0])
    req = main.ICPRegistrationRequest(
        points=cloud.ravel().tolist(),
        mesh_vertices=(verts + offset).ravel().tolist(),
        mesh_indices=tris.ravel().tolist(),
    )
    return req, offset


def test_c2m_worker_recovers_known_offset_from_a_sparse_cloud():
    """Cloud→mesh ICP pulls an offset mesh back onto a SPARSE target cloud,
    whatever the surface-sampling draw.

    The mesh-surface sample count is driven by the mesh's own complexity, not
    by `len(points)`. When it was tied to the cloud, a 60-point target sampled
    the mesh with only 60 points and ICP converged to a different pose on
    every run (residuals wandering ~20-190 mm on identical inputs). The draw
    is now seeded, so one seed would only prove one draw is good: the test
    sweeps seeds, which is what "does not depend on the draw" means.
    """
    req, offset = _c2m_cylinder_case()
    residuals = []
    for seed in range(12):
        result = main._do_c2m_icp(req, progress=None, sample_seed=seed)
        assert result["success"] is True, result.get("error")
        # What the renderer does with the matrix: newPos = R*currentPos + t.
        m = np.array(result["transformation_matrix"], dtype=np.float64).reshape(4, 4)
        residuals.append(float(np.linalg.norm(m[:3, :3] @ offset + m[:3, 3])))
    # The 150 mm offset must be largely removed on every draw. Measured over
    # 300 seeds: 3-18 mm. 50 mm is decisively below the offset with margin.
    worst = max(residuals)
    assert worst < 0.05, f"worst residual {worst:.4f} m vs 0.15 m offset: {residuals}"


def test_c2m_and_m2m_snap_is_repeatable():
    """The same inputs give the same pose. The surface sample used to come
    from Open3D's process-global RNG, so clicking Snap to Fit twice moved the
    mesh to two different places (position residual 4-26 mm over 40 runs on
    the E2E cylinder)."""
    req, _ = _c2m_cylinder_case()
    # Same pose, not same bits: Open3D's threaded reductions differ in the
    # last ulp, and another platform's BLAS may differ more. 1e-6 is still
    # four orders below the old spread of tens of millimeters.
    a = main._do_c2m_icp(req, progress=None)["transformation_matrix"]
    b = main._do_c2m_icp(req, progress=None)["transformation_matrix"]
    assert np.allclose(a, b, rtol=0, atol=1e-6), f"{a}\n!=\n{b}"

    verts, tris = _cube_mesh()
    src = (np.array(verts).reshape(-1, 3) + np.array([0.3, 0.2, -0.2])).ravel().tolist()
    m2m = main.MeshToMeshICPRequest(
        target_vertices=verts, target_indices=tris,
        source_vertices=src, source_indices=tris,
    )
    a = main._do_m2m_icp(m2m, progress=None)["transformation_matrix"]
    b = main._do_m2m_icp(m2m, progress=None)["transformation_matrix"]
    assert np.allclose(a, b, rtol=0, atol=1e-6), f"{a}\n!=\n{b}"


def test_mesh_surface_sample_is_uniform_by_area():
    """`_sample_mesh_surface` stands in for Open3D's sampler, so it must keep
    its distribution: points on the surface, in proportion to face area."""
    # Two triangles in z=0: one of area 0.5, one of area 1.5 (3x larger).
    V = np.array([[0, 0, 0], [1, 0, 0], [0, 1, 0],
                  [2, 0, 0], [5, 0, 0], [2, 1, 0]], dtype=np.float64)
    T = np.array([[0, 1, 2], [3, 4, 5]])
    pts = np.asarray(main._sample_mesh_surface(V, T, 40_000, seed=3).points)
    assert pts.shape == (40_000, 3)
    assert np.all(pts[:, 2] == 0.0)
    in_big = pts[:, 0] >= 2.0
    assert abs(in_big.mean() - 0.75) < 0.01
    # Inside the small triangle: x, y >= 0 and x + y <= 1.
    small = pts[~in_big]
    assert np.all(small[:, :2] >= 0) and np.all(small.sum(axis=1) <= 1.0 + 1e-12)
    # Seeded: the same seed is the same draw, a different seed is not.
    again = np.asarray(main._sample_mesh_surface(V, T, 40_000, seed=3).points)
    other = np.asarray(main._sample_mesh_surface(V, T, 40_000, seed=4).points)
    assert np.array_equal(pts, again) and not np.array_equal(pts, other)

def test_c2m_distance_worker_zero_for_points_on_mesh():
    """Points sampled ON the cube's surface have ~zero distance to the mesh."""
    verts, tris = _cube_mesh()
    # A grid of points on the top (z=+0.25) face of the 2×1×0.5 box lies exactly
    # on the mesh surface.
    gx = np.linspace(-1.0, 1.0, 5)
    gy = np.linspace(-0.5, 0.5, 5)
    xs, ys = np.meshgrid(gx, gy)
    face = np.column_stack([xs.ravel(), ys.ravel(), np.full(xs.size, 0.25)])

    req = main.C2MDistanceRequest(
        points=face.ravel().tolist(), mesh_vertices=verts, mesh_indices=tris,
    )
    result = main._do_c2m_distance(req, progress=None)
    assert result["success"] is True, result.get("error")
    assert result["mean_distance"] < 1e-4
    assert result["point_count"] == face.shape[0]


def test_worker_reports_progress_fractions():
    """A reporter passed to a worker receives a monotonic non-decreasing set of
    fractions ending at 1.0 — proving the pill actually advances."""
    target = _cube_cloud()
    source = target + np.array([0.2, 0.0, 0.0])
    req = main.CloudToCloudICPRequest(
        target_points=target.ravel().tolist(),
        source_points=source.ravel().tolist(),
    )
    q: "queue.Queue" = queue.Queue()
    reporter = main._ProgressReporter(q, threading.Event())
    result = main._do_c2c_icp(req, progress=reporter)
    assert result["success"] is True

    fractions = []
    while not q.empty():
        frac, _msg = q.get_nowait()
        fractions.append(frac)
    assert fractions, "worker emitted no progress"
    assert fractions == sorted(fractions), f"fractions regressed: {fractions}"
    assert fractions[-1] == pytest.approx(1.0)


# ---- Cooperative cancellation (the ICP loop bails between batches) ----------

def test_icp_loop_raises_when_canceled():
    """run_icp_until_convergence with a pre-set cancel Event raises ScanCanceled
    between batches rather than running to convergence."""
    import open3d as o3d

    target = _cube_cloud()
    source = target + np.array([0.3, 0.0, 0.0])
    tpcd = o3d.geometry.PointCloud()
    tpcd.points = o3d.utility.Vector3dVector(target)
    spcd = o3d.geometry.PointCloud()
    spcd.points = o3d.utility.Vector3dVector(source)
    for p in (tpcd, spcd):
        p.estimate_normals(search_param=o3d.geometry.KDTreeSearchParamHybrid(radius=0.3, max_nn=30))

    event = threading.Event()
    event.set()  # canceled before the first batch boundary
    reporter = main._ProgressReporter(queue.Queue(), event)

    with pytest.raises(main.ScanCanceled):
        main.run_icp_until_convergence(
            spcd, tpcd, 0.2, np.eye(4), max_iterations=100, rmse_threshold=1e-9,
            progress=reporter,
        )


def test_c2c_worker_propagates_cancel():
    """The worker does not swallow ScanCanceled (its except re-raises it) so the
    streaming wrapper can emit the terminal canceled marker."""
    target = _cube_cloud()
    source = target + np.array([0.3, 0.0, 0.0])
    req = main.CloudToCloudICPRequest(
        target_points=target.ravel().tolist(),
        source_points=source.ravel().tolist(),
    )
    event = threading.Event()
    event.set()
    reporter = main._ProgressReporter(queue.Queue(), event)
    with pytest.raises(main.ScanCanceled):
        main._do_c2c_icp(req, progress=reporter)


# ---- End-to-end through the streaming endpoint ------------------------------

def test_c2c_endpoint_streams_run_id_then_json_result(client):
    """The route now streams: first a PHP1 run_id marker, then the JSON result as
    the tail. The renderer's fetchJsonWithProgress drains the markers and parses
    the tail into ICPRegistrationResponse."""
    from tests.binframe import decode_progress_markers

    target = _cube_cloud()
    source = target + np.array([0.2, 0.1, 0.0])
    body = {
        "target_points": target.ravel().tolist(),
        "source_points": source.ravel().tolist(),
    }
    with client.stream("POST", "/api/c2c/icp-register", json=body) as resp:
        assert resp.status_code == 200, resp.text
        raw = b"".join(resp.iter_bytes())

    markers = decode_progress_markers(raw)
    assert markers, "expected at least the run_id marker"
    assert isinstance(markers[0].get("run_id"), str) and markers[0]["run_id"]

    # The JSON result is the tail after the leading PHP1 markers. Reuse the
    # backend's own marker length accounting: find the last 'PHP1' magic and skip
    # past its payload, then parse the remainder.
    tail = _json_tail(raw)
    result = json.loads(tail)
    assert result["success"] is True, result.get("error")
    assert len(result["transformation_matrix"]) == 16


def _json_tail(raw: bytes) -> bytes:
    """Strip leading PHP1 markers (and whitespace keepalives) and return the JSON
    payload tail — mirrors the renderer's parseProgressMarkers drain loop."""
    import struct
    off = 0
    magic = b"PHP1"
    while True:
        # Skip any whitespace keepalive padding.
        while off < len(raw) and raw[off:off + 1] == b" ":
            off += 1
        if raw[off:off + 4] != magic:
            break
        json_len = struct.unpack_from("<I", raw, off + 4)[0]
        off += 8 + json_len
    return raw[off:]


# --------------------------------------------------------------------------
# Correspondence window is scaled from point spacing, not cloud extent
# --------------------------------------------------------------------------

def test_correspondence_distance_tracks_spacing_not_extent():
    """Denser points must get a TIGHTER window, at unchanged extent.

    The old rule was `robust_diagonal * 0.05`, which ignores density entirely:
    two clouds filling the same box got the same window whether points sat 2 cm
    or 20 cm apart. On every real scan measured that resolved to ~100x the point
    spacing -- wide enough on a repetitive planting to pair a point with the
    wrong plant row.

    The fixture is scan-SHAPED (clustered plants over a wide plot) rather than a
    uniform cube. That matters: for uniformly filled volumes 20x the spacing
    always exceeds the extent cap, so a cube would measure the cap instead of
    the rule. Real scans are dense relative to their footprint -- measured on
    three orchards, the spacing term wins (0.22-0.41 m against caps of
    1.3-2.0 m).
    """
    def planting(per_plant, seed):
        rng = np.random.default_rng(seed)
        return np.vstack([
            np.array([i * 4.0, j * 4.0, 1.5]) + rng.normal(0, 0.5, size=(per_plant, 3))
            for i in range(7) for j in range(7)
        ])

    sparse, dense = planting(300, 5), planting(6000, 5)

    diag_sparse = main._robust_cloud_diagonal(sparse)
    diag_dense = main._robust_cloud_diagonal(dense)
    assert diag_sparse == pytest.approx(diag_dense, rel=0.1)

    w_sparse = main._auto_correspondence_distance(sparse, diag_sparse)
    w_dense = main._auto_correspondence_distance(dense, diag_dense)

    assert w_dense < w_sparse, (
        f"denser cloud got a window of {w_dense:.3f} m against the sparse "
        f"cloud's {w_sparse:.3f} m at the same extent -- the rule is still "
        "ignoring point density"
    )


def test_correspondence_distance_never_exceeds_the_old_extent_rule():
    """A sparse cloud must not get a window wider than the plot itself."""
    rng = np.random.default_rng(7)
    sparse = rng.uniform(0, 4, size=(200, 3))       # very few points, wide gaps
    diagonal = main._robust_cloud_diagonal(sparse)
    assert (main._auto_correspondence_distance(sparse, diagonal)
            <= diagonal * 0.05 + 1e-9)


def test_correspondence_distance_falls_back_when_spacing_is_unmeasurable():
    """Too few points to measure spacing => the previous rule, not a guess."""
    tiny = np.array([[0.0, 0.0, 0.0], [1.0, 0.0, 0.0], [0.0, 1.0, 0.0]])
    assert main._median_point_spacing(tiny) is None
    assert main._auto_correspondence_distance(tiny, 20.0) == pytest.approx(1.0)


# The row-hop failure itself is NOT reproduced here. A synthetic planting was
# tried and the fix made no difference to it -- the bug needs real scan
# characteristics (a ~100:1 near-to-far density gradient over a 150 m plot, with
# 5.2 m rows) that a generated fixture did not capture, and a test that passes
# with the fix reverted proves nothing. It is covered instead by
# `test_raster_correlation.py::test_second_orchard_is_not_regressed_by_peach_tuning`
# and the GrapeX benchmark, which run against real scans. The unit tests above
# pin the RULE (window follows spacing, capped by extent); the real-data tests
# pin the OUTCOME.


# ── The binary transport for the two meshes ─────────────────────────────────
#
# MeshAlignDialog does not filter the mesh list, so a Helios triangulation is
# selectable — millions of triangles. The renderer used to build four number[]
# and JSON.stringify them, which at that size exceeds V8's max string length:
# the request died in the renderer before it was ever sent. The meshes now ride
# a PHB1 frame, decoded by `_m2m_request_from_frame`.

def _m2m_frame(meta: dict, tv, ti, sv, si) -> bytes:
    """Mirror the renderer's encodeBinaryFrame for this endpoint."""
    import struct as _struct
    bufs = [("target_vertices", np.asarray(tv, dtype=np.float32)),
            ("target_indices", np.asarray(ti, dtype=np.uint32)),
            ("source_vertices", np.asarray(sv, dtype=np.float32)),
            ("source_indices", np.asarray(si, dtype=np.uint32))]
    header = json.dumps({
        "meta": meta,
        "buffers": [{"name": n, "dtype": "f32" if a.dtype == np.float32 else "u32",
                     "length": int(a.size)} for n, a in bufs],
    }).encode("utf-8")
    header += b" " * ((4 - len(header) % 4) % 4)
    out = b"PHB1" + _struct.pack("<I", len(header)) + header
    for _, a in bufs:
        out += a.tobytes()
    return out


def _m2m_result(client, *, body=None, frame=None) -> dict:
    from tests.binframe import decode_streamed_json
    if frame is not None:
        resp = client.post("/api/m2m/icp-register", content=frame,
                           headers={"Content-Type": "application/octet-stream"})
    else:
        resp = client.post("/api/m2m/icp-register", json=body)
    assert resp.status_code == 200, resp.text
    return decode_streamed_json(resp.content)


def test_m2m_endpoint_accepts_a_binary_frame(client):
    verts, tris = _cube_mesh()
    offset = np.array([0.3, 0.2, -0.2])
    src = (np.array(verts).reshape(-1, 3) + offset).ravel().tolist()

    result = _m2m_result(client, frame=_m2m_frame({}, verts, tris, src, tris))
    assert result["success"] is True, result.get("error")
    m = np.array(result["transformation_matrix"], dtype=np.float64).reshape(4, 4)
    centroid = np.array(verts).reshape(-1, 3).mean(axis=0)
    moved = m @ np.array([*(centroid + offset), 1.0])
    assert np.linalg.norm(moved[:3] - centroid) < 0.15


def test_m2m_binary_and_json_transports_agree(client):
    """The transport must not change the registration."""
    verts, tris = _cube_mesh()
    offset = np.array([0.3, 0.2, -0.2])
    src = (np.array(verts).reshape(-1, 3) + offset).ravel().tolist()

    via_json = _m2m_result(client, body={
        "target_vertices": verts, "target_indices": tris,
        "source_vertices": src, "source_indices": tris,
    })
    via_bin = _m2m_result(client, frame=_m2m_frame({}, verts, tris, src, tris))

    assert via_json["success"] and via_bin["success"]
    # float32 on the wire vs float64 in JSON, on a unit-scale cube: the recovered
    # transforms must agree to well under the sampling floor.
    a = np.array(via_json["transformation_matrix"], dtype=np.float64)
    b = np.array(via_bin["transformation_matrix"], dtype=np.float64)
    assert np.allclose(a, b, atol=1e-3), f"{a}\n!=\n{b}"

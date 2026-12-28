"""The corrected triangulated G(theta) (lad_tri_gtheta.py) and its LAD endpoint wiring.

The module tests build a synthetic canopy whose meshability follows exactly the rule the
correction assumes (a leaf is meshed by a scanner when |n.d| > max(1/aspect,
R x step / Lmax)), so the correction must recover the true per-voxel G, while Helios's
estimate (own-scan |n.d|, area x sin(zenith) weighted) reads high. They test the logic, not
the rule's realism; that is measured against exact ground truth in
research/lad_benchmark (README, "Revised C").
"""
from __future__ import annotations

import math
import os

import numpy as np
import pytest

import lad_tri_gtheta as ltg

ASPECT, LMAX, STEP = 4.0, 0.05, math.radians(0.1)


def _grid(nz=1):
    """2 x 2 x nz cells of 1 m centered on the origin in x, y; z from 0."""
    c = [(x, y, z + 0.5) for z in range(nz) for y in (-0.5, 0.5) for x in (-0.5, 0.5)]
    centers = np.array(c, float)
    layer = np.repeat(np.arange(nz), 4)
    return centers, layer


def _scanners():
    return np.array([[6.0, 0.0, -1.0], [0.0, 6.0, -1.0], [-6.0, 0.0, -1.0], [0.0, -6.0, -1.0]])


def _normals(rng, n, kind):
    if kind == "spherical":
        v = rng.normal(size=(n, 3))
        v /= np.linalg.norm(v, axis=1, keepdims=True)
        v[:, 2] = np.abs(v[:, 2])
        return v
    mu, nu = {"planophile": (2.770, 1.172), "erectophile": (1.172, 2.770)}[kind]
    t = rng.beta(nu, mu, n) * (math.pi / 2)            # Phytograph: 2 theta_L / pi ~ Beta(nu, mu)
    az = rng.uniform(0, 2 * math.pi, n)
    return np.column_stack([np.sin(t) * np.cos(az), np.sin(t) * np.sin(az), np.cos(t)])


def _canopy(kind="spherical", n=6000, nz=1, seed=0, size=0.01):
    """Leaves (tiny triangles) and, per scanner, the copies that scanner meshes."""
    rng = np.random.default_rng(seed)
    centers, layer = _grid(nz)
    O = _scanners()
    pos = np.column_stack([rng.uniform(-1, 1, n), rng.uniform(-1, 1, n), rng.uniform(0, nz, n)])
    nrm = _normals(rng, n, kind)
    # an equilateral triangle in the leaf plane
    u = np.cross(nrm, [0.3, 0.5, 0.8])
    u /= np.linalg.norm(u, axis=1, keepdims=True)
    w = np.cross(nrm, u)
    tri = np.stack([pos + size * u, pos + size * (-0.5 * u + 0.866 * w),
                    pos + size * (-0.5 * u - 0.866 * w)], axis=1)
    ijk = np.floor(pos + [1, 1, 0]).astype(int)
    cell = ijk[:, 2] * 4 + ijk[:, 1] * 2 + ijk[:, 0]
    copies = []
    for s, o in enumerate(O):
        d = pos - o
        R = np.linalg.norm(d, axis=1)
        cos = np.abs((nrm * d / R[:, None]).sum(1))
        m = cos > np.maximum(1 / ASPECT, R * STEP / LMAX)
        copies.append((tri[m], np.full(m.sum(), s), cell[m]))
    return dict(tri=tri, nrm=nrm, cell=cell, copies=copies, centers=centers, layer=layer, O=O)


def _true_g(cv):
    g = np.zeros(len(cv["centers"]))
    for v, c in enumerate(cv["centers"]):
        m = cv["cell"] == v
        d = c - cv["O"]
        d /= np.linalg.norm(d, axis=1, keepdims=True)
        g[v] = np.mean(np.abs(cv["nrm"][m] @ d.T).mean(axis=0))
    return g


def _helios_like_g(cv):
    """Helios's computeGtheta: own-scan |n.d|, area x sin(zenith) weighted, per cell."""
    num = np.zeros(len(cv["centers"]))
    den = np.zeros(len(cv["centers"]))
    for tri, sid, cell in cv["copies"]:
        n = np.cross(tri[:, 1] - tri[:, 0], tri[:, 2] - tri[:, 0])
        a = 0.5 * np.linalg.norm(n, axis=1)
        n /= (2 * a)[:, None]
        d = tri[:, 0] - cv["O"][sid]
        d /= np.linalg.norm(d, axis=1, keepdims=True)
        w = a * np.sqrt(1 - d[:, 2] ** 2)
        np.add.at(num, cell, w * np.abs((n * d).sum(1)))
        np.add.at(den, cell, w)
    return num / den


def _correct(cv, chunks=1, wood_mask=None, active=None, method="fit", aspect=ASPECT, lmax=LMAX):
    corr = ltg.TriGthetaCorrection(cv["O"], [STEP] * 4, lmax, aspect, cv["centers"], cv["layer"],
                                   wood_mask=wood_mask, method=method)
    for tri, sid, cell in cv["copies"]:
        for part in np.array_split(np.arange(len(tri)), chunks):
            corr.add_chunk(tri[part].reshape(-1, 9), sid[part], cell[part])
    return corr.finalize(active=active)


@pytest.mark.parametrize("kind", ["spherical", "planophile", "erectophile"])
def test_recovers_the_true_per_voxel_g_where_helios_reads_high(kind):
    cv = _canopy(kind)
    truth = _true_g(cv)
    res = _correct(cv)
    helios = _helios_like_g(cv)
    np.testing.assert_allclose(res.gtheta, truth, atol=0.03)
    # The bias being corrected is real in this canopy: Helios's estimate is well off.
    assert np.all(np.abs(helios - truth) > 0.04)
    assert [f.source for f in res.layer_fits] == ["fit"]


def test_fitted_distribution_matches_the_generating_one():
    res = _correct(_canopy("planophile", n=20000))
    f = res.layer_fits[0]
    # planophile in Phytograph's convention: nu < mu, mean inclination ~27 deg
    mean_t = f.nu / (f.mu + f.nu) * 90.0
    assert f.nu < f.mu and 20.0 < mean_t < 34.0


def test_fitted_share_is_the_unmeshable_fraction():
    cv = _canopy("planophile")
    res = _correct(cv)
    for v, c in enumerate(cv["centers"]):
        m = cv["cell"] == v
        d = c - cv["O"]
        R = np.linalg.norm(d, axis=1)
        cos = np.abs(cv["nrm"][m] @ (d / R[:, None]).T)
        unmeshable = np.mean(~(cos > np.maximum(1 / ASPECT, R * STEP / LMAX)).any(axis=1))
        assert res.fitted_share[v] == pytest.approx(unmeshable, abs=0.04)


def test_streaming_in_chunks_gives_the_same_answer():
    cv = _canopy("spherical", n=3000)
    a, b = _correct(cv, chunks=1), _correct(cv, chunks=7)
    # The same answer to float32, not bit for bit: chunking reorders the sums, the
    # optimizer turns that into ~4e-7 on the fitted parameters, and G is evaluated in
    # float32. Measured up to 1.2e-7 over 2-41 chunks; which counts show it varies by CPU.
    np.testing.assert_allclose(a.gtheta, b.gtheta, rtol=1e-6)
    np.testing.assert_allclose(a.fitted_share, b.fitted_share, rtol=1e-6)


def test_is_deterministic():
    cv = _canopy("erectophile", n=3000)
    np.testing.assert_array_equal(_correct(cv).gtheta, _correct(cv).gtheta)


def test_a_sparse_layer_falls_back_to_spherical():
    cv = _canopy("planophile", n=8000, nz=2)
    # keep only a handful of the upper layer's triangles
    copies = []
    for tri, sid, cell in cv["copies"]:
        up = np.flatnonzero(cell >= 4)[:4]
        keep = np.r_[np.flatnonzero(cell < 4), up]
        copies.append((tri[keep], sid[keep], cell[keep]))
    cv["copies"] = copies
    res = _correct(cv)
    assert res.layer_fits[0].source == "fit"
    assert res.layer_fits[1].source == "fallback_sparse"
    assert res.stats["layers_fallback"] == 1


def test_a_voxel_without_triangles_takes_the_layer_distribution_g():
    cv = _canopy("spherical", n=6000)
    cv["copies"] = [(t[c != 3], s[c != 3], c[c != 3]) for t, s, c in cv["copies"]]
    res = _correct(cv)
    assert res.fitted_share[3] == 1.0
    # spherical: G is 0.5 from every direction
    assert res.gtheta[3] == pytest.approx(0.5, abs=0.02)


def test_a_fit_at_a_bound_is_flagged(monkeypatch):
    monkeypatch.setattr(ltg, "MU_NU_BOUNDS", (0.9, 1.1))
    res = _correct(_canopy("planophile"))
    assert res.layer_fits[0].at_bound
    assert res.stats["layers_at_bound"] == 1


def test_wood_triangles_are_left_out():
    cv = _canopy("spherical", n=3000)
    all_wood = _correct(cv, wood_mask=lambda v: np.ones(len(v), bool))
    assert all_wood.stats["triangles_in_grid"] == 0
    assert all_wood.stats["triangles_wood_excluded"] > 0
    assert all(f.source == "fallback_sparse" for f in all_wood.layer_fits)


def test_bridges_are_dropped_from_the_covered_part():
    cv = _canopy("spherical", n=3000)
    # an edge-on "bridge" for scanner 0 in cell 0: normal perpendicular to its beam
    o = cv["O"][0]
    p = np.array([-0.5, -0.5, 0.5])
    d = (p - o) / np.linalg.norm(p - o)
    e1 = np.cross(d, [0, 0, 1.0])
    e1 /= np.linalg.norm(e1)
    big = np.stack([p, p + 0.3 * d, p + 0.3 * e1])[None]      # contains the beam direction
    tri, sid, cell = cv["copies"][0]
    cv["copies"][0] = (np.r_[tri, big], np.r_[sid, 0], np.r_[cell, 0])
    res = _correct(cv)
    assert res.stats["bridge_area_fraction"] > 0
    np.testing.assert_allclose(res.gtheta[0], _true_g(cv)[0], atol=0.03)


def test_inactive_cells_are_not_computed():
    cv = _canopy("spherical", n=3000)
    res = _correct(cv, active=np.array([True, False, True, True]))
    assert res.gtheta[1] == 0.5 and np.isnan(res.fitted_share[1])


def test_g_stays_inside_helios_range():
    res = _correct(_canopy("planophile"))
    assert np.all((res.gtheta >= ltg.G_MIN) & (res.gtheta <= 1.0))


def test_rejects_mismatched_inputs():
    centers, layer = _grid()
    with pytest.raises(ValueError):
        ltg.TriGthetaCorrection(_scanners(), [STEP] * 3, LMAX, ASPECT, centers, layer)
    with pytest.raises(ValueError):
        ltg.TriGthetaCorrection(_scanners(), [STEP] * 4, 0.0, ASPECT, centers, layer)
    corr = ltg.TriGthetaCorrection(_scanners(), [STEP] * 4, LMAX, ASPECT, centers, layer)
    with pytest.raises(ValueError):
        corr.add_chunk(np.zeros((2, 9)), [0, 0], [0])


# ---------------------------------------------------------------- LIAD-based G
@pytest.mark.parametrize("kind", ["spherical", "planophile", "erectophile"])
def test_liad_g_is_exact_when_every_leaf_is_meshed(kind):
    """With nothing lost to meshing, the inclination histogram is the canopy's own, and the
    projection kernel turns it into the true G at each scanner's beam."""
    cv = _canopy(kind, n=20000)
    O = cv["O"]
    cv["copies"] = [(cv["tri"], np.full(len(cv["tri"]), s), cv["cell"]) for s in range(len(O))]
    res = _correct(cv, method="liad", aspect=1e9, lmax=1e9)
    np.testing.assert_allclose(res.gtheta, _true_g(cv), atol=0.015)
    assert [f.source for f in res.layer_fits] == ["liad"]


def test_liad_g_is_closer_than_helios_on_a_selective_mesh():
    cv = _canopy("spherical")
    truth = _true_g(cv)
    liad = _correct(cv, method="liad").gtheta
    assert np.all(np.abs(liad - truth) < 0.5 * np.abs(_helios_like_g(cv) - truth))


def test_liad_voxel_follows_its_own_leaves_given_enough_triangles():
    """Half the layer planophile, half erectophile: each voxel's G tracks its own leaves,
    shrunk toward the layer only by K / (n + K)."""
    a, b = _canopy("planophile", n=20000, seed=1), _canopy("erectophile", n=20000, seed=2)
    left = lambda cv: cv["cell"] % 2 == 0          # noqa: E731  (x < 0 cells)
    cv = dict(a)
    cv["nrm"] = np.where(left(a)[:, None], a["nrm"], b["nrm"])
    cv["tri"] = np.where(left(a)[:, None, None], a["tri"], b["tri"])
    cv["copies"] = [(cv["tri"], np.full(len(cv["tri"]), s), cv["cell"]) for s in range(4)]
    res = _correct(cv, method="liad", aspect=1e9, lmax=1e9)
    np.testing.assert_allclose(res.gtheta, _true_g(cv), atol=0.02)
    assert np.all(res.mesh_triangles > 10000)


def test_liad_voxel_without_triangles_takes_its_layer():
    cv = _canopy("planophile", n=8000)
    cv["copies"] = [(t[c != 3], s[c != 3], c[c != 3]) for t, s, c in cv["copies"]]
    res = _correct(cv, method="liad")
    assert res.mesh_triangles[3] == 0
    # same layer distribution, so G differs from a neighbor only by the beam directions
    assert abs(res.gtheta[3] - res.gtheta[0]) < 0.05


def test_liad_sparse_layer_falls_back_and_flat_layer_is_flagged():
    cv = _canopy("planophile", n=8000, nz=2)
    flat = np.array([0.0, 0.0, 1.0])
    copies = []
    for tri, sid, cell in cv["copies"]:
        keep = np.r_[np.flatnonzero(cell < 4), np.flatnonzero(cell >= 4)[:4]]
        copies.append((tri[keep], sid[keep], cell[keep]))
    cv["copies"] = copies
    res = _correct(cv, method="liad")
    assert res.layer_fits[1].source == "fallback_sparse"
    # a layer of horizontal triangles only (a ground plane) is flagged flat
    g = _canopy("spherical", n=4000)
    u = np.cross(flat, [1.0, 0, 0])
    p = np.column_stack([np.random.default_rng(3).uniform(-1, 1, (4000, 2)), np.full(4000, 0.05)])
    tri = np.stack([p, p + 0.01 * u, p + 0.01 * np.array([1.0, 0, 0])], axis=1)
    cell = (np.floor(p[:, 1] + 1) * 2 + np.floor(p[:, 0] + 1)).astype(int)
    g["copies"] = [(tri, np.full(4000, s), cell) for s in range(4)]
    res = _correct(g, method="liad", aspect=1e9, lmax=1e9)
    assert res.layer_fits[0].at_bound and res.layer_fits[0].mean_inclination_deg < 5


def test_liad_streaming_in_chunks_gives_the_same_answer():
    cv = _canopy("erectophile", n=3000)
    a, b = _correct(cv, method="liad"), _correct(cv, chunks=5, method="liad")
    np.testing.assert_allclose(a.gtheta, b.gtheta, rtol=1e-6)


def test_liad_g_follows_the_scanners_that_see_the_voxel():
    """A voxel meshed only by a near-overhead scanner takes that scanner's beam zenith, not
    an equal average with a horizontal scanner that never reached it. Planophile leaves make
    G depend strongly on zenith."""
    rng = np.random.default_rng(4)
    centers, layer = _grid()
    O = np.array([[0.0, 0.0, 8.0], [20.0, 0.0, 0.5]])            # overhead, and far to the side
    n = 6000
    pos = np.column_stack([rng.uniform(-1, 1, n), rng.uniform(-1, 1, n), rng.uniform(0, 1, n)])
    nrm = _normals(rng, n, "planophile")
    u = np.cross(nrm, [0.3, 0.5, 0.8])
    u /= np.linalg.norm(u, axis=1, keepdims=True)
    w = np.cross(nrm, u)
    tri = np.stack([pos + 0.01 * u, pos + 0.01 * (-0.5 * u + 0.866 * w),
                    pos + 0.01 * (-0.5 * u - 0.866 * w)], axis=1)
    ijk = np.floor(pos + [1, 1, 0]).astype(int)
    cell = ijk[:, 1] * 2 + ijk[:, 0]
    corr = ltg.TriGthetaCorrection(O, [STEP] * 2, 1e9, 1e9, centers, layer, method="liad")
    corr.add_chunk(tri.reshape(-1, 9), np.zeros(n, int), cell)    # only the overhead scanner
    visible = np.zeros((4, 2), bool)
    visible[:, 0] = True                                          # the side scanner returned nothing
    res = corr.finalize(scan_visible=visible)
    for v, c in enumerate(centers):
        d = (c - O[0]) / np.linalg.norm(c - O[0])
        m = cell == v
        assert res.gtheta[v] == pytest.approx(np.abs(nrm[m] @ d).mean(), abs=0.02)


def _leaf_tris(pos, nrm, size=0.01):
    u = np.cross(nrm, [0.3, 0.5, 0.8])
    u /= np.linalg.norm(u, axis=1, keepdims=True)
    w = np.cross(nrm, u)
    return np.stack([pos + size * u, pos + size * (-0.5 * u + 0.866 * w),
                     pos + size * (-0.5 * u - 0.866 * w)], axis=1)


def test_liad_scanner_weights_do_not_follow_how_much_each_scanner_meshed():
    """Two scanners both see the voxel. One meshes many more triangles, in proportion to
    how face-on it sees each leaf (as returns and triangles do). G must still be the equal
    average over the two scanners, not tilted toward the one that meshed more."""
    rng = np.random.default_rng(5)
    centers, layer = _grid()
    O = np.array([[0.0, 0.0, -6.0], [20.0, 0.0, 0.5]])           # below, and to the side
    n = 8000
    pos = np.column_stack([rng.uniform(-1, 1, n), rng.uniform(-1, 1, n), rng.uniform(0, 1, n)])
    nrm = _normals(rng, n, "planophile")
    tri = _leaf_tris(pos, nrm)
    cell = (np.floor(pos[:, 1] + 1) * 2 + np.floor(pos[:, 0] + 1)).astype(int)
    corr = ltg.TriGthetaCorrection(O, [STEP] * 2, 1e9, 1e9, centers, layer, method="liad")
    for s in range(2):
        d = (pos - O[s]) / np.linalg.norm(pos - O[s], axis=1, keepdims=True)
        copies = np.rint(4 * np.abs((nrm * d).sum(1))).astype(int)   # area-conserving copies
        rep_idx = np.repeat(np.arange(n), copies)
        corr.add_chunk(tri[rep_idx].reshape(-1, 9), np.full(len(rep_idx), s), cell[rep_idx])
    res = corr.finalize(scan_visible=np.ones((4, 2), bool))
    for v, c in enumerate(centers):
        m = cell == v
        d = (c - O) / np.linalg.norm(c - O, axis=1, keepdims=True)
        truth = np.abs(nrm[m] @ d.T).mean(axis=0).mean()
        assert res.gtheta[v] == pytest.approx(truth, abs=0.03)


def _overhead_planophile_with_bridges(rng, n_leaf=6000, n_bridge=3000):
    """Planophile leaves under an overhead scanner (every leaf seen nearly face on, so all
    are meshable) plus gap-bridging triangles edge-on to that beam."""
    centers, layer = _grid()
    O = np.array([[0.0, 0.0, 10.0]])
    pos = np.column_stack([rng.uniform(-1, 1, n_leaf), rng.uniform(-1, 1, n_leaf),
                           rng.uniform(0, 1, n_leaf)])
    nrm = _normals(rng, n_leaf, "planophile")
    nrm = nrm[np.abs(nrm[:, 2]) > 0.5]                           # leaves within 60 deg of flat
    pos = pos[:len(nrm)]
    bp = np.column_stack([rng.uniform(-1, 1, n_bridge), rng.uniform(-1, 1, n_bridge),
                          rng.uniform(0, 1, n_bridge)])
    d = (bp - O[0]) / np.linalg.norm(bp - O[0], axis=1, keepdims=True)
    side = np.cross(d, [1.0, 0.0, 0.0])
    side /= np.linalg.norm(side, axis=1, keepdims=True)
    bridges = np.stack([bp, bp + 0.03 * d, bp + 0.03 * side], axis=1)    # contains the beam
    tri = np.concatenate([_leaf_tris(pos, nrm), bridges])
    allpos = np.concatenate([pos, bp])
    cell = (np.floor(allpos[:, 1] + 1) * 2 + np.floor(allpos[:, 0] + 1)).astype(int)
    truth = []
    for c in centers:
        m = (np.floor(pos[:, 1] + 1) * 2 + np.floor(pos[:, 0] + 1)).astype(int) == len(truth)
        dc = (c - O[0]) / np.linalg.norm(c - O[0])
        truth.append(np.abs(nrm[m] @ dc).mean())
    return centers, layer, O, tri, cell, np.array(truth)


@pytest.mark.parametrize("rule", [True, False])
def test_liad_drops_bridges_with_the_bridge_rule(monkeypatch, rule):
    rng = np.random.default_rng(6)
    centers, layer, O, tri, cell, truth = _overhead_planophile_with_bridges(rng)
    monkeypatch.setattr(ltg, "LIAD_BRIDGE_RULE", rule)
    corr = ltg.TriGthetaCorrection(O, [STEP], LMAX, ASPECT, centers, layer, method="liad")
    corr.add_chunk(tri.reshape(-1, 9), np.zeros(len(tri), int), cell)
    g = corr.finalize().gtheta
    if rule:
        np.testing.assert_allclose(g, truth, atol=0.03)
    else:   # edge-on bridges read as upright leaves and pull G well down
        assert np.all(g < truth - 0.08)


def test_liad_histogram_is_weighted_by_area_and_sin_of_own_beam_zenith():
    """Bailey & Mahaffee's weight, checked directly: two triangles of known inclination,
    area and beam zenith land in their 5 deg bins with weight area x sin(zenith)."""
    centers, layer = _grid()
    O = np.array([[0.0, 0.0, 10.0], [10.0, 0.0, 0.5]])
    corr = ltg.TriGthetaCorrection(O, [STEP] * 2, 1e9, 1e9, centers, layer, method="liad")
    p = np.array([[0.5, 0.5, 0.5]])
    flat = np.array([[0.0, 0.0, 0.0], [0.04, 0.0, 0.0], [0.0, 0.02, 0.0]])        # area 4e-4, incl 0
    t45 = np.array([[0.0, 0.0, 0.0], [0.03, 0.0, 0.03], [0.0, 0.03, 0.0]])        # incl 45 deg
    tri = np.stack([flat + p, t45 + p])
    corr.add_chunk(tri.reshape(-1, 9), [0, 1], [3, 3])
    expect = np.zeros(ltg.LIAD_BINS)
    for t, s in zip(tri, (0, 1)):
        nrm = np.cross(t[1] - t[0], t[2] - t[0])
        area = 0.5 * np.linalg.norm(nrm)
        incl = np.degrees(np.arccos(abs(nrm[2]) / (2 * area)))
        d = t.mean(0) - O[s]
        sin_zen = np.linalg.norm(d[:2]) / np.linalg.norm(d)
        expect[min(int(incl / 5.0), ltg.LIAD_BINS - 1)] += area * sin_zen
    np.testing.assert_allclose(corr.l_layer[0], expect, rtol=1e-6)


def test_liad_is_leaf_only_when_wood_is_classified():
    """Upright 'wood' triangles among planophile leaves: with the wood mask the voxel G is
    the leaves' own; without it the wood pulls G down."""
    rng = np.random.default_rng(7)
    centers, layer, O, tri, cell, truth = _overhead_planophile_with_bridges(rng, n_bridge=0)
    n_wood = 3000
    wp = np.column_stack([rng.uniform(-1, 1, n_wood), rng.uniform(-1, 1, n_wood),
                          rng.uniform(0, 1, n_wood)])
    wn = np.column_stack([np.cos(a := rng.uniform(0, 2 * np.pi, n_wood)), np.sin(a),
                          np.full(n_wood, 0.6)])
    wn /= np.linalg.norm(wn, axis=1, keepdims=True)
    wood = _leaf_tris(wp, wn)
    all_tri = np.concatenate([tri, wood])
    all_cell = np.concatenate([cell, (np.floor(wp[:, 1] + 1) * 2 + np.floor(wp[:, 0] + 1)).astype(int)])
    is_wood = np.r_[np.zeros(len(tri), bool), np.ones(n_wood, bool)]
    lut = {t.tobytes(): w for t, w in zip(all_tri.astype(np.float64), is_wood)}

    def mask(v):
        return np.array([lut[x.tobytes()] for x in np.asarray(v, np.float64)])

    def run(wood_mask):
        corr = ltg.TriGthetaCorrection(O, [STEP], 1e9, 1e9, centers, layer, method="liad",
                                       wood_mask=wood_mask)
        corr.add_chunk(all_tri.reshape(-1, 9), np.zeros(len(all_tri), int), all_cell)
        return corr.finalize().gtheta
    np.testing.assert_allclose(run(mask), truth, atol=0.03)
    assert np.all(run(None) < truth - 0.05)


def test_wiring_maps_cells_layers_and_frames_on_a_rotated_terrain_grid():
    """_make_tri_gtheta_correction against a real Helios grid: world centers are Helios's
    rotated, terrain-shifted ones; layers are the lattice k; and the locator a reused mesh
    uses puts each world center back in its own cell."""
    pytest.importorskip("pyhelios")
    from pyhelios import LiDARCloud
    nx, ny, nz = 3, 2, 4
    offs = [0.0, 0.3, -0.2, 0.5, 0.1, -0.4]
    cloud = LiDARCloud()
    cloud.disableMessages()
    cloud.addScan(origin=[-5.0, 0.0, 1.0], Ntheta=100, theta_range=(0.5, 2.5),
                  Nphi=100, phi_range=(0.0, 6.28), exit_diameter=0.0, beam_divergence=0.0)
    cloud.addGrid(center=[1.0, 2.0, 3.0], size=[3.0, 2.0, 4.0], ndiv=[nx, ny, nz],
                  rotation=30.0, column_z_offsets=offs)
    scans = [dict(origin=[-5.0, 0.0, 1.0], theta_min=30.0, theta_max=130.0, n_theta=1001)]
    corr, locate = main._make_tri_gtheta_correction(
        cloud, scans, 0.05, 4.0, nx, ny, None, np.radians(30.0), offs, (nx, ny, nz))
    n = cloud.getGridCellCount()
    world = np.array([[c.x, c.y, c.z] for c in (cloud.getCellCenter(i) for i in range(n))])
    np.testing.assert_allclose(corr.centers, world)
    assert [int(k) for k in corr.layer] == [cloud.getCellGlobalIJK(i)[2] for i in range(n)]
    np.testing.assert_array_equal(locate(world), np.arange(n))
    np.testing.assert_allclose(corr.steps, [np.radians(0.1)])


def test_rejects_an_unknown_method():
    centers, layer = _grid()
    with pytest.raises(ValueError):
        ltg.TriGthetaCorrection(_scanners(), [STEP] * 4, LMAX, ASPECT, centers, layer, method="x")


# ---------------------------------------------------------------- endpoint wiring
import main  # noqa: E402

_FIXTURE_XYZ = os.path.join(os.path.dirname(__file__), "fixtures", "lad-leafcube", "leafcube.xyz")
_ORIGIN = [-5.0, 0.0, 0.5]


def _request(path=_FIXTURE_XYZ, fmt="x y z is_miss", **kw):
    scan = main.HeliosScanEntry(
        file_path=path, ascii_format=fmt, origin=_ORIGIN,
        n_theta=2600, n_phi=5200, theta_min=0, theta_max=180,
        phi_min=0, phi_max=360, return_type="single")
    return main.LADComputeRequest(
        scans=[scan], grid=main.HeliosGrid(center=[0, 0, 0.5], size=[1, 1, 1], nx=2, ny=2, nz=2),
        lmax=0.04, max_aspect_ratio=10, min_voxel_hits=1, **kw)


@pytest.fixture(scope="module")
def corrected():
    pytest.importorskip("pyhelios")
    return main._do_lad_computation(_request(gtheta_estimator="liad"))


def test_endpoint_reports_the_correction(corrected):
    r = corrected
    assert r["success"] is True, r.get("error")
    rep = r["gtheta_estimate"]
    assert r["gtheta_estimator"] == "liad" and rep["method"] == "liad"
    assert len(rep["layers"]) == 2 and rep["triangles_in_grid"] > 0
    assert rep["voxels_with_returns"] > 0
    # the bridge rule used the request's own Lmax and aspect (the renderer must send the
    # filter the reused mesh was cut at, not a placeholder)
    assert rep["bridge_rule_lmax"] == pytest.approx(0.04)
    assert rep["bridge_rule_aspect"] == pytest.approx(10.0)
    for c in r["cells"]:
        if c["hit_count"] > 0:
            assert c["gtheta_mesh_triangles"] >= 0
            assert 0.0 < c["gtheta"] <= 1.0


def test_endpoint_fit_estimator_reports_fitted_share():
    pytest.importorskip("pyhelios")
    r = main._do_lad_computation(_request(gtheta_estimator="fit"))
    assert r["success"] is True and r["gtheta_estimate"]["method"] == "fit"
    for c in r["cells"]:
        if c["hit_count"] > 0:
            assert 0.0 <= c["gtheta_fitted_share"] <= 1.0


def test_endpoint_defaults_to_liad():
    assert main.LADComputeRequest.model_fields["gtheta_estimator"].default == "liad"


def test_endpoint_own_beam_is_helios_unchanged():
    pytest.importorskip("pyhelios")
    r = main._do_lad_computation(_request(gtheta_estimator="own_beam"))
    assert r["success"] is True and r["gtheta_estimate"] is None
    assert r["gtheta_estimator"] == "own_beam"
    assert all("gtheta_fitted_share" not in c and "gtheta_mesh_triangles" not in c
               for c in r["cells"])


def test_endpoint_correction_differs_from_helios_g(corrected):
    pytest.importorskip("pyhelios")
    plain = main._do_lad_computation(_request(gtheta_estimator="own_beam"))
    by_idx = {c["index"]: c for c in plain["cells"]}
    diffs = [abs(c["gtheta"] - by_idx[c["index"]]["gtheta"]) for c in corrected["cells"]
             if c["hit_count"] > 0 and by_idx[c["index"]]["gtheta"] > 0]
    assert diffs and max(diffs) > 1e-3


def test_retained_mesh_path_matches_the_streamed_one(corrected, monkeypatch):
    monkeypatch.setenv("PHYTOGRAPH_LAD_TRI_STREAM", "0")
    r = main._do_lad_computation(_request(gtheta_estimator="liad"))
    a = {c["index"]: c["gtheta"] for c in corrected["cells"]}
    for c in r["cells"]:
        assert c["gtheta"] == pytest.approx(a[c["index"]], rel=1e-5, abs=1e-6)


def test_reused_mesh_is_corrected_too(corrected, monkeypatch):
    from pyhelios import LiDARCloud
    captured = {}
    real = LiDARCloud.triangulateHitPoints

    def spy(self, lmax, aspect):
        real(self, lmax, aspect)
        flat, scan = self.getTriangleVerticesAll()
        captured["flat"] = np.asarray(flat, np.float32).reshape(-1, 3)
        captured["scan"] = np.asarray(scan, np.int32)
    monkeypatch.setattr(LiDARCloud, "triangulateHitPoints", spy)
    monkeypatch.setenv("PHYTOGRAPH_LAD_TRI_STREAM", "0")
    main._do_lad_computation(_request(gtheta_estimator="own_beam"))
    monkeypatch.undo()
    verts = captured["flat"]
    idx = np.arange(len(verts), dtype=np.uint32).reshape(-1, 3)
    r = main._do_lad_computation(_request(gtheta_estimator="liad"),
                                 reuse_mesh=(verts, idx, captured["scan"]))
    assert r["success"] is True, r.get("error")
    assert r["gtheta_estimate"]["triangles_in_grid"] > 0
    a = {c["index"]: c["gtheta"] for c in corrected["cells"]}
    # a reused triangle is binned by centroid, a fresh one by its first vertex
    for c in r["cells"]:
        if c["hit_count"] > 0:
            assert c["gtheta"] == pytest.approx(a[c["index"]], rel=0.03, abs=1e-3)


def test_supplied_gtheta_ignores_the_correction_and_says_so():
    pytest.importorskip("pyhelios")
    r = main._do_lad_computation(_request(gtheta=0.5, gtheta_override=True, gtheta_estimator="liad"))
    assert r["success"] is True and r["gtheta_estimate"] is None
    assert r["gtheta_estimator"] == "supplied"
    assert any("gtheta_estimator" in w for w in r["warnings"])


def test_wood_is_excluded_and_blended(tmp_path, monkeypatch):
    pytest.importorskip("pyhelios")
    leaf_g = {}
    real_finalize = ltg.TriGthetaCorrection.finalize

    def spy(self, *a, **k):
        res = real_finalize(self, *a, **k)
        leaf_g["g"] = res.gtheta.copy()
        return res
    monkeypatch.setattr(ltg.TriGthetaCorrection, "finalize", spy)
    d = np.loadtxt(_FIXTURE_XYZ)
    rng = np.random.default_rng(0)
    cls = np.where(d[:, 3] == 0, rng.choice([main.WOOD_CLASS_WOOD, main.WOOD_CLASS_LEAF], len(d),
                                            p=[0.2, 0.8]), 0)
    p = tmp_path / "wood.xyz"
    np.savetxt(p, np.column_stack([d, cls]), fmt="%.6f %.6f %.6f %.1f %.1f")
    r = main._do_lad_computation(_request(str(p), "x y z is_miss wood_class", gtheta_estimator="liad"))
    assert r["success"] is True, r.get("error")
    assert r["gtheta_estimate"]["triangles_wood_excluded"] > 0
    # The corrected G is leaf-only, so it was blended with the wood coefficient by the
    # voxel's wood share of returns, exactly as a supplied leaf G is.
    gw = r["wood_gtheta"]
    checked = 0
    for c in r["cells"]:
        if c["hit_count"] > 0 and c.get("wood_fraction"):
            f = c["wood_fraction"]
            expect = min(1.0, max(1e-4, f * gw + (1 - f) * leaf_g["g"][c["index"]]))
            assert c["gtheta"] == pytest.approx(expect, rel=1e-5)
            checked += 1
    assert checked > 0


def test_leaf_cube_recovers_the_analytic_lad_and_g(corrected):
    """The lidar plugin's leaf cube: spherical leaves, LAD 2.0, G 0.5. 1 cm leaves at 6 mm
    spacing from one scanner, the case that broke the fit (LAD 3.3)."""
    assert corrected["total_leaf_area"] == pytest.approx(2.0, rel=0.15)
    for c in corrected["cells"]:
        if c["hit_count"] > 0:
            assert c["gtheta"] == pytest.approx(0.5, abs=0.05)


@pytest.mark.xfail(strict=True, reason=(
    "Known limit of the experimental fit (lad_tri_gtheta.py): on the leaf cube bridges "
    "dominate its kept mesh and it reads G low (LAD 3.3 against 2.0)."))
def test_fit_estimator_on_the_leaf_cube():
    pytest.importorskip("pyhelios")
    r = main._do_lad_computation(_request(gtheta_estimator="fit"))
    assert r["total_leaf_area"] == pytest.approx(2.0, rel=0.2)


def test_rounded_reused_mesh_still_excludes_wood(tmp_path, monkeypatch):
    """A reused mesh whose vertices are NOT bit-identical to the classified points (here
    rounded to 5 decimals, as an older export did; the app's own reuse path is exact).
    Wood must still be found through the 0.1 mm fallback; exact matching alone found 18
    wood triangles of 10,771 on the dev almond."""
    pytest.importorskip("pyhelios")
    from pyhelios import LiDARCloud
    d = np.loadtxt(_FIXTURE_XYZ)
    rng = np.random.default_rng(1)
    cls = np.where(d[:, 3] == 0, rng.choice([main.WOOD_CLASS_WOOD, main.WOOD_CLASS_LEAF], len(d),
                                            p=[0.2, 0.8]), 0)
    p = tmp_path / "wood.xyz"
    np.savetxt(p, np.column_stack([d, cls]), fmt="%.6f %.6f %.6f %.1f %.1f")
    req = _request(str(p), "x y z is_miss wood_class", gtheta_estimator="liad")
    cap = {}
    real = LiDARCloud.triangulateHitPoints

    def spy(self, lmax, aspect):
        real(self, lmax, aspect)
        flat, scan = self.getTriangleVerticesAll()
        cap["flat"] = np.asarray(flat, np.float32).reshape(-1, 3)
        cap["scan"] = np.asarray(scan, np.int32)
    monkeypatch.setattr(LiDARCloud, "triangulateHitPoints", spy)
    monkeypatch.setenv("PHYTOGRAPH_LAD_TRI_STREAM", "0")
    fresh = main._do_lad_computation(req)
    monkeypatch.undo()
    u, inv = np.unique(np.round(cap["flat"], 5), axis=0, return_inverse=True)
    reuse = main._do_lad_computation(
        req, reuse_mesh=(u.astype(np.float32), inv.ravel().reshape(-1, 3).astype(np.uint32), cap["scan"]))
    nf = fresh["gtheta_estimate"]["triangles_wood_excluded"]
    assert nf > 0
    assert reuse["gtheta_estimate"]["triangles_wood_excluded"] == pytest.approx(nf, rel=0.02)
    assert reuse["gtheta_estimate"]["wood_vertices_matched"] > 0.99
    assert not any("could not be left out" in w for w in reuse["warnings"])


def test_unmatchable_reused_mesh_keeps_wood_in_and_does_not_blend_it_twice(tmp_path, monkeypatch):
    """If the reused mesh's vertices cannot be matched to the classified points at all
    (here moved 0.5 mm, beyond the 0.1 mm lookup), wood stays in the estimate. The run
    must then say so and NOT blend the wood coefficient in on top."""
    pytest.importorskip("pyhelios")
    from pyhelios import LiDARCloud
    d = np.loadtxt(_FIXTURE_XYZ)
    rng = np.random.default_rng(2)
    cls = np.where(d[:, 3] == 0, rng.choice([main.WOOD_CLASS_WOOD, main.WOOD_CLASS_LEAF], len(d),
                                            p=[0.2, 0.8]), 0)
    p = tmp_path / "wood.xyz"
    np.savetxt(p, np.column_stack([d, cls]), fmt="%.6f %.6f %.6f %.1f %.1f")
    req = _request(str(p), "x y z is_miss wood_class", gtheta_estimator="liad")
    cap = {}
    real = LiDARCloud.triangulateHitPoints

    def spy(self, lmax, aspect):
        real(self, lmax, aspect)
        flat, scan = self.getTriangleVerticesAll()
        cap["flat"] = np.asarray(flat, np.float32).reshape(-1, 3)
        cap["scan"] = np.asarray(scan, np.int32)
    monkeypatch.setattr(LiDARCloud, "triangulateHitPoints", spy)
    monkeypatch.setenv("PHYTOGRAPH_LAD_TRI_STREAM", "0")
    main._do_lad_computation(req)
    monkeypatch.undo()
    verts = cap["flat"] + np.float32(5e-4)
    idx = np.arange(len(verts), dtype=np.uint32).reshape(-1, 3)
    r = main._do_lad_computation(req, reuse_mesh=(verts, idx, cap["scan"]))
    assert r["success"] is True, r.get("error")
    assert r["gtheta_estimate"]["wood_vertices_matched"] < 0.5
    assert any("could not be left out" in w for w in r["warnings"])
    checked = 0
    for c in r["cells"]:
        if c["hit_count"] > 0 and c.get("wood_fraction"):
            assert c["leaf_gtheta"] == pytest.approx(c["gtheta"])     # no blend
            checked += 1
    assert checked > 0

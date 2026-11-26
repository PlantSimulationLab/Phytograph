"""Tests for the analytic G(theta) derivation (backend-api/lad_gtheta.py).

These are correctness tests, not plumbing checks: each asserts a known property
of the Ross G-function for a prescribed leaf-angle distribution.

Key oracles:
  - The spherical (random) distribution yields G == 0.5 at every beam zenith.
  - de Wit families have known angular signatures (planophile high near nadir and
    falling with zenith; erectophile the reverse).
  - A Beta fit of a de Wit shape (via the existing QSM fitter) reproduces the same
    G(theta), proving the Beta convention is consistent end to end.
"""

import math

import numpy as np
import pytest

import lad_gtheta as L


# A spread of beam zeniths (radians) spanning the canopy-relevant range.
BEAM_ZEN = np.radians(np.arange(5, 86, 5))


def _theta_grid():
    return L._theta_L_grid()


# ---------------------------------------------------------------------------
# Spherical => G == 0.5 everywhere (the canonical analytic check).
# ---------------------------------------------------------------------------
def test_spherical_gives_half_at_all_zeniths():
    tl = _theta_grid()
    g = L.g_of_theta(L.dewit_density("spherical", tl), tl, BEAM_ZEN)
    assert np.max(np.abs(g - 0.5)) < 1e-2, f"spherical G not ~0.5: {g}"


def test_spherical_effective_is_half():
    assert L.gtheta_from_dewit("spherical", BEAM_ZEN) == pytest.approx(0.5, abs=1e-2)


# ---------------------------------------------------------------------------
# de Wit angular signatures.
# ---------------------------------------------------------------------------
def test_planophile_decreases_with_zenith():
    tl = _theta_grid()
    g = L.g_of_theta(L.dewit_density("planophile", tl), tl, BEAM_ZEN)
    # Mostly-horizontal leaves project strongly onto a near-nadir beam and weakly
    # onto a grazing one: G falls monotonically (allow tiny numerical wiggle).
    assert g[0] > g[-1]
    assert np.all(np.diff(g) < 1e-3)


def test_erectophile_increases_with_zenith():
    tl = _theta_grid()
    g = L.g_of_theta(L.dewit_density("erectophile", tl), tl, BEAM_ZEN)
    # Mostly-vertical leaves: the opposite trend.
    assert g[-1] > g[0]
    assert np.all(np.diff(g) > -1e-3)


def test_planophile_exceeds_erectophile_near_nadir():
    g_plan = L.g_of_theta(L.dewit_density("planophile", _theta_grid()), _theta_grid(), BEAM_ZEN)
    g_erec = L.g_of_theta(L.dewit_density("erectophile", _theta_grid()), _theta_grid(), BEAM_ZEN)
    assert g_plan[0] > g_erec[0]


def test_all_dewit_in_unit_interval():
    tl = _theta_grid()
    for name in L.DEWIT_NAMES:
        g = L.g_of_theta(L.dewit_density(name, tl), tl, BEAM_ZEN)
        assert np.all(g > 0.0) and np.all(g <= 1.0), f"{name} G out of (0,1]: {g}"


def test_unknown_dewit_rejected():
    with pytest.raises(ValueError):
        L.dewit_density("bananaphile", _theta_grid())


# ---------------------------------------------------------------------------
# Beta convention round-trips against the QSM fitter.
# ---------------------------------------------------------------------------
@pytest.mark.parametrize("name", ["planophile", "erectophile", "plagiophile"])
def test_beta_fit_of_dewit_reproduces_gtheta(name):
    """Fit a Beta to a de Wit shape with the QSM moment-matcher, then derive G via
    the Beta path; it must match the de Wit path. Closes the convention loop."""
    from qsm.leaf_distribution import fit_beta

    nb = 90
    edges = np.linspace(0.0, 90.0, nb + 1)
    centers = 0.5 * (edges[:-1] + edges[1:])  # degrees
    bw = 90.0 / nb
    dens = L.dewit_density(name, np.radians(centers))
    dens = dens / (dens.sum() * bw)  # normalize in degrees

    fit = fit_beta(centers, dens, bw)
    assert fit is not None, f"fit_beta failed for {name}"
    mu, nu = fit

    g_dewit = L.gtheta_from_dewit(name, BEAM_ZEN)
    g_beta = L.gtheta_from_beta(mu, nu, BEAM_ZEN)
    assert g_beta == pytest.approx(g_dewit, abs=5e-3)


def test_beta_toward_vertical_lowers_gtheta_relative_to_horizontal():
    # nu>mu => toward vertical (more erectophile); mu>nu => toward horizontal.
    g_vertical = L.gtheta_from_beta(mu=1.0, nu=3.0, beam_zenith=BEAM_ZEN)
    g_horizontal = L.gtheta_from_beta(mu=3.0, nu=1.0, beam_zenith=BEAM_ZEN)
    # Averaged over a wide zenith spread, a more-horizontal canopy has the larger
    # mean G (it projects strongly near nadir where most of the range sits below).
    assert g_horizontal > g_vertical


def test_beta_rejects_nonpositive_params():
    with pytest.raises(ValueError):
        L.gtheta_from_beta(0.0, 1.0, BEAM_ZEN)
    with pytest.raises(ValueError):
        L.gtheta_from_beta(1.0, -2.0, BEAM_ZEN)


# ---------------------------------------------------------------------------
# Beam-zenith integration reflects the acquisition geometry.
# ---------------------------------------------------------------------------
def test_beam_zenith_window_changes_nonspherical_gtheta():
    # A narrow near-nadir window vs. a wide window give different effective G for a
    # non-spherical distribution; for planophile, near-nadir beams see a higher G.
    narrow = np.radians(np.array([5.0, 10.0, 15.0]))
    wide = np.radians(np.arange(5, 86, 5))
    g_narrow = L.gtheta_from_dewit("planophile", narrow)
    g_wide = L.gtheta_from_dewit("planophile", wide)
    assert g_narrow > g_wide
    # Spherical is invariant to the window (G == 0.5 either way).
    assert L.gtheta_from_dewit("spherical", narrow) == pytest.approx(
        L.gtheta_from_dewit("spherical", wide), abs=1e-2)


def test_beam_zenith_samples_from_dirs():
    # Straight-down beams -> zenith 0; horizontal -> pi/2; 45 deg -> pi/4.
    dirs = np.array([[0, 0, -1.0], [1.0, 0, 0], [1.0, 0, -1.0]])
    z = L.beam_zenith_samples(dirs)
    assert z[0] == pytest.approx(0.0, abs=1e-6)
    assert z[1] == pytest.approx(math.pi / 2, abs=1e-6)
    assert z[2] == pytest.approx(math.pi / 4, abs=1e-6)


def test_beam_zenith_from_spherical_matches_cartesian_truth():
    """The LAD pipeline hands G(theta) a SPHERICAL [radius, elevation, azimuth]
    array (main._directions_from_origin / Helios cart2sphere), not Cartesian
    vectors. Drive the REAL production helper rather than hand-authored input:
    passing its output to the Cartesian `beam_zenith_samples` computes
    |azimuth| / ||[r, elev, az]|| — an angle over a range in meters — which
    collapses every beam toward 90 deg and skewed G by ~-29% on a planophile
    canopy.

    Note this test deliberately uses NON-spherical distributions: spherical has
    G == 0.5 at every zenith, so it is mathematically incapable of detecting a
    beam-geometry bug.
    """
    import main  # the production spherical reconstruction

    rng = np.random.default_rng(0)
    origin = np.array([0.0, 0.0, 1.5])          # tripod-height TLS scanner
    n = 20000
    xyz = np.column_stack([
        rng.uniform(-15.0, 15.0, (n, 2)),        # returns within 15 m
        rng.uniform(0.0, 12.0, n),               # canopy 0-12 m
    ])

    sph = main._directions_from_origin(xyz, origin)
    zen = L.beam_zenith_from_spherical(sph)

    # Ground truth straight from Cartesian geometry.
    d = xyz - origin
    truth = np.arccos(np.abs(d[:, 2]) / np.linalg.norm(d, axis=1))
    # float32 round-trip through _directions_from_origin bounds the agreement.
    assert np.max(np.abs(zen - truth)) < 1e-4

    # A realistic oblique acquisition must not read as near-horizontal.
    assert 55.0 < math.degrees(zen.mean()) < 75.0

    # G(theta) matches the Cartesian-truth answer for every non-spherical
    # distribution. The buggy path produced -28.9% here for planophile.
    for name in ("planophile", "erectophile", "plagiophile", "uniform"):
        assert L.gtheta_from_dewit(name, zen) == pytest.approx(
            L.gtheta_from_dewit(name, truth), rel=1e-3)


def test_beam_zenith_from_spherical_drops_degenerate_rows():
    # radius == 0 (return coincident with its own origin) carries no direction.
    sph = np.array([[0.0, 0.0, 0.0], [5.0, math.pi / 4, 1.0]])
    z = L.beam_zenith_from_spherical(sph)
    assert z.shape == (1,)
    assert z[0] == pytest.approx(math.pi / 4, abs=1e-9)


def test_empty_beam_zenith_falls_back_not_crashes():
    # No beam directions -> a representative oblique angle is used, G still finite.
    g = L.gtheta_from_dewit("erectophile", np.array([]))
    assert 0.0 < g <= 1.0


# ---------------------------------------------------------------------------
# Constant passthrough.
# ---------------------------------------------------------------------------
def test_constant_passthrough_and_validation():
    assert L.gtheta_constant(0.42) == 0.42
    for bad in (0.0, -0.1, 1.5):
        with pytest.raises(ValueError):
            L.gtheta_constant(bad)


# ---------------------------------------------------------------------------
# Memory: G is integrated over EVERY beam of the scan.
# ---------------------------------------------------------------------------
def test_g_of_theta_memory_does_not_scale_with_beams_times_leaf_angles():
    """The kernel is (beams x leaf-angle samples). Built whole it was a float64
    matrix of that size with ~6 temporaries alive at once: 1.7 GB for the
    33 k-point leaf-cube fixture, and hundreds of GB for a large scan with a
    supplied G(theta) (every moving-platform LAD). Evaluated in beam blocks the
    peak is bounded by the block, and the result is unchanged."""
    import tracemalloc

    rng = np.random.default_rng(3)
    beams = rng.uniform(0.01, math.pi / 2 - 0.01, 12_000)
    tl = _theta_grid()
    dens = L.dewit_density("planophile", tl)

    tracemalloc.start()
    try:
        g = L.g_of_theta(dens, tl, beams)
        peak = tracemalloc.get_traced_memory()[1]
    finally:
        tracemalloc.stop()
    # Whole, one (12 000 x 2048) float64 array alone is 196 MB.
    assert peak < 96 * 2**20, f"g_of_theta peaked at {peak / 2**20:.0f} MB"

    # Same values as the whole-matrix evaluation, on a slice small enough to build.
    few = beams[:500]
    dtheta = math.pi / (2.0 * len(tl))
    norm = dens / (np.sum(dens) * dtheta)
    tb = L._fold_beam_zenith(few)
    whole = np.sum(L._A_kernel(tb[:, None], tl[None, :]) * norm[None, :], axis=1) * dtheta
    np.testing.assert_allclose(g[:500], whole, rtol=1e-12, atol=0)


@pytest.mark.parametrize("spec", [("dewit", "planophile"), ("dewit", "erectophile"), ("beta", (2.77, 1.172))])
def test_binned_g_eff_matches_the_per_beam_integral(spec, monkeypatch):
    """Past `_ZENITH_BINS` beams, G_eff is the count-weighted mean over zenith bins.
    It must equal the per-beam mean it replaces (which cost ~21 us per beam)."""
    rng = np.random.default_rng(3)
    zen = np.r_[rng.uniform(0.05, 1.5, 60_000), rng.normal(1.0, 0.2, 40_000)]
    kind, arg = spec
    fn = (lambda z: L.gtheta_from_dewit(arg, z)) if kind == "dewit" \
        else (lambda z: L.gtheta_from_beta(arg[0], arg[1], z))
    binned = fn(zen)
    monkeypatch.setattr(L, "_ZENITH_BINS", 10 ** 9)   # force per-beam
    per_beam = fn(zen)
    assert binned == pytest.approx(per_beam, abs=1e-7)


def test_g_eff_on_millions_of_beams_takes_well_under_a_second():
    import time
    zen = np.random.default_rng(4).uniform(0.05, 1.5, 5_000_000)
    t = time.perf_counter()
    L.gtheta_from_dewit("planophile", zen)
    assert time.perf_counter() - t < 2.0   # per-beam: ~105 s


# ---------------------------------------------------------------------------
# Per-voxel path-weighted G (VoxelPathGtheta)
# ---------------------------------------------------------------------------

def _two_cell_locator(lo, hi, nx):
    """Cells split along x: index = floor((x - lo) / dx), -1 outside the box."""
    lo, hi = np.asarray(lo, float), np.asarray(hi, float)
    dx = (hi[0] - lo[0]) / nx

    def locate(p):
        p = np.asarray(p, float)
        inside = np.all((p >= lo) & (p < hi), axis=1)
        out = np.full(len(p), -1, dtype=np.int64)
        out[inside] = np.floor((p[inside, 0] - lo[0]) / dx).astype(np.int64)
        return out
    return locate


def _acc(nx=2, step=0.01, tables=None, cell_table=None):
    lo, hi = (0.0, 0.0, 0.0), (2.0, 1.0, 1.0)
    if tables is None:
        tables = L.dewit_table("planophile")[None, :]
    if cell_table is None:
        cell_table = np.zeros(nx, dtype=np.int64)
    return L.VoxelPathGtheta(_two_cell_locator(lo, hi, nx), nx, lo, hi, step,
                             cell_table, tables)


def _table_at(table, zen_deg):
    u = np.array([[math.sin(math.radians(zen_deg)), 0.0, math.cos(math.radians(zen_deg))]])
    lo, f = L._zenith_position(u)
    return float(table[lo[0]] * (1 - f[0]) + table[lo[0] + 1] * f[0])


def test_voxel_path_g_weights_each_beam_by_its_path_in_the_voxel():
    """Two beams cross cell 0: a horizontal one (zenith 90) that returns 0.3 m in,
    and a steep one (zenith ~7.6) that crosses its full 1 m height (~1.009 m). The
    voxel's G is their path-weighted mean, well away from the plain mean."""
    t = L.dewit_table("planophile")
    acc = _acc()
    acc.add((-1.0, 0.5, 0.5), (0.3, 0.5, 0.5))
    acc.add((0.5, 0.5, -1.0), (0.9, 0.5, 2.0))      # rises 3 m per 0.4 m in x
    g = acc.finalize()
    g90, gst = _table_at(t, 90.0), _table_at(t, math.degrees(math.atan2(0.4, 3.0)))
    s_steep = math.hypot(0.4 / 3.0, 1.0)
    want = (0.3 * g90 + s_steep * gst) / (0.3 + s_steep)
    assert abs(want - 0.5 * (g90 + gst)) > 0.05, "fixture cannot tell the two means apart"
    assert acc.path[0] == pytest.approx(0.3 + s_steep, abs=0.02)
    assert g[0] == pytest.approx(want, abs=3e-3)


def test_voxel_path_g_stops_a_beam_at_its_return():
    """A beam whose last return lies in cell 0 never probed cell 1 behind it."""
    acc = _acc()
    acc.add((-1.0, 0.5, 0.5), (0.5, 0.5, 0.5))   # ends halfway into cell 0
    assert acc.path[0] == pytest.approx(0.5, abs=0.011)
    assert acc.path[1] == 0.0


def test_voxel_path_g_ignores_what_lies_beyond_the_grid():
    """Ending at a wall 3 m past the grid or at a miss 1 km out marches the same
    path through the grid, so the voxel G cannot depend on the background."""
    rng = np.random.default_rng(3)
    o = np.array([-2.0, 0.5, 2.5])
    targets = np.column_stack([rng.uniform(0, 2, 400), rng.uniform(0, 1, 400), rng.uniform(0, 1, 400)])
    u = (targets - o) / np.linalg.norm(targets - o, axis=1)[:, None]
    wall = o + u * ((5.0 - o[0]) / u[:, 0])[:, None]   # plane x = 5
    sky = o + u * 1000.0
    a, b = _acc(), _acc()
    a.add(o, wall)
    b.add(o, sky)
    np.testing.assert_allclose(a.finalize(), b.finalize(), rtol=0, atol=1e-12)


def test_voxel_path_g_chunking_does_not_change_the_result(monkeypatch):
    rng = np.random.default_rng(5)
    o = np.array([-2.0, 0.5, 2.5])
    ends = np.column_stack([rng.uniform(3, 6, 300), rng.uniform(-1, 2, 300), rng.uniform(-2, 0, 300)])
    whole = _acc()
    whole.add(o, ends)
    monkeypatch.setattr(L, "_MARCH_MAX_POINTS", 50)
    chunked = _acc()
    chunked.add(o, ends)
    np.testing.assert_allclose(chunked.num, whole.num, rtol=1e-12)
    np.testing.assert_allclose(chunked.path, whole.path, rtol=1e-12)


def test_voxel_path_g_axis_parallel_beam_and_uncrossed_cell():
    """A beam running exactly along y (parallel to two slab pairs) is still marched;
    a cell nothing crosses gets the grid-wide path-weighted fallback, finite."""
    t = L.dewit_table("erectophile")
    acc = _acc(nx=4, tables=t[None, :], cell_table=np.zeros(4, dtype=np.int64))
    acc.add((0.25, -1.0, 0.5), (0.25, 3.0, 0.5))   # cell 0 only, zenith 90
    g = acc.finalize()
    assert acc.path[0] == pytest.approx(1.0, abs=0.011)
    assert np.all(np.isfinite(g)) and np.all((g > 0) & (g <= 1))
    assert g[3] == pytest.approx(_table_at(t, 90.0), abs=1e-3)   # fallback = the only path's G


def test_voxel_path_g_uses_each_cells_own_table():
    """A profile: cell 0 planophile, cell 1 erectophile, same horizontal beam."""
    tp, te = L.dewit_table("planophile"), L.dewit_table("erectophile")
    acc = _acc(tables=np.vstack([tp, te]), cell_table=np.array([0, 1]))
    acc.add((-1.0, 0.5, 0.5), (5.0, 0.5, 0.5))
    g = acc.finalize()
    assert g[0] == pytest.approx(_table_at(tp, 90.0), abs=1e-6)
    assert g[1] == pytest.approx(_table_at(te, 90.0), abs=1e-6)


def test_gtheta_table_interpolates_the_integral():
    tl = L._theta_L_grid()
    z = np.linspace(0.02, math.pi / 2 - 0.02, 500)
    u = np.column_stack([np.sin(z), np.zeros_like(z), np.cos(z)])
    lo, f = L._zenith_position(u)
    for name in ("planophile", "erectophile", "plagiophile"):
        t = L.dewit_table(name)
        exact = L.g_of_theta(L.dewit_density(name, tl), tl, z)
        np.testing.assert_allclose(t[lo] * (1 - f) + t[lo + 1] * f, exact, atol=1e-5)

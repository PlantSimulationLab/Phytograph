"""Derive the mean leaf-projection coefficient G(theta) from a prescribed
leaf-angle distribution, for the LAD inversion's "supply G(theta) directly" path.

Background
----------
The leaf-area-density (LAD) inversion converts beam attenuation into leaf area via
Beer's law, in which G(theta) is the mean fraction of leaf area projected onto the
plane perpendicular to a beam traveling at zenith angle ``theta``. Normally G(theta)
is estimated per voxel from a triangulated leaf surface. This module instead computes
G(theta) analytically from a *prescribed* leaf-inclination distribution g_L(theta_L)
(de Wit classical families, or a Goel-Strebel Beta), so a user with a known or assumed
canopy structure can skip triangulation entirely.

The math
--------
For a leaf-inclination distribution g_L(theta_L) with a uniform (random) azimuth, the
Ross G-function at beam zenith ``theta`` is the azimuthally-averaged projection

    G(theta) = integral_0^{pi/2} A(theta, theta_L) g_L(theta_L) dtheta_L

with the standard Warren-Wilson / Lemeur kernel (e.g. Wang et al. 2007, Eq. 4):

    x = cot(theta) * cot(theta_L)
    if |x| > 1:  A = |cos(theta) cos(theta_L)|
    else:        psi = arccos(x)
                 A = cos(theta) cos(theta_L) * (1 + (2/pi) * (tan(psi) - psi))

The spherical (random) distribution g_L = sin(theta_L) yields G == 0.5 at every beam
zenith, which is the canonical correctness check.

Beam zenith
-----------
G(theta) depends on the beam zenith, and the beams cross each voxel at their own
angles. The LAD inversion therefore uses a G per voxel (`VoxelPathGtheta`): the mean
of G over the beams crossing that voxel, weighted by their path through it, read from
a G-by-zenith table (`gtheta_table`). `gtheta_from_dewit` / `gtheta_from_beta` give
the mean over an arbitrary set of beam zeniths, for callers that want one number.

Beta convention
---------------
Matches the QSM leaf-angle convention (``qsm.leaf_angles.sample_beta_inclination``):
zenith = (pi/2) * b with b ~ Beta(alpha=nu, beta=mu), so the mean inclination fraction
is nu/(nu+mu) (nu = toward-vertical weight, mu = toward-horizontal weight). A Beta fit
produced by ``qsm.leaf_distribution.fit_beta`` therefore round-trips through here.
"""

from __future__ import annotations

import math
from typing import Sequence

import numpy as np
from scipy.stats import beta as _beta_dist

# Canonical de Wit leaf-inclination distributions (Bunnik 1978 / de Wit 1965 forms).
# Names are the user-facing menu values.
DEWIT_NAMES = (
    "spherical",
    "planophile",
    "erectophile",
    "plagiophile",
    "extremophile",
    "uniform",
)

# Number of inclination samples used for the numerical integral over theta_L. The
# integrand is smooth, so a modest grid is accurate to well under 1e-3.
_N_THETA_L = 2048
# Kernel elements (beams x leaf-angle samples) evaluated at once in `g_of_theta`:
# 1 M float64 = 8 MB per temporary, ~50 MB peak across the kernel's temporaries.
_KERNEL_BLOCK_ELEMENTS = 1 << 20


def _theta_L_grid() -> np.ndarray:
    """Midpoint inclination grid over (0, pi/2), avoiding the cot() singularities at
    the endpoints (theta_L = 0 and pi/2)."""
    edges = np.linspace(0.0, 0.5 * math.pi, _N_THETA_L + 1)
    return 0.5 * (edges[:-1] + edges[1:])


def dewit_density(name: str, theta_L: np.ndarray) -> np.ndarray:
    """Leaf-inclination density g_L(theta_L) for a named de Wit distribution,
    evaluated on ``theta_L`` (radians in [0, pi/2]). Not assumed pre-normalized;
    callers normalize numerically over the integration grid."""
    name = name.lower()
    t = np.asarray(theta_L, dtype=float)
    two_over_pi = 2.0 / math.pi
    if name == "spherical":
        # The spherical (random) distribution: density proportional to sin(theta_L).
        return np.sin(t)
    if name == "planophile":  # mostly horizontal leaves
        return two_over_pi * (1.0 + np.cos(2.0 * t))
    if name == "erectophile":  # mostly vertical leaves
        return two_over_pi * (1.0 - np.cos(2.0 * t))
    if name == "plagiophile":  # mostly oblique (~45 deg) leaves
        return two_over_pi * (1.0 - np.cos(4.0 * t))
    if name == "extremophile":  # bimodal: horizontal + vertical
        return two_over_pi * (1.0 + np.cos(4.0 * t))
    if name == "uniform":  # flat density across all inclinations
        return np.full_like(t, two_over_pi)
    raise ValueError(
        f"Unknown de Wit distribution '{name}'. Expected one of {DEWIT_NAMES}.")


def beta_density(mu: float, nu: float, theta_L: np.ndarray) -> np.ndarray:
    """Leaf-inclination density g_L(theta_L) for a Goel-Strebel Beta(mu, nu),
    in the Helios convention zenith = (pi/2) * b, b ~ Beta(alpha=nu, beta=mu).

    Change of variables b = theta_L / (pi/2): g_L(theta_L) = (2/pi) * Beta_pdf(b; nu, mu).
    """
    mu = max(1e-6, float(mu))
    nu = max(1e-6, float(nu))
    t = np.asarray(theta_L, dtype=float)
    b = t / (0.5 * math.pi)
    b = np.clip(b, 1e-9, 1.0 - 1e-9)
    return (2.0 / math.pi) * _beta_dist.pdf(b, a=nu, b=mu)


def _A_kernel(theta_beam: np.ndarray, theta_L: np.ndarray) -> np.ndarray:
    """Warren-Wilson / Lemeur projection kernel A(theta_beam, theta_L).

    ``theta_beam`` and ``theta_L`` broadcast against each other. Beam zeniths are
    expected in (0, pi/2]; fold > pi/2 to the supplement before calling.
    """
    tb = np.asarray(theta_beam, dtype=float)
    tl = np.asarray(theta_L, dtype=float)
    cos_b, cos_l = np.cos(tb), np.cos(tl)
    # cot = cos/sin; the midpoint grids keep sin away from zero.
    cot_b = cos_b / np.sin(tb)
    cot_l = cos_l / np.sin(tl)
    x = cot_b * cot_l
    # |x| > 1: beam and leaf-normal cones don't overlap -> A = |cos*cos|.
    simple = np.abs(cos_b * cos_l)
    # |x| <= 1: partial overlap.
    x_clipped = np.clip(x, -1.0, 1.0)
    psi = np.arccos(x_clipped)
    overlap = cos_b * cos_l * (1.0 + (2.0 / math.pi) * (np.tan(psi) - psi))
    return np.where(np.abs(x) > 1.0, simple, overlap)


def _fold_beam_zenith(theta_beam: np.ndarray) -> np.ndarray:
    """Fold beam zeniths into (0, pi/2] (the kernel is defined on the hemisphere;
    a downward-looking beam at theta and an upward one at pi-theta project leaves
    identically). Clamp away from the exact 0 / pi/2 singularities."""
    tb = np.asarray(theta_beam, dtype=float)
    tb = np.where(tb > 0.5 * math.pi, math.pi - tb, tb)
    return np.clip(tb, 1e-4, 0.5 * math.pi - 1e-4)


def g_of_theta(g_L_density: np.ndarray, theta_L: np.ndarray,
               theta_beam: np.ndarray) -> np.ndarray:
    """G(theta) for each beam zenith in ``theta_beam``, given a leaf-inclination
    density sampled on ``theta_L``. The density is normalized over the grid first."""
    tl = np.asarray(theta_L, dtype=float)
    dens = np.asarray(g_L_density, dtype=float)
    dtheta = math.pi / (2.0 * len(tl))  # uniform grid spacing
    norm = float(np.sum(dens) * dtheta)
    if norm <= 0:
        raise ValueError("Leaf-inclination density integrates to zero; cannot derive G(theta).")
    dens = dens / norm
    tb = np.atleast_1d(_fold_beam_zenith(theta_beam))
    # A is (n_beam, n_theta_L); integrate over theta_L. Built in beam blocks: the
    # kernel keeps ~6 temporaries of that shape alive, and n_beam is every beam
    # of the scan, so one whole matrix was 1.7 GB on a 33 k-point cloud.
    rows = max(1, _KERNEL_BLOCK_ELEMENTS // len(tl))
    g = np.empty(tb.shape[0], dtype=float)
    for start in range(0, tb.shape[0], rows):
        block = tb[start:start + rows]
        A = _A_kernel(block[:, None], tl[None, :])
        g[start:start + len(block)] = np.sum(A * dens[None, :], axis=1) * dtheta
    return g


# Zenith bins for G_eff. G is a smooth function of the beam zenith alone, so the
# mean over N beams equals the count-weighted mean over bins of their zeniths, to
# within the curvature of G across one bin (~1e-8 at this width). Integrating every
# beam instead cost ~21 us each: 3.6 min for a 10 M-hit scan, ~72 min for a
# 20-level profile, with no cancel point inside.
_ZENITH_BINS = 8192


def _gtheta_eff(g_L_density: np.ndarray, beam_zenith_samples: np.ndarray) -> float:
    """Mean G over the fired beams: G_eff = mean_b G(theta_beam_b). Falls back to the
    nadir-ish single angle when no beam zeniths are available."""
    tl = _theta_L_grid()
    samples = np.asarray(beam_zenith_samples, dtype=float)
    samples = samples[np.isfinite(samples)]
    if samples.size == 0:
        # No beam directions: evaluate at a representative oblique zenith (57.3 deg,
        # the angle where G is least sensitive to leaf inclination).
        samples = np.array([math.radians(57.3)])
    if samples.size > _ZENITH_BINS:
        counts, edges = np.histogram(_fold_beam_zenith(samples), bins=_ZENITH_BINS,
                                     range=(0.0, 0.5 * math.pi))
        populated = counts > 0
        centers = 0.5 * (edges[:-1] + edges[1:])[populated]
        weights = counts[populated].astype(float)
        g = g_of_theta(g_L_density, tl, centers)
        val = float(np.sum(g * weights) / np.sum(weights))
    else:
        g = g_of_theta(g_L_density, tl, samples)
        val = float(np.mean(g))
    # Numerical guard: keep strictly within (0, 1] so the native inversion accepts it.
    return float(min(1.0, max(1e-4, val)))


# ---------------------------------------------------------------------------
# Public API
# ---------------------------------------------------------------------------
def beam_zenith_samples(dirs: np.ndarray) -> np.ndarray:
    """Beam zenith angles (radians) from CARTESIAN per-beam ray directions.

    ``dirs`` is an (N, 3) array of (not necessarily normalized) Cartesian direction
    vectors ``[dx, dy, dz]``. The zenith is ``arccos(|dz| / |d|)`` — the absolute z
    keeps up/down beams together, consistent with the hemispheric kernel.

    NOTE: the LAD pipeline's `_directions_from_origin` returns SPHERICAL triples
    ``[radius, elevation, azimuth]``, NOT Cartesian vectors — passing those here
    computes ``|azimuth| / ||[r, elev, az]||``, which divides an angle by a range in
    meters and collapses every beam toward 90 degrees. Use
    `beam_zenith_from_spherical` for that array instead.
    """
    d = np.asarray(dirs, dtype=float)
    if d.ndim != 2 or d.shape[1] != 3:
        raise ValueError("dirs must be an (N, 3) array of beam directions")
    norm = np.linalg.norm(d, axis=1)
    good = norm > 0
    cosz = np.zeros(d.shape[0])
    cosz[good] = np.abs(d[good, 2]) / norm[good]
    cosz = np.clip(cosz, -1.0, 1.0)
    return np.arccos(cosz)[good]


def beam_zenith_from_spherical(dirs: np.ndarray) -> np.ndarray:
    """Beam zenith angles (radians) from the LAD pipeline's SPHERICAL beam array.

    ``dirs`` is the (N, 3) ``[radius, elevation, azimuth]`` array that
    `_directions_from_origin` (main.py) produces to mirror Helios's
    ``cart2sphere(xyz - origin)``. Elevation is measured from the horizontal plane,
    so the zenith is exactly ``pi/2 - |elevation|`` — no trig round-trip needed. The
    absolute elevation folds up/down beams together, matching
    `beam_zenith_samples`'s ``|dz|`` and the hemispheric kernel.

    Degenerate rows (radius == 0, i.e. a return coincident with its own origin) carry
    no direction and are dropped, mirroring the ``norm > 0`` filter in
    `beam_zenith_samples`.
    """
    d = np.asarray(dirs, dtype=float)
    if d.ndim != 2 or d.shape[1] != 3:
        raise ValueError("dirs must be an (N, 3) [radius, elevation, azimuth] array")
    good = d[:, 0] > 0
    elev = np.clip(d[good, 1], -np.pi / 2.0, np.pi / 2.0)
    return (np.pi / 2.0) - np.abs(elev)


def gtheta_constant(value: float) -> float:
    """Validate and pass through a constant G(theta) in (0, 1]."""
    v = float(value)
    if not (0.0 < v <= 1.0):
        raise ValueError(
            f"G(theta) must be in (0, 1] (0.5 = spherical), but {v} was given.")
    return v


def gtheta_from_dewit(name: str, beam_zenith: Sequence[float] | np.ndarray) -> float:
    """Effective G(theta) for a named de Wit distribution, integrated over the supplied
    beam zenith angles (radians)."""
    tl = _theta_L_grid()
    dens = dewit_density(name, tl)
    return _gtheta_eff(dens, np.asarray(beam_zenith, dtype=float))


def gtheta_from_beta(mu: float, nu: float,
                     beam_zenith: Sequence[float] | np.ndarray) -> float:
    """Effective G(theta) for a Goel-Strebel Beta(mu, nu), integrated over the supplied
    beam zenith angles (radians)."""
    if not (math.isfinite(mu) and math.isfinite(nu)) or mu <= 0 or nu <= 0:
        raise ValueError(f"Beta parameters must be finite and > 0, got mu={mu}, nu={nu}.")
    tl = _theta_L_grid()
    dens = beta_density(mu, nu, tl)
    return _gtheta_eff(dens, np.asarray(beam_zenith, dtype=float))


# ---------------------------------------------------------------------------
# Per-voxel G(theta): each voxel's G from the beams that cross it
# ---------------------------------------------------------------------------

# Zenith bins of a G table, read by linear interpolation. G is smooth in the beam
# zenith, so 1024 bins (0.09 deg) interpolate to within ~1e-6 of the integral while
# keeping each table to a ~2 M-element kernel integral.
_TABLE_BINS = 1024
# Sample points per marching chunk: each holds three float64 coordinates plus a few
# per-sample arrays, so 2 M points is ~150 MB at peak.
_MARCH_MAX_POINTS = 2_000_000


def gtheta_table(g_L_density: np.ndarray) -> np.ndarray:
    """G(theta) at the centers of `_TABLE_BINS` folded beam-zenith bins over
    [0, pi/2], for a leaf-inclination density sampled on `_theta_L_grid()`."""
    centers = (np.arange(_TABLE_BINS) + 0.5) * (0.5 * math.pi / _TABLE_BINS)
    return np.clip(g_of_theta(g_L_density, _theta_L_grid(), centers), 1e-4, 1.0)


def dewit_table(name: str) -> np.ndarray:
    """`gtheta_table` for a named de Wit distribution (raises on an unknown name)."""
    return gtheta_table(dewit_density(name, _theta_L_grid()))


def beta_table(mu: float, nu: float) -> np.ndarray:
    """`gtheta_table` for a Goel-Strebel Beta(mu, nu) (raises on invalid parameters)."""
    if not (math.isfinite(mu) and math.isfinite(nu)) or mu <= 0 or nu <= 0:
        raise ValueError(f"Beta parameters must be finite and > 0, got mu={mu}, nu={nu}.")
    return gtheta_table(beta_density(mu, nu, _theta_L_grid()))


def _zenith_position(unit_dirs: np.ndarray):
    """For each (N, 3) unit direction (up and down beams folded together), the table
    bin below its zenith and the fraction of the way to the next bin center, for
    linear interpolation between the two."""
    zen = np.arccos(np.clip(np.abs(unit_dirs[:, 2]), 0.0, 1.0))
    pos = zen * (_TABLE_BINS / (0.5 * math.pi)) - 0.5
    lo = np.clip(np.floor(pos).astype(np.int64), 0, _TABLE_BINS - 2)
    return lo, np.clip(pos - lo, 0.0, 1.0)


class VoxelPathGtheta:
    """Path-weighted G(theta) per voxel for a prescribed leaf-angle distribution.

    Beer's law attenuates a beam crossing a voxel by exp(-G(theta) * LAD * s), with s
    its path through the voxel, so the G that turns a voxel's measured attenuation into
    leaf area is the mean of G over the beams crossing it, each weighted by its path
    there. Every beam that crosses counts, hit or miss: a transmitted beam is as much a
    part of the voxel's measurement as an intercepted one. A beam stops at its last
    return, so a voxel behind it is not counted as probed by it.

    One G for the whole grid cannot do this. The grid's beams change angle with height
    and position, so one G is right on average and wrong per layer; and whichever beam
    population it is averaged over leaks in what lies beyond the canopy (returns from
    ground behind the grid, beams through its empty corners), which no voxel's leaves
    see.

    Beams are marched in steps of `step` (a fraction of the smallest voxel edge), each
    sample standing for the path between it and the next; `locate` maps sample points
    to cell indices (-1 outside), so rotated and terrain-following grids are handled by
    whoever built it. `cell_table[i]` names which row of `tables` (one G table per
    prescribed distribution, from `gtheta_table`) cell `i` uses.
    """

    def __init__(self, locate, n_cells: int, box_lo, box_hi, step: float,
                 cell_table: np.ndarray, tables: np.ndarray):
        if step <= 0:
            raise ValueError("The marching step must be positive.")
        self.locate = locate
        self.n_cells = int(n_cells)
        self.box_lo = np.asarray(box_lo, dtype=np.float64)
        self.box_hi = np.asarray(box_hi, dtype=np.float64)
        self.step = float(step)
        self.cell_table = np.asarray(cell_table, dtype=np.int64)
        self.tables = np.atleast_2d(np.asarray(tables, dtype=np.float64))
        self.num = np.zeros(self.n_cells)
        self.path = np.zeros(self.n_cells)
        self.zen_hist = np.zeros(_TABLE_BINS)  # path inside the grid per zenith bin

    def add(self, origins, ends, checkpoint=None, step=None) -> None:
        """March the beams origin -> end (rows of two (N, 3) arrays; an origin may be
        one (3,) point shared by every beam). A miss's end is its far placeholder.
        `step` overrides the marching step for these beams (a finer one resolves a
        return lying just inside a voxel face)."""
        step = self.step if step is None else float(step)
        e = np.asarray(ends, dtype=np.float64).reshape(-1, 3)
        o = np.broadcast_to(np.asarray(origins, dtype=np.float64), e.shape)
        d = e - o
        length = np.linalg.norm(d, axis=1)
        good = length > 0
        o, d, length = o[good], d[good], length[good]
        u = d / length[:, None]
        with np.errstate(divide="ignore", invalid="ignore"):
            t1 = (self.box_lo - o) / u
            t2 = (self.box_hi - o) / u
        # An axis the beam runs parallel to gives +-inf (or nan on a face): ignore it
        # there, and require the origin inside that slab instead.
        tlo = np.where(np.isnan(t1) | np.isnan(t2), -np.inf, np.minimum(t1, t2))
        thi = np.where(np.isnan(t1) | np.isnan(t2), np.inf, np.maximum(t1, t2))
        t_in = np.maximum(tlo.max(axis=1), 0.0)
        t_out = np.minimum(thi.min(axis=1), length)
        keep = t_out > t_in
        if not keep.any():
            return
        o, u, t_in, t_out = o[keep], u[keep], t_in[keep], t_out[keep]
        zbin, zfrac = _zenith_position(u)
        n_samp = np.ceil((t_out - t_in) / step).astype(np.int64)
        n_samp = np.maximum(n_samp, 1)
        csum = np.cumsum(n_samp)
        start = 0
        while start < len(n_samp):
            # Beams [start, stop) whose samples fit one chunk (always at least one beam).
            base = csum[start - 1] if start > 0 else 0
            stop = int(np.searchsorted(csum, base + _MARCH_MAX_POINTS, side="right"))
            stop = max(stop, start + 1)
            ns = n_samp[start:stop]
            beam = np.repeat(np.arange(start, stop), ns)
            first = np.repeat(np.cumsum(ns) - ns, ns)
            k = np.arange(len(beam)) - first
            seg_a = t_in[beam] + k * step
            seg_b = np.minimum(seg_a + step, t_out[beam])
            w = seg_b - seg_a
            t_mid = 0.5 * (seg_a + seg_b)
            cell = self.locate(o[beam] + t_mid[:, None] * u[beam])
            ok = (cell >= 0) & (w > 0)
            cell, w, zb, zf = cell[ok], w[ok], zbin[beam[ok]], zfrac[beam[ok]]
            row = self.cell_table[cell]
            g = self.tables[row, zb] * (1.0 - zf) + self.tables[row, zb + 1] * zf
            self.num += np.bincount(cell, weights=w * g, minlength=self.n_cells)
            self.path += np.bincount(cell, weights=w, minlength=self.n_cells)
            self.zen_hist += np.bincount(zb, weights=w, minlength=_TABLE_BINS)
            start = stop
            if checkpoint is not None:
                checkpoint()

    def table_fallback(self) -> np.ndarray:
        """Per table: G averaged over every beam's path inside the grid, the value a
        voxel no sampled beam crossed gets (it measured nothing, so its leaf area does
        not depend on it). With no path at all, the table's value at 57.3 deg, where G
        depends least on leaf inclination."""
        total = self.zen_hist.sum()
        if total > 0:
            return self.tables @ self.zen_hist / total
        ref = int(math.radians(57.3) * _TABLE_BINS / (0.5 * math.pi))
        return self.tables[:, ref].copy()

    def finalize(self) -> np.ndarray:
        """G per cell, in (0, 1]: the path-weighted mean over the beams that crossed
        it, or its table's grid-wide fallback where none did."""
        fb = self.table_fallback()[self.cell_table]
        crossed = self.path > 0
        g = np.where(crossed, self.num / np.where(crossed, self.path, 1.0), fb)
        return np.clip(g, 1e-4, 1.0)
